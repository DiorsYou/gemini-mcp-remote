"""新增五项增强功能测试：Host 白名单、/ui 隔离与暂停开关、工作区容错、批量文件、读图与系统状态。"""

from __future__ import annotations

import json
from pathlib import Path

from PIL import Image
from starlette.testclient import TestClient

from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import build_context, create_app


def _make_env(tmp_path: Path, access: str = "full"):
    ws = tmp_path / "demo-workspace"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    (ws / "a.txt").write_text("alpha = 1\n", encoding="utf-8")
    (ws / "b.txt").write_text("beta = 2\n", encoding="utf-8")
    Image.new("RGB", (64, 48), color=(15, 118, 110)).save(ws / "sample.png")
    cfg = AppConfig(
        public_url="https://mcp.example.com",
        state_dir=state,
        access_level=access,  # type: ignore[arg-type]
        workspaces=[WorkspaceConfig(name="demo", path=ws)],
    )
    cfg.validate()
    return cfg, ws, state


def test_host_allowlist_and_local_ui_isolation_and_kill_switch(tmp_path: Path):
    cfg, _, _ = _make_env(tmp_path, access="full")
    app = create_app(cfg, start_bridge=False)

    # 1. Host 白名单拦截 DNS Rebinding
    with TestClient(app, base_url="https://evil.attacker.com") as bad_client:
        res = bad_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert res.status_code == 403
        assert res.json()["error"] == "invalid_host"

    # 2. 公网代理头请求 /ui 和 /api/local/* 必须被 403 拒绝；/healthz 仅返回最简字段
    with TestClient(app, base_url="http://127.0.0.1:18731", client=("127.0.0.1", 50000)) as local:
        proxied_ui = local.get("/ui", headers={"CF-Connecting-IP": "1.2.3.4"})
        assert proxied_ui.status_code == 403
        proxied_status = local.get("/api/local/status", headers={"X-Forwarded-For": "1.2.3.4"})
        assert proxied_status.status_code == 403
        proxied_health = local.get("/healthz", headers={"CF-Connecting-IP": "1.2.3.4"}).json()
        assert "oauth" not in proxied_health
        assert "browser_bridge" not in proxied_health

        # 3. 无自定义头 POST 必须被 CSRF 防护拒绝
        csrf_block = local.post("/api/local/pause", json={"paused": True})
        assert csrf_block.status_code == 403

        # 4. 本机合法打开 /ui + 切换 Kill Switch + 动态切换权限
        assert local.get("/ui").status_code == 200
        ui_headers = {"X-PC-Remote-UI": "1"}
        pair = app.state.oauth_store.issue_token_pair(client_id="c1", scope="mcp", resource=f"{cfg.public_url}/mcp")
        mcp_headers = {"Authorization": f"Bearer {pair['access_token']}"}

        # 暂停后工具调用必须返回 E_PAUSED
        assert local.post("/api/local/pause", headers=ui_headers, json={"paused": True}).json()["paused"] is True
        blocked_call = local.post(
            "/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pc_doctor", "arguments": {}}},
        ).json()
        payload = json.loads(blocked_call["result"]["content"][0]["text"])
        assert payload["error_code"] == "E_PAUSED"

        # 恢复并动态降权到 read
        assert local.post("/api/local/pause", headers=ui_headers, json={"paused": False}).json()["paused"] is False
        assert local.post("/api/local/access", headers=ui_headers, json={"access_level": "read"}).json()["access_level"] == "read"
        tools = local.post("/mcp", headers=mcp_headers, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).json()["result"]["tools"]
        names = {t["name"] for t in tools}
        assert "file_batch_read" in names
        assert "file_read_image" in names
        assert "system_stats" in names
        assert "file_batch_edit" not in names
        assert "job_run" not in names


def test_workspace_alias_batch_tools_image_and_stats(tmp_path: Path):
    cfg, ws, _ = _make_env(tmp_path, access="full")
    ctx = build_context(cfg)

    # 工作区容错：精确名 / 目录名 / 绝对路径
    assert ctx.workspaces.resolve_workspace("demo").name == "demo"
    assert ctx.workspaces.resolve_workspace("demo-workspace").name == "demo"
    assert ctx.workspaces.resolve_workspace(str(ws)).name == "demo"

    # 批量读取
    br = ctx.registry.get("file_batch_read").handler(
        {"workspace": "demo-workspace", "files": ["a.txt", {"path": "b.txt", "start_line": 1, "end_line": 1}]},
        ctx,
    )
    assert br["ok"] is True
    assert br["count"] == 2
    sha_a = br["results"][0]["sha256"]
    sha_b = br["results"][1]["sha256"]

    # 批量原子编辑（含一次冲突验证）
    be = ctx.registry.get("file_batch_edit").handler(
        {
            "workspace": "demo",
            "edits": [
                {"path": "a.txt", "expected_hash": sha_a, "old_text": "alpha = 1", "new_text": "alpha = 10"},
                {"path": "b.txt", "expected_hash": "deadbeef", "old_text": "beta = 2", "new_text": "beta = 20"},
            ],
        },
        ctx,
    )
    assert be["ok"] is False
    assert be["succeeded"] == 1
    assert be["results"][1]["error_code"] == "E_CONFLICT"
    assert "alpha = 10" in (ws / "a.txt").read_text(encoding="utf-8")
    assert "beta = 2" in (ws / "b.txt").read_text(encoding="utf-8")
    assert sha_b != "deadbeef"

    # 本地图片读取
    img = ctx.registry.get("file_read_image").handler({"path": "sample.png", "include_image_content": True}, ctx)
    assert img["ok"] is True
    assert img["orig_width"] == 64 and img["orig_height"] == 48
    assert len(img["image_base64"]) > 20
    assert img["_image_content"]["mimeType"] == "image/jpeg"

    # 系统状态
    st = ctx.registry.get("system_stats").handler({}, ctx)
    assert st["ok"] is True
    assert st["cpu_count"] >= 1
    assert len(st["disks"]) >= 1

    # session_bootstrap
    boot = ctx.registry.get("session_bootstrap").handler({}, ctx)
    assert boot["ok"] is True
    assert "git" in boot["tools_by_category"]
    assert any("反引号" in tip for tip in boot["tips"])


def test_git_readonly_tools_and_token_ttl(tmp_path: Path):
    import subprocess
    from pc_remote.auth import ACCESS_TOKEN_TTL_SEC, REFRESH_ROTATION_GRACE_SEC

    assert ACCESS_TOKEN_TTL_SEC == 7200
    assert REFRESH_ROTATION_GRACE_SEC == 300

    cfg, ws, _ = _make_env(tmp_path, access="read")
    subprocess.run(["git", "init", "-b", "main"], cwd=str(ws), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(ws), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(ws), check=True)
    subprocess.run(["git", "add", "a.txt"], cwd=str(ws), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws), check=True, capture_output=True)
    (ws / "a.txt").write_text("alpha = 99\n", encoding="utf-8")

    ctx = build_context(cfg)
    gs = ctx.registry.get("git_status").handler({}, ctx)
    assert gs["ok"] is True and gs["branch"] == "main"
    assert "a.txt" in gs["status"]

    gd = ctx.registry.get("git_diff").handler({"path": "a.txt"}, ctx)
    assert gd["ok"] is True and "alpha = 99" in gd["diff"]

    gl = ctx.registry.get("git_log").handler({"limit": 5}, ctx)
    assert gl["ok"] is True and len(gl["commits"]) == 1

    # 敏感文件 diff 必须拦截
    import pytest
    from pc_remote.tools import ToolError

    with pytest.raises(ToolError) as exc_info:
        ctx.registry.get("git_diff").handler({"path": ".env"}, ctx)
    assert exc_info.value.code == "E_PERMISSION"


def test_security_path_windows_edge_cases_and_config_hardening(tmp_path: Path):
    import pytest
    from pc_remote.config import DEFAULT_DENIED_GLOBS, load_config, normalize_public_url
    from pc_remote.security import is_sensitive_relpath, safe_resolve_in_workspace

    # 1. normalize_public_url 严防 XSS / 用户信息 / 反斜杠 / 控制字符 / 非法端口
    assert normalize_public_url("https://mcp.example.com/") == "https://mcp.example.com"
    assert normalize_public_url("http://[::1]:18731") == "http://[::1]:18731"
    for bad_url in (
        "https://<img src=x onerror=alert(1)>",
        "https://evil.com\\@mcp.example.com",
        "https://user:pass@mcp.example.com",
        'https://mcp.example.com"',
        "https://mcp.example.com\r\nX-Bad: 1",
        "https://mcp.example.com:99999",
    ):
        with pytest.raises(ValueError):
            normalize_public_url(bad_url)

    # 2. plugins_dir 不能与工作区互相包含；历史遗留字段 desktop_allow_screen_fallback 仍安全忽略
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    cfg_overlap = AppConfig(
        public_url="https://mcp.example.com",
        state_dir=state,
        workspaces=[WorkspaceConfig(name="main", path=ws)],
        plugins_dir=ws / "plugins",
    )
    with pytest.raises(ValueError, match="plugins_dir"):
        cfg_overlap.validate()

    cfg_file = tmp_path / "legacy.toml"
    cfg_file.write_text(
        'public_url = "https://mcp.example.com"\n'
        f'state_dir = "{state.as_posix()}"\n'
        "desktop_allow_screen_fallback = false\n",
        encoding="utf-8",
    )
    loaded = load_config(cfg_file)
    assert not hasattr(loaded, "desktop_allow_screen_fallback")

    # 3. safe_resolve_in_workspace & is_sensitive_relpath 防 Windows 尾部点/ADS/保留设备名/UNC/目录级 glob
    for bad_path in (
        "credentials.json.",
        "server.key.",
        "sub /normal.txt",
        "secret.pem:ads",
        ".env:hidden",
        "a.txt:stream",
        "CON",
        "NUL",
        "AUX.txt",
        "COM1",
        "sub/LPT9.log",
        r"\\attacker.invalid\share\file.txt",
        "//attacker.invalid/share/file.txt",
        r"\\?\C:\Windows\win.ini",
        r"\\.\NUL",
    ):
        with pytest.raises(PermissionError):
            safe_resolve_in_workspace(ws, bad_path, denied_globs=DEFAULT_DENIED_GLOBS)

    assert is_sensitive_relpath(".ssh/config", [".ssh"]) is True
    assert is_sensitive_relpath("sub/.env/config", [".env"]) is True
    assert is_sensitive_relpath("credentials.json.", DEFAULT_DENIED_GLOBS) is True
    assert is_sensitive_relpath("secret.pem:ads", DEFAULT_DENIED_GLOBS) is True


def test_local_ui_headers_origin_json_xss_healthz_batch_and_dynamic_bridge(tmp_path: Path):
    cfg, _, _ = _make_env(tmp_path, access="read")
    app = create_app(cfg, start_bridge=True)

    # 1. /healthz 拦截非法 Host（防 DNS Rebinding）且对非回环 Host 隐藏敏感字段
    with TestClient(app, base_url="https://evil.attacker.com") as bad_client:
        assert bad_client.get("/healthz").status_code == 403

    with TestClient(app, base_url="https://mcp.example.com", client=("127.0.0.1", 50000)) as pub_host_client:
        pub_health = pub_host_client.get("/healthz")
        assert pub_health.status_code == 200
        assert "oauth" not in pub_health.json()
        assert "browser_bridge" not in pub_health.json()

    with TestClient(app, base_url="http://127.0.0.1:18731", client=("127.0.0.1", 50000)) as local:
        # 2. /ui 安全头 & 彻底移除 innerHTML 注入点
        ui_res = local.get("/ui")
        assert ui_res.status_code == 200
        assert ui_res.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in ui_res.headers["content-security-policy"]
        assert ui_res.headers["x-content-type-options"] == "nosniff"
        assert ui_res.headers["cache-control"] == "no-store"
        assert ".innerHTML" not in ui_res.text

        # 3. _guard_local_post 严格校验 Origin（端口、协议、反斜杠/用户信息）
        base_hdrs = {"X-PC-Remote-UI": "1"}
        for bad_origin in (
            "http://127.0.0.1:3000",
            "https://127.0.0.1:18731",
            "https://evil.com\\@127.0.0.1:18731",
            "http://user@127.0.0.1:18731",
        ):
            r = local.post("/api/local/pause", headers={**base_hdrs, "Origin": bad_origin}, json={"paused": True})
            assert r.status_code == 403
        ok_orig = local.post("/api/local/pause", headers={**base_hdrs, "Origin": "http://127.0.0.1:18731"}, json={"paused": False})
        assert ok_orig.status_code == 200

    # 3b. listen_port=80 时允许省略默认端口的 Origin: http://127.0.0.1
    cfg80 = AppConfig(
        listen_port=80,
        public_url="https://mcp.example.com",
        state_dir=tmp_path / "state80",
        access_level="read",
        workspaces=cfg.workspaces,
    )
    cfg80.validate()
    app80 = create_app(cfg80, start_bridge=False)
    with TestClient(app80, base_url="http://127.0.0.1", client=("127.0.0.1", 50000)) as local80:
        r80 = local80.post(
            "/api/local/pause",
            headers={"X-PC-Remote-UI": "1", "Origin": "http://127.0.0.1"},
            json={"paused": True},
        )
        assert r80.status_code == 200

    with TestClient(app, base_url="http://127.0.0.1:18731", client=("127.0.0.1", 50000)) as local:
        base_hdrs = {"X-PC-Remote-UI": "1"}

        # 4. 非法 JSON / 非对象 JSON 返回 400（绝不 500）
        assert local.post("/api/local/pause", headers=base_hdrs, content=b"{bad",).status_code == 400
        assert local.post("/api/local/access", headers=base_hdrs, json=["not-a-dict"]).status_code == 400

        # 5. 从 read 动态切换到 full 时自动按需启动 browser_bridge
        assert app.state.ctx.browser_bridge.port is None
        sw = local.post("/api/local/access", headers=base_hdrs, json={"access_level": "full"})
        assert sw.status_code == 200
        assert app.state.ctx.browser_bridge.port is not None

        # 6. /mcp 拒绝超大 JSON-RPC 批处理
        pair = app.state.oauth_store.issue_token_pair(client_id="c1", scope="mcp", resource=f"{cfg.public_url}/mcp")
        big_batch = [{"jsonrpc": "2.0", "id": i, "method": "ping"} for i in range(40)]
        r_batch = local.post("/mcp", headers={"Authorization": f"Bearer {pair['access_token']}"}, json=big_batch)
        assert r_batch.status_code == 400


def test_tunnel_runner_token_file_proxy_and_native_host_guards(tmp_path: Path, monkeypatch):
    import socket
    from pc_remote import _tunnel_runner, native_host

    # 1. cloudflared 命令必须使用 --token-file，绝不把明文 token 暴露在命令行参数中，且自动去除 UTF-8 BOM
    token_file = tmp_path / "cf-tunnel-token.txt"
    token_file.write_bytes(b"\xef\xbb\xbfeyJSECRET_SHOULD_NOT_BE_IN_ARGV\r\n")
    assert _tunnel_runner._normalize_token_file(token_file) is True
    assert not token_file.read_bytes().startswith(b"\xef\xbb\xbf")
    assert token_file.read_bytes() == b"eyJSECRET_SHOULD_NOT_BE_IN_ARGV\r\n"

    empty_bom = tmp_path / "empty-bom.txt"
    empty_bom.write_bytes(b"\xef\xbb\xbf   \r\n")
    assert _tunnel_runner._normalize_token_file(empty_bom) is False

    cmd = _tunnel_runner._build_cloudflared_cmd(Path("C:/bin/cloudflared.exe"), token_file)
    assert "--token" not in cmd
    assert "--token-file" in cmd
    assert str(token_file) in cmd
    assert "eyJSECRET_SHOULD_NOT_BE_IN_ARGV" not in " ".join(cmd)

    # 2. 分协议 Windows ProxyServer 解析 & cloudflared PATH 回退
    assert _tunnel_runner._parse_windows_proxy_server("127.0.0.1:7890") == "http://127.0.0.1:7890"
    assert _tunnel_runner._parse_windows_proxy_server("http=127.0.0.1:7890;https=127.0.0.1:7891") == "http://127.0.0.1:7891"
    assert _tunnel_runner._parse_windows_proxy_server("http=127.0.0.1:7890;ftp=127.0.0.1:21") == "http://127.0.0.1:7890"
    assert _tunnel_runner._parse_windows_proxy_server("socks=127.0.0.1:1080") == "socks5://127.0.0.1:1080"
    assert _tunnel_runner._parse_windows_proxy_server("") is None

    monkeypatch.setattr(_tunnel_runner.shutil, "which", lambda name: "C:/tools/cloudflared.exe" if name == "cloudflared" else None)
    assert _tunnel_runner._find_cloudflared(tmp_path) == Path("C:/tools/cloudflared.exe")

    # 3. native_host 拒绝非回环 host 与非法端口，绝不外发 token
    called = False

    def _forbid_connect(*args, **kwargs):
        nonlocal called
        called = True
        raise AssertionError("should not attempt TCP connection to non-loopback host")

    monkeypatch.setattr(socket, "create_connection", _forbid_connect)
    for bad_info in (
        {"host": "8.8.8.8", "port": 18731, "token": "secret"},
        {"host": "evil.example.com", "port": 18731, "token": "secret"},
        {"host": "127.0.0.1", "port": 0, "token": "secret"},
        {"host": "127.0.0.1", "port": 70000, "token": "secret"},
    ):
        (tmp_path / "browser_bridge.json").write_text(json.dumps(bad_info), encoding="utf-8")
        assert native_host._connect_bridge(tmp_path) is None
    assert called is False
