"""Windows 后台桌面观察与无焦点 UIA 操控模块（预留 DesktopBackend 抽象以便扩展 Child Session）。"""

from __future__ import annotations

import base64
import ctypes
import io
import os
import secrets
import sys
import threading
import time
from abc import ABC, abstractmethod
from collections import deque
from typing import Any

from ..config import AppConfig
from ..security import AuditLogger
from . import AppContext, ToolDef, ToolError, ToolRegistry

CONTROL_REF_TTL_SEC = 60.0
INTERACTIVE_CONTROL_TYPES = {
    "ButtonControl",
    "EditControl",
    "DocumentControl",
    "ComboBoxControl",
    "CheckBoxControl",
    "RadioButtonControl",
    "HyperlinkControl",
    "MenuItemControl",
    "TabItemControl",
}


class DesktopBackend(ABC):
    """桌面操控后端抽象：当前实现 MainDesktopBackend，后续可扩展 ChildSessionBackend。"""

    name: str = "abstract"

    @abstractmethod
    def list_windows(self, title_filter: str = "", limit: int = 50) -> list[dict[str, Any]]: ...

    @abstractmethod
    def observe_window(
        self,
        *,
        hwnd: int | None,
        window_title: str,
        include_controls: bool,
        include_image_base64: bool,
        include_image_content: bool,
        fmt: str,
        max_width: int,
        quality: int,
        max_controls: int,
    ) -> dict[str, Any]: ...

    @abstractmethod
    def act_on_window(
        self,
        *,
        action: str,
        hwnd: int | None,
        window_title: str,
        control_ref: str,
        text: str,
        allow_foreground: bool,
    ) -> dict[str, Any]: ...


def _is_windows() -> bool:
    return sys.platform == "win32"


if _is_windows():
    from ctypes import wintypes

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.GetWindowDC.argtypes = [wintypes.HWND]
    _user32.GetWindowDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
    _user32.PrintWindow.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    _user32.SetForegroundWindow.restype = wintypes.BOOL
    _user32.GetParent.argtypes = [wintypes.HWND]
    _user32.GetParent.restype = wintypes.HWND
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = wintypes.LONG
    _user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.LONG]
    _user32.SetWindowLongW.restype = wintypes.LONG

    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    _gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.GetDIBits.argtypes = [
        wintypes.HDC,
        wintypes.HBITMAP,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.UINT,
    ]
    _gdi32.GetDIBits.restype = ctypes.c_int
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL


def _win32_list_windows(title_filter: str = "", limit: int = 50) -> list[dict[str, Any]]:
    if not _is_windows():
        return []
    fg = int(_user32.GetForegroundWindow() or 0)
    results: list[dict[str, Any]] = []
    flt = title_filter.lower().strip()

    def enum_cb(hwnd: int | None, _lparam: int) -> bool:
        if not hwnd:
            return True
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        _user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        if flt and flt not in title.lower():
            return True
        is_min = bool(_user32.IsIconic(hwnd))
        rect = wintypes.RECT()
        _user32.GetWindowRect(hwnd, ctypes.byref(rect))
        w, h = int(rect.right - rect.left), int(rect.bottom - rect.top)
        if (w <= 0 or h <= 0) and not is_min:
            return True
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        results.append(
            {
                "hwnd": int(hwnd),
                "title": title[:200],
                "pid": int(pid.value),
                "is_foreground": int(hwnd) == fg,
                "is_minimized": is_min,
                "rect": {"left": int(rect.left), "top": int(rect.top), "width": w, "height": h},
            }
        )
        return len(results) < limit

    _user32.EnumWindows(_WNDENUMPROC(enum_cb), 0)
    return results


def _win32_capture_window_image(hwnd: int, fmt: str = "jpeg", max_width: int = 1024, quality: int = 75) -> dict[str, Any]:
    """使用 PrintWindow(PW_RENDERFULLCONTENT) 截取后台/被遮挡窗口，不抢焦点、不偷拍整屏。"""
    if not _is_windows():
        raise ToolError("E_PLATFORM", "仅支持在 Windows 上抓取窗口画面")
    from PIL import Image

    if not _user32.IsWindow(hwnd):
        raise ToolError("E_NOT_FOUND", f"窗口句柄无效：{hwnd}")
    if _user32.IsIconic(hwnd):
        raise ToolError("E_WINDOW_MINIMIZED", "窗口已最小化，请先调用 desktop_act(action='restore')。")

    rect = wintypes.RECT()
    _user32.GetWindowRect(hwnd, ctypes.byref(rect))
    orig_w = int(rect.right - rect.left)
    orig_h = int(rect.bottom - rect.top)
    if orig_w <= 0 or orig_h <= 0:
        raise ToolError("E_WINDOW_MINIMIZED", "窗口尺寸为 0（可能已最小化），请先调用 desktop_act(action='restore')。")

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", ctypes.c_uint32),
            ("biWidth", ctypes.c_int32),
            ("biHeight", ctypes.c_int32),
            ("biPlanes", ctypes.c_uint16),
            ("biBitCount", ctypes.c_uint16),
            ("biCompression", ctypes.c_uint32),
            ("biSizeImage", ctypes.c_uint32),
            ("biXPelsPerMeter", ctypes.c_int32),
            ("biYPelsPerMeter", ctypes.c_int32),
            ("biClrUsed", ctypes.c_uint32),
            ("biClrImportant", ctypes.c_uint32),
        ]

    hdc_win = None
    hdc_mem = None
    hbmp = None
    old_obj = None
    try:
        hdc_win = _user32.GetWindowDC(hwnd)
        if not hdc_win:
            raise ToolError("E_CAPTURE_FAILED", "GetWindowDC 获取窗口设备上下文失败")
        hdc_mem = _gdi32.CreateCompatibleDC(hdc_win)
        if not hdc_mem:
            raise ToolError("E_CAPTURE_FAILED", "CreateCompatibleDC 创建内存上下文失败")
        hbmp = _gdi32.CreateCompatibleBitmap(hdc_win, orig_w, orig_h)
        if not hbmp:
            raise ToolError("E_CAPTURE_FAILED", "CreateCompatibleBitmap 创建位图失败")
        old_obj = _gdi32.SelectObject(hdc_mem, hbmp)
        if not old_obj:
            raise ToolError("E_CAPTURE_FAILED", "SelectObject 绑定绘图位图失败")

        PW_RENDERFULLCONTENT = 2
        ok = _user32.PrintWindow(hwnd, hdc_mem, PW_RENDERFULLCONTENT)
        if not ok:
            ok = _user32.PrintWindow(hwnd, hdc_mem, 0)
        if not ok:
            raise ToolError("E_CAPTURE_FAILED", "PrintWindow 无法抓取该窗口画面（可能受硬件渲染保护）")

        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = orig_w
        bmi.biHeight = -orig_h  # top-down DIB
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0  # BI_RGB

        buf_size = orig_w * orig_h * 4
        buf = ctypes.create_string_buffer(buf_size)
        lines = _gdi32.GetDIBits(hdc_mem, hbmp, 0, orig_h, buf, ctypes.byref(bmi), 0)
        if lines == 0:
            raise ToolError("E_CAPTURE_FAILED", "GetDIBits 读取窗口像素失败")
        img = Image.frombuffer("RGB", (orig_w, orig_h), buf, "raw", "BGRX", 0, 1).copy()
    finally:
        if hdc_mem and old_obj:
            _gdi32.SelectObject(hdc_mem, old_obj)
        if hbmp:
            _gdi32.DeleteObject(hbmp)
        if hdc_mem:
            _gdi32.DeleteDC(hdc_mem)
        if hdc_win:
            _user32.ReleaseDC(hwnd, hdc_win)

    target_w = max(256, min(int(max_width), 1920))
    if img.width > target_w:
        new_h = max(1, int(img.height * (target_w / img.width)))
        img = img.resize((target_w, new_h), Image.Resampling.LANCZOS)

    out_fmt = "PNG" if fmt.lower() == "png" else "JPEG"
    mime = "image/png" if out_fmt == "PNG" else "image/jpeg"
    bio = io.BytesIO()
    if out_fmt == "JPEG":
        img.save(bio, format="JPEG", quality=max(30, min(int(quality), 95)), optimize=True)
    else:
        img.save(bio, format="PNG", optimize=True)
    raw_bytes = bio.getvalue()
    return {
        "mime_type": mime,
        "format": out_fmt.lower(),
        "orig_width": orig_w,
        "orig_height": orig_h,
        "width": img.width,
        "height": img.height,
        "size_bytes": len(raw_bytes),
        "image_base64": base64.b64encode(raw_bytes).decode("ascii"),
    }


class NoticeOverlay:
    """不抢焦点的顶部迷你状态条（带一键「停止并接管」按钮），仅在 lease 激活期间显示。"""

    def __init__(self, on_takeover: Any) -> None:
        self._on_takeover = on_takeover
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._status_text = "AI 正在后台观察/操作桌面"

    def show(self, status_text: str = "AI 正在后台观察/操作桌面") -> None:
        with self._lock:
            self._status_text = status_text
            if not _is_windows():
                return
            if self._thread is not None and self._thread.is_alive() and not self._stop_evt.is_set():
                return
            old = self._thread
        # 若旧浮层线程正在退出，先短暂等待其销毁 Tk 窗口，避免新租约被旧线程误关
        if old is not None and old.is_alive() and old is not threading.current_thread():
            old.join(timeout=0.5)
        with self._lock:
            self._stop_evt.clear()
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run_tk, daemon=True)
            self._thread.start()

    def close(self) -> None:
        with self._lock:
            self._stop_evt.set()
            t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)

    def _run_tk(self) -> None:
        try:
            import tkinter as tk

            root = tk.Tk()
            root.overrideredirect(True)
            root.attributes("-topmost", True)
            root.configure(bg="#111827")
            sw = root.winfo_screenwidth()
            w, h = 380, 38
            root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+8")

            # 设置 WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW，防止弹窗或点击抢走打字焦点
            root.update_idletasks()
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x00000080
            hwnd = int(_user32.GetParent(root.winfo_id()) or root.winfo_id())
            style = _user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            _user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)

            with self._lock:
                initial_text = self._status_text
            lbl = tk.Label(root, text=initial_text, fg="#f8fafc", bg="#111827", font=("Microsoft YaHei UI", 9))
            lbl.pack(side="left", padx=12)

            def stop_click() -> None:
                self._on_takeover()
                self._stop_evt.set()

            btn = tk.Button(
                root,
                text="停止并接管",
                command=stop_click,
                fg="#ffffff",
                bg="#dc2626",
                activebackground="#b91c1c",
                relief="flat",
                font=("Microsoft YaHei UI", 9, "bold"),
                padx=10,
                pady=2,
            )
            btn.pack(side="right", padx=8, pady=5)

            def poll() -> None:
                with self._lock:
                    should_stop = self._stop_evt.is_set()
                    text = self._status_text
                if should_stop:
                    root.destroy()
                    return
                lbl.config(text=text)
                root.after(100, poll)

            root.after(100, poll)
            root.mainloop()
        except Exception:
            # 无图形界面环境或 Tk 不可用时静默降级
            pass
        finally:
            with self._lock:
                if self._thread is threading.current_thread():
                    self._thread = None


class MainDesktopBackend(DesktopBackend):
    """Windows 主桌面后台 UIA 后端：仅对非前台窗口执行 set_text / invoke，严禁随意抢焦点。"""

    name = "background"

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self._refs: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def _prune_refs(self) -> None:
        now = time.time()
        expired = [k for k, v in self._refs.items() if now - float(v["ts"]) > CONTROL_REF_TTL_SEC]
        for k in expired:
            self._refs.pop(k, None)

    def _find_window(self, hwnd: int | None, window_title: str) -> dict[str, Any]:
        wins = _win32_list_windows(title_filter="" if hwnd else window_title, limit=200)
        if hwnd:
            for w in wins:
                if w["hwnd"] == int(hwnd):
                    return w
            raise ToolError("E_NOT_FOUND", f"未找到可见窗口 hwnd={hwnd}")
        if not window_title.strip():
            raise ToolError("E_INVALID_ARGUMENT", "请提供 hwnd 或 window_title")
        if not wins:
            raise ToolError("E_NOT_FOUND", f"未找到标题包含 {window_title!r} 的窗口")
        return wins[0]

    def list_windows(self, title_filter: str = "", limit: int = 50) -> list[dict[str, Any]]:
        return _win32_list_windows(title_filter=title_filter, limit=limit)

    def _collect_uia_controls(self, hwnd: int, max_controls: int = 120) -> tuple[list[dict[str, Any]], bool]:
        import uiautomation as auto

        controls: list[dict[str, Any]] = []
        truncated = False
        with auto.UIAutomationInitializerInThread():
            win = auto.ControlFromHandle(hwnd)
            if not win:
                raise ToolError("E_NOT_FOUND", f"UIA 无法附加到窗口 hwnd={hwnd}")
            queue = deque([(win, 0)])
            visited = 0
            while queue and visited < 1500:
                node, depth = queue.popleft()
                visited += 1
                try:
                    ctype = node.ControlTypeName
                    if ctype in INTERACTIVE_CONTROL_TYPES and node.IsEnabled:
                        name = (node.Name or "").strip()[:120]
                        is_pwd = False
                        try:
                            is_pwd = bool(node.IsPassword)
                        except Exception:
                            pass
                        # 不对密码框或缺少 RuntimeId 的控件分配可编辑/读取 ref
                        runtime_id = tuple(node.GetRuntimeId() or ())
                        if not is_pwd and runtime_id:
                            rect = node.BoundingRectangle
                            ref = "ctl_" + secrets.token_hex(6)
                            entry = {
                                "hwnd": hwnd,
                                "runtime_id": runtime_id,
                                "control_type": ctype,
                                "name": name,
                                "automation_id": (node.AutomationId or "")[:80],
                                "ts": time.time(),
                            }
                            with self._lock:
                                self._prune_refs()
                                self._refs[ref] = entry
                            controls.append(
                                {
                                    "control_ref": ref,
                                    "type": ctype.replace("Control", ""),
                                    "name": name,
                                    "automation_id": entry["automation_id"],
                                    "rect": {
                                        "left": rect.left,
                                        "top": rect.top,
                                        "width": rect.width(),
                                        "height": rect.height(),
                                    },
                                }
                            )
                            if len(controls) >= max_controls:
                                truncated = True
                                break
                    if depth < 8:
                        for child in node.GetChildren():
                            queue.append((child, depth + 1))
                except Exception:
                    continue
        return controls, truncated

    def observe_window(
        self,
        *,
        hwnd: int | None,
        window_title: str,
        include_controls: bool,
        include_image_base64: bool,
        include_image_content: bool,
        fmt: str,
        max_width: int,
        quality: int,
        max_controls: int,
    ) -> dict[str, Any]:
        win = self._find_window(hwnd, window_title)
        payload: dict[str, Any] = {
            "ok": True,
            "desktop_mode": self.name,
            "window": win,
        }
        if include_controls:
            try:
                controls, truncated = self._collect_uia_controls(win["hwnd"], max_controls=max_controls)
                payload["controls"] = controls
                payload["controls_truncated"] = truncated
            except ImportError:
                payload["controls"] = []
                payload["controls_error"] = "uiautomation 未安装"
            except Exception as exc:
                payload["controls"] = []
                payload["controls_error"] = str(exc)[:300]

        if include_image_base64 or include_image_content:
            shot = _win32_capture_window_image(win["hwnd"], fmt=fmt, max_width=max_width, quality=quality)
            if include_image_base64:
                payload["image"] = shot
            if include_image_content:
                payload["_image_content"] = {"data": shot["image_base64"], "mimeType": shot["mime_type"]}
                if not include_image_base64:
                    meta = {k: v for k, v in shot.items() if k != "image_base64"}
                    payload["image_meta"] = meta
        return payload

    def _find_control_by_runtime_id(self, hwnd: int, runtime_id: tuple[Any, ...]) -> Any:
        if not runtime_id:
            return None
        import uiautomation as auto

        win = auto.ControlFromHandle(hwnd)
        if not win:
            return None
        queue = deque([(win, 0)])
        visited = 0
        while queue and visited < 2000:
            node, depth = queue.popleft()
            visited += 1
            try:
                if tuple(node.GetRuntimeId() or ()) == runtime_id:
                    return node
                if depth < 8:
                    for child in node.GetChildren():
                        queue.append((child, depth + 1))
            except Exception:
                continue
        return None

    def act_on_window(
        self,
        *,
        action: str,
        hwnd: int | None,
        window_title: str,
        control_ref: str,
        text: str,
        allow_foreground: bool,
    ) -> dict[str, Any]:
        if action in ("restore", "maximize", "minimize", "focus"):
            if not _is_windows():
                raise ToolError("E_PLATFORM", "仅支持在 Windows 上操作桌面窗口")
            if hwnd is not None and _user32.IsWindow(int(hwnd)):
                target_hwnd = int(hwnd)
            else:
                win = self._find_window(hwnd, window_title)
                target_hwnd = int(win["hwnd"])
            if action == "focus":
                if not allow_foreground:
                    raise ToolError("E_FOCUS_DENIED", "默认禁止抢焦点，如确需置前请显式传 allow_foreground=true")
                _user32.SetForegroundWindow(target_hwnd)
                return {"ok": True, "action": action, "hwnd": target_hwnd}
            if action == "maximize":
                if not allow_foreground:
                    raise ToolError("E_FOCUS_DENIED", "maximize 会激活窗口并抢占焦点，如确需最大化请显式传 allow_foreground=true")
                _user32.ShowWindow(target_hwnd, 3)  # SW_SHOWMAXIMIZED
                return {"ok": True, "action": action, "hwnd": target_hwnd}
            if action == "restore":
                # 默认用 SW_SHOWNOACTIVATE(4) 恢复窗口且不抢焦点；显式 allow_foreground 时才 SW_RESTORE(9)
                _user32.ShowWindow(target_hwnd, 9 if allow_foreground else 4)
                return {"ok": True, "action": action, "hwnd": target_hwnd}
            # minimize: SW_SHOWMINNOACTIVE(7) 不抢焦点
            _user32.ShowWindow(target_hwnd, 7)
            return {"ok": True, "action": action, "hwnd": target_hwnd}

        if action not in ("set_text", "invoke"):
            raise ToolError("E_INVALID_ARGUMENT", f"不支持的 desktop_act action: {action}")
        if not control_ref:
            raise ToolError("E_INVALID_ARGUMENT", "set_text / invoke 必须提供 control_ref")
        if not _is_windows():
            raise ToolError("E_PLATFORM", "仅支持在 Windows 上执行后台 UIA 操作")

        # 先只读取不弹出，确保命中 E_FOREGROUND_PROTECTED 后用户改传 allow_foreground=true 仍可复用该 ref
        with self._lock:
            self._prune_refs()
            entry = self._refs.get(control_ref)
        if entry is None:
            raise ToolError("E_STALE_GUI_REF", "control_ref 已失效或已使用，请重新调用 desktop_observe。")

        fg_hwnd = int(_user32.GetForegroundWindow() or 0)
        if entry["hwnd"] == fg_hwnd and not allow_foreground:
            raise ToolError(
                "E_FOREGROUND_PROTECTED",
                "目标窗口当前正处于你的前台焦点中，为防打断输入已拒绝后台操作。请先切开窗口或显式传 allow_foreground=true。",
                extra={"human_yielded": True},
            )

        with self._lock:
            entry = self._refs.pop(control_ref, None)
        if entry is None:
            raise ToolError("E_STALE_GUI_REF", "control_ref 已失效或已使用，请重新调用 desktop_observe。")

        import uiautomation as auto

        with auto.UIAutomationInitializerInThread():
            node = self._find_control_by_runtime_id(entry["hwnd"], entry["runtime_id"])
            if node is None:
                raise ToolError("E_STALE_GUI_REF", "目标控件已消失，请重新调用 desktop_observe。")
            if action == "set_text":
                vp = node.GetValuePattern()
                if vp is None:
                    raise ToolError("E_UNSUPPORTED_CONTROL", "该控件不支持后台 UIA ValuePattern 填值")
                vp.SetValue(text)
                readback = ""
                try:
                    readback = str(vp.Value or "")
                except Exception:
                    pass
                return {
                    "ok": True,
                    "action": "set_text",
                    "desktop_mode": self.name,
                    "hwnd": entry["hwnd"],
                    "control_name": entry["name"],
                    "text_verification": "matched" if readback == text else "pending",
                }
            # invoke
            ip = node.GetInvokePattern()
            if ip is not None:
                ip.Invoke()
                return {"ok": True, "action": "invoke", "desktop_mode": self.name, "hwnd": entry["hwnd"], "control_name": entry["name"]}
            tp = node.GetTogglePattern()
            if tp is not None:
                tp.Toggle()
                return {"ok": True, "action": "toggle", "desktop_mode": self.name, "hwnd": entry["hwnd"], "control_name": entry["name"]}
            raise ToolError("E_UNSUPPORTED_CONTROL", "该控件不支持后台 UIA InvokePattern / TogglePattern")


class WindowsDesktopManager:
    """管理桌面操控租约（Lease）、顶部状态浮层与多后端分发（预留 child 后端）。"""

    def __init__(self, config: AppConfig, audit: AuditLogger) -> None:
        self.config = config
        self.audit = audit
        self.backends: dict[str, DesktopBackend] = {
            "background": MainDesktopBackend(config),
        }
        self._lock = threading.Lock()
        self._usage_id: str | None = None
        self._human_yielded = False
        self._overlay = NoticeOverlay(on_takeover=self._handle_takeover)

    def _handle_takeover(self) -> None:
        with self._lock:
            self._human_yielded = True
            self._usage_id = None
        self.audit.log("desktop_human_takeover")

    def begin_use(self, reason: str = "AI 正在后台观察/操作桌面") -> dict[str, Any]:
        usage_id = "lease_" + secrets.token_hex(4)
        with self._lock:
            self._usage_id = usage_id
            self._human_yielded = False
            backends = list(self.backends.keys())
        if self.config.desktop_overlay_enabled:
            self._overlay.show(reason[:40])
        self.audit.log("desktop_lease_started", usage_id=usage_id)
        return {"ok": True, "usage_id": usage_id, "human_yielded": False, "backends": backends}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "active": self._usage_id is not None,
                "usage_id": self._usage_id,
                "human_yielded": self._human_yielded,
                "backends": list(self.backends.keys()),
            }

    def end_use(self, usage_id: str = "") -> dict[str, Any]:
        with self._lock:
            self._usage_id = None
        self._overlay.close()
        self.audit.log("desktop_lease_ended", usage_id=usage_id)
        return {"ok": True, "active": False}

    def get_backend(self, desktop: str = "background") -> DesktopBackend:
        if desktop == "child" and "child" not in self.backends:
            raise ToolError(
                "E_CHILD_SESSION_UNAVAILABLE",
                "Windows Child Session 独立子桌面后端尚未挂载（已预留 DesktopBackend 扩展接口，可在 plugins/ 中注册）。",
            )
        if desktop not in self.backends:
            raise ToolError("E_INVALID_ARGUMENT", f"未知桌面后端: {desktop}")
        with self._lock:
            yielded = self._human_yielded
        if yielded:
            raise ToolError(
                "E_HUMAN_YIELDED",
                "用户已点击「停止并接管」。如需继续，请先告知用户并重新调用 desktop_lease(action='begin_use')。",
                extra={"human_yielded": True},
            )
        return self.backends[desktop]


def check_uia_available() -> dict[str, Any]:
    if not _is_windows():
        return {"available": False, "reason": "non_windows"}
    try:
        import comtypes  # noqa: F401
        import uiautomation  # noqa: F401

        return {"available": True, "comtypes_version": getattr(comtypes, "__version__", "unknown")}
    except Exception as exc:
        return {"available": False, "reason": str(exc)[:200]}


def register_tools(registry: ToolRegistry) -> None:
    def desktop_lease(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        action = str(args.get("action") or "status")
        if action == "begin_use":
            return ctx.desktop.begin_use(str(args.get("reason") or "AI 正在后台观察/操作桌面"))
        if action == "end_use":
            return ctx.desktop.end_use(str(args.get("usage_id") or ""))
        return ctx.desktop.status()

    def desktop_observe(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        desktop_mode = str(args.get("desktop") or "background")
        backend = ctx.desktop.get_backend(desktop_mode)
        action = str(args.get("action") or ("window" if (args.get("hwnd") or args.get("window_title")) else "windows"))
        if action == "windows":
            wins = backend.list_windows(title_filter=str(args.get("window_title") or ""), limit=int(args.get("limit") or 50))
            return {"ok": True, "desktop_mode": backend.name, "windows": wins}
        hwnd = int(args["hwnd"]) if args.get("hwnd") is not None else None
        return backend.observe_window(
            hwnd=hwnd,
            window_title=str(args.get("window_title") or ""),
            include_controls=bool(args.get("include_controls", True)),
            include_image_base64=bool(args.get("include_image_base64", False)),
            include_image_content=bool(args.get("include_image_content", False)),
            fmt=str(args.get("format") or "jpeg"),
            max_width=int(args.get("max_width") or 1024),
            quality=int(args.get("quality") or 75),
            max_controls=min(int(args.get("max_controls") or 120), 250),
        )

    def desktop_act(args: dict[str, Any], ctx: AppContext) -> dict[str, Any]:
        desktop_mode = str(args.get("desktop") or "background")
        backend = ctx.desktop.get_backend(desktop_mode)
        hwnd = int(args["hwnd"]) if args.get("hwnd") is not None else None
        res = backend.act_on_window(
            action=str(args.get("action") or ""),
            hwnd=hwnd,
            window_title=str(args.get("window_title") or ""),
            control_ref=str(args.get("control_ref") or ""),
            text=str(args.get("text") or ""),
            allow_foreground=bool(args.get("allow_foreground", False)),
        )
        ctx.audit.log("desktop_act", action=res.get("action"), hwnd=res.get("hwnd"))
        return res

    registry.register(
        ToolDef(
            name="desktop_lease",
            description="管理桌面操控状态条租约：begin_use 显示不抢焦点的顶部「停止并接管」提示条，end_use 关闭，status 查询是否被人工接管。",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["begin_use", "status", "end_use"]},
                    "usage_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["action"],
            },
            min_access="full",
            handler=desktop_lease,
            category="desktop",
            annotations={"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="desktop_observe",
            description=(
                "列出可见桌面窗口，或观察指定窗口的后台 UIA 控件树（返回 60 秒有效的 control_ref）与后台截图。"
                "Gemini 网页端若不透传标准图片块，请传 include_image_base64=true、format='jpeg'、max_width=1024。"
            ),
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["windows", "window"]},
                    "desktop": {"type": "string", "enum": ["background", "child"]},
                    "hwnd": {"type": "integer"},
                    "window_title": {"type": "string"},
                    "include_controls": {"type": "boolean"},
                    "include_image_base64": {"type": "boolean"},
                    "include_image_content": {"type": "boolean"},
                    "format": {"type": "string", "enum": ["jpeg", "png"]},
                    "max_width": {"type": "integer"},
                    "quality": {"type": "integer"},
                    "max_controls": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
            },
            min_access="full",
            handler=desktop_observe,
            category="desktop",
            annotations={"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False},
        )
    )
    registry.register(
        ToolDef(
            name="desktop_act",
            description="对非前台窗口执行无焦点 UIA 操作（set_text / invoke），或 restore/maximize/minimize 窗口；默认禁止抢焦点。",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["set_text", "invoke", "restore", "maximize", "minimize", "focus"]},
                    "desktop": {"type": "string", "enum": ["background", "child"]},
                    "hwnd": {"type": "integer"},
                    "window_title": {"type": "string"},
                    "control_ref": {"type": "string"},
                    "text": {"type": "string"},
                    "allow_foreground": {"type": "boolean"},
                },
                "required": ["action"],
            },
            min_access="full",
            handler=desktop_act,
            category="desktop",
            annotations={"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": False},
        )
    )
