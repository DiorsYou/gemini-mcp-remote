"""Chrome 桥接回环鉴权模拟测试 + Windows 桌面枚举与接管租约测试。"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import build_context
from pc_remote.tools import ToolError


def test_browser_bridge_authenticated_roundtrip(tmp_path: Path):
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state,
        access_level="full",
        workspaces=[WorkspaceConfig(name="main", path=ws)],
    )
    ctx = build_context(cfg)

    async def scenario():
        await ctx.browser_bridge.start()
        try:
            info = json.loads((state / "browser_bridge.json").read_text(encoding="utf-8"))
            # 1. 错误密钥必须被拒绝
            r_bad, w_bad = await asyncio.open_connection(info["host"], info["port"])
            w_bad.write(b'{"type":"auth","token":"bad"}\n')
            await w_bad.drain()
            bad_reply = json.loads((await r_bad.readline()).decode("utf-8"))
            assert bad_reply["type"] == "auth_fail"
            w_bad.close()

            # 2. 正确密钥连接并响应 status
            reader, writer = await asyncio.open_connection(info["host"], info["port"])
            writer.write((json.dumps({"type": "auth", "token": info["token"]}) + "\n").encode("utf-8"))
            await writer.drain()
            ok_reply = json.loads((await reader.readline()).decode("utf-8"))
            assert ok_reply["type"] == "auth_ok"

            async def fake_ext():
                req = json.loads((await reader.readline()).decode("utf-8"))
                assert req["action"] == "open"
                reply = {"id": req["id"], "data": {"page_id": "pg_1", "origin": "https://example.com"}}
                writer.write((json.dumps(reply) + "\n").encode("utf-8"))
                await writer.drain()

            task = asyncio.create_task(fake_ext())
            res = await ctx.browser_bridge.send_request({"action": "open", "url": "https://example.com"})
            await task
            assert res["page_id"] == "pg_1"
            writer.close()
        finally:
            await ctx.browser_bridge.stop()

    asyncio.run(scenario())


def test_desktop_lease_takeover_and_child_stub(tmp_path: Path):
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state,
        access_level="full",
        desktop_overlay_enabled=False,
        workspaces=[WorkspaceConfig(name="main", path=ws)],
    )
    ctx = build_context(cfg)

    lease = ctx.desktop.begin_use()
    assert lease["ok"] is True
    # 模拟用户点「停止并接管」
    ctx.desktop._handle_takeover()
    with pytest.raises(ToolError) as exc_info:
        ctx.desktop.get_backend("background")
    assert exc_info.value.code == "E_HUMAN_YIELDED"

    # 预留 child 后端尚未挂载时返回清晰错误码
    ctx.desktop.begin_use()
    with pytest.raises(ToolError) as exc_info2:
        ctx.desktop.get_backend("child")
    assert exc_info2.value.code == "E_CHILD_SESSION_UNAVAILABLE"
    ctx.desktop.end_use()

    if sys.platform == "win32":
        wins = ctx.desktop.get_backend("background").list_windows(limit=10)
        assert isinstance(wins, list)


def test_browser_bridge_reconnect_no_leak_and_unstarted_stop(tmp_path: Path):
    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state,
        access_level="full",
        workspaces=[WorkspaceConfig(name="main", path=ws)],
    )
    ctx = build_context(cfg)

    # 校验高危注解
    assert ctx.registry.get("browser_bg").resolved_annotations()["destructiveHint"] is True
    assert ctx.registry.get("desktop_act").resolved_annotations()["destructiveHint"] is True
    assert ctx.registry.get("desktop_lease").resolved_annotations()["destructiveHint"] is False

    # 未启动的 BrowserBridgeServer 调用 stop() 绝不能误删已有 browser_bridge.json
    existing_info = state / "browser_bridge.json"
    existing_info.write_text('{"port":9999}', encoding="utf-8")
    asyncio.run(ctx.browser_bridge.stop())
    assert existing_info.is_file()

    async def reconnect_scenario():
        await ctx.browser_bridge.start()
        try:
            info = json.loads((state / "browser_bridge.json").read_text(encoding="utf-8"))
            r1, w1 = await asyncio.open_connection(info["host"], info["port"])
            w1.write((json.dumps({"type": "auth", "token": info["token"]}) + "\n").encode("utf-8"))
            await w1.drain()
            assert json.loads((await r1.readline()).decode("utf-8"))["type"] == "auth_ok"
            # 发一条不回复的在途请求，然后用连接 2 接管，旧请求应立即 E_BRIDGE_DISCONNECTED
            pending_task = asyncio.create_task(
                ctx.browser_bridge.send_request({"action": "read", "page_id": "pg_1"}, timeout_sec=10.0)
            )
            await asyncio.sleep(0.05)

            r2, w2 = await asyncio.open_connection(info["host"], info["port"])
            w2.write((json.dumps({"type": "auth", "token": info["token"]}) + "\n").encode("utf-8"))
            await w2.drain()
            assert json.loads((await r2.readline()).decode("utf-8"))["type"] == "auth_ok"

            with pytest.raises(ToolError) as exc_info:
                await pending_task
            assert exc_info.value.code == "E_BRIDGE_DISCONNECTED"

            # 发送非 dict JSON 不应崩溃连接
            w2.write(b"123\n")
            await w2.drain()
            await asyncio.sleep(0.05)
            assert ctx.browser_bridge.status_summary()["clients"] == 1

            w1.close()
            w2.close()
            await w1.wait_closed()
            await w2.wait_closed()
            await asyncio.sleep(0.05)
            assert ctx.browser_bridge.status_summary()["clients"] == 0
            assert ctx.browser_bridge.status_summary()["chrome_connected"] is False
        finally:
            await ctx.browser_bridge.stop()

    asyncio.run(reconnect_scenario())


def test_desktop_act_preserves_ref_on_foreground_and_blocks_maximize_without_flag(tmp_path: Path, monkeypatch):
    from pc_remote.tools import desktop_win

    ws = tmp_path / "ws"
    state = tmp_path / "state"
    ws.mkdir()
    state.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state,
        access_level="full",
        desktop_overlay_enabled=False,
        workspaces=[WorkspaceConfig(name="main", path=ws)],
    )
    ctx = build_context(cfg)
    backend = ctx.desktop.get_backend("background")

    if sys.platform == "win32":
        fg_hwnd = int(desktop_win._user32.GetForegroundWindow() or 12345)
        backend._refs["ctl_test"] = {
            "hwnd": fg_hwnd,
            "runtime_id": (42, 1),
            "control_type": "ButtonControl",
            "name": "OK",
            "automation_id": "",
            "ts": 9999999999.0,
        }
        # 命中前台保护时不应提前消耗 control_ref
        with pytest.raises(ToolError) as exc_fg:
            backend.act_on_window(
                action="invoke",
                hwnd=None,
                window_title="",
                control_ref="ctl_test",
                text="",
                allow_foreground=False,
            )
        assert exc_fg.value.code == "E_FOREGROUND_PROTECTED"
        assert "ctl_test" in backend._refs

        # maximize 默认禁止抢焦点
        wins = backend.list_windows(limit=5)
        if wins:
            with pytest.raises(ToolError) as exc_max:
                backend.act_on_window(
                    action="maximize",
                    hwnd=wins[0]["hwnd"],
                    window_title="",
                    control_ref="",
                    text="",
                    allow_foreground=False,
                )
            assert exc_max.value.code == "E_FOCUS_DENIED"
