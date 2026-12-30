"""Windows 桌面一键并排工作台：自动拉起并像素级贴边排列 VS Code、浏览器与 Gemini 独立侧窗。

设计要点：
- 纯 Python + ctypes 调用 Win32/DWM API（零 Add-Type / 零 csc.exe 编译，不触发安全软件拦截）；
- 启用 Per-Monitor DPI Awareness v2 并通过 DWMWA_EXTENDED_FRAME_BOUNDS 补偿 Win11 隐形阴影边框，
  实现真正零缝隙贴边排版，同时保持所有窗口均为原生独立窗口，可随时自由拖动和调整大小；
- 仅用于本机桌面排版，不修改任何注册表或进程状态。
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 支持的预设布局与默认分屏比例
LAYOUT_PRESETS: dict[str, dict[str, Any]] = {
    "vscode_gemini": {
        "label": "双屏开发：左 VS Code + 右 Gemini 侧窗",
        "slots": ("vscode", "gemini"),
        "default_ratio": "65:35",
        "ratios": ("65:35", "60:40", "50:50", "40:60"),
    },
    "browser_vscode": {
        "label": "双屏刷题：左浏览器 + 右 VS Code",
        "slots": ("browser", "vscode"),
        "default_ratio": "50:50",
        "ratios": ("50:50", "45:55", "40:60", "60:40"),
    },
    "triple": {
        "label": "三列工作台：左浏览器 + 中 VS Code + 右 Gemini 侧窗",
        "slots": ("browser", "vscode", "gemini"),
        "default_ratio": "30:40:30",
        "ratios": ("30:40:30", "25:50:25", "33:34:33"),
    },
}

_SLOT_LABELS = {
    "vscode": "VS Code",
    "gemini": "Gemini 侧窗",
    "browser": "浏览器",
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_BROWSER_EXES = {"chrome.exe", "msedge.exe"}
_VSCODE_EXES = {"code.exe", "code - insiders.exe"}


@dataclass(frozen=True)
class Rect:
    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top


@dataclass(frozen=True)
class WindowEntry:
    hwnd: int
    pid: int
    exe_name: str
    class_name: str
    title: str
    is_minimized: bool = False
    is_maximized: bool = False


def parse_ratio_weights(ratio_str: str, expected_count: int) -> list[float]:
    """将形如 '65:35' 或 '30:40:30' 的比例字符串解析为归一化权重列表。"""
    raw = (ratio_str or "").strip()
    parts = [p.strip() for p in raw.replace("/", ":").split(":") if p.strip()]
    if len(parts) != expected_count:
        raise ValueError(f"比例 {ratio_str!r} 与槽位数 {expected_count} 不匹配")
    nums: list[float] = []
    for p in parts:
        val = float(p)
        if val <= 0:
            raise ValueError(f"比例值必须大于 0: {ratio_str!r}")
        nums.append(val)
    total = sum(nums)
    return [v / total for v in nums]


def compute_slot_rects(work_area: Rect, weights: list[float]) -> list[Rect]:
    """根据工作区矩形与权重列表切分精确无缝的水平槽位（最后一列严丝合缝贴齐右边缘）。"""
    if not weights:
        return []
    total_w = work_area.width
    if total_w <= 0 or work_area.height <= 0:
        raise ValueError(f"无效的工作区尺寸: {work_area}")
    norm_sum = sum(weights)
    norm = [w / norm_sum for w in weights]

    rects: list[Rect] = []
    cur_x = work_area.left
    for idx, w in enumerate(norm):
        if idx == len(norm) - 1:
            next_x = work_area.right
        else:
            slot_w = max(1, int(round(total_w * w)))
            next_x = min(work_area.right - (len(norm) - 1 - idx), cur_x + slot_w)
        rects.append(Rect(cur_x, work_area.top, next_x, work_area.bottom))
        cur_x = next_x
    return rects


def compensate_frame_rect(slot: Rect, outer: Rect, extended_frame: Rect, *, max_pad: int = 20) -> Rect:
    """补偿 Windows 10/11 不可见阴影边框，使可见窗体边缘与目标槽位完全齐平。"""
    pad_l = max(0, min(max_pad, extended_frame.left - outer.left))
    pad_t = max(0, min(max_pad, extended_frame.top - outer.top))
    pad_r = max(0, min(max_pad, outer.right - extended_frame.right))
    pad_b = max(0, min(max_pad, outer.bottom - extended_frame.bottom))
    return Rect(
        left=slot.left - pad_l,
        top=slot.top - pad_t,
        right=slot.right + pad_r,
        bottom=slot.bottom + pad_b,
    )


def resolve_gemini_url(account: str | int | None) -> str:
    val = "" if account is None else str(account).strip()
    if val.isdigit():
        return f"https://gemini.google.com/u/{val}/app"
    return "https://gemini.google.com/app"


def load_switch_prefs(prefs_path: Path) -> dict[str, Any]:
    defaults: dict[str, Any] = {
        "gemini_browser": "ask",
        "gemini_account": "default",
        "browser_profile": "",
        "tile_layout": "vscode_gemini",
        "tile_ratio": "",
    }
    try:
        if prefs_path.is_file():
            raw = json.loads(prefs_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                defaults.update(raw)
    except Exception:
        pass
    return defaults


def classify_window(win: WindowEntry) -> tuple[str, int] | None:
    """将顶层窗口分类为 (role, priority)，priority 越高越优先选中。

    - vscode: Visual Studio Code 主窗口
    - gemini: Gemini 独立应用窗口（--app= 模式优先，普通浏览器里的 Gemini 标签页次之）
    - browser: 普通 Chrome / Edge 浏览器窗口
    """
    exe = (win.exe_name or "").lower()
    title = (win.title or "").strip()
    cls = win.class_name or ""
    if not title:
        return None

    if exe in _VSCODE_EXES and cls.startswith("Chrome_WidgetWin"):
        # 优先选择未最小化的主窗口
        return ("vscode", 20 if not win.is_minimized else 10)

    if exe in _BROWSER_EXES and cls.startswith("Chrome_WidgetWin"):
        tl = title.lower()
        is_normal_chrome_title = (
            tl.endswith(" - google chrome")
            or tl.endswith(" - microsoft\u200b edge")
            or tl.endswith(" - microsoft edge")
            or " - personal - microsoft" in tl
            or " - 个人 - microsoft" in tl
        )
        if "gemini" in tl:
            # --app= 独立应用窗通常标题直接为 "Google Gemini" / "Gemini"，不带浏览器后缀
            prio = 30 if not is_normal_chrome_title else 15
            if win.is_minimized:
                prio -= 5
            return ("gemini", prio)
        prio = 20 if not win.is_minimized else 10
        return ("browser", prio)

    return None


def pick_windows_for_slots(
    windows: list[WindowEntry],
    slots: tuple[str, ...],
    *,
    preferred_browser_exe: str = "",
) -> dict[str, WindowEntry | None]:
    """按槽位需求挑选不重复的最佳现有窗口（保留 Z-order 先后顺序与优先级）。"""
    assigned: dict[str, WindowEntry | None] = {role: None for role in slots}
    used_hwnds: set[int] = set()
    pref_exe = preferred_browser_exe.lower().strip()

    # 先挑特征最明确的 gemini 与 vscode，再挑通用 browser，避免普通浏览器槽位误抢 Gemini 独立窗
    order = [r for r in ("gemini", "vscode", "browser") if r in slots]
    for role in order:
        best: tuple[int, int, WindowEntry] | None = None
        for z_idx, win in enumerate(windows):
            if win.hwnd in used_hwnds:
                continue
            cls = classify_window(win)
            if cls is None:
                continue
            w_role, prio = cls
            if w_role != role:
                continue
            if role in ("gemini", "browser") and pref_exe and win.exe_name.lower() == pref_exe:
                prio += 4
            # 优先级高者胜出；同优先级时 Z-order 靠前（z_idx 更小）者胜出
            score = (prio, -z_idx)
            if best is None or score > (best[0], best[1]):
                best = (prio, -z_idx, win)
        if best is not None:
            assigned[role] = best[2]
            used_hwnds.add(best[2].hwnd)

    # 兜底：若需要 browser 且未找到非 Gemini 浏览器窗，允许复用“普通带边框浏览器窗（非 --app 独立窗）”，绝不抢已分配的 HWND
    if "browser" in slots and assigned["browser"] is None:
        best_fb: tuple[int, int, WindowEntry] | None = None
        for z_idx, win in enumerate(windows):
            if win.hwnd in used_hwnds:
                continue
            cls = classify_window(win)
            if cls is None:
                continue
            w_role, prio = cls
            # prio <= 15 的 gemini 窗属于普通浏览器标签页（带 " - Google Chrome" / " - Microsoft Edge" 后缀）
            if w_role == "gemini" and prio <= 15:
                if pref_exe and win.exe_name.lower() == pref_exe:
                    prio += 4
                score = (prio, -z_idx)
                if best_fb is None or score > (best_fb[0], best_fb[1]):
                    best_fb = (prio, -z_idx, win)
        if best_fb is not None:
            assigned["browser"] = best_fb[2]
            used_hwnds.add(best_fb[2].hwnd)

    return assigned


# ---------------------------------------------------------------------------
# Windows Win32 / DWM 交互层
# ---------------------------------------------------------------------------

def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        user32 = ctypes.windll.user32
        user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        user32.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            user32.SetProcessDPIAware()
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def get_work_area(anchor_hwnd: int | None = None) -> Rect:
    """获取目标窗口所在显示器（或主显示器）的精确工作区（已自动扣除任务栏）。"""
    if os.name != "nt":
        return Rect(0, 0, 1920, 1040)
    _enable_dpi_awareness()
    user32 = ctypes.windll.user32

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    if anchor_hwnd:
        try:
            user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
            user32.MonitorFromWindow.restype = ctypes.c_void_p
            user32.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
            user32.GetMonitorInfoW.restype = wintypes.BOOL
            hmon = user32.MonitorFromWindow(wintypes.HWND(anchor_hwnd), 2)  # MONITOR_DEFAULTTONEAREST
            if hmon:
                mi = _MONITORINFO()
                mi.cbSize = ctypes.sizeof(_MONITORINFO)
                if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    r = mi.rcWork
                    if r.right > r.left and r.bottom > r.top:
                        return Rect(r.left, r.top, r.right, r.bottom)
        except Exception:
            pass

    rect = wintypes.RECT()
    user32.SystemParametersInfoW(48, 0, ctypes.byref(rect), 0)  # SPI_GETWORKAREA
    return Rect(rect.left, rect.top, rect.right, rect.bottom)


def _query_process_exe_name(pid: int) -> str:
    if os.name != "nt" or pid <= 0:
        return ""
    kernel32 = ctypes.windll.kernel32
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.QueryFullProcessImageNameW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        buf_len = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_len)):
            return Path(buf.value).name
        return ""
    finally:
        kernel32.CloseHandle(handle)


def _is_window_cloaked(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    try:
        dwmapi = ctypes.windll.dwmapi
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            14,  # DWMWA_CLOAKED
            ctypes.byref(cloaked),
            ctypes.sizeof(cloaked),
        )
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def enumerate_top_windows() -> list[WindowEntry]:
    """按 Z-order（前景到背景）枚举本机所有可见、未隐藏的顶层应用窗口。"""
    if os.name != "nt":
        return []
    _enable_dpi_awareness()
    user32 = ctypes.windll.user32
    GW_OWNER = 4
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080

    results: list[WindowEntry] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        if user32.GetWindow(hwnd, GW_OWNER):
            return True
        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True
        if _is_window_cloaked(hwnd):
            return True

        title_len = user32.GetWindowTextLengthW(hwnd)
        if title_len <= 0:
            return True
        title_buf = ctypes.create_unicode_buffer(title_len + 2)
        user32.GetWindowTextW(hwnd, title_buf, title_len + 2)
        title = title_buf.value.strip()
        if not title:
            return True

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(hwnd, cls_buf, 256)
        cls_name = cls_buf.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        exe_name = _query_process_exe_name(int(pid.value))
        results.append(
            WindowEntry(
                hwnd=int(hwnd),
                pid=int(pid.value),
                exe_name=exe_name,
                class_name=cls_name,
                title=title,
                is_minimized=bool(user32.IsIconic(hwnd)),
                is_maximized=bool(user32.IsZoomed(hwnd)),
            )
        )
        return True

    cb = EnumWindowsProc(_callback)
    user32.EnumWindows(cb, 0)
    return results


def _get_outer_and_extended_rect(hwnd: int) -> tuple[Rect, Rect]:
    user32 = ctypes.windll.user32
    outer = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(outer))
    outer_r = Rect(outer.left, outer.top, outer.right, outer.bottom)
    try:
        dwmapi = ctypes.windll.dwmapi
        ext = wintypes.RECT()
        hr = dwmapi.DwmGetWindowAttribute(
            wintypes.HWND(hwnd),
            9,  # DWMWA_EXTENDED_FRAME_BOUNDS
            ctypes.byref(ext),
            ctypes.sizeof(ext),
        )
        if hr == 0 and ext.right > ext.left and ext.bottom > ext.top:
            return outer_r, Rect(ext.left, ext.top, ext.right, ext.bottom)
    except Exception:
        pass
    return outer_r, outer_r


def move_window_to_slot(hwnd: int, slot: Rect) -> Rect:
    """将指定窗口恢复为普通态并像素级对齐到目标槽位（补偿 Win11 阴影边距）。"""
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    SWP_NOOWNERZORDER = 0x0200
    SWP_SHOWWINDOW = 0x0040

    was_special = bool(user32.IsIconic(hwnd) or user32.IsZoomed(hwnd))
    if was_special:
        user32.ShowWindow(wintypes.HWND(hwnd), SW_RESTORE)
        time.sleep(0.08)

    outer, ext = _get_outer_and_extended_rect(hwnd)
    target = compensate_frame_rect(slot, outer, ext)
    user32.SetWindowPos(
        wintypes.HWND(hwnd),
        wintypes.HWND(0),  # HWND_TOP
        target.left,
        target.top,
        target.width,
        target.height,
        SWP_NOOWNERZORDER | SWP_SHOWWINDOW,
    )

    # 若刚从最大化/最小化恢复，二次校对 DWM 边框，消除首帧延迟误差
    if was_special:
        time.sleep(0.08)
        outer2, ext2 = _get_outer_and_extended_rect(hwnd)
        target2 = compensate_frame_rect(slot, outer2, ext2)
        if target2 != target:
            user32.SetWindowPos(
                wintypes.HWND(hwnd),
                wintypes.HWND(0),
                target2.left,
                target2.top,
                target2.width,
                target2.height,
                SWP_NOOWNERZORDER | SWP_SHOWWINDOW,
            )
            return target2
    return target


# ---------------------------------------------------------------------------
# 本机程序定位与缺失窗口拉起
# ---------------------------------------------------------------------------

def _read_reg_default(hkey_name: str, subkey: str) -> str | None:
    if os.name != "nt":
        return None
    import winreg

    root_map = {
        "HKCU": winreg.HKEY_CURRENT_USER,
        "HKLM": winreg.HKEY_LOCAL_MACHINE,
    }
    try:
        with winreg.OpenKey(root_map[hkey_name], subkey) as key:
            val, _ = winreg.QueryValueEx(key, "")
            return str(val).strip() if val else None
    except OSError:
        return None


def _extract_exe_from_cmd(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip()
    if s.startswith('"'):
        end = s.find('"', 1)
        if end > 1:
            return s[1:end]
    for token in s.split():
        if token.lower().endswith(".exe"):
            return token.strip('"')
    return s.strip('"')


def find_browser_exe(browser_name: str) -> Path | None:
    """定位官方 Chrome 或 Edge 可执行文件。"""
    key = browser_name.lower().strip()
    candidates: list[str] = []
    if key == "chrome":
        for hk, sk in (
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
            ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
            ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe"),
        ):
            v = _read_reg_default(hk, sk)
            if v:
                candidates.append(v.strip('"'))
        for hk, sk in (
            ("HKCU", r"Software\Clients\StartMenuInternet\Google Chrome\shell\open\command"),
            ("HKLM", r"Software\Clients\StartMenuInternet\Google Chrome\shell\open\command"),
            ("HKLM", r"Software\WOW6432Node\Clients\StartMenuInternet\Google Chrome\shell\open\command"),
        ):
            v = _extract_exe_from_cmd(_read_reg_default(hk, sk))
            if v:
                candidates.append(v)
        for env_k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_k)
            if base:
                candidates.append(str(Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"))
    elif key == "edge":
        for hk, sk in (
            ("HKCU", r"Software\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"),
            ("HKLM", r"Software\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"),
            ("HKLM", r"Software\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe"),
        ):
            v = _read_reg_default(hk, sk)
            if v:
                candidates.append(v.strip('"'))
        for hk, sk in (
            ("HKCU", r"Software\Clients\StartMenuInternet\Microsoft Edge\shell\open\command"),
            ("HKLM", r"Software\Clients\StartMenuInternet\Microsoft Edge\shell\open\command"),
            ("HKLM", r"Software\WOW6432Node\Clients\StartMenuInternet\Microsoft Edge\shell\open\command"),
        ):
            v = _extract_exe_from_cmd(_read_reg_default(hk, sk))
            if v:
                candidates.append(v)
        for env_k in ("ProgramFiles(x86)", "ProgramFiles"):
            base = os.environ.get(env_k)
            if base:
                candidates.append(str(Path(base) / "Microsoft" / "Edge" / "Application" / "msedge.exe"))

    for c in candidates:
        p = Path(c)
        if p.is_file():
            return p
    return None


def find_vscode_exe() -> Path | None:
    """定位本机 VS Code 可执行文件（Code.exe）。"""
    candidates: list[Path] = []
    for env_k, rel in (
        ("LOCALAPPDATA", Path("Programs") / "Microsoft VS Code" / "Code.exe"),
        ("ProgramFiles", Path("Microsoft VS Code") / "Code.exe"),
        ("ProgramFiles(x86)", Path("Microsoft VS Code") / "Code.exe"),
    ):
        base = os.environ.get(env_k)
        if base:
            candidates.append(Path(base) / rel)

    which_code = shutil.which("code.cmd") or shutil.which("code")
    if which_code:
        p = Path(which_code).resolve()
        # ...\Microsoft VS Code\bin\code.cmd -> ...\Microsoft VS Code\Code.exe
        candidates.append(p.parent.parent / "Code.exe")

    for c in candidates:
        if c.is_file():
            return c
    return None


def _spawn_detached(cmd: list[str]) -> None:
    creationflags = (0x00000200 | 0x08000000) if os.name == "nt" else 0  # CREATE_NEW_PROCESS_GROUP | CREATE_NO_WINDOW
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )


def _resolve_browser_choice(preferred: str) -> tuple[str, Path | None]:
    p = (preferred or "").lower().strip()
    if p in ("chrome", "edge"):
        exe = find_browser_exe(p)
        if exe:
            return p, exe
    # 若偏好为 ask / default / 未找到，优先选官方 Chrome，否则 Edge
    for cand in ("chrome", "edge"):
        exe = find_browser_exe(cand)
        if exe:
            return cand, exe
    return "", None


def arrange_workspace(
    *,
    layout: str,
    ratio: str = "",
    browser: str = "",
    account: str = "",
    browser_profile: str = "",
    launch_missing: bool = True,
    wait_timeout_sec: float = 10.0,
) -> dict[str, Any]:
    """执行一次完整的桌面并排工作台排版（必要时自动拉起缺失窗口）。"""
    if layout not in LAYOUT_PRESETS:
        return {"ok": False, "error": f"未知布局预设: {layout}"}

    spec = LAYOUT_PRESETS[layout]
    slots: tuple[str, ...] = spec["slots"]
    chosen_ratio = ratio.strip() or str(spec["default_ratio"])
    try:
        weights = parse_ratio_weights(chosen_ratio, len(slots))
    except ValueError:
        chosen_ratio = str(spec["default_ratio"])
        weights = parse_ratio_weights(chosen_ratio, len(slots))

    browser_name, browser_exe = _resolve_browser_choice(browser)
    pref_browser_exe_name = browser_exe.name if browser_exe else ""

    windows = enumerate_top_windows()
    picked = pick_windows_for_slots(windows, slots, preferred_browser_exe=pref_browser_exe_name)

    launched_roles: list[str] = []
    warnings: list[str] = []
    gemini_url = resolve_gemini_url(account)

    if launch_missing:
        for role in slots:
            if picked.get(role) is not None:
                continue
            if role == "vscode":
                vs_exe = find_vscode_exe()
                if vs_exe:
                    _spawn_detached([str(vs_exe)])
                    launched_roles.append(role)
                else:
                    warnings.append("未找到本机 VS Code（Code.exe）")
            elif role == "gemini":
                if browser_exe:
                    args = [str(browser_exe)]
                    if browser_profile:
                        args.append(f"--profile-directory={browser_profile}")
                    args.extend(["--new-window", f"--app={gemini_url}"])
                    _spawn_detached(args)
                    launched_roles.append(role)
                else:
                    warnings.append("未找到官方 Chrome 或 Edge，无法拉起 Gemini 侧窗")
            elif role == "browser":
                if browser_exe:
                    args = [str(browser_exe)]
                    if browser_profile:
                        args.append(f"--profile-directory={browser_profile}")
                    args.append("--new-window")
                    _spawn_detached(args)
                    launched_roles.append(role)
                else:
                    warnings.append("未找到官方 Chrome 或 Edge，无法拉起浏览器窗口")

        if launched_roles:
            deadline = time.monotonic() + max(1.0, float(wait_timeout_sec))
            while time.monotonic() < deadline:
                time.sleep(0.35)
                windows = enumerate_top_windows()
                picked = pick_windows_for_slots(windows, slots, preferred_browser_exe=pref_browser_exe_name)
                if all(picked.get(r) is not None for r in slots):
                    # 给新拉起的 Electron/Chromium 窗体一点初始化布局时间
                    time.sleep(0.35)
                    break

    # 选定目标显示器：优先使用已有 VS Code 所在的显示器，其次任意已找到窗口，最后主显示器
    anchor_hwnd = None
    for anchor_role in ("vscode", "browser", "gemini"):
        w = picked.get(anchor_role)
        if w is not None:
            anchor_hwnd = w.hwnd
            break

    work_area = get_work_area(anchor_hwnd)
    slot_rects = compute_slot_rects(work_area, weights)

    placed: list[dict[str, Any]] = []
    missing: list[str] = []
    for role, slot_rect in zip(slots, slot_rects):
        win = picked.get(role)
        if win is None:
            missing.append(_SLOT_LABELS.get(role, role))
            continue
        applied = move_window_to_slot(win.hwnd, slot_rect)
        placed.append(
            {
                "role": role,
                "label": _SLOT_LABELS.get(role, role),
                "title": win.title,
                "exe": win.exe_name,
                "pid": win.pid,
                "slot": [slot_rect.left, slot_rect.top, slot_rect.width, slot_rect.height],
                "applied": [applied.left, applied.top, applied.width, applied.height],
            }
        )

    ok = len(placed) > 0
    return {
        "ok": ok,
        "layout": layout,
        "layout_label": spec["label"],
        "ratio": chosen_ratio,
        "browser": browser_name,
        "gemini_url": gemini_url,
        "work_area": [work_area.left, work_area.top, work_area.width, work_area.height],
        "launched": [_SLOT_LABELS.get(r, r) for r in launched_roles],
        "placed": placed,
        "missing": missing,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows 桌面一键并排工作台（VS Code + 浏览器 + Gemini 侧窗）")
    parser.add_argument("--prefs", help="mcp-switch-prefs.json 路径")
    parser.add_argument("--layout", choices=list(LAYOUT_PRESETS.keys()), help="覆盖布局预设")
    parser.add_argument("--ratio", help="覆盖分屏比例，例如 65:35 或 30:40:30")
    parser.add_argument("--browser", help="偏好浏览器：chrome / edge / auto")
    parser.add_argument("--account", help="Google 账号槽位：default 或 0-9")
    parser.add_argument("--profile", help="可选浏览器 --profile-directory 名称")
    parser.add_argument("--no-launch", action="store_true", help="仅重排已打开的窗口，不自动拉起缺失程序")
    parser.add_argument("--timeout", type=float, default=10.0, help="等待新拉起窗口出现的秒数（默认 10s）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args(argv)

    prefs_path = Path(args.prefs) if args.prefs else (_REPO_ROOT / "state" / "mcp-switch-prefs.json")
    prefs = load_switch_prefs(prefs_path)

    layout = args.layout or str(prefs.get("tile_layout") or "vscode_gemini")
    if layout not in LAYOUT_PRESETS:
        layout = "vscode_gemini"
    ratio = args.ratio if args.ratio is not None else str(prefs.get("tile_ratio") or "")
    browser = args.browser if args.browser is not None else str(prefs.get("gemini_browser") or "")
    account = args.account if args.account is not None else str(prefs.get("gemini_account") or "default")
    profile = args.profile if args.profile is not None else str(prefs.get("browser_profile") or "")

    res = arrange_workspace(
        layout=layout,
        ratio=ratio,
        browser=browser,
        account=account,
        browser_profile=profile,
        launch_missing=not args.no_launch,
        wait_timeout_sec=args.timeout,
    )

    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        placed_desc = " / ".join(f"{p['label']}({p['slot'][2]}x{p['slot'][3]})" for p in res.get("placed", []))
        print(f"[{res.get('layout_label')}] 比例={res.get('ratio')} -> {placed_desc}")
        if res.get("missing"):
            print(f"未就绪窗口: {', '.join(res['missing'])}")
        for w in res.get("warnings", []):
            print(f"提示: {w}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
