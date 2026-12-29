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


def test_plugin_loader_dataclass_and_broken_isolation(tmp_path: Path):
    ws_dir = tmp_path / "ws"
    state_dir = tmp_path / "state"
    plugin_dir = tmp_path / "plugins"
    ws_dir.mkdir()
    state_dir.mkdir()
    plugin_dir.mkdir()
    (plugin_dir / "a_broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    (plugin_dir / "b_dataclass.py").write_text(
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from pc_remote.tools import ToolDef\n"
        "@dataclass\n"
        "class Item:\n"
        "    val: int = 7\n"
        "def register_tools(registry, ctx):\n"
        "    registry.register(ToolDef(\n"
        "        name='dc_tool', description='dc', input_schema={'type': 'object', 'properties': {}},\n"
        "        min_access='write', handler=lambda a, c: {'ok': True, 'val': Item().val},\n"
        "    ))\n",
        encoding="utf-8",
    )
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="write",
        workspaces=[WorkspaceConfig(name="main", path=ws_dir)],
        plugins_dir=plugin_dir,
    )
    ctx = build_context(cfg)
    assert "b_dataclass.py" in ctx.registry.loaded_plugins
    assert any(item["plugin"] == "a_broken.py" for item in ctx.registry.failed_plugins)
    dc_tool = ctx.registry.get("dc_tool")
    assert dc_tool is not None
    assert dc_tool.handler({}, ctx)["val"] == 7
    # 非只读插件默认 destructiveHint 应为 True
    assert dc_tool.resolved_annotations()["destructiveHint"] is True


def test_workspace_register_hardening_and_case_insensitive(tmp_path: Path):
    import json

    ws_dir = tmp_path / "ws"
    extra_dir = tmp_path / "extra"
    state_dir = tmp_path / "state"
    plugin_dir = tmp_path / "plugins"
    for d in (ws_dir, extra_dir, state_dir, plugin_dir):
        d.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="full",
        workspaces=[WorkspaceConfig(name="MainRepo", path=ws_dir)],
        plugins_dir=plugin_dir,
    )
    ctx = build_context(cfg)
    reg_tool = ctx.registry.get("workspace_register")
    assert reg_tool is not None
    assert reg_tool.min_access == "full"
    assert reg_tool.resolved_annotations()["destructiveHint"] is True
    assert "workspace_register" not in {t.name for t in ctx.registry.visible_tools("write")}

    # 大小写不敏感解析静态工作区名
    assert ctx.workspaces.resolve_workspace("mainrepo").name == "MainRepo"

    # 拒绝空路径、覆盖静态工作区、以及与 state_dir/plugins_dir 重叠
    with pytest.raises(ToolError) as e_empty:
        ctx.workspaces.register("dyn", "   ")
    assert e_empty.value.code == "E_INVALID_ARGUMENT"

    with pytest.raises(ToolError) as e_static:
        ctx.workspaces.register("mainrepo", str(extra_dir))
    assert e_static.value.code == "E_PERMISSION"

    with pytest.raises(ToolError) as e_plug:
        ctx.workspaces.register("bad_plug", str(plugin_dir))
    assert e_plug.value.code == "E_PERMISSION"

    with pytest.raises(ToolError) as e_parent:
        ctx.workspaces.register("bad_parent", str(tmp_path))
    assert e_parent.value.code == "E_PERMISSION"

    # 合法动态工作区可注册，重启后仍生效；被篡改的 workspaces.json 非法条目在 _reload 时被忽略
    ok = ctx.workspaces.register("Extra", str(extra_dir))
    assert ok["ok"] is True
    store_file = state_dir / "workspaces.json"
    tampered = json.loads(store_file.read_text(encoding="utf-8"))
    tampered.extend(
        [
            {"name": "MainRepo", "path": str(extra_dir), "host": "local"},
            {"name": "evil_plugins", "path": str(plugin_dir), "host": "local"},
            {"name": "evil_state", "path": str(state_dir), "host": "local"},
        ]
    )
    store_file.write_text(json.dumps(tampered), encoding="utf-8")
    ctx2 = build_context(cfg)
    assert ctx2.workspaces.resolve_workspace("MainRepo").path == ws_dir.resolve()
    names = {w["name"] for w in ctx2.workspaces.list_workspaces()}
    assert "Extra" in names
    assert "evil_plugins" not in names
    assert "evil_state" not in names


def test_file_search_rg_windows_flag_injection_and_schema_and_image(tmp_path: Path, monkeypatch):
    import base64
    import io
    import shutil
    import subprocess
    from PIL import Image
    from pc_remote.tools import files as files_mod

    ctx, ws_dir, _, _ = _make_ctx(tmp_path, access="write")
    sub = ws_dir / "sub"
    sub.mkdir()
    target = sub / "note.py"
    target.write_text("flag = '-NoProfile'\n", encoding="utf-8")
    (ws_dir / ".env").write_text("flag = '-NoProfile'\n", encoding="utf-8")

    # 1. 模拟 ripgrep 在 Windows 上输出相对/盘符路径与 flag 查询
    captured_cmds: list[tuple[list[str], str | None]] = []

    def fake_run(cmd, **kwargs):
        captured_cmds.append((list(cmd), kwargs.get("cwd")))
        return subprocess.CompletedProcess(
            cmd,
            0,
            stdout=f"{target}:1:flag = '-NoProfile'\n.env:1:flag = '-NoProfile'\n",
            stderr="",
        )

    monkeypatch.setattr(shutil, "which", lambda name: "rg.exe" if name == "rg" else None)
    monkeypatch.setattr(subprocess, "run", fake_run)
    res = ctx.registry.get("file_search").handler({"query": "-NoProfile"}, ctx)
    assert res["engine"] == "ripgrep"
    assert len(res["matches"]) == 1
    assert res["matches"][0]["path"] == "sub/note.py"
    assert res["matches"][0]["line"] == 1
    cmd_used, cwd_used = captured_cmds[0]
    assert cwd_used == str(ws_dir.resolve())
    assert "-e" in cmd_used and "--" in cmd_used
    assert cmd_used[cmd_used.index("-e") + 1] == "-NoProfile"
    assert any(arg == "--glob=!.env" for arg in cmd_used)

    # 2. ripgrep rc=2 应映射为 E_INVALID_ARGUMENT，超时映射为 E_TIMEOUT
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 2, stdout="", stderr="regex parse error"),
    )
    with pytest.raises(ToolError) as e_rg2:
        ctx.registry.get("file_search").handler({"query": "[bad", "regex": True}, ctx)
    assert e_rg2.value.code == "E_INVALID_ARGUMENT"

    def fake_timeout(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 20)

    monkeypatch.setattr(subprocess, "run", fake_timeout)
    with pytest.raises(ToolError) as e_rgt:
        ctx.registry.get("file_search").handler({"query": "x"}, ctx)
    assert e_rgt.value.code == "E_TIMEOUT"

    # 3. Python 回退分支：非法正则 -> E_INVALID_ARGUMENT；越界路径由 _safe_resolved_rel 拦截
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ToolError) as e_re:
        ctx.registry.get("file_search").handler({"query": "[unclosed", "regex": True}, ctx)
    assert e_re.value.code == "E_INVALID_ARGUMENT"

    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET", encoding="utf-8")
    assert files_mod._safe_resolved_rel(outside, ws_dir.resolve()) is None

    # 4. 非法编码与损坏图片应返回 E_INVALID_ARGUMENT；透明 PNG 转 JPEG 应铺白底
    with pytest.raises(ToolError) as e_enc:
        ctx.registry.get("file_read").handler({"path": "sub/note.py", "encoding": "no-such-encoding"}, ctx)
    assert e_enc.value.code == "E_INVALID_ARGUMENT"

    bad_img = ws_dir / "broken.png"
    bad_img.write_bytes(b"not-a-png")
    with pytest.raises(ToolError) as e_img:
        ctx.registry.get("file_read_image").handler({"path": "broken.png"}, ctx)
    assert e_img.value.code == "E_INVALID_ARGUMENT"

    rgba_img = ws_dir / "transparent.png"
    Image.new("RGBA", (16, 16), (0, 0, 0, 0)).save(rgba_img)
    out_img = ctx.registry.get("file_read_image").handler({"path": "transparent.png", "format": "jpeg"}, ctx)
    decoded = Image.open(io.BytesIO(base64.b64decode(out_img["image_base64"])))
    r, g, b = decoded.getpixel((8, 8))
    assert r > 240 and g > 240 and b > 240

    # 5. 批量工具 JSON Schema 必须声明 items
    assert "items" in ctx.registry.get("file_batch_read").input_schema["properties"]["files"]
    assert "items" in ctx.registry.get("file_batch_edit").input_schema["properties"]["edits"]


def test_git_unborn_repo_and_diff_excludes_sensitive(tmp_path: Path):
    import subprocess

    ctx, ws_dir, _, _ = _make_ctx(tmp_path, access="read")
    subprocess.run(["git", "init", "-b", "main"], cwd=str(ws_dir), check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(ws_dir), check=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(ws_dir), check=True)

    # 零提交（unborn HEAD）时 git_status 不应失败
    gs = ctx.registry.get("git_status").handler({}, ctx)
    assert gs["ok"] is True
    assert gs["branch"] == "main"

    # 提交普通文件与敏感文件后修改两者，无 path 的 git_diff 绝不能泄露敏感文件内容
    (ws_dir / "ok.txt").write_text("v1\n", encoding="utf-8")
    (ws_dir / ".env").write_text("API_KEY=old\n", encoding="utf-8")
    sub = ws_dir / "nested"
    sub.mkdir()
    (sub / "credentials.json").write_text('{"k":"old"}\n', encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=str(ws_dir), check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=str(ws_dir), check=True, capture_output=True)

    (ws_dir / "ok.txt").write_text("v2_visible\n", encoding="utf-8")
    (ws_dir / ".env").write_text("API_KEY=TOP_SECRET_LEAK\n", encoding="utf-8")
    (sub / "credentials.json").write_text('{"k":"NESTED_SECRET_LEAK"}\n', encoding="utf-8")

    gd = ctx.registry.get("git_diff").handler({}, ctx)
    assert gd["ok"] is True
    assert "v2_visible" in gd["diff"]
    assert "TOP_SECRET_LEAK" not in gd["diff"]
    assert "NESTED_SECRET_LEAK" not in gd["diff"]
