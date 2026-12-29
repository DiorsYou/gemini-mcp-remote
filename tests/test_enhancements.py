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
