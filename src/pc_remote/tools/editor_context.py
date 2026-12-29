"""VS Code 编辑器实时上下文只读桥接工具（vscode_get_context）。

安全边界：
- 仅读取本地 state_dir/vscode_context.json（由轻量 VS Code 伴生扩展防抖写入，零网络、零 Cookie、零 API）；
- 强制校验当前文件、诊断与打开的标签页是否均位于已授权 workspaces 内且未命中 denied_globs；
- 对工作区外或敏感文件绝不泄露路径、选中文本或报错内容。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from ..security import is_sensitive_relpath
from . import AppContext, ToolDef, ToolRegistry

CONTEXT_FILENAME = "vscode_context.json"
STALE_THRESHOLD_SEC = 1800  # 30 分钟未更新视为可能过期
MAX_SELECTION_CHARS = 12_000
MAX_SURROUNDING_LINES = 40
MAX_SURROUNDING_CHARS = 16_000
MAX_DIAGNOSTICS = 30
MAX_OPEN_TABS = 25


def _context_file(ctx: AppContext) -> Path:
    return ctx.config.state_dir / CONTEXT_FILENAME


def _read_context_raw(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _match_authorized_workspace(file_path_str: str, ctx: AppContext) -> tuple[str, str, Path] | None:
    """将绝对文件路径映射到最匹配的已授权工作区，返回 (workspace_name, rel_posix, resolved_path)。"""
    raw = (file_path_str or "").strip()
    if not raw or ctx.workspaces is None:
        return None
    try:
        target = Path(raw).expanduser().resolve()
    except OSError:
        return None

    best: tuple[int, str, str, Path] | None = None
    for ws in ctx.workspaces.list_workspaces():
        try:
            ws_root = Path(ws["path"]).expanduser().resolve()
            rel = target.relative_to(ws_root)
        except (OSError, ValueError):
            continue
        depth = len(ws_root.parts)
        rel_posix = rel.as_posix()
        if best is None or depth > best[0]:
            best = (depth, str(ws["name"]), rel_posix, target)
    if best is None:
        return None
    return best[1], best[2], best[3]


def _is_blocked_sensitive(rel_posix: str, ctx: AppContext) -> bool:
    if ctx.config.allow_sensitive_reads:
        return False
    return is_sensitive_relpath(rel_posix, ctx.config.denied_globs)


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 1) -> int:
    try:
        return int(val) if val is not None else default
    except (TypeError, ValueError):
        return default


def _decode_text_best_effort(raw_bytes: bytes) -> str:
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return raw_bytes.decode("utf-8-sig", errors="replace")
    try:
        return raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        try:
            return raw_bytes.decode("gb18030")
        except UnicodeDecodeError:
            return raw_bytes.decode("utf-8", errors="replace")


def _read_surrounding_snippet(
    file_path: Path,
    start_line: int,
    end_line: int,
    radius: int,
) -> dict[str, Any] | None:
    if radius <= 0 or not file_path.is_file():
        return None
    try:
        raw_bytes = file_path.read_bytes()
    except OSError:
        return None
    if len(raw_bytes) > 2 * 1024 * 1024:
        return None
    text = _decode_text_best_effort(raw_bytes)
    lines = text.splitlines()
    if not lines:
        return {"start_line": 1, "end_line": 0, "total_lines": 0, "content": ""}

    s = max(1, min(start_line, len(lines)) - radius)
    e = min(len(lines), max(end_line, start_line) + radius)
    numbered = [f"{ln:>5}: {lines[ln - 1]}" for ln in range(s, e + 1)]
    content = "\n".join(numbered)
    truncated = False
    if len(content) > MAX_SURROUNDING_CHARS:
        content = content[:MAX_SURROUNDING_CHARS] + "\n... [truncated]"
        truncated = True
    return {
        "start_line": s,
        "end_line": e,
        "total_lines": len(lines),
        "truncated": truncated,
        "content": content,
    }


def collect_vscode_context_summary(ctx: AppContext) -> dict[str, Any]:
    path = _context_file(ctx)
    data = _read_context_raw(path)
    if data is None:
        return {
            "connected": False,
            "paused": False,
            "stale": False,
            "age_seconds": None,
        }
    updated_at = _safe_float(data.get("updated_at"), 0.0)
    age = round(max(0.0, time.time() - updated_at), 1) if updated_at > 0 else None
    return {
        "connected": True,
        "paused": bool(data.get("paused", False)),
        "stale": bool(age is not None and age > STALE_THRESHOLD_SEC),
        "age_seconds": age,
    }


def register_tools(registry: ToolRegistry) -> None:
    def vscode_get_context(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        radius = max(0, min(int(args.get("include_surrounding_lines") or 0), MAX_SURROUNDING_LINES))
        include_diag = bool(args.get("include_diagnostics", True))
        include_tabs = bool(args.get("include_open_tabs", True))

        path = _context_file(ctx)
        data = _read_context_raw(path)
        if data is None:
            return {
                "ok": True,
                "connected": False,
                "hint": "未检测到 VS Code 伴生扩展上下文文件。请运行 scripts/install-vscode.ps1 安装扩展并在 VS Code 中打开工作区文件。",
            }

        updated_at = _safe_float(data.get("updated_at"), 0.0)
        age_sec = round(max(0.0, time.time() - updated_at), 1) if updated_at > 0 else None
        stale = bool(age_sec is not None and age_sec > STALE_THRESHOLD_SEC)

        if bool(data.get("paused", False)):
            return {
                "ok": True,
                "connected": True,
                "paused": True,
                "age_seconds": age_sec,
                "stale": stale,
                "hint": "用户已在 VS Code 状态栏暂停了上下文同步（MCP Paused）。",
            }

        # 过滤工作区内的打开标签页（绝不暴露工作区外路径）
        safe_tabs: list[dict[str, str]] = []
        if include_tabs and isinstance(data.get("open_tabs"), list):
            seen: set[tuple[str, str]] = set()
            for tab in data["open_tabs"]:
                if not isinstance(tab, str):
                    continue
                matched = _match_authorized_workspace(tab, ctx)
                if matched is None:
                    continue
                ws_name, rel_posix, _ = matched
                if _is_blocked_sensitive(rel_posix, ctx):
                    continue
                key = (ws_name, rel_posix)
                if key not in seen:
                    seen.add(key)
                    safe_tabs.append({"workspace": ws_name, "relative_path": rel_posix})
                if len(safe_tabs) >= MAX_OPEN_TABS:
                    break

        active_raw = str(data.get("active_file") or "").strip()
        if not active_raw:
            return {
                "ok": True,
                "connected": True,
                "paused": False,
                "age_seconds": age_sec,
                "stale": stale,
                "has_active_editor": False,
                "open_tabs": safe_tabs if include_tabs else [],
                "hint": "VS Code 当前没有处于焦点中的文本编辑器。",
            }

        if bool(data.get("sensitive", False)):
            return {
                "ok": True,
                "connected": True,
                "paused": False,
                "age_seconds": age_sec,
                "stale": stale,
                "has_active_editor": True,
                "blocked_sensitive": True,
                "open_tabs": safe_tabs if include_tabs else [],
                "hint": "VS Code 当前打开的文件命中敏感文件规则，扩展端已屏蔽内容。",
            }

        matched_active = _match_authorized_workspace(active_raw, ctx)
        if matched_active is None:
            return {
                "ok": True,
                "connected": True,
                "paused": False,
                "age_seconds": age_sec,
                "stale": stale,
                "has_active_editor": True,
                "in_authorized_workspace": False,
                "open_tabs": safe_tabs if include_tabs else [],
                "hint": "VS Code 当前打开的文件不在已授权工作区内（出于安全边界未暴露其路径或内容）。请将该目录加入 config.toml 的 [[workspaces]] 或调用 workspace_register。",
            }

        ws_name, rel_posix, resolved_path = matched_active
        if _is_blocked_sensitive(rel_posix, ctx):
            return {
                "ok": True,
                "connected": True,
                "paused": False,
                "age_seconds": age_sec,
                "stale": stale,
                "has_active_editor": True,
                "in_authorized_workspace": True,
                "blocked_sensitive": True,
                "open_tabs": safe_tabs if include_tabs else [],
                "hint": "VS Code 当前打开的文件命中网关 denied_globs 敏感文件规则，已屏蔽内容。",
            }

        raw_cursor = data.get("cursor") if isinstance(data.get("cursor"), dict) else {}
        cursor_line = max(1, _safe_int(raw_cursor.get("line"), 1))
        cursor_char = max(1, _safe_int(raw_cursor.get("character"), 1))

        selections: list[dict[str, Any]] = []
        raw_sels = data.get("selections") if isinstance(data.get("selections"), list) else []
        remaining_chars = MAX_SELECTION_CHARS
        for item in raw_sels[:5]:
            if not isinstance(item, dict):
                continue
            s_line = max(1, _safe_int(item.get("start_line"), cursor_line))
            e_line = max(s_line, _safe_int(item.get("end_line"), s_line))
            sel_text = str(item.get("text") or "")
            truncated = False
            if len(sel_text) > remaining_chars:
                sel_text = sel_text[: max(0, remaining_chars)]
                truncated = True
            remaining_chars = max(0, remaining_chars - len(sel_text))
            selections.append(
                {
                    "start_line": s_line,
                    "start_character": max(1, _safe_int(item.get("start_character"), 1)),
                    "end_line": e_line,
                    "end_character": max(1, _safe_int(item.get("end_character"), 1)),
                    "is_empty": bool(item.get("is_empty", len(sel_text) == 0)),
                    "text": sel_text,
                    "truncated": truncated,
                }
            )

        surrounding = None
        if radius > 0:
            s_anchor = selections[0]["start_line"] if selections else cursor_line
            e_anchor = selections[0]["end_line"] if selections else cursor_line
            surrounding = _read_surrounding_snippet(resolved_path, s_anchor, e_anchor, radius)

        safe_diags: list[dict[str, Any]] = []
        if include_diag and isinstance(data.get("diagnostics"), list):
            for d in data["diagnostics"]:
                if not isinstance(d, dict):
                    continue
                d_file = str(d.get("file") or active_raw)
                d_match = _match_authorized_workspace(d_file, ctx)
                if d_match is None:
                    continue
                d_ws, d_rel, _ = d_match
                if _is_blocked_sensitive(d_rel, ctx):
                    continue
                safe_diags.append(
                    {
                        "workspace": d_ws,
                        "relative_path": d_rel,
                        "severity": str(d.get("severity") or "error"),
                        "line": max(1, _safe_int(d.get("line"), 1)),
                        "character": max(1, _safe_int(d.get("character"), 1)),
                        "source": str(d.get("source") or "")[:60],
                        "message": str(d.get("message") or "")[:400],
                    }
                )
                if len(safe_diags) >= MAX_DIAGNOSTICS:
                    break

        res: dict[str, Any] = {
            "ok": True,
            "connected": True,
            "paused": False,
            "age_seconds": age_sec,
            "stale": stale,
            "has_active_editor": True,
            "in_authorized_workspace": True,
            "workspace": ws_name,
            "relative_path": rel_posix,
            "language_id": str(data.get("language_id") or ""),
            "is_dirty": bool(data.get("is_dirty", False)),
            "cursor": {"line": cursor_line, "character": cursor_char},
            "selections": selections,
            "diagnostics": safe_diags if include_diag else [],
            "open_tabs": safe_tabs if include_tabs else [],
        }
        if surrounding is not None:
            res["surrounding"] = surrounding
        return res

    registry.register(
        ToolDef(
            name="vscode_get_context",
            description=(
                "只读获取用户本地 VS Code 伴生扩展同步的实时编辑器上下文：当前打开的文件（自动映射到已授权工作区与相对路径）、"
                "光标行号、鼠标选中的代码片段、当前报错/警告（Diagnostics）及打开的标签页。适合用户说“看我选中的这段代码”"
                "或“解释我光标这行的报错”时直接定位。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "include_surrounding_lines": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 40,
                        "description": "可选：从磁盘读取光标/选区前后各 N 行带行号的上下文代码（0-40，默认 0）。",
                    },
                    "include_diagnostics": {
                        "type": "boolean",
                        "description": "是否返回当前文件及工作区内的报错/警告列表（默认 true）。",
                    },
                    "include_open_tabs": {
                        "type": "boolean",
                        "description": "是否返回已授权工作区内当前打开的标签页列表（默认 true）。",
                    },
                },
            },
            min_access="read",
            handler=vscode_get_context,
            category="editor",
            annotations={
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
        )
    )
