"""VS Code 伴生扩展上下文工具（vscode_get_context）与安全边界测试。"""

from __future__ import annotations

import json
import time
from pathlib import Path

from pc_remote.config import AppConfig, WorkspaceConfig
from pc_remote.mcp_server import build_context


def _make_ctx(tmp_path: Path):
    ws_dir = tmp_path / "transformer_ws"
    state_dir = tmp_path / "state"
    outside_dir = tmp_path / "private_outside"
    ws_dir.mkdir()
    state_dir.mkdir()
    outside_dir.mkdir()
    cfg = AppConfig(
        public_url="http://127.0.0.1:18731",
        state_dir=state_dir,
        access_level="read",
        workspaces=[WorkspaceConfig(name="transformer", path=ws_dir)],
    )
    return build_context(cfg), ws_dir, state_dir, outside_dir


def test_vscode_context_unconnected_and_valid_selection_with_guardrails(tmp_path: Path):
    ctx, ws_dir, state_dir, outside_dir = _make_ctx(tmp_path)
    tool = ctx.registry.get("vscode_get_context")
    assert tool is not None
    assert tool.resolved_annotations()["readOnlyHint"] is True

    # 1. 未安装/未写入上下文文件
    unconnected = tool.handler({}, ctx)
    assert unconnected["ok"] is True
    assert unconnected["connected"] is False

    # 2. 写入正常上下文（同时混入工作区外标签页与诊断，校验过滤是否生效）
    attn_file = ws_dir / "attention.py"
    attn_file.write_text(
        "import math\n"
        "def attention(q, k, v):\n"
        "    scale = math.sqrt(q.shape[-1])\n"
        "    return q @ k.transpose(-2, -1) / scale\n",
        encoding="utf-8",
    )
    outside_file = outside_dir / "secret_notes.py"
    outside_file.write_text("TOP_SECRET = 'do-not-leak'\n", encoding="utf-8")
    env_file = ws_dir / ".env"
    env_file.write_text("API_KEY=123\n", encoding="utf-8")

    payload = {
        "schema_version": 1,
        "updated_at": time.time(),
        "paused": False,
        "sensitive": False,
        "active_file": str(attn_file),
        "language_id": "python",
        "is_dirty": True,
        "cursor": {"line": 3, "character": 12},
        "selections": [
            {
                "start_line": 3,
                "start_character": 5,
                "end_line": 4,
                "end_character": 43,
                "is_empty": False,
                "text": "scale = math.sqrt(q.shape[-1])\n    return q @ k.transpose(-2, -1) / scale",
            }
        ],
        "diagnostics": [
            {
                "file": str(attn_file),
                "severity": "error",
                "line": 4,
                "character": 12,
                "source": "pyright",
                "message": "Tensor shape mismatch",
            },
            {
                "file": str(outside_file),
                "severity": "error",
                "line": 1,
                "character": 1,
                "source": "pyright",
                "message": "LEAKED_OUTSIDE_DIAG",
            },
            {
                "file": str(env_file),
                "severity": "warning",
                "line": 1,
                "character": 1,
                "source": "dotenv",
                "message": "LEAKED_ENV_DIAG",
            },
        ],
        "open_tabs": [str(attn_file), str(outside_file), str(env_file)],
    }
    (state_dir / "vscode_context.json").write_text(json.dumps(payload), encoding="utf-8")

    res = tool.handler({"include_surrounding_lines": 2}, ctx)
    assert res["ok"] is True
    assert res["connected"] is True
    assert res["in_authorized_workspace"] is True
    assert res["workspace"] == "transformer"
    assert res["relative_path"] == "attention.py"
    assert res["is_dirty"] is True
    assert res["cursor"] == {"line": 3, "character": 12}
    assert len(res["selections"]) == 1
    assert "math.sqrt" in res["selections"][0]["text"]
    assert "surrounding" in res
    assert "def attention" in res["surrounding"]["content"]
    # 仅保留工作区内的非敏感诊断与标签页
    assert len(res["diagnostics"]) == 1
    assert res["diagnostics"][0]["message"] == "Tensor shape mismatch"
    assert res["open_tabs"] == [{"workspace": "transformer", "relative_path": "attention.py"}]

    # pc_doctor 与 session_bootstrap 应反映已连接状态
    doctor = ctx.registry.get("pc_doctor").handler({}, ctx)
    assert doctor["vscode_context"]["connected"] is True
    boot = ctx.registry.get("session_bootstrap").handler({}, ctx)
    assert boot["runtime"]["vscode_context_connected"] is True


def test_vscode_context_blocks_outside_workspace_sensitive_and_paused(tmp_path: Path):
    ctx, ws_dir, state_dir, outside_dir = _make_ctx(tmp_path)
    tool = ctx.registry.get("vscode_get_context")
    outside_file = outside_dir / "company_secret.py"
    outside_file.write_text("SECRET = 42\n", encoding="utf-8")

    # 1. 工作区外文件不可泄露路径与选中文本
    (state_dir / "vscode_context.json").write_text(
        json.dumps(
            {
                "updated_at": time.time(),
                "paused": False,
                "active_file": str(outside_file),
                "selections": [{"start_line": 1, "end_line": 1, "text": "SECRET = 42"}],
                "diagnostics": [{"file": str(outside_file), "severity": "error", "line": 1, "message": "secret"}],
            }
        ),
        encoding="utf-8",
    )
    blocked_ws = tool.handler({"include_surrounding_lines": 5}, ctx)
    assert blocked_ws["ok"] is True
    assert blocked_ws["in_authorized_workspace"] is False
    assert "selections" not in blocked_ws
    assert "surrounding" not in blocked_ws
    assert "company_secret.py" not in json.dumps(blocked_ws)

    # 2. 工作区内敏感文件 (.env) 即使扩展未拦截也会被网关拦截
    env_file = ws_dir / ".env"
    env_file.write_text("TOKEN=supersecret\n", encoding="utf-8")
    (state_dir / "vscode_context.json").write_text(
        json.dumps(
            {
                "updated_at": time.time(),
                "paused": False,
                "sensitive": False,
                "active_file": str(env_file),
                "selections": [{"start_line": 1, "end_line": 1, "text": "TOKEN=supersecret"}],
            }
        ),
        encoding="utf-8",
    )
    blocked_env = tool.handler({}, ctx)
    assert blocked_env["ok"] is True
    assert blocked_env["blocked_sensitive"] is True
    assert "supersecret" not in json.dumps(blocked_env)

    # 3. 暂停同步状态
    (state_dir / "vscode_context.json").write_text(
        json.dumps({"updated_at": time.time(), "paused": True}),
        encoding="utf-8",
    )
    paused = tool.handler({}, ctx)
    assert paused["ok"] is True
    assert paused["paused"] is True


def test_vscode_context_gb18030_and_malformed_timestamps(tmp_path: Path):
    ctx, ws_dir, state_dir, _ = _make_ctx(tmp_path)
    tool = ctx.registry.get("vscode_get_context")

    gbk_file = ws_dir / "legacy_gbk.py"
    gbk_file.write_bytes("# 中文注释\nx = '你好世界'\n".encode("gb18030"))
    (state_dir / "vscode_context.json").write_text(
        json.dumps(
            {
                "updated_at": "not-a-number",
                "paused": False,
                "active_file": str(gbk_file),
                "cursor": {"line": "bad", "character": "bad"},
                "selections": [{"start_line": "bad", "end_line": "bad", "text": "x = '你好世界'"}],
            }
        ),
        encoding="utf-8",
    )
    res = tool.handler({"include_surrounding_lines": 2}, ctx)
    assert res["ok"] is True
    assert res["age_seconds"] is None
    assert "中文注释" in res["surrounding"]["content"]
    assert "\ufffd" not in res["surrounding"]["content"]

    doc = ctx.registry.get("pc_doctor").handler({}, ctx)
    assert doc["vscode_context"]["connected"] is True
    assert doc["vscode_context"]["age_seconds"] is None
