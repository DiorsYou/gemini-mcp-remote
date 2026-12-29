"""仅限本机访问的管理仪表盘（/ui 与 /api/local/*）。

安全边界：
- 所有端点均强制调用 is_local_only_request(request)：拒收任何带 CF/Proxy 转发头的请求；
- 所有写操作额外校验自定义请求头 X-PC-Remote-UI: 1 与回环 Origin，防止本地浏览器 CSRF。
"""

from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response

from .auth import OAuthStore, is_local_only_request
from .config import ACCESS_ORDER, is_loopback_host
from .tools import AppContext

_UI_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>pc-remote-mcp 本机控制台</title>
<style>
  :root { color-scheme: dark; }
  body { font-family: system-ui, -apple-system, sans-serif; background:#0f172a; color:#e2e8f0; margin:0; padding:24px; }
  .wrap { max-width:960px; margin:0 auto; display:grid; gap:16px; }
  .card { background:#1e293b; border:1px solid #334155; border-radius:12px; padding:18px 20px; }
  h1 { font-size:20px; margin:0 0 6px; display:flex; align-items:center; gap:10px; }
  h2 { font-size:15px; margin:0 0 12px; color:#cbd5e1; }
  .badge { font-size:12px; padding:3px 10px; border-radius:999px; font-weight:600; }
  .ok { background:#064e3b; color:#6ee7b7; }
  .paused { background:#7f1d1d; color:#fca5a5; }
  .row { display:flex; flex-wrap:wrap; gap:10px; align-items:center; }
  button, select { font:inherit; font-size:13px; padding:8px 14px; border-radius:8px; border:1px solid #475569; background:#0f172a; color:#f8fafc; cursor:pointer; }
  button.primary { background:#0f766e; border-color:#0f766e; font-weight:600; }
  button.danger { background:#991b1b; border-color:#991b1b; font-weight:600; }
  button.warn { background:#92400e; border-color:#92400e; font-weight:600; }
  .grid2 { display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:16px; }
  .kv { font-size:13px; line-height:1.8; color:#cbd5e1; }
  .kv strong { color:#f8fafc; }
  pre { background:#020617; border:1px solid #334155; border-radius:8px; padding:12px; overflow:auto; max-height:300px; font-size:12px; margin:0; }
  #msg { font-size:13px; color:#fcd34d; min-height:20px; margin-top:8px; }
  .code { font-size:20px; letter-spacing:2px; font-weight:700; color:#5eead4; }
</style>
</head>
<body>
<div class="wrap">
  <div class="card">
    <h1>pc-remote-mcp 本机控制台 <span id="stateBadge" class="badge ok">运行中</span></h1>
    <div class="kv" id="summary">正在读取状态…</div>
    <div class="row" style="margin-top:14px">
      <button id="togglePause" class="warn">暂停全部远程调用</button>
      <label style="font-size:13px">权限档位：
        <select id="accessSel">
          <option value="read">read（只读）</option>
          <option value="write">write（读写）</option>
          <option value="project">project（含命令）</option>
          <option value="full">full（完整）</option>
        </select>
      </label>
      <button id="applyAccess" class="primary">应用权限</button>
      <button id="genPair">生成 10 分钟配对码</button>
      <button id="revokeAll" class="danger">撤销全部令牌</button>
      <button id="refreshBtn">刷新</button>
    </div>
    <div id="msg"></div>
  </div>

  <div class="grid2">
    <div class="card">
      <h2>已授权工作区</h2>
      <pre id="workspaces">[]</pre>
    </div>
    <div class="card">
      <h2>Chrome / Edge 后台扩展桥接</h2>
      <pre id="bridge">{}</pre>
    </div>
  </div>

  <div class="card">
    <h2>最近审计日志（最新 40 条）</h2>
    <pre id="audit">[]</pre>
  </div>
</div>
<script>
const H = { "Content-Type": "application/json", "X-PC-Remote-UI": "1" };
const msgEl = document.getElementById("msg");

async function api(path, method = "GET", body = null) {
  const opts = { method, headers: H };
  if (body !== null) opts.body = JSON.stringify(body);
  const res = await fetch(path, opts);
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function render(s) {
  const badge = document.getElementById("stateBadge");
  const pauseBtn = document.getElementById("togglePause");
  if (s.paused) {
    badge.textContent = "已暂停（Kill Switch）";
    badge.className = "badge paused";
    pauseBtn.textContent = "恢复远程调用";
    pauseBtn.className = "primary";
  } else {
    badge.textContent = "运行中";
    badge.className = "badge ok";
    pauseBtn.textContent = "暂停全部远程调用";
    pauseBtn.className = "warn";
  }
  document.getElementById("accessSel").value = s.access_level;
  document.getElementById("summary").innerHTML =
    `公网端点：<strong>${s.public_url}/mcp</strong> · 版本：<strong>${s.version}</strong> · ` +
    `已授权客户端：<strong>${s.oauth.clients}</strong> · 活跃令牌：<strong>${s.oauth.active_access_tokens}</strong> · ` +
    `可见工具数：<strong>${s.visible_tool_count}</strong>`;
  document.getElementById("workspaces").textContent = JSON.stringify(s.workspaces, null, 2);
  document.getElementById("bridge").textContent = JSON.stringify(s.browser_bridge, null, 2);
  document.getElementById("audit").textContent = s.recent_audit.map(x => JSON.stringify(x)).join("\\n") || "(暂无日志)";
}

async function refresh() {
  try { render(await api("/api/local/status")); }
  catch (e) { msgEl.textContent = "刷新失败：" + e.message; }
}

document.getElementById("togglePause").onclick = async () => {
  const paused = document.getElementById("stateBadge").classList.contains("ok");
  const r = await api("/api/local/pause", "POST", { paused });
  msgEl.textContent = r.paused ? "已立即暂停所有远程 MCP 工具调用。" : "已恢复远程 MCP 工具调用。";
  await refresh();
};

document.getElementById("applyAccess").onclick = async () => {
  const level = document.getElementById("accessSel").value;
  await api("/api/local/access", "POST", { access_level: level });
  msgEl.textContent = `权限档位已切换为 ${level}（如 Gemini 缓存旧工具列表，需在网页重连一次）。`;
  await refresh();
};

document.getElementById("genPair").onclick = async () => {
  const r = await api("/api/local/pair", "POST", {});
  msgEl.innerHTML = `一次性配对码：<span class="code">${r.pairing_code}</span>（有效期至 ${r.expires_at}，切勿发给陌生人）`;
  await refresh();
};

document.getElementById("revokeAll").onclick = async () => {
  const r = await api("/api/local/revoke", "POST", {});
  msgEl.textContent = `已撤销 ${r.revoked_count} 条授权令牌与配对码。`;
  await refresh();
};

document.getElementById("refreshBtn").onclick = refresh;
refresh();
setInterval(refresh, 5000);
</script>
</body>
</html>"""


def _read_recent_audit(log_path: Path, limit: int = 40) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _guard_local_post(request: Request) -> Response | None:
    if not is_local_only_request(request):
        return JSONResponse({"error": "forbidden: local loopback only"}, status_code=403)
    if request.headers.get("x-pc-remote-ui") != "1":
        return JSONResponse({"error": "forbidden: missing ui header"}, status_code=403)
    origin = request.headers.get("origin", "")
    if origin:
        parsed = urlparse(origin)
        if not is_loopback_host(parsed.hostname or ""):
            return JSONResponse({"error": "forbidden: cross-origin blocked"}, status_code=403)
    return None


def make_local_ui_handlers(ctx: AppContext, store: OAuthStore, version: str):
    async def ui_page(request: Request) -> Response:
        if not is_local_only_request(request):
            return JSONResponse({"error": "forbidden: local loopback only"}, status_code=403)
        return HTMLResponse(_UI_HTML)

    async def local_status(request: Request) -> Response:
        if not is_local_only_request(request):
            return JSONResponse({"error": "forbidden: local loopback only"}, status_code=403)
        eff = str(ctx.extra.get("effective_access") or ctx.config.access_level)
        return JSONResponse(
            {
                "ok": True,
                "version": version,
                "public_url": ctx.config.public_url,
                "paused": bool(ctx.extra.get("paused", False)),
                "access_level": eff,
                "visible_tool_count": len(ctx.registry.visible_tools(eff)),  # type: ignore[union-attr]
                "oauth": store.active_grant_summary(),
                "workspaces": ctx.workspaces.list_workspaces(),
                "browser_bridge": ctx.browser_bridge.status_summary(),
                "recent_audit": _read_recent_audit(ctx.audit.log_path, 40),
            }
        )

    async def local_pause(request: Request) -> Response:
        blocked = _guard_local_post(request)
        if blocked:
            return blocked
        body = await request.json()
        paused = bool(body.get("paused", True))
        ctx.extra["paused"] = paused
        ctx.audit.log("kill_switch_toggled", paused=paused)
        return JSONResponse({"ok": True, "paused": paused})

    async def local_access(request: Request) -> Response:
        blocked = _guard_local_post(request)
        if blocked:
            return blocked
        body = await request.json()
        level = str(body.get("access_level") or "")
        if level not in ACCESS_ORDER:
            return JSONResponse({"error": f"invalid access_level: {level}"}, status_code=400)
        ctx.extra["effective_access"] = level
        ctx.audit.log("access_level_changed", access_level=level)
        return JSONResponse({"ok": True, "access_level": level})

    async def local_pair(request: Request) -> Response:
        blocked = _guard_local_post(request)
        if blocked:
            return blocked
        code, exp = store.create_pairing_code(ttl_sec=600)
        return JSONResponse(
            {
                "ok": True,
                "pairing_code": code,
                "expires_at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exp)),
                "nonce": secrets.token_hex(4),
            }
        )

    async def local_revoke(request: Request) -> Response:
        blocked = _guard_local_post(request)
        if blocked:
            return blocked
        count = store.revoke_all()
        return JSONResponse({"ok": True, "revoked_count": count})

    return ui_page, local_status, local_pause, local_access, local_pair, local_revoke
