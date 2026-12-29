"""安全沙箱、敏感文件过滤、编码保留、SHA-256 冲突与插件扩展测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import build_context
from pc_remote.tools import ToolError


def _make_ctx(tmp_path: Path, access: str = "write"):
    ws_dir = tmp_path / "ws"
    state_dir = tmp_path / "state"
    plugin_dir = tmp_path / "plugins"
    ws_dir.mkdir()
    state_dir.mkdir()
    plugin_dir.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level=access,  # type: ignore[arg-type]
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
        plugins_dir=plugin_dir,
    )
    cfg.validate()
    return build_context(cfg), ws_dir, state_dir, plugin_dir


def test_config_rejects_overlapping_state_and_workspace(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    state_dir = ws_dir / "state"
    cfg = AppConfig(
        public_url="https://example.ts.net",
        state_dir=state_dir,
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
    )
    with pytest.raises(ValueError, match="互相包含"):
        cfg.validate()


def test_config_rejects_non_loopback_listen(tmp_path: Path):
    cfg = AppConfig(
        listen_host="0.0.0.0",
        public_url="https://example.ts.net",
        state_dir=tmp_path / "state",
    )
    with pytest.raises(ValueError, match="回环地址"):
        cfg.validate()


def test_file_lifecycle_conflict_and_crlf(tmp_path: Path):
    ctx, ws_dir, _, _ = _make_ctx(tmp_path, access="write")
    sample = ws_dir / "app.py"
    sample.write_bytes(b"line1 = 1\r\nline2 = 2\r\n")

    read_res = ctx.registry.get("file_read").handler({"path": "app.py"}, ctx)
    assert read_res["newline"] == "crlf"
    sha = read_res["sha256"]

    edit_res = ctx.registry.get("file_edit").handler(
        {"path": "app.py", "expected_hash": sha, "old_text": "line2 = 2", "new_text": "line2 = 42"},
        ctx,
    )
    assert edit_res["ok"] is True
    assert sample.read_bytes() == b"line1 = 1\r\nline2 = 42\r\n"

    # 使用旧哈希必须触发 E_CONFLICT
    with pytest.raises(ToolError) as exc_info:
        ctx.registry.get("file_edit").handler(
            {"path": "app.py", "expected_hash": sha, "old_text": "line1 = 1", "new_text": "line1 = 9"},
            ctx,
        )
    assert exc_info.value.code == "E_CONFLICT"

    # 路径穿越与敏感文件拦截
    with pytest.raises(ToolError) as exc_info:
        ctx.registry.get("file_read").handler({"path": "../secret.txt"}, ctx)
    assert exc_info.value.code == "E_PERMISSION"

    (ws_dir / ".env").write_text("SECRET=123", encoding="utf-8")
    with pytest.raises(ToolError) as exc_info:
        ctx.registry.get("file_read").handler({"path": ".env"}, ctx)
    assert exc_info.value.code == "E_PERMISSION"

    listed = ctx.registry.get("file_list").handler({"path": "."}, ctx)
    assert ".env" not in [e["name"] for e in listed["entries"]]


def test_file_write_search_glob(tmp_path: Path):
    ctx, ws_dir, _, _ = _make_ctx(tmp_path, access="write")
    w1 = ctx.registry.get("file_write").handler(
        {"path": "sub/hello.txt", "content": "你好世界\nhello mcp\n", "expect_absent": True},
        ctx,
    )
    assert w1["ok"] is True
    with pytest.raises(ToolError):
        ctx.registry.get("file_write").handler(
            {"path": "sub/hello.txt", "content": "overwrite", "expect_absent": True},
            ctx,
        )
    globs = ctx.registry.get("file_glob").handler({"pattern": "*.txt"}, ctx)
    assert globs["matches"] == ["sub/hello.txt"]

    hits = ctx.registry.get("file_search").handler({"query": "hello mcp"}, ctx)
    assert len(hits["matches"]) == 1
    assert hits["matches"][0]["path"] == "sub/hello.txt"


def test_plugin_loader_registers_custom_tool(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    state_dir = tmp_path / "state"
    plugin_dir = tmp_path / "plugins"
    ws_dir.mkdir()
    state_dir.mkdir()
    plugin_dir.mkdir()
    (plugin_dir / "custom_ping.py").write_text(
        """
from pc_remote.tools import ToolDef
def register_tools(registry, ctx):
    registry.register(ToolDef(
        name="custom_ping",
        description="test plugin",
        input_schema={"type": "object", "properties": {}},
        min_access="read",
        handler=lambda args, c: {"ok": True, "pong": True},
    ))
""",
        encoding="utf-8",
    )
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="read",
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
        plugins_dir=plugin_dir,
    )
    ctx = build_context(cfg)
    assert "custom_ping.py" in ctx.registry.loaded_plugins
    assert ctx.registry.get("custom_ping").handler({}, ctx)["pong"] is True
