"""自定义插件模板（以 _ 开头的文件不会被自动加载）。

复制本文件并去掉前缀下划线（如 my_tools.py），重启网关即可自动注册新工具。
后续扩展 Windows Child Session 子桌面、多主机 SSH 转发或特定项目工作流都可放在这里。
"""

from __future__ import annotations

from typing import Any

from pc_remote.tools import AppContext, ToolDef, ToolRegistry


def register_tools(registry: ToolRegistry, ctx: AppContext) -> None:
    def hello_plugin(args: dict[str, Any], _ctx: AppContext) -> dict[str, Any]:
        return {"ok": True, "message": f"你好，{args.get('name', '世界')}！插件扩展点已就绪。"}

    registry.register(
        ToolDef(
            name="plugin_hello",
            description="示例扩展工具：验证 plugins/ 热插拔机制。",
            input_schema={
                "type": "object",
                "properties": {"name": {"type": "string"}},
            },
            min_access="read",
            handler=hello_plugin,
            category="plugin",
        )
    )
