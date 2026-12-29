"""Streamable HTTP MCP 网关 + OAuth 2.1 + 插件扩展点。"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import __version__
from .auth import OAuthController, OAuthStore, is_allowed_host_header, is_local_only_request
from .config import AppConfig, has_access
from .local_ui import make_local_ui_handlers
from .security import AuditLogger
from .tools import AppContext, ToolError, ToolRegistry, format_tool_result
from .tools import browser_bridge, desktop_win, editor_context, files, git_tools, jobs, system, workspace

SUPPORTED_PROTOCOLS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MCP_BODY_BYTES = 4 * 1024 * 1024
MAX_RPC_BATCH_SIZE = 32


def build_context(config: AppConfig) -> AppContext:
    config.state_dir.mkdir(parents=True, exist_ok=True)
    audit = AuditLogger(config.state_dir / "audit.jsonl")
    registry = ToolRegistry()
    ctx = AppContext(config=config, audit=audit, registry=registry)
    ctx.extra["paused"] = False
    ctx.extra["effective_access"] = config.access_level
    ctx.workspaces = workspace.WorkspaceManager(config)
    ctx.jobs = jobs.JobManager(config)
    ctx.browser_bridge = browser_bridge.BrowserBridgeServer(config.state_dir, audit)
    ctx.desktop = desktop_win.WindowsDesktopManager(config, audit)

    system.register_tools(registry)
    workspace.register_tools(registry)
    files.register_tools(registry)
    git_tools.register_tools(registry)
    editor_context.register_tools(registry)
    jobs.register_tools(registry)
    browser_bridge.register_tools(registry)
    desktop_win.register_tools(registry)
    registry.load_plugins_dir(config.plugins_dir, ctx)
    return ctx


def _rpc_error(req_id: Any, code: int, message: str, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


async def _handle_rpc(msg: dict[str, Any], ctx: AppContext) -> tuple[dict[str, Any] | None, int]:
    req_id = msg.get("id")
    method = str(msg.get("method") or "")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    if method.startswith("notifications/"):
        return None, 202

    if method == "initialize":
        requested = str(params.get("protocolVersion") or SUPPORTED_PROTOCOLS[0])
        negotiated = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        return (
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "pc-remote-mcp", "version": __version__},
                    "instructions": (
                        "本服务连接用户本机 Windows 电脑。编辑文件前先调用 file_read 获取 sha256；"
                        "用户提及 VS Code 当前打开的文件、选中代码或报错时先调用 vscode_get_context；"
                        "耗时命令优先用 job_run 并凭 job_id 查询日志；已登录网站优先用 browser_bg；"
                        "需要后台观察/操作桌面软件时用 desktop_observe/desktop_act 并在完成后调用 desktop_lease(end_use)。"
                    ),
                },
            },
            200,
        )

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}, 200

    if method == "tools/list":
        eff_access = str(ctx.extra.get("effective_access") or ctx.config.access_level)
        tools = [
            {
                "name": t.name,
                "description": t.description,
                "inputSchema": t.input_schema,
                "annotations": t.resolved_annotations(),
            }
            for t in ctx.registry.visible_tools(eff_access)  # type: ignore[union-attr]
        ]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}, 200

    if method == "tools/call":
        if bool(ctx.extra.get("paused", False)):
            payload = ToolError(
                "E_PAUSED",
                "本机控制台已开启紧急暂停（Kill Switch），当前拒绝所有远程工具调用。请用户在本机 /ui 恢复。",
            ).to_payload()
            ctx.audit.log("tool_blocked_paused", tool=str(params.get("name") or ""))
            return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(payload)}, 200
        name = str(params.get("name") or "")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        tool = ctx.registry.get(name)  # type: ignore[union-attr]
        if tool is None:
            return (
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"未知工具: {name}"}},
                200,
            )
        eff_access = str(ctx.extra.get("effective_access") or ctx.config.access_level)
        if not has_access(eff_access, tool.min_access):
            payload = ToolError(
                "E_ACCESS_DENIED",
                f"工具 {name} 需要 {tool.min_access} 权限，当前网关仅开放 {eff_access}",
            ).to_payload()
            return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(payload)}, 200

        try:
            if inspect.iscoroutinefunction(tool.handler):
                res = await tool.handler(args, ctx)
            else:
                raw_res = await asyncio.to_thread(tool.handler, args, ctx)
                if inspect.isawaitable(raw_res):
                    res = await raw_res
                else:
                    res = raw_res
            image_content = res.pop("_image_content", None) if isinstance(res, dict) else None
            if not isinstance(res, dict):
                res = {"ok": True, "result": res}
            ctx.audit.log("tool_called", tool=name, ok=res.get("ok", True))
            return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(res, image_content=image_content)}, 200
        except ToolError as exc:
            ctx.audit.log("tool_error", tool=name, code=exc.code)
            return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(exc.to_payload())}, 200
        except Exception as exc:
            ctx.audit.log("tool_exception", tool=name, error=str(exc)[:200])
            payload = ToolError("E_INTERNAL", f"执行失败：{exc}", side_effect="unknown").to_payload()
            return {"jsonrpc": "2.0", "id": req_id, "result": format_tool_result(payload)}, 200

    return (
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"不支持的方法: {method}"}},
        200,
    )


def create_app(config: AppConfig, *, start_bridge: bool = True) -> Starlette:
    ctx = build_context(config)
    ctx.extra["start_bridge"] = bool(start_bridge)
    store = OAuthStore(config.state_dir, ctx.audit)
    oauth = OAuthController(config, store)

    @asynccontextmanager
    async def lifespan(app: Starlette):
        if start_bridge and has_access(config.access_level, "full"):
            await ctx.browser_bridge.start()
        try:
            yield
        finally:
            if ctx.desktop:
                ctx.desktop.end_use()
            if start_bridge:
                await ctx.browser_bridge.stop()

    async def healthz(request: Request) -> Response:
        if not is_local_only_request(request):
            # 非本机回环/经由代理的探活仅返回最简状态，避免暴露本机端口和令牌统计
            return JSONResponse(
                {
                    "ok": True,
                    "service": "pc-remote-mcp",
                    "version": __version__,
                    "paused": bool(ctx.extra.get("paused", False)),
                }
            )
        eff = str(ctx.extra.get("effective_access") or config.access_level)
        return JSONResponse(
            {
                "ok": True,
                "service": "pc-remote-mcp",
                "version": __version__,
                "access_level": eff,
                "paused": bool(ctx.extra.get("paused", False)),
                "oauth": store.active_grant_summary(),
                "browser_bridge": ctx.browser_bridge.status_summary(),
            }
        )

    def _check_host(handler):
        async def wrapper(request: Request) -> Response:
            if not is_allowed_host_header(request, config):
                ctx.audit.log("host_rejected", host=request.headers.get("host", "")[:120])
                return JSONResponse({"error": "invalid_host"}, status_code=403)
            return await handler(request)

        return wrapper

    ui_page, local_status, local_pause, local_access, local_pair, local_revoke = make_local_ui_handlers(
        ctx, store, __version__
    )

    async def mcp_endpoint(request: Request) -> Response:
        if not is_allowed_host_header(request, config):
            ctx.audit.log("host_rejected", host=request.headers.get("host", "")[:120])
            return JSONResponse({"error": "invalid_host"}, status_code=403)
        check = oauth.verify_request(request)
        if not check.valid:
            ctx.audit.log("oauth_mcp_unauthorized", reason=check.reason, method=request.method)
            return JSONResponse(
                {"error": "unauthorized", "reason": check.reason},
                status_code=401,
                headers={"WWW-Authenticate": oauth.www_authenticate_header("invalid_token" if check.reason != "missing_bearer" else "")},
            )

        if request.method == "DELETE":
            return Response(status_code=204)
        if request.method == "GET":
            return Response("Streamable HTTP stateless endpoint: use POST", status_code=405)

        raw_body = await request.body()
        if len(raw_body) > MAX_MCP_BODY_BYTES:
            return _rpc_error(None, -32600, "Request body too large", status_code=413)
        try:
            body = json.loads(raw_body)
        except Exception:
            return _rpc_error(None, -32700, "Parse error", status_code=400)

        if isinstance(body, list):
            if len(body) > MAX_RPC_BATCH_SIZE:
                return _rpc_error(None, -32600, "Batch too large", status_code=400)
            replies = []
            for item in body:
                if isinstance(item, dict):
                    res, _ = await _handle_rpc(item, ctx)
                    if res is not None:
                        replies.append(res)
            if not replies:
                return Response(status_code=202)
            return JSONResponse(replies)

        if not isinstance(body, dict):
            return _rpc_error(None, -32600, "Invalid Request", status_code=400)

        res, status = await _handle_rpc(body, ctx)
        if res is None:
            return Response(status_code=status)
        return JSONResponse(res, status_code=status)

    routes = [
        Route("/healthz", _check_host(healthz), methods=["GET"]),
        Route("/ui", ui_page, methods=["GET"]),
        Route("/api/local/status", local_status, methods=["GET"]),
        Route("/api/local/pause", local_pause, methods=["POST"]),
        Route("/api/local/access", local_access, methods=["POST"]),
        Route("/api/local/pair", local_pair, methods=["POST"]),
        Route("/api/local/revoke", local_revoke, methods=["POST"]),
        Route("/.well-known/oauth-protected-resource", _check_host(oauth.protected_resource_metadata), methods=["GET"]),
        Route("/.well-known/oauth-protected-resource/mcp", _check_host(oauth.protected_resource_metadata), methods=["GET"]),
        Route("/.well-known/oauth-authorization-server", _check_host(oauth.authorization_server_metadata), methods=["GET"]),
        Route("/.well-known/openid-configuration", _check_host(oauth.authorization_server_metadata), methods=["GET"]),
        Route("/register", _check_host(oauth.register), methods=["POST"]),
        Route("/authorize", _check_host(oauth.authorize_get), methods=["GET"]),
        Route("/authorize", _check_host(oauth.authorize_post), methods=["POST"]),
        Route("/token", _check_host(oauth.token), methods=["POST"]),
        Route("/revoke", _check_host(oauth.revoke), methods=["POST"]),
        Route("/mcp", mcp_endpoint, methods=["POST", "GET", "DELETE"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.ctx = ctx
    app.state.oauth_store = store
    return app
