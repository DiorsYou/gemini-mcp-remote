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
import secrets
import shutil
import subprocess
import sys
import time
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# 支持的预设布局与默认分屏比例
VALID_SLOTS: tuple[str, ...] = ("vscode", "browser", "gemini")

LAYOUT_PRESETS: dict[str, dict[str, Any]] = {
    "vscode_gemini": {
        "label": "双屏开发：VS Code + Gemini 侧窗",
        "label_en": "Dual Dev: VS Code + Gemini Side Window",
        "slots": ("vscode", "gemini"),
        "default_ratio": "65:35",
        "ratios": ("65:35", "60:40", "50:50", "40:60", "35:65"),
    },
    "browser_gemini": {
        "label": "双屏刷题：浏览器 + Gemini 侧窗",
        "label_en": "Dual Practice: Browser + Gemini Side Window",
        "slots": ("browser", "gemini"),
        "default_ratio": "65:35",
        "ratios": ("65:35", "60:40", "50:50", "40:60", "35:65"),
    },
    "browser_vscode": {
        "label": "双屏对照：浏览器 + VS Code",
        "label_en": "Dual Side-by-Side: Browser + VS Code",
        "slots": ("browser", "vscode"),
        "default_ratio": "50:50",
        "ratios": ("50:50", "60:40", "45:55", "40:60", "55:45"),
    },
    "triple": {
        "label": "三列工作台：浏览器 + VS Code + Gemini 侧窗",
        "label_en": "Triple Workspace: Browser + VS Code + Gemini",
        "slots": ("browser", "vscode", "gemini"),
        "default_ratio": "30:40:30",
        "ratios": ("30:40:30", "25:50:25", "33:34:33", "35:35:30", "30:35:35"),
    },
}

_SLOT_LABELS_ZH = {
    "vscode": "VS Code",
    "gemini": "Gemini 侧窗",
    "browser": "浏览器",
}

_SLOT_LABELS_EN = {
    "vscode": "VS Code",
    "gemini": "Gemini Side Window",
    "browser": "Browser",
}

# 保持向后兼容的别名
_SLOT_LABELS = _SLOT_LABELS_ZH


def _normalize_lang(lang: str | None) -> str:
    val = (lang or "").strip().lower()
    if val.startswith("en"):
        return "en"
    return "zh"


def _slot_label(role: str, lang: str = "zh") -> str:
    table = _SLOT_LABELS_EN if _normalize_lang(lang) == "en" else _SLOT_LABELS_ZH
    return table.get(role, role)


def parse_slots(raw: str | list[str] | tuple[str, ...] | None) -> tuple[str, ...]:
    """解析并校验自定义窗口列顺序（2-3 列，且各槽位角色不重复）。"""
    if raw is None:
        raise ValueError("slots 不能为空")
    if isinstance(raw, str):
        items = [p.strip().lower() for p in raw.replace(";", ",").split(",") if p.strip()]
    else:
        items = [str(p).strip().lower() for p in raw if str(p).strip()]
    if len(items) < 2 or len(items) > 3:
        raise ValueError(f"槽位数量必须为 2 或 3，收到: {items!r}")
    seen: set[str] = set()
    for role in items:
        if role not in VALID_SLOTS:
            raise ValueError(f"不支持的槽位角色 {role!r}，可选: {VALID_SLOTS}")
        if role in seen:
            raise ValueError(f"槽位角色不能重复: {items!r}")
        seen.add(role)
    return tuple(items)


def _format_layout_label(layout: str, slots: tuple[str, ...], lang: str = "zh") -> str:
    norm = _normalize_lang(lang)
    spec = LAYOUT_PRESETS.get(layout)
    if spec and tuple(spec["slots"]) == tuple(slots):
        return str(spec["label_en"] if norm == "en" else spec["label"])
    sep = " | "
    joined = sep.join(_slot_label(r, norm) for r in slots)
    return f"Custom: {joined}" if norm == "en" else f"自定义顺序：{joined}"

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
        "tile_slots": [],
        "tile_ratio": "",
        "tile_linked": False,
        "ui_lang": "",
    }
    try:
        if prefs_path.is_file():
            raw = json.loads(prefs_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                defaults.update(raw)
    except Exception:
        pass
    return defaults


def compute_linked_boundaries(
    work_area: Rect,
    prev_bounds: list[int],
    cur_rects: list[Rect],
    *,
    min_width: int = 320,
    tolerance: int = 3,
) -> tuple[list[int], set[int], int | None, bool]:
    """根据当前可见窗口边框计算联动铺满后的新边界。

    返回 (new_bounds, changed_boundaries, active_mover_idx, any_edge_drift)：
    - 仅当窗口某侧边被拉伸/缩放（非整窗平移）时，更新对应内部边界并带动相邻窗口自动填满；
    - 整窗误拖平移不破坏既有分屏比例，松手后自动吸回原槽位；
    - 内部边界严格钳位，保证每个窗口至少保留 min_width 像素宽度。
    """
    n = len(cur_rects)
    if n < 2 or len(prev_bounds) != n + 1:
        return list(prev_bounds), set(), None, False

    eff_min = max(120, min(min_width, work_area.width // n))
    new_bounds = list(prev_bounds)
    new_bounds[0] = work_area.left
    new_bounds[-1] = work_area.right
    changed_boundaries: set[int] = set()
    active_mover_idx: int | None = None
    best_delta = 0

    # 先判断每个窗口是否属于“整窗平移”（左右边同时移动且宽度几乎不变）
    is_pure_move: list[bool] = []
    for i, r in enumerate(cur_rects):
        dl = r.left - prev_bounds[i]
        dr = r.right - prev_bounds[i + 1]
        prev_w = prev_bounds[i + 1] - prev_bounds[i]
        moved_both = abs(dl) > tolerance and abs(dr) > tolerance
        same_width = abs(r.width - prev_w) <= tolerance * 2
        is_pure_move.append(moved_both and same_width)

    for k in range(1, n):
        left_r = cur_rects[k - 1]
        right_r = cur_rects[k]
        d_left = 0 if is_pure_move[k - 1] else (left_r.right - prev_bounds[k])
        d_right = 0 if is_pure_move[k] else (right_r.left - prev_bounds[k])

        cand: int | None = None
        mover: int | None = None
        delta = 0
        if abs(d_left) > tolerance and abs(d_right) <= tolerance:
            cand = left_r.right
            mover = k - 1
            delta = abs(d_left)
        elif abs(d_right) > tolerance and abs(d_left) <= tolerance:
            cand = right_r.left
            mover = k
            delta = abs(d_right)
        elif abs(d_left) > tolerance and abs(d_right) > tolerance:
            if abs(d_left) >= abs(d_right):
                cand = left_r.right
                mover = k - 1
                delta = abs(d_left)
            else:
                cand = right_r.left
                mover = k
                delta = abs(d_right)

        if cand is not None:
            min_allowed = new_bounds[k - 1] + eff_min
            max_allowed = work_area.right - eff_min * (n - k)
            clamped = max(min_allowed, min(max_allowed, cand))
            if abs(clamped - prev_bounds[k]) > tolerance:
                new_bounds[k] = clamped
                changed_boundaries.add(k)
                if delta > best_delta:
                    best_delta = delta
                    active_mover_idx = mover
            # 若后续边界被压缩到不足 eff_min，顺次向右推开
            for m in range(k + 1, n):
                if new_bounds[m] < new_bounds[m - 1] + eff_min:
                    new_bounds[m] = min(work_area.right - eff_min * (n - m), new_bounds[m - 1] + eff_min)
                    changed_boundaries.add(m)

    any_edge_drift = False
    for i, r in enumerate(cur_rects):
        if (
            abs(r.left - new_bounds[i]) > tolerance
            or abs(r.right - new_bounds[i + 1]) > tolerance
            or abs(r.top - work_area.top) > tolerance
            or abs(r.bottom - work_area.bottom) > tolerance
        ):
            any_edge_drift = True
            break

    return new_bounds, changed_boundaries, active_mover_idx, any_edge_drift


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
# Windows Win32 / DWM 交互层（独立 WinDLL 实例 + 完整 64 位 argtypes/restype）
# ---------------------------------------------------------------------------

_USER32_DLL: Any = None
_KERNEL32_DLL: Any = None
_DWMAPI_DLL: Any = None


class _MONITORINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("rcMonitor", wintypes.RECT),
        ("rcWork", wintypes.RECT),
        ("dwFlags", wintypes.DWORD),
    ]


def _win32_user32() -> Any:
    global _USER32_DLL
    if _USER32_DLL is None:
        dll = ctypes.WinDLL("user32", use_last_error=True)
        try:
            dll.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            dll.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        except AttributeError:
            pass
        dll.SetProcessDPIAware.argtypes = []
        dll.SetProcessDPIAware.restype = wintypes.BOOL
        dll.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        dll.MonitorFromWindow.restype = ctypes.c_void_p
        dll.GetMonitorInfoW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_MONITORINFO)]
        dll.GetMonitorInfoW.restype = wintypes.BOOL
        dll.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
        dll.SystemParametersInfoW.restype = wintypes.BOOL
        dll.IsWindowVisible.argtypes = [wintypes.HWND]
        dll.IsWindowVisible.restype = wintypes.BOOL
        dll.IsWindow.argtypes = [wintypes.HWND]
        dll.IsWindow.restype = wintypes.BOOL
        dll.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        dll.GetWindow.restype = wintypes.HWND
        dll.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        dll.GetWindowLongW.restype = wintypes.LONG
        dll.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        dll.GetWindowTextLengthW.restype = ctypes.c_int
        dll.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        dll.GetWindowTextW.restype = ctypes.c_int
        dll.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        dll.GetClassNameW.restype = ctypes.c_int
        dll.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        dll.GetWindowThreadProcessId.restype = wintypes.DWORD
        dll.IsIconic.argtypes = [wintypes.HWND]
        dll.IsIconic.restype = wintypes.BOOL
        dll.IsZoomed.argtypes = [wintypes.HWND]
        dll.IsZoomed.restype = wintypes.BOOL
        dll.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        dll.EnumWindows.restype = wintypes.BOOL
        dll.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        dll.GetWindowRect.restype = wintypes.BOOL
        dll.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        dll.ShowWindow.restype = wintypes.BOOL
        dll.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        dll.SetWindowPos.restype = wintypes.BOOL
        dll.GetAsyncKeyState.argtypes = [ctypes.c_int]
        dll.GetAsyncKeyState.restype = wintypes.SHORT
        _USER32_DLL = dll
    return _USER32_DLL


def _win32_kernel32() -> Any:
    global _KERNEL32_DLL
    if _KERNEL32_DLL is None:
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        dll.OpenProcess.restype = ctypes.c_void_p
        dll.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        dll.QueryFullProcessImageNameW.restype = wintypes.BOOL
        dll.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.DWORD)]
        dll.GetExitCodeProcess.restype = wintypes.BOOL
        dll.CloseHandle.argtypes = [ctypes.c_void_p]
        dll.CloseHandle.restype = wintypes.BOOL
        _KERNEL32_DLL = dll
    return _KERNEL32_DLL


def _win32_dwmapi() -> Any:
    global _DWMAPI_DLL
    if _DWMAPI_DLL is None:
        dll = ctypes.WinDLL("dwmapi", use_last_error=True)
        dll.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        dll.DwmGetWindowAttribute.restype = ctypes.c_long
        _DWMAPI_DLL = dll
    return _DWMAPI_DLL


def _enable_dpi_awareness() -> None:
    if os.name != "nt":
        return
    try:
        user32 = _win32_user32()
        # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = -4
        if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            user32.SetProcessDPIAware()
    except Exception:
        try:
            _win32_user32().SetProcessDPIAware()
        except Exception:
            pass


def get_work_area(anchor_hwnd: int | None = None) -> Rect:
    """获取目标窗口所在显示器（或主显示器）的精确工作区（已自动扣除任务栏）。"""
    if os.name != "nt":
        return Rect(0, 0, 1920, 1040)
    _enable_dpi_awareness()
    user32 = _win32_user32()

    if anchor_hwnd:
        try:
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
    kernel32 = _win32_kernel32()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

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
        dwmapi = _win32_dwmapi()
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
    user32 = _win32_user32()
    GW_OWNER = 4
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080

    results: list[WindowEntry] = []
    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _callback(hwnd: int, _lparam: int) -> bool:
        h = wintypes.HWND(hwnd)
        if not user32.IsWindowVisible(h):
            return True
        if user32.GetWindow(h, GW_OWNER):
            return True
        ex_style = user32.GetWindowLongW(h, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True
        if _is_window_cloaked(int(hwnd)):
            return True

        title_len = user32.GetWindowTextLengthW(h)
        if title_len <= 0:
            return True
        title_buf = ctypes.create_unicode_buffer(title_len + 2)
        user32.GetWindowTextW(h, title_buf, title_len + 2)
        title = title_buf.value.strip()
        if not title:
            return True

        cls_buf = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(h, cls_buf, 256)
        cls_name = cls_buf.value

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(h, ctypes.byref(pid))
        exe_name = _query_process_exe_name(int(pid.value))
        results.append(
            WindowEntry(
                hwnd=int(hwnd),
                pid=int(pid.value),
                exe_name=exe_name,
                class_name=cls_name,
                title=title,
                is_minimized=bool(user32.IsIconic(h)),
                is_maximized=bool(user32.IsZoomed(h)),
            )
        )
        return True

    cb = EnumWindowsProc(_callback)
    user32.EnumWindows(ctypes.cast(cb, ctypes.c_void_p), 0)
    return results


def _get_outer_and_extended_rect(hwnd: int) -> tuple[Rect, Rect]:
    user32 = _win32_user32()
    outer = wintypes.RECT()
    user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(outer))
    outer_r = Rect(outer.left, outer.top, outer.right, outer.bottom)
    try:
        dwmapi = _win32_dwmapi()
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


def move_window_to_slot(hwnd: int, slot: Rect, *, activate: bool = True, settle: bool = True) -> Rect:
    """将指定窗口恢复为普通态并像素级对齐到目标槽位（补偿 Win11 阴影边距）。"""
    user32 = _win32_user32()
    h = wintypes.HWND(hwnd)
    SW_RESTORE = 9
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_NOOWNERZORDER = 0x0200
    SWP_SHOWWINDOW = 0x0040

    was_special = bool(user32.IsIconic(h) or user32.IsZoomed(h))
    if was_special and activate:
        user32.ShowWindow(h, SW_RESTORE)
        time.sleep(0.08)

    flags = (SWP_NOOWNERZORDER | SWP_SHOWWINDOW) if activate else (SWP_NOZORDER | SWP_NOACTIVATE | SWP_NOOWNERZORDER)
    outer, ext = _get_outer_and_extended_rect(hwnd)
    target = compensate_frame_rect(slot, outer, ext)
    user32.SetWindowPos(
        h,
        wintypes.HWND(0),  # HWND_TOP
        target.left,
        target.top,
        target.width,
        target.height,
        flags,
    )

    # 若刚从最大化/最小化恢复，二次校对 DWM 边框，消除首帧延迟误差
    if was_special and activate and settle:
        time.sleep(0.08)
        outer2, ext2 = _get_outer_and_extended_rect(hwnd)
        target2 = compensate_frame_rect(slot, outer2, ext2)
        if target2 != target:
            user32.SetWindowPos(
                h,
                wintypes.HWND(0),
                target2.left,
                target2.top,
                target2.width,
                target2.height,
                flags,
            )
            return target2
    return target


def _is_left_mouse_down() -> bool:
    if os.name != "nt":
        return False
    try:
        # VK_LBUTTON = 0x01; 最高位为 1 表示当前正按住鼠标左键
        return bool(_win32_user32().GetAsyncKeyState(0x01) & 0x8000)
    except Exception:
        return False


def _is_window_alive_for_watch(hwnd: int) -> bool:
    if os.name != "nt":
        return False
    user32 = _win32_user32()
    h = wintypes.HWND(hwnd)
    if not user32.IsWindow(h):
        return False
    # 最小化时 IsIconic 为 True，仍视为存活；若既未最小化又不可见，通常已关闭/隐藏
    if not user32.IsWindowVisible(h) and not user32.IsIconic(h):
        return False
    return True


def _is_pid_running(pid: int) -> bool:
    if os.name != "nt" or pid <= 0:
        return False
    kernel32 = _win32_kernel32()
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259

    h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return False
    try:
        code = wintypes.DWORD(0)
        return bool(kernel32.GetExitCodeProcess(h, ctypes.byref(code)) and code.value == STILL_ACTIVE)
    finally:
        kernel32.CloseHandle(h)


def _watcher_state_path(prefs_path: Path) -> Path:
    return prefs_path.parent / "tile_watcher.json"


def stop_linked_watcher(watcher_path: Path) -> bool:
    """通过删除状态文件优雅通知现有联动铺满守护自动退出（无需强杀进程）。"""
    existed = watcher_path.is_file()
    try:
        if existed:
            watcher_path.unlink()
    except OSError:
        pass
    return existed


def get_linked_watcher_status(watcher_path: Path) -> dict[str, Any]:
    """查询当前是否已有活跃的联动铺满后台守护。"""
    if not watcher_path.is_file():
        return {"active": False}
    try:
        data = json.loads(watcher_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return {"active": False}
    pid = int(data.get("pid") or 0)
    started_at = float(data.get("started_at") or 0)
    # 刚拉起 3 秒内 pid 可能尚未回写，视为活跃；之后校验进程仍在运行
    alive = (time.time() - started_at < 3.0) if pid == 0 else _is_pid_running(pid)
    if not alive:
        stop_linked_watcher(watcher_path)
        return {"active": False}
    return {
        "active": True,
        "pid": pid,
        "layout": str(data.get("layout") or ""),
        "hwnds": list(data.get("hwnds") or []),
    }


def _start_linked_watcher_daemon(
    watcher_path: Path,
    *,
    layout: str,
    hwnds: list[int],
    work_area: Rect,
    bounds: list[int],
) -> str:
    """写入守护配置并以后台无黑框 pythonw.exe 拉起联动铺满监听进程。"""
    run_id = secrets.token_hex(8)
    watcher_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "run_id": run_id,
        "pid": 0,
        "layout": layout,
        "hwnds": hwnds,
        "work_area": [work_area.left, work_area.top, work_area.right, work_area.bottom],
        "bounds": bounds,
        "started_at": time.time(),
    }
    watcher_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    base_pyw = Path(sys.base_prefix) / "pythonw.exe"
    py_exe = str(base_pyw) if base_pyw.is_file() else sys.executable
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_REPO_ROOT / "src")
    env["PYTHONUTF8"] = "1"
    creationflags = (0x00000200 | 0x08000000) if os.name == "nt" else 0
    subprocess.Popen(
        [py_exe, "-m", "pc_remote._desktop_tile", "--watch-state", str(watcher_path), "--run-id", run_id],
        cwd=str(_REPO_ROOT),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
        close_fds=True,
    )
    return run_id


def run_linked_watcher(watcher_path: Path, run_id: str) -> int:
    """后台联动铺满主循环：拖动交界线时实时带动相邻窗口填满；关闭任一受管窗口或被替换后自动退出。"""
    if os.name != "nt":
        return 0
    _enable_dpi_awareness()
    user32 = _win32_user32()

    try:
        state = json.loads(watcher_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return 1
    if str(state.get("run_id") or "") != run_id:
        return 0

    # 回写自身 PID 供界面查询运行状态
    state["pid"] = os.getpid()
    try:
        watcher_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass

    hwnds = [int(h) for h in state.get("hwnds", [])]
    wa_raw = state.get("work_area", [0, 0, 1920, 1040])
    work_area = Rect(int(wa_raw[0]), int(wa_raw[1]), int(wa_raw[2]), int(wa_raw[3]))
    bounds = [int(b) for b in state.get("bounds", [])]
    if len(hwnds) < 2 or len(bounds) != len(hwnds) + 1:
        return 0

    was_dragging = False
    missing_strikes = 0
    last_state_check = 0.0

    def _still_owner() -> bool:
        try:
            cur = json.loads(watcher_path.read_text(encoding="utf-8-sig"))
            return str(cur.get("run_id") or "") == run_id
        except Exception:
            return False

    try:
        while True:
            now = time.monotonic()
            # 每 0.4s 检查是否被用户手动停止或新排版取代
            if now - last_state_check >= 0.4:
                last_state_check = now
                if not _still_owner():
                    return 0

            # 1. 检测是否有任意受管窗口被用户关闭
            if not all(_is_window_alive_for_watch(h) for h in hwnds):
                missing_strikes += 1
                if missing_strikes >= 2:
                    return 0
                time.sleep(0.25)
                continue
            missing_strikes = 0

            # 2. 若用户临时最小化或最大化了其中某个窗口，暂停干预（绝不与用户抢最大化/最小化）
            if any(bool(user32.IsIconic(wintypes.HWND(h)) or user32.IsZoomed(wintypes.HWND(h))) for h in hwnds):
                was_dragging = False
                time.sleep(0.25)
                continue

            cur_rects = [_get_outer_and_extended_rect(h)[1] for h in hwnds]
            dragging = _is_left_mouse_down()
            new_bounds, changed_b, mover_idx, any_drift = compute_linked_boundaries(
                work_area, bounds, cur_rects
            )

            if dragging:
                if changed_b:
                    # 拖动进行中：只实时调整“非正在被拖动的邻居窗口”，绝不打断鼠标当前拖拽的窗口
                    for idx, h in enumerate(hwnds):
                        if idx == mover_idx:
                            continue
                        slot = Rect(new_bounds[idx], work_area.top, new_bounds[idx + 1], work_area.bottom)
                        cur = cur_rects[idx]
                        if (
                            abs(cur.left - slot.left) > 3
                            or abs(cur.right - slot.right) > 3
                            or abs(cur.top - slot.top) > 3
                            or abs(cur.bottom - slot.bottom) > 3
                        ):
                            move_window_to_slot(h, slot, activate=False, settle=False)
                    bounds = new_bounds
                was_dragging = True
                time.sleep(0.05)
            else:
                if was_dragging or changed_b or any_drift:
                    # 鼠标松开或有边缘偏差：统一把所有窗口严丝合缝贴齐新边界与全高度
                    for idx, h in enumerate(hwnds):
                        slot = Rect(new_bounds[idx], work_area.top, new_bounds[idx + 1], work_area.bottom)
                        cur = cur_rects[idx]
                        if (
                            abs(cur.left - slot.left) > 3
                            or abs(cur.right - slot.right) > 3
                            or abs(cur.top - slot.top) > 3
                            or abs(cur.bottom - slot.bottom) > 3
                        ):
                            move_window_to_slot(h, slot, activate=False, settle=False)
                    bounds = new_bounds
                was_dragging = False
                time.sleep(0.18)
    finally:
        if _still_owner():
            stop_linked_watcher(watcher_path)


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
    slots: tuple[str, ...] | list[str] | str | None = None,
    ratio: str = "",
    browser: str = "",
    account: str = "",
    browser_profile: str = "",
    launch_missing: bool = True,
    wait_timeout_sec: float = 10.0,
    lang: str = "zh",
) -> dict[str, Any]:
    """执行一次完整的桌面并排工作台排版（支持自定义槽位顺序，必要时自动拉起缺失窗口）。"""
    norm_lang = _normalize_lang(lang)
    is_en = norm_lang == "en"

    resolved_slots: tuple[str, ...]
    if slots is not None and (not isinstance(slots, (list, tuple, str)) or len(slots) > 0):
        try:
            resolved_slots = parse_slots(slots)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
    else:
        if layout not in LAYOUT_PRESETS:
            msg = f"Unknown layout preset: {layout}" if is_en else f"未知布局预设: {layout}"
            return {"ok": False, "error": msg}
        resolved_slots = tuple(LAYOUT_PRESETS[layout]["slots"])

    spec = LAYOUT_PRESETS.get(layout)
    if spec and len(spec["slots"]) == len(resolved_slots):
        fallback_ratio = str(spec["default_ratio"])
    elif len(resolved_slots) == 3:
        fallback_ratio = "30:40:30"
    elif "gemini" in resolved_slots:
        fallback_ratio = "65:35" if resolved_slots[1] == "gemini" else "35:65"
    else:
        fallback_ratio = "50:50"

    chosen_ratio = ratio.strip() or fallback_ratio
    try:
        weights = parse_ratio_weights(chosen_ratio, len(resolved_slots))
    except ValueError:
        chosen_ratio = fallback_ratio
        weights = parse_ratio_weights(chosen_ratio, len(resolved_slots))

    browser_name, browser_exe = _resolve_browser_choice(browser)
    pref_browser_exe_name = browser_exe.name if browser_exe else ""

    windows = enumerate_top_windows()
    picked = pick_windows_for_slots(windows, resolved_slots, preferred_browser_exe=pref_browser_exe_name)

    launched_roles: list[str] = []
    warnings: list[str] = []
    gemini_url = resolve_gemini_url(account)

    if launch_missing:
        for role in resolved_slots:
            if picked.get(role) is not None:
                continue
            if role == "vscode":
                vs_exe = find_vscode_exe()
                if vs_exe:
                    _spawn_detached([str(vs_exe)])
                    launched_roles.append(role)
                else:
                    warnings.append("VS Code (Code.exe) not found" if is_en else "未找到本机 VS Code（Code.exe）")
            elif role == "gemini":
                if browser_exe:
                    args = [str(browser_exe)]
                    if browser_profile:
                        args.append(f"--profile-directory={browser_profile}")
                    args.extend(["--new-window", f"--app={gemini_url}"])
                    _spawn_detached(args)
                    launched_roles.append(role)
                else:
                    warnings.append(
                        "Chrome or Edge not found; cannot launch Gemini side window"
                        if is_en
                        else "未找到官方 Chrome 或 Edge，无法拉起 Gemini 侧窗"
                    )
            elif role == "browser":
                if browser_exe:
                    args = [str(browser_exe)]
                    if browser_profile:
                        args.append(f"--profile-directory={browser_profile}")
                    args.append("--new-window")
                    _spawn_detached(args)
                    launched_roles.append(role)
                else:
                    warnings.append(
                        "Chrome or Edge not found; cannot launch browser window"
                        if is_en
                        else "未找到官方 Chrome 或 Edge，无法拉起浏览器窗口"
                    )

        if launched_roles:
            deadline = time.monotonic() + max(1.0, float(wait_timeout_sec))
            while time.monotonic() < deadline:
                time.sleep(0.35)
                windows = enumerate_top_windows()
                picked = pick_windows_for_slots(windows, resolved_slots, preferred_browser_exe=pref_browser_exe_name)
                if all(picked.get(r) is not None for r in resolved_slots):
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
    for role, slot_rect in zip(resolved_slots, slot_rects):
        win = picked.get(role)
        if win is None:
            missing.append(_slot_label(role, norm_lang))
            continue
        applied = move_window_to_slot(win.hwnd, slot_rect)
        placed.append(
            {
                "role": role,
                "label": _slot_label(role, norm_lang),
                "hwnd": win.hwnd,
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
        "layout_label": _format_layout_label(layout, resolved_slots, norm_lang),
        "slots": list(resolved_slots),
        "ratio": chosen_ratio,
        "browser": browser_name,
        "gemini_url": gemini_url,
        "work_area": [work_area.left, work_area.top, work_area.width, work_area.height],
        "slot_bounds": [slot_rects[0].left, *[sr.right for sr in slot_rects]] if slot_rects else [],
        "launched": [_slot_label(r, norm_lang) for r in launched_roles],
        "placed": placed,
        "missing": missing,
        "warnings": warnings,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Windows side-by-side desktop workspace tiler (VS Code / Browser / Gemini)")
    parser.add_argument("--prefs", help="mcp-switch-prefs.json 路径")
    parser.add_argument("--layout", choices=list(LAYOUT_PRESETS.keys()), help="覆盖布局预设")
    parser.add_argument("--slots", help="自定义列顺序（逗号分隔，例如 browser,gemini 或 gemini,vscode,browser）")
    parser.add_argument("--ratio", help="覆盖分屏比例，例如 65:35 或 30:40:30")
    parser.add_argument("--browser", help="偏好浏览器：chrome / edge / auto")
    parser.add_argument("--account", help="Google 账号槽位：default 或 0-9")
    parser.add_argument("--profile", help="可选浏览器 --profile-directory 名称")
    parser.add_argument("--lang", choices=["zh", "en"], help="输出语言：zh 或 en")
    parser.add_argument("--no-launch", action="store_true", help="仅重排已打开的窗口，不自动拉起缺失程序")
    parser.add_argument("--linked", dest="linked", action="store_true", default=None, help="开启联动铺满守护")
    parser.add_argument("--no-linked", dest="linked", action="store_false", help="关闭联动铺满守护")
    parser.add_argument("--stop-watch", action="store_true", help="停止当前运行中的联动铺满守护并退出")
    parser.add_argument("--watch-status", action="store_true", help="输出当前联动铺满守护状态 JSON")
    parser.add_argument("--watch-state", help="内部参数：联动守护状态文件路径")
    parser.add_argument("--run-id", help="内部参数：联动守护代次 ID")
    parser.add_argument("--timeout", type=float, default=10.0, help="等待新拉起窗口出现的秒数（默认 10s）")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出结果")
    args = parser.parse_args(argv)

    # 内部后台守护模式
    if args.watch_state and args.run_id:
        return run_linked_watcher(Path(args.watch_state), args.run_id)

    prefs_path = Path(args.prefs) if args.prefs else (_REPO_ROOT / "state" / "mcp-switch-prefs.json")
    watcher_path = _watcher_state_path(prefs_path)
    prefs = load_switch_prefs(prefs_path)
    lang = _normalize_lang(args.lang or str(prefs.get("ui_lang") or "zh"))
    is_en = lang == "en"

    if args.stop_watch:
        stopped = stop_linked_watcher(watcher_path)
        out = {"ok": True, "stopped": stopped}
        if args.json:
            print(json.dumps(out, ensure_ascii=False))
        else:
            if is_en:
                print("Linked auto-fill watcher stopped." if stopped else "No active linked auto-fill watcher.")
            else:
                print("已停止联动铺满守护。" if stopped else "当前没有运行中的联动铺满守护。")
        return 0

    if args.watch_status:
        st = get_linked_watcher_status(watcher_path)
        print(json.dumps(st, ensure_ascii=False))
        return 0

    layout = args.layout or str(prefs.get("tile_layout") or "vscode_gemini")
    if layout not in LAYOUT_PRESETS:
        layout = "vscode_gemini"

    slots_override: tuple[str, ...] | None = None
    if args.slots:
        slots_override = parse_slots(args.slots)
    elif not args.layout and prefs.get("tile_slots"):
        try:
            slots_override = parse_slots(prefs.get("tile_slots"))
        except ValueError:
            slots_override = None

    ratio = args.ratio if args.ratio is not None else str(prefs.get("tile_ratio") or "")
    browser = args.browser if args.browser is not None else str(prefs.get("gemini_browser") or "")
    account = args.account if args.account is not None else str(prefs.get("gemini_account") or "default")
    profile = args.profile if args.profile is not None else str(prefs.get("browser_profile") or "")
    linked_mode = bool(prefs.get("tile_linked", False)) if args.linked is None else bool(args.linked)

    # 每次重新排版前先停掉旧的联动守护，防止旧守护干扰新排版
    stop_linked_watcher(watcher_path)

    res = arrange_workspace(
        layout=layout,
        slots=slots_override,
        ratio=ratio,
        browser=browser,
        account=account,
        browser_profile=profile,
        launch_missing=not args.no_launch,
        wait_timeout_sec=args.timeout,
        lang=lang,
    )

    placed_items = res.get("placed") or []
    res["linked_active"] = False
    if linked_mode and res.get("ok") and not res.get("missing") and len(placed_items) >= 2:
        wa = res["work_area"]
        wa_rect = Rect(wa[0], wa[1], wa[0] + wa[2], wa[1] + wa[3])
        hwnds = [int(p["hwnd"]) for p in placed_items]
        bounds = [int(b) for b in res.get("slot_bounds", [])]
        if len(bounds) == len(hwnds) + 1:
            _start_linked_watcher_daemon(
                watcher_path,
                layout=layout,
                hwnds=hwnds,
                work_area=wa_rect,
                bounds=bounds,
            )
            res["linked_active"] = True
    elif linked_mode and res.get("missing"):
        res.setdefault("warnings", []).append(
            "Some windows were not ready; linked auto-fill watcher was not started."
            if is_en
            else "有窗口未就绪，本次未启动联动铺满守护。"
        )

    if args.json:
        print(json.dumps(res, ensure_ascii=False))
    else:
        placed_desc = " / ".join(f"{p['label']}({p['slot'][2]}x{p['slot'][3]})" for p in placed_items)
        if is_en:
            suffix = " [Linked Auto-Fill ON]" if res.get("linked_active") else ""
            print(f"[{res.get('layout_label')}] ratio={res.get('ratio')} -> {placed_desc}{suffix}")
            if res.get("missing"):
                print(f"Missing windows: {', '.join(res['missing'])}")
            for w in res.get("warnings", []):
                print(f"Note: {w}")
        else:
            suffix = " [联动铺满已开启]" if res.get("linked_active") else ""
            print(f"[{res.get('layout_label')}] 比例={res.get('ratio')} -> {placed_desc}{suffix}")
            if res.get("missing"):
                print(f"未就绪窗口: {', '.join(res['missing'])}")
            for w in res.get("warnings", []):
                print(f"提示: {w}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
