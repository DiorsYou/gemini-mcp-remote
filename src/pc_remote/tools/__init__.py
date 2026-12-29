"""可扩展工具注册表与共享上下文定义。"""

from __future__ import annotations

import importlib.util
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

from ..config import AccessLevel, AppConfig, has_access
from ..security import AuditLogger

ToolHandler = Callable[[dict[str, Any], "AppContext"], dict[str, Any] | Awaitable[dict[str, Any]]]


class ToolError(Exception):
    """结构化工具错误，包含稳定错误码与副作用状态。"""

    def __init__(self, code: str, message: str, *, side_effect: str = "none", extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.side_effect = side_effect
        self.extra = extra or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "error_code": self.code,
            "error": self.message,
            "side_effect_state": self.side_effect,
        }
        payload.update(self.extra)
        return payload


@dataclass
class ToolDef:
    name: str
    description: str
    input_schema: dict[str, Any]
    min_access: AccessLevel
    handler: ToolHandler
    category: str = "core"
    annotations: dict[str, Any] | None = None

    def resolved_annotations(self) -> dict[str, Any]:
        """返回准确的 MCP ToolAnnotations，避免 Gemini 将只读工具误判为高危写入工具而频繁弹窗。"""
        if self.annotations is not None:
            return dict(self.annotations)
        is_read_only = self.min_access == "read"
        return {
            "readOnlyHint": is_read_only,
            "destructiveHint": not is_read_only,
            "idempotentHint": is_read_only,
            "openWorldHint": self.name == "browser_bg",
        }


@dataclass
class AppContext:
    config: AppConfig
    audit: AuditLogger
    workspaces: Any = None
    jobs: Any = None
    browser_bridge: Any = None
    desktop: Any = None
    registry: "ToolRegistry | None" = None
    extra: dict[str, Any] = field(default_factory=dict)


class ToolRegistry:
    """支持按权限动态暴露工具，并可通过 plugins 目录无缝扩展。"""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDef] = {}
        self.loaded_plugins: list[str] = []
        self.failed_plugins: list[dict[str, str]] = []

    def register(self, tool: ToolDef) -> None:
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDef | None:
        return self._tools.get(name)

    def all_tools(self) -> list[ToolDef]:
        return list(self._tools.values())

    def visible_tools(self, access_level: str) -> list[ToolDef]:
        return [t for t in self._tools.values() if has_access(access_level, t.min_access)]

    def load_plugins_dir(self, plugins_dir: Path | None, ctx: AppContext) -> list[str]:
        """从插件目录加载 *.py，每个插件导出 register_tools(registry, ctx)。"""
        if plugins_dir is None or not plugins_dir.is_dir():
            return []
        loaded: list[str] = []
        for py_file in sorted(plugins_dir.glob("*.py")):
            if py_file.name.startswith("_"):
                continue
            mod_name = f"pc_remote_plugin_{py_file.stem}"
            spec = importlib.util.spec_from_file_location(mod_name, py_file)
            if spec is None or spec.loader is None:
                continue
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            try:
                spec.loader.exec_module(mod)
                hook = getattr(mod, "register_tools", None)
                if callable(hook):
                    hook(self, ctx)
                    loaded.append(py_file.name)
                    ctx.audit.log("plugin_loaded", plugin=py_file.name)
            except Exception as exc:
                sys.modules.pop(mod_name, None)
                err = str(exc)[:300]
                self.failed_plugins.append({"plugin": py_file.name, "error": err})
                ctx.audit.log("plugin_load_failed", plugin=py_file.name, error=err)
        self.loaded_plugins.extend(loaded)
        return loaded


def format_tool_result(payload: dict[str, Any], *, image_content: dict[str, str] | None = None) -> dict[str, Any]:
    """将工具返回值包装为 MCP CallToolResult（支持可选标准 ImageContent）。"""
    content: list[dict[str, Any]] = [
        {"type": "text", "text": json.dumps(payload, ensure_ascii=False)}
    ]
    if image_content is not None:
        content.append(
            {
                "type": "image",
                "data": image_content["data"],
                "mimeType": image_content["mimeType"],
            }
        )
    return {
        "content": content,
        "isError": payload.get("ok") is False,
    }
