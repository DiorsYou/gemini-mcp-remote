"""工作区管理（预留 host 字段以支持后续多机扩展）。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

from ..config import AppConfig, WorkspaceConfig, is_path_within
from ..security import atomic_write_json, read_json_or_default
from . import AppContext, ToolDef, ToolError, ToolRegistry


class WorkspaceManager:
    """合并配置中的静态工作区与运行时注册的动态工作区。"""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.store_path = config.state_dir / "workspaces.json"
        self._lock = threading.Lock()
        self._workspaces: dict[str, WorkspaceConfig] = {}
        self._reload()

    def _reload(self) -> None:
        merged: dict[str, WorkspaceConfig] = {}
        for ws in self.config.workspaces:
            norm = ws.normalized()
            merged[norm.name] = norm
        extra = read_json_or_default(self.store_path, [])
        if isinstance(extra, list):
            for item in extra:
                if isinstance(item, dict) and item.get("name") and item.get("path"):
                    ws = WorkspaceConfig(
                        name=str(item["name"]),
                        path=Path(str(item["path"])),
                        host=str(item.get("host", "local")),
                    ).normalized()
                    merged[ws.name] = ws
        self._workspaces = merged

    def _save_dynamic(self, name: str, ws: WorkspaceConfig) -> None:
        extra = read_json_or_default(self.store_path, [])
        items = [x for x in (extra if isinstance(extra, list) else []) if x.get("name") != name]
        items.append({"name": ws.name, "path": str(ws.path), "host": ws.host})
        atomic_write_json(self.store_path, items)

    def list_workspaces(self, host: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            result = []
            for ws in self._workspaces.values():
                if host and ws.host != host:
                    continue
                result.append(
                    {
                        "name": ws.name,
                        "path": str(ws.path),
                        "host": ws.host,
                        "exists": ws.path.is_dir(),
                    }
                )
            return result

    def resolve_workspace(self, workspace: str | None = None, host: str = "local") -> WorkspaceConfig:
        if host and host != "local":
            raise ToolError("E_HOST_UNSUPPORTED", f"当前版本仅支持 local 主机，预留扩展 host={host!r}")
        with self._lock:
            if not self._workspaces:
                raise ToolError("E_NO_WORKSPACE", "尚未配置任何工作区，请先在 config.toml 添加或调用 workspace_register")
            if not workspace:
                return next(iter(self._workspaces.values()))
            raw = workspace.strip()
            # 1. 精确匹配工作区 name
            if raw in self._workspaces:
                return self._workspaces[raw]
            # 2. 容错匹配目录名（不区分大小写，例如传 "demo-workspace" 自动匹配 "demo"）
            low = raw.lower().rstrip("/\\")
            by_dirname = [ws for ws in self._workspaces.values() if ws.path.name.lower() == low]
            if len(by_dirname) == 1:
                return by_dirname[0]
            # 3. 容错匹配已注册工作区的完整绝对路径
            try:
                candidate = Path(raw).expanduser().resolve()
                for ws in self._workspaces.values():
                    if ws.path.resolve() == candidate:
                        return ws
            except OSError:
                pass
            raise ToolError(
                "E_WORKSPACE_NOT_FOUND",
                f"未找到工作区 {workspace!r}，当前可用：{', '.join(f'{w.name} ({w.path.name})' for w in self._workspaces.values())}",
            )

    def register(self, name: str, path_str: str, host: str = "local") -> dict[str, Any]:
        clean_name = name.strip()
        if not clean_name:
            raise ToolError("E_INVALID_ARGUMENT", "工作区名称不能为空")
        if host != "local":
            raise ToolError("E_HOST_UNSUPPORTED", f"当前版本仅支持注册 local 工作区，收到 host={host!r}")
        target = Path(path_str).expanduser().resolve()
        if not target.is_dir():
            raise ToolError("E_NOT_FOUND", f"目录不存在：{target}")
        if is_path_within(self.config.state_dir, target) or is_path_within(target, self.config.state_dir):
            raise ToolError("E_PERMISSION", f"安全限制：不允许工作区与 state_dir ({self.config.state_dir}) 互相包含")
        ws = WorkspaceConfig(name=clean_name, path=target, host="local")
        with self._lock:
            self._workspaces[clean_name] = ws
            self._save_dynamic(clean_name, ws)
        return {"ok": True, "workspace": {"name": ws.name, "path": str(ws.path), "host": ws.host, "exists": True}}


def register_tools(registry: ToolRegistry) -> None:
    def _list(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        host = args.get("host")
        return {"ok": True, "workspaces": ctx.workspaces.list_workspaces(host=str(host) if host else None)}

    def _register(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        name = str(args.get("name", ""))
        path = str(args.get("path", ""))
        host = str(args.get("host", "local"))
        res = ctx.workspaces.register(name, path, host=host)
        ctx.audit.log("workspace_registered", name=name, path=path)
        return res

    registry.register(
        ToolDef(
            name="workspace_list",
            description="列出所有已授权的本机工作区目录（预留 host 参数便于后续多机扩展）。",
            input_schema={
                "type": "object",
                "properties": {
                    "host": {"type": "string", "description": "可选，主机别名（默认 local）。"}
                },
            },
            min_access="read",
            handler=_list,
            category="workspace",
        )
    )
    registry.register(
        ToolDef(
            name="workspace_register",
            description="在运行时新增或更新一个已授权的本地工作区目录（不能与 state_dir 重叠）。",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "工作区短名称。"},
                    "path": {"type": "string", "description": "本机目录绝对路径。"},
                    "host": {"type": "string", "description": "可选，默认 local。"},
                },
                "required": ["name", "path"],
            },
            min_access="write",
            handler=_register,
            category="workspace",
        )
    )
