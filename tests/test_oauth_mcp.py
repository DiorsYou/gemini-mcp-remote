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


def test_redirect_uri_host_and_proxy_header_hardening():
    from starlette.requests import Request
    from pc_remote.auth import extract_host_name, has_proxy_headers, validate_redirect_uri

    cfg = AppConfig()
    assert validate_redirect_uri("https://oauth-redirect.googleusercontent.com/r/app", cfg) is True
    assert validate_redirect_uri("https://evil.com\\@oauth-redirect.googleusercontent.com/cb", cfg) is False
    assert validate_redirect_uri("https://user:pass@oauth-redirect.googleusercontent.com/cb", cfg) is False
    assert validate_redirect_uri("https://oauth-redirect.googleusercontent.com/cb\r\nX-Injected: 1", cfg) is False
    assert validate_redirect_uri("https://oauth-redirect.googleusercontent.com:99999/cb", cfg) is False
    assert validate_redirect_uri("https://oauth-redirect.googleusercontent.com/" + "a" * 2100, cfg) is False

    assert extract_host_name("127.0.0.1:18731") == "127.0.0.1"
    assert extract_host_name("[::1]:18731") == "::1"
    assert extract_host_name("[::1]") == "::1"
    assert extract_host_name("[::1]junk") == ""
    assert extract_host_name("127.0.0.1:abc") == ""
    assert extract_host_name("::1") == ""

    for hdr in (b"via", b"cdn-loop", b"cf-visitor", b"true-client-ip", b"x-forwarded-port"):
        req = Request({"type": "http", "headers": [(hdr, b"1")], "method": "GET", "path": "/"})
        assert has_proxy_headers(req) is True


def test_token_endpoint_required_params_pkce_and_security_headers(tmp_path: Path):
    app, _ = _make_app(tmp_path, access="read")
    with TestClient(app, base_url="https://test.example.ts.net") as client:
        redirect_uri = "https://oauth-redirect.googleusercontent.com/r/demo-app"
        reg = client.post("/register", json={"client_name": "SecTest", "redirect_uris": [redirect_uri]})
        assert reg.status_code == 201
        client_id = reg.json()["client_id"]

        # 无效 PKCE challenge 必须被拒绝且返回防点击劫持安全头
        bad_auth = client.get(
            "/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "code_challenge": "too_short_challenge",
                "code_challenge_method": "S256",
            },
        )
        assert bad_auth.status_code == 400
        assert bad_auth.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in bad_auth.headers["content-security-policy"]
        assert bad_auth.headers["cache-control"] == "no-store"

        verifier = "verifier_" + "v" * 40
        challenge = pkce_s256_challenge(verifier)

        def mint_code() -> str:
            pair_code, _ = app.state.oauth_store.create_pairing_code()
            page = client.get(
                "/authorize",
                params={
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                },
            )
            assert page.status_code == 200
            assert page.headers["x-frame-options"] == "DENY"
            assert page.headers["x-content-type-options"] == "nosniff"
            assert page.headers["referrer-policy"] == "no-referrer"
            csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', page.text).group(1)  # type: ignore[union-attr]
            posted = client.post(
                "/authorize",
                data={
                    "csrf_token": csrf,
                    "client_id": client_id,
                    "redirect_uri": redirect_uri,
                    "response_type": "code",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "pairing_code": pair_code,
                },
                follow_redirects=False,
            )
            assert posted.status_code == 302
            return parse_qs(urlparse(posted.headers["location"]).query)["code"][0]

        # 缺少 client_id 必须拒绝（400）
        r_no_cid = client.post(
            "/token",
            data={"grant_type": "authorization_code", "code": mint_code(), "redirect_uri": redirect_uri, "code_verifier": verifier},
        )
        assert r_no_cid.status_code == 400
        assert r_no_cid.headers["cache-control"] == "no-store"

        # 缺少 redirect_uri 必须拒绝（400）
        r_no_redir = client.post(
            "/token",
            data={"grant_type": "authorization_code", "code": mint_code(), "client_id": client_id, "code_verifier": verifier},
        )
        assert r_no_redir.status_code == 400

        # 非 ASCII code_verifier 必须返回 400（绝不 500 UnicodeEncodeError）
        r_unicode = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": mint_code(),
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": "非ASCII" * 15,
            },
        )
        assert r_unicode.status_code == 400
        assert r_unicode.json()["error"] == "invalid_grant"

        # 合法换取返回 no-store / no-cache
        r_ok = client.post(
            "/token",
            data={
                "grant_type": "authorization_code",
                "code": mint_code(),
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_verifier": verifier,
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["cache-control"] == "no-store"
        assert r_ok.headers["pragma"] == "no-cache"


def test_revoke_token_cleans_access_and_disk_restart_prevents_fork(tmp_path: Path):
    from pc_remote.auth import OAuthStore
    from pc_remote.security import AuditLogger

    app, state = _make_app(tmp_path, access="read")
    store1 = app.state.oauth_store
    resource = "https://test.example.ts.net/mcp"

    # 1. 撤销初始 refresh_token 必须连同配对 access_token 一起失效
    p1 = store1.issue_token_pair(client_id="c1", scope="mcp", resource=resource)
    assert store1.verify_access_token(p1["access_token"], resource).valid is True
    assert store1.revoke_token(p1["refresh_token"]) is True
    assert store1.verify_access_token(p1["access_token"], resource).valid is False

    # 2. 轮换 R1 -> (A2, R2)，重启后宽限重放 R1 -> (A3, R3) 必须撤销旧 (A2, R2)，防止刷新链分叉
    p2 = store1.issue_token_pair(client_id="c1", scope="mcp", resource=resource)
    p3 = store1.rotate_refresh_token(p2["refresh_token"], "c1")
    assert p3 is not None
    store2 = OAuthStore(state, AuditLogger(state / "audit.jsonl"))
    p4 = store2.rotate_refresh_token(p2["refresh_token"], "c1")
    assert p4 is not None
    assert store2.verify_access_token(p3["access_token"], resource).valid is False
    assert store2.rotate_refresh_token(p3["refresh_token"], "c1") is None

    # 3. 撤销新 R3 (p4) 必须连同 A3 (p4) 和宽限期旧 R1 (p2) 一并失效
    assert store2.revoke_token(p4["refresh_token"]) is True
    assert store2.verify_access_token(p4["access_token"], resource).valid is False
    assert store2.rotate_refresh_token(p2["refresh_token"], "c1") is None


def test_dcr_validation_active_eviction_protection_csrf_cap_and_rate_limit(tmp_path: Path):
    from pc_remote.auth import MAX_CLIENTS, MAX_CSRF_TOKENS

    app, _ = _make_app(tmp_path, access="read")
    store = app.state.oauth_store
    redirect_uri = "https://oauth-redirect.googleusercontent.com/r/demo-app"

    with TestClient(app, base_url="https://test.example.ts.net") as client:
        # 非法类型 grant_types / auth_method / 过多 redirect_uris 必须返回 400（绝不 500）
        assert client.post("/register", json={"redirect_uris": [redirect_uri], "grant_types": 123}).status_code == 400
        assert client.post("/register", json={"redirect_uris": [redirect_uri], "response_types": ["token"]}).status_code == 400
        assert client.post("/register", json={"redirect_uris": [redirect_uri], "token_endpoint_auth_method": "bad"}).status_code == 400
        assert client.post("/register", json={"redirect_uris": [redirect_uri] * 9}).status_code == 400

        # 注册一个活跃客户端并签发令牌，再填满并溢出 MAX_CLIENTS，活跃客户端绝不能被淘汰
        active = store.register_client(
            client_name="ActiveGemini",
            redirect_uris=[redirect_uri],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        )
        assert active is not None
        store.issue_token_pair(client_id=active["client_id"], scope="mcp", resource="https://test.example.ts.net/mcp")
        for i in range(MAX_CLIENTS + 10):
            rec = store.register_client(
                client_name=f"Idle-{i}",
                redirect_uris=[redirect_uri],
                grant_types=["authorization_code"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            )
            assert rec is not None
        assert store.get_client(active["client_id"]) is not None

        # CSRF 表有上限保护，防止无限制膨胀
        for i in range(MAX_CSRF_TOKENS + 15):
            store.issue_csrf(f"binding-{i}")
        with store._state_lock():
            assert len(store._load()["csrf_tokens"]) <= MAX_CSRF_TOKENS

        # /register 频率限制触发 429
        statuses = [
            client.post("/register", json={"redirect_uris": [redirect_uri]}).status_code
            for _ in range(21)
        ]
        assert 429 in statuses


def test_oauth_store_cross_process_lock_blocks_second_handle(tmp_path: Path):
    import os
    import pytest

    app, _ = _make_app(tmp_path, access="read")
    store = app.state.oauth_store

    with store._state_lock():
        with store._lock_path.open("a+b") as fh2:
            if os.name == "nt":
                import msvcrt

                fh2.seek(0)
                with pytest.raises(OSError):
                    msvcrt.locking(fh2.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                with pytest.raises(BlockingIOError):
                    fcntl.flock(fh2.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
