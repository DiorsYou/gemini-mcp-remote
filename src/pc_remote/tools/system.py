"""系统自检（pc_doctor）与轻量资源监控（system_stats）。"""

from __future__ import annotations

import ctypes
import json
import os
import platform
import shutil
import string
import subprocess
import sys
from pathlib import Path
from typing import Any

from .. import __version__
from . import AppContext, ToolDef, ToolError, ToolRegistry
from .desktop_win import check_uia_available
from .editor_context import collect_vscode_context_summary

if sys.platform == "win32":
    from ctypes import wintypes

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.c_void_p]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _kernel32.GetTickCount64.argtypes = []
    _kernel32.GetTickCount64.restype = ctypes.c_uint64
    _kernel32.GetLogicalDrives.argtypes = []
    _kernel32.GetLogicalDrives.restype = wintypes.DWORD
    _kernel32.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetDriveTypeW.restype = wintypes.UINT


def _has_cloudflared() -> bool:
    if shutil.which("cloudflared") is not None:
        return True
    for base in (Path(__file__).resolve().parents[3], Path.cwd()):
        if (base / "bin" / "cloudflared.exe").is_file():
            return True
    return False


def _collect_memory_and_uptime() -> tuple[dict[str, Any], float | None]:
    if sys.platform != "win32":
        return {}, None

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    stat = MEMORYSTATUSEX()
    stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    mem: dict[str, Any] = {}
    if _kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        gb = 1024**3
        mem = {
            "percent_used": int(stat.dwMemoryLoad),
            "total_gb": round(stat.ullTotalPhys / gb, 2),
            "available_gb": round(stat.ullAvailPhys / gb, 2),
            "used_gb": round((stat.ullTotalPhys - stat.ullAvailPhys) / gb, 2),
        }
    uptime_ms = int(_kernel32.GetTickCount64())
    return mem, round(float(uptime_ms) / 3_600_000.0, 2)


def _collect_disks() -> list[dict[str, Any]]:
    gb = 1024**3
    disks: list[dict[str, Any]] = []
    if sys.platform == "win32":
        DRIVE_REMOVABLE = 2
        DRIVE_FIXED = 3
        mask = int(_kernel32.GetLogicalDrives())
        for idx, ch in enumerate(string.ascii_uppercase):
            if not (mask & (1 << idx)):
                continue
            root = f"{ch}:\\"
            if int(_kernel32.GetDriveTypeW(root)) not in (DRIVE_FIXED, DRIVE_REMOVABLE):
                continue
            try:
                u = shutil.disk_usage(root)
                disks.append(
                    {
                        "drive": root,
                        "total_gb": round(u.total / gb, 1),
                        "free_gb": round(u.free / gb, 1),
                        "percent_used": round((u.used / u.total) * 100, 1) if u.total else 0.0,
                    }
                )
            except OSError:
                continue
    else:
        u = shutil.disk_usage("/")
        disks.append(
            {
                "drive": "/",
                "total_gb": round(u.total / gb, 1),
                "free_gb": round(u.free / gb, 1),
                "percent_used": round((u.used / u.total) * 100, 1) if u.total else 0.0,
            }
        )
    return disks


def collect_doctor_report(ctx: AppContext) -> dict[str, Any]:
    eff = str(ctx.extra.get("effective_access") or ctx.config.access_level)
    return {
        "ok": True,
        "version": __version__,
        "platform": platform.platform(),
        "python": sys.version.split()[0],
        "access_level": eff,
        "paused": bool(ctx.extra.get("paused", False)),
        "public_url": ctx.config.public_url,
        "listen": f"{ctx.config.listen_host}:{ctx.config.listen_port}",
        "ripgrep": shutil.which("rg") is not None,
        "tunnels_installed": {
            "cloudflared": _has_cloudflared(),
            "tailscale": shutil.which("tailscale") is not None,
            "ngrok": shutil.which("ngrok") is not None,
        },
        "workspaces": ctx.workspaces.list_workspaces() if ctx.workspaces else [],
        "browser_bridge": ctx.browser_bridge.status_summary() if ctx.browser_bridge else {},
        "vscode_context": collect_vscode_context_summary(ctx),
        "desktop_uia": check_uia_available(),
        "desktop_backends": list(ctx.desktop.backends.keys()) if ctx.desktop else [],
        "desktop_child_session_extensible": True,
        "job_survival_mode": "create_no_window",
        "loaded_plugins": ctx.registry.loaded_plugins if ctx.registry else [],
        "visible_tools": [t.name for t in ctx.registry.visible_tools(eff)] if ctx.registry else [],
    }


def _send_windows_toast(title: str, message: str) -> dict[str, Any]:
    """零依赖通过 PowerShell 调用 Windows 原生 Toast 通知。"""
    if sys.platform != "win32":
        raise ToolError("E_PLATFORM", "仅支持 Windows 桌面通知")
    clean_title = (title or "pc-remote-mcp")[:80]
    clean_msg = (message or "")[:240]
    # 使用环境变量传参，彻底避免 PowerShell 引号/反引号注入问题
    ps_script = (
        "$t = [System.Security.SecurityElement]::Escape($env:PCRM_TOAST_TITLE); "
        "$m = [System.Security.SecurityElement]::Escape($env:PCRM_TOAST_MSG); "
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$m</text></binding></visual></toast>\"); "
        "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
        "$notifier = [Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'); "
        "$notifier.Show($toast)"
    )
    env = os.environ.copy()
    env["PCRM_TOAST_TITLE"] = clean_title
    env["PCRM_TOAST_MSG"] = clean_msg
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps_script],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        if proc.returncode != 0:
            raise ToolError("E_NOTIFY_FAILED", (proc.stderr or "Toast 调用失败").strip()[:200])
        return {"ok": True, "delivered": True, "title": clean_title}
    except subprocess.TimeoutExpired as exc:
        raise ToolError("E_TIMEOUT", "发送桌面通知超时") from exc


def _recent_audit_compact(log_path: Path, limit: int = 8) -> list[dict[str, Any]]:
    if not log_path.is_file():
        return []
    try:
        size = log_path.stat().st_size
        with log_path.open("rb") as fh:
            if size > 65536:
                fh.seek(size - 65536)
                fh.readline()
            raw = fh.read()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for line in reversed(raw.decode("utf-8", errors="replace").splitlines()[-limit:]):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def register_tools(registry: ToolRegistry) -> None:
    def pc_doctor(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        return collect_doctor_report(ctx)

    def session_bootstrap(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        eff = str(ctx.extra.get("effective_access") or ctx.config.access_level)
        by_cat: dict[str, list[str]] = {}
        for t in ctx.registry.visible_tools(eff):  # type: ignore[union-attr]
            by_cat.setdefault(t.category, []).append(t.name)
        return {
            "ok": True,
            "runtime": {
                "version": __version__,
                "os": platform.platform(),
                "shell_default": "powershell" if sys.platform == "win32" else "sh",
                "access_level": eff,
                "paused": bool(ctx.extra.get("paused", False)),
                "desktop_uia_available": check_uia_available().get("available", False),
                "browser_bridge_connected": ctx.browser_bridge.status_summary().get("chrome_connected", False) if ctx.browser_bridge else False,
                "vscode_context_connected": collect_vscode_context_summary(ctx).get("connected", False),
            },
            "workspaces": ctx.workspaces.list_workspaces() if ctx.workspaces else [],
            "tools_by_category": by_cat,
            "tips": [
                "读多个文件优先用 file_batch_read；多处修改优先用 file_batch_edit。",
                "查看代码变更优先用只读 git_status / git_diff / git_log。",
                "PowerShell 双引号内反引号(`)是转义符，含反引号的文本请用单引号或 file_write 落盘。",
                "不确定目录路径时请先调用 workspace_list 或 file_list 查看已授权工作区，不要盲猜本机盘符路径。",
            ],
            "recent_events": _recent_audit_compact(ctx.audit.log_path, 8),
        }

    def notify_user(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        title = str(args.get("title") or "pc-remote-mcp")
        message = str(args.get("message") or "").strip()
        if not message:
            raise ToolError("E_INVALID_ARGUMENT", "message 不能为空")
        res = _send_windows_toast(title, message)
        ctx.audit.log("user_notified", title=title[:40])
        return res

    def system_stats(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        memory, uptime_hours = _collect_memory_and_uptime()
        return {
            "ok": True,
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "uptime_hours": uptime_hours,
            "memory": memory,
            "disks": _collect_disks(),
            "access_level": str(ctx.extra.get("effective_access") or ctx.config.access_level),
            "paused": bool(ctx.extra.get("paused", False)),
        }

    registry.register(
        ToolDef(
            name="session_bootstrap",
            description="新会话启动时优先调用一次：一次性获取本机运行环境、已注册工作区、可用工具分类、PowerShell 避坑提示与最近事件。",
            input_schema={"type": "object", "properties": {}},
            min_access="read",
            handler=session_bootstrap,
            category="system",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="pc_doctor",
            description="检查本机 pc-remote-mcp 的运行状态、工作区、权限等级、ripgrep、Chrome/Edge 桥接与 Windows UIA 可用性。",
            input_schema={"type": "object", "properties": {}},
            min_access="read",
            handler=pc_doctor,
            category="system",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="system_stats",
            description="查询本机 CPU 核数、内存占用、各盘符剩余空间与系统运行时长。",
            input_schema={"type": "object", "properties": {}},
            min_access="read",
            handler=system_stats,
            category="system",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="notify_user",
            description="向本机 Windows 右下角发送一条原生 Toast 通知（适合长任务完成或需要用户介入时提醒）。",
            input_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "通知标题，默认 pc-remote-mcp。"},
                    "message": {"type": "string", "description": "通知正文（最多 240 字符）。"},
                },
                "required": ["message"],
            },
            min_access="write",
            handler=notify_user,
            category="system",
            annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        )
    )
