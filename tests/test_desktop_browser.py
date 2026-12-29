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
