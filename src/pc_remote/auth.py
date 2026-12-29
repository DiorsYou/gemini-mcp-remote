"""完整 OAuth 2.1 授权层（RFC 9728 / RFC 8414 / RFC 7591 DCR / PKCE S256 / 一次性配对码）。

安全特性：
- 磁盘仅保存令牌、配对码、授权码的 SHA-256 摘要，绝不保存明文；
- 配对码默认 10 分钟有效、单次使用、连续猜错 5 次立即作废；
- 强制 PKCE S256 与 redirect_uri 主机白名单校验；
- Refresh Token 支持滚动轮换（Rotation），撤销即刻生效。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import html
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from .config import AppConfig, allowed_hostnames, is_loopback_host
from .security import (
    AuditLogger,
    atomic_write_json,
    constant_time_equal,
    generate_pairing_code,
    generate_token,
    normalize_pairing_code,
    read_json_or_default,
    sha256_text,
)

PAIRING_TTL_SEC = 600
AUTH_CODE_TTL_SEC = 300
ACCESS_TOKEN_TTL_SEC = 7200  # 2 小时访问令牌：降低高频刷新与网络抖动竞态；撤权仍即时生效
REFRESH_TOKEN_TTL_SEC = 30 * 24 * 3600
REFRESH_ROTATION_GRACE_SEC = 300  # 5 分钟轮换宽限期：容忍隧道闪断丢响应与 Google 多节点并发刷新
MAX_PAIRING_ATTEMPTS = 5
MAX_CLIENTS = 64


def pkce_s256_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


_PROXY_HEADERS = (
    "cf-connecting-ip",
    "cf-ray",
    "x-forwarded-for",
    "x-forwarded-host",
    "x-forwarded-proto",
    "x-real-ip",
    "forwarded",
)


def extract_host_name(host_header: str) -> str:
    raw = (host_header or "").strip()
    if not raw:
        return ""
    if raw.startswith("["):
        end = raw.find("]")
        return raw[1:end].lower() if end > 0 else ""
    return raw.rsplit(":", 1)[0].lower() if ":" in raw else raw.lower()


def is_allowed_host_header(request: Request, config: AppConfig) -> bool:
    """严格校验 Host 头，防御 DNS Rebinding 攻击。"""
    host = extract_host_name(request.headers.get("host", ""))
    return bool(host) and host in allowed_hostnames(config)


def has_proxy_headers(request: Request) -> bool:
    return any(h in request.headers for h in _PROXY_HEADERS)


def is_local_only_request(request: Request) -> bool:
    """管理接口与 /ui 严格要求：来自本机回环 IP、且绝不携带任何反向代理/隧道转发头。"""
    if has_proxy_headers(request):
        return False
    client_host = request.client.host if request.client else ""
    if not is_loopback_host(client_host):
        return False
    host = extract_host_name(request.headers.get("host", ""))
    return is_loopback_host(host)


def validate_redirect_uri(uri: str, config: AppConfig) -> bool:
    """严格校验 OAuth 回调地址：仅允许白名单 HTTPS 主机或可选回环地址。"""
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    if parsed.fragment or not parsed.netloc:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http":
        return config.allow_loopback_redirect and is_loopback_host(host)
    if parsed.scheme == "https":
        if host in {h.lower() for h in config.oauth_redirect_hosts}:
            return True
        if config.allow_loopback_redirect and is_loopback_host(host):
            return True
        return False
    return False


@dataclass
class TokenCheck:
    valid: bool
    subject: str = ""
    client_id: str = ""
    scope: str = ""
    reason: str = ""


class OAuthStore:
    """基于本地 JSON 文件的轻量 OAuth 状态存储（线程安全，原子落盘）。"""

    def __init__(self, state_dir: Path, audit: AuditLogger, *, rotation_grace_sec: int = REFRESH_ROTATION_GRACE_SEC) -> None:
        self.path = state_dir / "oauth_state.json"
        self.audit = audit
        self.rotation_grace_sec = max(0, int(rotation_grace_sec))
        self._lock = threading.Lock()
        # 仅驻留内存的短期幂等轮换缓存（绝不落盘明文令牌），用于吸收隧道闪断与并发刷新重试
        self._recent_rotations: dict[str, dict[str, Any]] = {}
        self._ensure_file()

    def _default(self) -> dict[str, Any]:
        return {
            "clients": {},
            "pairing_codes": {},
            "auth_codes": {},
            "access_tokens": {},
            "refresh_tokens": {},
            "csrf_tokens": {},
        }

    def _ensure_file(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            atomic_write_json(self.path, self._default())

    def _load(self) -> dict[str, Any]:
        data = read_json_or_default(self.path, self._default())
        if not isinstance(data, dict):
            return self._default()
        for k, v in self._default().items():
            if not isinstance(data.get(k), dict):
                data[k] = v
        return data

    def _save(self, data: dict[str, Any]) -> None:
        self._prune(data)
        atomic_write_json(self.path, data)

    def _prune(self, data: dict[str, Any]) -> None:
        now = time.time()
        for bucket in ("pairing_codes", "auth_codes", "access_tokens", "refresh_tokens", "csrf_tokens"):
            expired = [k for k, v in data[bucket].items() if float(v.get("expires_at", 0)) <= now]
            for k in expired:
                data[bucket].pop(k, None)
        # 清理已过宽限期的旧轮换 refresh_token 摘要
        expired_rotated = [
            k
            for k, v in data["refresh_tokens"].items()
            if v.get("rotated_at") and float(v.get("grace_until", 0)) <= now
        ]
        for k in expired_rotated:
            data["refresh_tokens"].pop(k, None)
        # 同步清理内存中的过期轮换缓存
        expired_mem = [k for k, v in self._recent_rotations.items() if float(v.get("grace_until", 0)) <= now]
        for k in expired_mem:
            self._recent_rotations.pop(k, None)

    def register_client(
        self,
        *,
        client_name: str,
        redirect_uris: list[str],
        grant_types: list[str],
        response_types: list[str],
        token_endpoint_auth_method: str,
    ) -> dict[str, Any]:
        with self._lock:
            data = self._load()
            if len(data["clients"]) >= MAX_CLIENTS:
                oldest = sorted(data["clients"].items(), key=lambda kv: kv[1].get("created_at", 0))
                for k, _ in oldest[: len(data["clients"]) - MAX_CLIENTS + 1]:
                    data["clients"].pop(k, None)
            client_id = "pcrm_" + generate_token(16)
            record = {
                "client_id": client_id,
                "client_name": (client_name or "MCP Client")[:80],
                "redirect_uris": redirect_uris,
                "grant_types": grant_types,
                "response_types": response_types,
                "token_endpoint_auth_method": token_endpoint_auth_method,
                "created_at": time.time(),
            }
            data["clients"][client_id] = record
            self._save(data)
        self.audit.log("oauth_client_registered", client_id=client_id, client_name=record["client_name"])
        return record

    def get_client(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._load()["clients"].get(client_id)

    def create_pairing_code(self, ttl_sec: int = PAIRING_TTL_SEC) -> tuple[str, float]:
        code = generate_pairing_code()
        digest = sha256_text(normalize_pairing_code(code))
        expires_at = time.time() + ttl_sec
        with self._lock:
            data = self._load()
            data["pairing_codes"][digest] = {
                "expires_at": expires_at,
                "attempts": 0,
                "used": False,
            }
            self._save(data)
        self.audit.log("oauth_pairing_created", expires_at=round(expires_at, 1))
        return code, expires_at

    def consume_pairing_code(self, raw_code: str) -> tuple[bool, str]:
        """校验并一次性消费配对码；任意未过期配对码输错都会递增失败计数，防止暴力破解。"""
        norm = normalize_pairing_code(raw_code)
        if not norm:
            return False, "请输入配对码。"
        digest = sha256_text(norm)
        with self._lock:
            data = self._load()
            self._prune(data)
            active = {k: v for k, v in data["pairing_codes"].items() if not v.get("used")}
            if not active:
                self._save(data)
                return False, "当前没有有效配对码，请先在本机运行 pc-remote pair 生成。"
            matched_key = None
            for k in active:
                if constant_time_equal(k, digest):
                    matched_key = k
                    break
            if matched_key is None:
                # 对全部未使用的配对码累计失败次数，到达阈值立即销毁
                for k in list(active.keys()):
                    rec = data["pairing_codes"][k]
                    rec["attempts"] = int(rec.get("attempts", 0)) + 1
                    if rec["attempts"] >= MAX_PAIRING_ATTEMPTS:
                        data["pairing_codes"].pop(k, None)
                self._save(data)
                self.audit.log("oauth_pairing_failed")
                return False, "配对码错误（连续输错 5 次会自动作废）。"
            data["pairing_codes"].pop(matched_key, None)
            self._save(data)
        self.audit.log("oauth_pairing_consumed")
        return True, ""

    def issue_csrf(self, binding: str, ttl_sec: int = 600) -> str:
        token = generate_token(24)
        digest = sha256_text(token)
        with self._lock:
            data = self._load()
            data["csrf_tokens"][digest] = {
                "binding": sha256_text(binding),
                "expires_at": time.time() + ttl_sec,
            }
            self._save(data)
        return token

    def verify_csrf(self, token: str, binding: str) -> bool:
        if not token:
            return False
        digest = sha256_text(token)
        expected_binding = sha256_text(binding)
        with self._lock:
            data = self._load()
            rec = data["csrf_tokens"].pop(digest, None)
            self._save(data)
        if not rec:
            return False
        return float(rec.get("expires_at", 0)) > time.time() and constant_time_equal(
            str(rec.get("binding", "")), expected_binding
        )

    def create_auth_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        resource: str,
    ) -> str:
        code = generate_token(24)
        digest = sha256_text(code)
        with self._lock:
            data = self._load()
            data["auth_codes"][digest] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": code_challenge,
                "code_challenge_method": code_challenge_method,
                "scope": scope,
                "resource": resource,
                "expires_at": time.time() + AUTH_CODE_TTL_SEC,
            }
            self._save(data)
        return code

    def consume_auth_code(self, code: str) -> dict[str, Any] | None:
        digest = sha256_text(code)
        with self._lock:
            data = self._load()
            rec = data["auth_codes"].pop(digest, None)
            self._save(data)
        if not rec or float(rec.get("expires_at", 0)) <= time.time():
            return None
        return rec

    def _mint_pair_into(
        self,
        data: dict[str, Any],
        *,
        client_id: str,
        scope: str,
        resource: str,
        now: float,
    ) -> tuple[dict[str, Any], str, str]:
        """在已持有 _lock 的前提下生成一对新令牌并写入 data（尚未落盘）。"""
        access_token = generate_token(32)
        refresh_token = generate_token(32)
        access_digest = sha256_text(access_token)
        refresh_digest = sha256_text(refresh_token)
        data["access_tokens"][access_digest] = {
            "client_id": client_id,
            "scope": scope,
            "resource": resource,
            "expires_at": now + ACCESS_TOKEN_TTL_SEC,
            "subject": "owner",
        }
        data["refresh_tokens"][refresh_digest] = {
            "client_id": client_id,
            "scope": scope,
            "resource": resource,
            "expires_at": now + REFRESH_TOKEN_TTL_SEC,
            "subject": "owner",
        }
        pair = {
            "access_token": access_token,
            "token_type": "Bearer",
            "expires_in": ACCESS_TOKEN_TTL_SEC,
            "refresh_token": refresh_token,
            "scope": scope,
        }
        return pair, access_digest, refresh_digest

    def issue_token_pair(self, *, client_id: str, scope: str, resource: str) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            data = self._load()
            pair, _, _ = self._mint_pair_into(
                data,
                client_id=client_id,
                scope=scope,
                resource=resource,
                now=now,
            )
            self._save(data)
        self.audit.log("oauth_tokens_issued", client_id=client_id, scope=scope)
        return pair

    def rotate_refresh_token(self, refresh_token: str, client_id: str) -> dict[str, Any] | None:
        digest = sha256_text(refresh_token)
        now = time.time()
        grace_mode = ""
        issued_client = ""
        issued_scope = "mcp"
        result_pair: dict[str, Any] | None = None

        with self._lock:
            data = self._load()
            self._prune(data)

            # 1. 内存级幂等宽限命中：同一次轮换在宽限期内被重试（隧道丢包/多节点并发），返回同一对新令牌
            cached = self._recent_rotations.get(digest)
            if cached is not None and float(cached.get("grace_until", 0)) > now:
                if client_id and cached.get("client_id") != client_id:
                    return None
                new_ref_digest = str(cached.get("new_refresh_digest", ""))
                new_ref_rec = data["refresh_tokens"].get(new_ref_digest)
                if new_ref_rec and float(new_ref_rec.get("expires_at", 0)) > now:
                    grace_mode = "memory"
                    issued_client = str(cached["client_id"])
                    result_pair = dict(cached["pair"])
                else:
                    # 已被撤销，立即清除宽限缓存
                    self._recent_rotations.pop(digest, None)
                    return None
            else:
                rec = data["refresh_tokens"].get(digest)
                if not rec or float(rec.get("expires_at", 0)) <= now:
                    self._save(data)
                    return None
                if client_id and rec.get("client_id") != client_id:
                    return None

                issued_client = str(rec["client_id"])
                issued_scope = str(rec.get("scope", "mcp"))
                resource = str(rec.get("resource", ""))

                # 2. 磁盘级宽限命中（例如网关恰好在轮换后重启，内存缓存丢失，但仍处于宽限期内）
                if rec.get("rotated_at"):
                    grace_until = float(rec.get("grace_until", 0))
                    replaced_by = str(rec.get("replaced_by", ""))
                    if grace_until <= now or (replaced_by and replaced_by not in data["refresh_tokens"]):
                        data["refresh_tokens"].pop(digest, None)
                        self._save(data)
                        return None
                    pair, new_acc_digest, new_ref_digest = self._mint_pair_into(
                        data,
                        client_id=issued_client,
                        scope=issued_scope,
                        resource=resource,
                        now=now,
                    )
                    self._recent_rotations[digest] = {
                        "grace_until": grace_until,
                        "client_id": issued_client,
                        "new_access_digest": new_acc_digest,
                        "new_refresh_digest": new_ref_digest,
                        "pair": dict(pair),
                    }
                    self._save(data)
                    grace_mode = "disk_restart"
                    result_pair = pair
                else:
                    # 3. 正常首次轮换：单次加锁、单次原子落盘，并保留短期宽限标记
                    pair, new_acc_digest, new_ref_digest = self._mint_pair_into(
                        data,
                        client_id=issued_client,
                        scope=issued_scope,
                        resource=resource,
                        now=now,
                    )
                    if self.rotation_grace_sec > 0:
                        grace_until = now + self.rotation_grace_sec
                        rec["rotated_at"] = now
                        rec["grace_until"] = grace_until
                        rec["replaced_by"] = new_ref_digest
                        self._recent_rotations[digest] = {
                            "grace_until": grace_until,
                            "client_id": issued_client,
                            "new_access_digest": new_acc_digest,
                            "new_refresh_digest": new_ref_digest,
                            "pair": dict(pair),
                        }
                    else:
                        data["refresh_tokens"].pop(digest, None)
                    self._save(data)
                    result_pair = pair

        if grace_mode:
            self.audit.log("oauth_refresh_grace_hit", client_id=issued_client, mode=grace_mode)
        elif result_pair is not None:
            self.audit.log("oauth_tokens_issued", client_id=issued_client, scope=issued_scope)
        return result_pair

    def verify_access_token(self, token: str, expected_resource: str) -> TokenCheck:
        digest = sha256_text(token)
        with self._lock:
            data = self._load()
            rec = data["access_tokens"].get(digest)
        if not rec:
            return TokenCheck(False, reason="unknown_token")
        if float(rec.get("expires_at", 0)) <= time.time():
            return TokenCheck(False, reason="expired_token")
        res = str(rec.get("resource", ""))
        if res and expected_resource and res.rstrip("/") != expected_resource.rstrip("/"):
            return TokenCheck(False, reason="resource_mismatch")
        return TokenCheck(
            True,
            subject=str(rec.get("subject", "owner")),
            client_id=str(rec.get("client_id", "")),
            scope=str(rec.get("scope", "mcp")),
        )

    def revoke_token(self, token: str) -> bool:
        digest = sha256_text(token)
        with self._lock:
            data = self._load()
            removed_acc = data["access_tokens"].pop(digest, None)
            removed_ref = data["refresh_tokens"].pop(digest, None)
            removed = bool(removed_acc or removed_ref)
            # 若撤销的是已轮换旧令牌或新令牌，同步吊销关联记录并清空宽限缓存
            if removed_ref and removed_ref.get("replaced_by"):
                data["refresh_tokens"].pop(str(removed_ref["replaced_by"]), None)
            cached = self._recent_rotations.pop(digest, None)
            if cached:
                data["access_tokens"].pop(str(cached.get("new_access_digest", "")), None)
                data["refresh_tokens"].pop(str(cached.get("new_refresh_digest", "")), None)
                removed = True
            for old_d in list(self._recent_rotations.keys()):
                ent = self._recent_rotations[old_d]
                if ent.get("new_refresh_digest") == digest or ent.get("new_access_digest") == digest:
                    self._recent_rotations.pop(old_d, None)
                    data["refresh_tokens"].pop(old_d, None)
            for k in list(data["refresh_tokens"].keys()):
                if data["refresh_tokens"][k].get("replaced_by") == digest:
                    data["refresh_tokens"].pop(k, None)
            self._save(data)
        if removed:
            self.audit.log("oauth_token_revoked")
        return removed

    def revoke_all(self) -> int:
        with self._lock:
            data = self._load()
            active_refresh = sum(1 for v in data["refresh_tokens"].values() if not v.get("rotated_at"))
            count = len(data["access_tokens"]) + active_refresh + len(data["auth_codes"]) + len(data["pairing_codes"])
            data["access_tokens"] = {}
            data["refresh_tokens"] = {}
            data["auth_codes"] = {}
            data["pairing_codes"] = {}
            self._recent_rotations.clear()
            self._save(data)
        self.audit.log("oauth_all_revoked", count=count)
        return count

    def active_grant_summary(self) -> dict[str, int]:
        with self._lock:
            data = self._load()
            self._prune(data)
            return {
                "clients": len(data["clients"]),
                "active_access_tokens": len(data["access_tokens"]),
                "active_refresh_tokens": sum(1 for v in data["refresh_tokens"].values() if not v.get("rotated_at")),
                "active_pairing_codes": len(data["pairing_codes"]),
            }


def _render_authorize_html(
    *,
    client_name: str,
    redirect_uri: str,
    access_level: str,
    csrf_token: str,
    hidden_fields: dict[str, str],
    error: str = "",
) -> str:
    inputs = "\n".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in hidden_fields.items()
    )
    err_block = f'<div class="err">{html.escape(error)}</div>' if error else ""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权连接到本机 · pc-remote-mcp</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#f4f6f8; color:#1c2530; margin:0; padding:24px; display:flex; justify-content:center; }}
  .card {{ max-width:440px; width:100%; background:#fff; border-radius:14px; padding:28px; box-shadow:0 8px 30px rgba(0,0,0,.08); }}
  h1 {{ font-size:20px; margin:0 0 8px; }}
  .meta {{ background:#f0f4f8; padding:12px; border-radius:8px; font-size:13px; margin:14px 0; line-height:1.6; word-break:break-all; }}
  .err {{ background:#fdecec; color:#9b1c1c; padding:10px 12px; border-radius:8px; font-size:13px; margin:12px 0; }}
  label {{ display:block; font-size:13px; font-weight:600; margin:16px 0 6px; }}
  input[type=text] {{ width:100%; box-sizing:border-box; padding:10px 12px; font-size:16px; letter-spacing:1.5px; border:1px solid #cbd5e1; border-radius:8px; }}
  button {{ width:100%; margin-top:16px; padding:11px; border:none; border-radius:8px; font-size:15px; font-weight:600; color:#fff; background:#0f766e; cursor:pointer; }}
  .hint {{ font-size:12px; color:#64748b; margin-top:14px; line-height:1.5; }}
</style>
</head>
<body>
<div class="card">
  <h1>确认授权本机 MCP 访问</h1>
  <div class="meta">
    <div><strong>请求客户端：</strong>{html.escape(client_name)}</div>
    <div><strong>当前开放权限：</strong>{html.escape(access_level)}</div>
    <div><strong>回调地址：</strong>{html.escape(redirect_uri)}</div>
  </div>
  {err_block}
  <form method="post" action="/authorize">
    <input type="hidden" name="csrf_token" value="{html.escape(csrf_token)}">
    {inputs}
    <label for="pairing_code">输入本机一次性配对码</label>
    <input id="pairing_code" name="pairing_code" type="text" placeholder="XXXX-XXXX-XXXX" autocomplete="off" required>
    <button type="submit">验证配对码并授权</button>
  </form>
  <p class="hint">请在本机终端运行 <code>pc-remote pair</code> 生成 10 分钟有效的一次性配对码。切勿把配对码发送给任何聊天机器人或陌生人。</p>
</div>
</body>
</html>"""


class OAuthController:
    """封装所有 OAuth 2.1 HTTP 端点。"""

    def __init__(self, config: AppConfig, store: OAuthStore) -> None:
        self.config = config
        self.store = store

    @property
    def mcp_resource_url(self) -> str:
        return f"{self.config.public_url}/mcp"

    def www_authenticate_header(self, error: str = "") -> str:
        parts = [
            'Bearer realm="pc-remote-mcp"',
            f'resource_metadata="{self.config.public_url}/.well-known/oauth-protected-resource/mcp"',
            'scope="mcp"',
        ]
        if error:
            parts.append(f'error="{error}"')
        return ", ".join(parts)

    async def protected_resource_metadata(self, request: Request) -> Response:
        return JSONResponse(
            {
                "resource": self.mcp_resource_url,
                "authorization_servers": [self.config.public_url],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp"],
                "resource_name": "pc-remote-mcp",
            }
        )

    async def authorization_server_metadata(self, request: Request) -> Response:
        base = self.config.public_url
        return JSONResponse(
            {
                "issuer": base,
                "authorization_endpoint": f"{base}/authorize",
                "token_endpoint": f"{base}/token",
                "registration_endpoint": f"{base}/register",
                "revocation_endpoint": f"{base}/revoke",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
                "code_challenge_methods_supported": ["S256"],
                "scopes_supported": ["mcp"],
            }
        )

    async def register(self, request: Request) -> Response:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid_client_metadata", "error_description": "Invalid JSON"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "invalid_client_metadata"}, status_code=400)
        redirect_uris = body.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris or not all(isinstance(u, str) for u in redirect_uris):
            return JSONResponse({"error": "invalid_redirect_uri", "error_description": "redirect_uris required"}, status_code=400)
        for uri in redirect_uris:
            if not validate_redirect_uri(uri, self.config):
                return JSONResponse(
                    {"error": "invalid_redirect_uri", "error_description": f"Redirect host not allowed: {uri}"},
                    status_code=400,
                )
        grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
        response_types = body.get("response_types") or ["code"]
        auth_method = str(body.get("token_endpoint_auth_method") or "none")
        record = self.store.register_client(
            client_name=str(body.get("client_name") or "MCP Client"),
            redirect_uris=redirect_uris,
            grant_types=[str(x) for x in grant_types],
            response_types=[str(x) for x in response_types],
            token_endpoint_auth_method=auth_method,
        )
        return JSONResponse(
            {
                "client_id": record["client_id"],
                "client_id_issued_at": int(record["created_at"]),
                "client_name": record["client_name"],
                "redirect_uris": record["redirect_uris"],
                "grant_types": record["grant_types"],
                "response_types": record["response_types"],
                "token_endpoint_auth_method": record["token_endpoint_auth_method"],
            },
            status_code=201,
        )

    def _validate_auth_params(self, params: dict[str, str]) -> tuple[dict[str, Any] | None, str]:
        client_id = params.get("client_id", "")
        redirect_uri = params.get("redirect_uri", "")
        response_type = params.get("response_type", "")
        code_challenge = params.get("code_challenge", "")
        method = params.get("code_challenge_method", "")

        client = self.store.get_client(client_id)
        if not client:
            return None, "未知的 client_id，请重新连接应用以完成动态注册。"
        if redirect_uri not in client.get("redirect_uris", []) or not validate_redirect_uri(redirect_uri, self.config):
            return None, "非法的 redirect_uri。"
        if response_type != "code":
            return None, "仅支持 response_type=code。"
        if method != "S256" or len(code_challenge) < 32:
            return None, "必须提供有效的 PKCE S256 参数。"
        return client, ""

    def _binding_str(self, params: dict[str, str]) -> str:
        keys = ("client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "scope", "resource")
        return "|".join(params.get(k, "") for k in keys)

    async def authorize_get(self, request: Request) -> Response:
        params = {k: str(v) for k, v in request.query_params.items()}
        client, err = self._validate_auth_params(params)
        if err or client is None:
            return HTMLResponse(f"<h3>授权参数无效</h3><p>{html.escape(err)}</p>", status_code=400)
        keep_keys = ("client_id", "redirect_uri", "response_type", "state", "code_challenge", "code_challenge_method", "scope", "resource")
        hidden = {k: params[k] for k in keep_keys if k in params}
        csrf = self.store.issue_csrf(self._binding_str(hidden))
        return HTMLResponse(
            _render_authorize_html(
                client_name=str(client["client_name"]),
                redirect_uri=params["redirect_uri"],
                access_level=self.config.access_level,
                csrf_token=csrf,
                hidden_fields=hidden,
            )
        )

    async def authorize_post(self, request: Request) -> Response:
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        client, err = self._validate_auth_params(params)
        if err or client is None:
            return HTMLResponse(f"<h3>授权参数无效</h3><p>{html.escape(err)}</p>", status_code=400)
        keep_keys = ("client_id", "redirect_uri", "response_type", "state", "code_challenge", "code_challenge_method", "scope", "resource")
        hidden = {k: params[k] for k in keep_keys if k in params}
        binding = self._binding_str(hidden)

        if not self.store.verify_csrf(params.get("csrf_token", ""), binding):
            csrf = self.store.issue_csrf(binding)
            return HTMLResponse(
                _render_authorize_html(
                    client_name=str(client["client_name"]),
                    redirect_uri=params["redirect_uri"],
                    access_level=self.config.access_level,
                    csrf_token=csrf,
                    hidden_fields=hidden,
                    error="页面已过期，请重新提交配对码。",
                ),
                status_code=403,
            )

        ok, pair_err = self.store.consume_pairing_code(params.get("pairing_code", ""))
        if not ok:
            # 失败退避 500ms，进一步拖慢远程暴力尝试
            await asyncio.sleep(0.5)
            csrf = self.store.issue_csrf(binding)
            return HTMLResponse(
                _render_authorize_html(
                    client_name=str(client["client_name"]),
                    redirect_uri=params["redirect_uri"],
                    access_level=self.config.access_level,
                    csrf_token=csrf,
                    hidden_fields=hidden,
                    error=pair_err,
                ),
                status_code=403,
            )

        code = self.store.create_auth_code(
            client_id=params["client_id"],
            redirect_uri=params["redirect_uri"],
            code_challenge=params["code_challenge"],
            code_challenge_method="S256",
            scope=params.get("scope") or "mcp",
            resource=params.get("resource") or self.mcp_resource_url,
        )
        qs = {"code": code}
        if params.get("state"):
            qs["state"] = params["state"]
        sep = "&" if "?" in params["redirect_uri"] else "?"
        return RedirectResponse(f"{params['redirect_uri']}{sep}{urlencode(qs)}", status_code=302)

    async def token(self, request: Request) -> Response:
        form = await request.form()
        grant_type = str(form.get("grant_type", ""))
        client_id = str(form.get("client_id", ""))
        auth_header = request.headers.get("authorization", "")
        if not client_id and auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                client_id = decoded.split(":", 1)[0]
            except Exception:
                pass

        if grant_type == "authorization_code":
            code = str(form.get("code", ""))
            redirect_uri = str(form.get("redirect_uri", ""))
            verifier = str(form.get("code_verifier", ""))
            rec = self.store.consume_auth_code(code)
            if not rec:
                self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="invalid_code", client_id=client_id)
                return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired code"}, status_code=400)
            if client_id and rec["client_id"] != client_id:
                self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="client_id_mismatch", client_id=client_id)
                return JSONResponse({"error": "invalid_grant", "error_description": "client_id mismatch"}, status_code=400)
            if redirect_uri and rec["redirect_uri"] != redirect_uri:
                self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="redirect_uri_mismatch", client_id=client_id)
                return JSONResponse({"error": "invalid_grant", "error_description": "redirect_uri mismatch"}, status_code=400)
            if not verifier or not constant_time_equal(pkce_s256_challenge(verifier), str(rec["code_challenge"])):
                self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="pkce_failed", client_id=client_id)
                return JSONResponse({"error": "invalid_grant", "error_description": "PKCE verification failed"}, status_code=400)
            pair = self.store.issue_token_pair(
                client_id=str(rec["client_id"]),
                scope=str(rec.get("scope", "mcp")),
                resource=str(rec.get("resource", "")),
            )
            return JSONResponse(pair)

        if grant_type == "refresh_token":
            refresh_token = str(form.get("refresh_token", ""))
            pair = self.store.rotate_refresh_token(refresh_token, client_id)
            if not pair:
                self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="invalid_refresh_token", client_id=client_id)
                return JSONResponse({"error": "invalid_grant", "error_description": "Invalid or expired refresh_token"}, status_code=400)
            return JSONResponse(pair)

        self.store.audit.log("oauth_token_error", grant_type=grant_type, reason="unsupported_grant_type", client_id=client_id)
        return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)

    async def revoke(self, request: Request) -> Response:
        form = await request.form()
        token = str(form.get("token", ""))
        if token:
            self.store.revoke_token(token)
        return JSONResponse({})

    def verify_request(self, request: Request) -> TokenCheck:
        auth = request.headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            return TokenCheck(False, reason="missing_bearer")
        raw = auth[7:].strip()
        if not raw:
            return TokenCheck(False, reason="empty_bearer")
        return self.store.verify_access_token(raw, self.mcp_resource_url)
