"""完整 OAuth 2.1（RFC 9728 / 8414 / DCR / PKCE S256 / 一次性配对码 / Refresh 轮换）+ MCP 端到端测试。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient

from pc_remote.auth import pkce_s256_challenge
from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import create_app


def _make_app(tmp_path: Path, access: str = "read"):
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    (ws / "hello.txt").write_text("hi gemini", encoding="utf-8")
    cfg = AppConfig(
        public_url="https://test.example.ts.net",
        state_dir=state,
        access_level=access,  # type: ignore[arg-type]
        workspaces=[WorkspaceConfig(name="demo", path=ws)],
    )
    cfg.validate()
    return create_app(cfg, start_bridge=False), state


def test_full_oauth_dcr_pkce_and_mcp_flow(tmp_path: Path):
    app, state = _make_app(tmp_path, access="read")
    with TestClient(app, base_url="https://test.example.ts.net") as client:
        # 1. 未认证访问 /mcp 必须返回 401 + WWW-Authenticate 指向 RFC 9728 元数据
        unauth = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert unauth.status_code == 401
        assert "oauth-protected-resource/mcp" in unauth.headers["www-authenticate"]

        # 2. 发现元数据
        prm = client.get("/.well-known/oauth-protected-resource/mcp").json()
        assert prm["resource"] == "https://test.example.ts.net/mcp"
        asm = client.get("/.well-known/oauth-authorization-server").json()
        assert asm["code_challenge_methods_supported"] == ["S256"]

        # 3. 拒绝非法 redirect_uri，允许 Google 官方回调域名
        bad_reg = client.post("/register", json={"redirect_uris": ["https://evil.attacker.com/cb"]})
        assert bad_reg.status_code == 400

        redirect_uri = "https://oauth-redirect.googleusercontent.com/r/demo-app"
        reg = client.post(
            "/register",
            json={"client_name": "Gemini Test", "redirect_uris": [redirect_uri]},
        )
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        # 4. 本机生成一次性配对码（并验证磁盘不存明文）
        pair_code, _ = app.state.oauth_store.create_pairing_code()
        raw_state = (state / "oauth_state.json").read_text(encoding="utf-8")
        assert pair_code not in raw_state

        verifier = "verifier_" + "x" * 40
        challenge = pkce_s256_challenge(verifier)
        auth_page = client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "state": "st123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mcp",
            },
        )
        assert auth_page.status_code == 200
        m = re.search(r'name="csrf_token"\s+value="([^"]+)"', auth_page.text)
        assert m is not None
        csrf = m.group(1)

        # 5. 提交正确配对码获取 authorization_code
        posted = client.post(
            "/authorize",
            data={
                "csrf_token": csrf,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "state": "st123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "scope": "mcp",
                "pairing_code": pair_code,
            },
            follow_redirects=False,
        )
        assert posted.status_code == 302
        loc = urlparse(posted.headers["location"])
        assert loc.netloc == "oauth-redirect.googleusercontent.com"
        qs = parse_qs(loc.query)
        assert qs["state"] == ["st123"]
        code = qs["code"][0]

        # 6. 换取 token（验证磁盘不存 token 明文）
        tok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        pair = tok.json()
        access_token = pair["access_token"]
        refresh_token = pair["refresh_token"]
        raw_state2 = (state / "oauth_state.json").read_text(encoding="utf-8")
        assert access_token not in raw_state2
        assert refresh_token not in raw_state2

        # 7. MCP initialize + tools/list + 权限隔离 + file_read
        headers = {"Authorization": f"Bearer {access_token}"}
        init_res = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25"}},
        )
        assert init_res.json()["result"]["protocolVersion"] == "2025-11-25"

        tools = client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert "file_read" in names
        assert "pc_doctor" in names
        assert "job_run" not in names       # read 模式不应暴露
        assert "browser_bg" not in names    # read 模式不应暴露
        by_name = {t["name"]: t for t in tools}
        assert by_name["file_read"]["annotations"]["readOnlyHint"] is True
        assert by_name["file_read"]["annotations"]["destructiveHint"] is False

        read_call = client.post(
            "/mcp",
            headers=headers,
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "file_read", "arguments": {"path": "hello.txt"}}},
        ).json()
        payload = json.loads(read_call["result"]["content"][0]["text"])
        assert payload["ok"] is True
        assert "hi gemini" in payload["content"]

        # 8. Refresh token 滚动轮换 + 宽限期内幂等重放（防隧道闪断/多节点并发误伤）
        ref_res = client.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        )
        assert ref_res.status_code == 200
        ref_pair = ref_res.json()
        assert ref_pair["refresh_token"] != refresh_token
        assert app.state.oauth_store.active_grant_summary()["active_refresh_tokens"] == 1

        # 宽限期内重试旧 refresh_token 必须幂等返回同一对新令牌，绝不报 400
        ref_retry = client.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        )
        assert ref_retry.status_code == 200
        assert ref_retry.json()["access_token"] == ref_pair["access_token"]
        assert ref_retry.json()["refresh_token"] == ref_pair["refresh_token"]
        # 磁盘仍绝不保存任何明文令牌
        raw_state3 = (state / "oauth_state.json").read_text(encoding="utf-8")
        assert ref_pair["access_token"] not in raw_state3
        assert ref_pair["refresh_token"] not in raw_state3

        # 宽限期过期后，旧 refresh_token 必须被拒绝（400 invalid_grant）
        store = app.state.oauth_store
        with store._lock:
            store._recent_rotations.clear()
            data = store._load()
            for rec in data["refresh_tokens"].values():
                if rec.get("rotated_at"):
                    rec["grace_until"] = 1.0
            store._save(data)
        ref_expired = client.post(
            "/token",
            data={"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": client_id},
        )
        assert ref_expired.status_code == 400


def test_refresh_grace_survives_restart_and_respects_cross_process_revoke(tmp_path: Path):
    from pc_remote.auth import OAuthStore
    from pc_remote.security import AuditLogger

    app, state = _make_app(tmp_path, access="read")
    store1 = app.state.oauth_store
    pair1 = store1.issue_token_pair(client_id="c1", scope="mcp", resource="https://test.example.ts.net/mcp")

    # 1. 首次轮换 R1 -> R2
    pair2 = store1.rotate_refresh_token(pair1["refresh_token"], "c1")
    assert pair2 is not None and pair2["refresh_token"] != pair1["refresh_token"]

    # 2. 模拟网关重启（全新 OAuthStore 实例，内存缓存为空），宽限期内重放 R1 仍应恢复成功
    store_restarted = OAuthStore(state, AuditLogger(state / "audit.jsonl"))
    pair_recovered = store_restarted.rotate_refresh_token(pair1["refresh_token"], "c1")
    assert pair_recovered is not None and pair_recovered["access_token"]

    # 3. 模拟外部 CLI (`pc-remote revoke`) 跨进程撤销全部令牌，原实例的内存宽限缓存必须立即失效
    cli_store = OAuthStore(state, AuditLogger(state / "audit.jsonl"))
    assert cli_store.revoke_all() >= 1
    assert store1.rotate_refresh_token(pair1["refresh_token"], "c1") is None
    assert store1.rotate_refresh_token(pair2["refresh_token"], "c1") is None


def test_pairing_code_burns_after_5_wrong_attempts(tmp_path: Path):
    app, _ = _make_app(tmp_path, access="read")
    store = app.state.oauth_store
    code, _ = store.create_pairing_code()
    for _ in range(5):
        ok, _ = store.consume_pairing_code("WRONG-CODE-0000")
        assert ok is False
    ok, _ = store.consume_pairing_code(code)
    assert ok is False
