"""桌面一键并排工作台（_desktop_tile）核心布局计算与窗口分类单元测试。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from pc_remote._desktop_tile import (
    LAYOUT_PRESETS,
    Rect,
    WindowEntry,
    _format_layout_label,
    classify_window,
    compensate_frame_rect,
    compute_linked_boundaries,
    compute_slot_rects,
    get_linked_watcher_status,
    get_work_area,
    load_switch_prefs,
    parse_ratio_weights,
    parse_slots,
    pick_windows_for_slots,
    resolve_gemini_url,
    stop_linked_watcher,
)


def test_compute_slot_rects_zero_gap_and_secondary_monitor():
    # 2K 主屏工作区：65:35 双列必须严丝合缝贴满 0..2560
    work_2k = Rect(0, 0, 2560, 1392)
    w2 = parse_ratio_weights("65:35", 2)
    r2 = compute_slot_rects(work_2k, w2)
    assert len(r2) == 2
    assert r2[0].left == 0 and r2[0].right == r2[1].left
    assert r2[1].right == 2560
    assert r2[0].height == 1392 and r2[1].height == 1392
    assert r2[0].width == 1664 and r2[1].width == 896

    # 副屏带非零起点 + 奇数宽度：33:34:33 三列必须无缝拼接到右边界
    work_sub = Rect(2560, 40, 2560 + 1919, 1080)
    w3 = parse_ratio_weights("33:34:33", 3)
    r3 = compute_slot_rects(work_sub, w3)
    assert len(r3) == 3
    assert r3[0].left == 2560
    assert r3[0].right == r3[1].left
    assert r3[1].right == r3[2].left
    assert r3[2].right == 2560 + 1919


def test_compensate_frame_rect_handles_win11_shadow_and_clamps():
    slot = Rect(0, 0, 1280, 1392)
    # 典型 Win11 窗口左右底各带 7px 不可见阴影边框
    outer = Rect(100, 100, 900, 700)
    frame = Rect(107, 100, 893, 693)
    comp = compensate_frame_rect(slot, outer, frame)
    assert comp == Rect(-7, 0, 1287, 1399)

    # 异常大偏差应被限制在 max_pad=20 内
    weird_frame = Rect(200, 200, 800, 600)
    clamped = compensate_frame_rect(slot, outer, weird_frame)
    assert clamped == Rect(-20, -20, 1300, 1412)


def test_window_classification_and_slot_assignment_no_duplicate_hwnd():
    windows = [
        WindowEntry(hwnd=1, pid=101, exe_name="msedge.exe", class_name="Chrome_WidgetWin_1", title="两数之和 - 力扣 (LeetCode) - Microsoft Edge"),
        WindowEntry(hwnd=2, pid=102, exe_name="chrome.exe", class_name="Chrome_WidgetWin_1", title="Google Gemini - Google Chrome"),
        WindowEntry(hwnd=3, pid=103, exe_name="chrome.exe", class_name="Chrome_WidgetWin_1", title="Google Gemini"),
        WindowEntry(hwnd=4, pid=104, exe_name="Code.exe", class_name="Chrome_WidgetWin_1", title="cli.py - gemini-mcp-remote - Visual Studio Code"),
        WindowEntry(hwnd=5, pid=105, exe_name="notepad.exe", class_name="Notepad", title="notes.txt - 记事本"),
    ]

    # 独立 --app= Gemini 窗（hwnd=3）优先级高于普通标签页（hwnd=2）
    assert classify_window(windows[2])[0] == "gemini"
    assert classify_window(windows[2])[1] > classify_window(windows[1])[1]
    assert classify_window(windows[3])[0] == "vscode"
    assert classify_window(windows[0])[0] == "browser"
    assert classify_window(windows[4]) is None

    picked = pick_windows_for_slots(windows, ("browser", "vscode", "gemini"), preferred_browser_exe="chrome.exe")
    assert picked["gemini"].hwnd == 3
    assert picked["vscode"].hwnd == 4
    assert picked["browser"].hwnd == 1
    assert len({w.hwnd for w in picked.values() if w}) == 3

    # 仅打开普通浏览器（恰好当前标签页是 Gemini）+ VS Code，选 browser_vscode 时应能复用普通浏览器窗而不抢独立 --app 窗
    only_normal_tab = [
        WindowEntry(hwnd=2, pid=102, exe_name="chrome.exe", class_name="Chrome_WidgetWin_1", title="Google Gemini - Google Chrome"),
        WindowEntry(hwnd=4, pid=104, exe_name="Code.exe", class_name="Chrome_WidgetWin_1", title="app.py - Visual Studio Code"),
    ]
    picked_fb = pick_windows_for_slots(only_normal_tab, ("browser", "vscode"))
    assert picked_fb["browser"].hwnd == 2
    assert picked_fb["vscode"].hwnd == 4


def test_resolve_gemini_url_and_prefs_loading(tmp_path: Path):
    assert resolve_gemini_url("default") == "https://gemini.google.com/app"
    assert resolve_gemini_url("") == "https://gemini.google.com/app"
    assert resolve_gemini_url("3") == "https://gemini.google.com/u/3/app"

    prefs_file = tmp_path / "mcp-switch-prefs.json"
    prefs_file.write_text(
        json.dumps({"gemini_browser": "chrome", "gemini_account": "3", "tile_layout": "triple", "tile_ratio": "25:50:25"}),
        encoding="utf-8",
    )
    loaded = load_switch_prefs(prefs_file)
    assert loaded["gemini_browser"] == "chrome"
    assert loaded["gemini_account"] == "3"
    assert loaded["tile_layout"] == "triple"
    assert loaded["tile_ratio"] == "25:50:25"


def test_get_work_area_smoke_on_windows():
    if os.name == "nt":
        wa = get_work_area()
        assert wa.width >= 640 and wa.height >= 400


def test_compute_linked_boundaries_two_and_three_columns():
    wa = Rect(0, 0, 2560, 1392)

    # 1. 双列：左窗右边框向左拉到 1400 -> 边界更新到 1400，active_mover_idx = 0
    prev2 = [0, 1664, 2560]
    rects_drag_left = [Rect(0, 0, 1400, 1392), Rect(1664, 0, 2560, 1392)]
    nb, ch, mover, drift = compute_linked_boundaries(wa, prev2, rects_drag_left)
    assert nb == [0, 1400, 2560]
    assert ch == {1} and mover == 0 and drift is True

    # 2. 双列：右窗左边框向右拉到 1800 -> 边界更新到 1800，active_mover_idx = 1
    rects_drag_right = [Rect(0, 0, 1400, 1392), Rect(1800, 0, 2560, 1392)]
    nb2, ch2, mover2, _ = compute_linked_boundaries(wa, [0, 1400, 2560], rects_drag_right)
    assert nb2 == [0, 1800, 2560]
    assert ch2 == {1} and mover2 == 1

    # 3. 整窗平移（标题栏误拖）：不应破坏分屏边界，仅标记 drift 以便松手吸回原位
    rects_moved = [Rect(60, 20, 1860, 1412), Rect(1800, 0, 2560, 1392)]
    nb3, ch3, mover3, drift3 = compute_linked_boundaries(wa, [0, 1800, 2560], rects_moved)
    assert nb3 == [0, 1800, 2560]
    assert ch3 == set() and mover3 is None and drift3 is True

    # 4. 最小宽度保护：把左窗拉太窄（50px）会被钳位到 min_width=320
    rects_crushed = [Rect(0, 0, 50, 1392), Rect(1800, 0, 2560, 1392)]
    nb4, ch4, _, _ = compute_linked_boundaries(wa, [0, 1800, 2560], rects_crushed, min_width=320)
    assert nb4 == [0, 320, 2560] and 1 in ch4

    # 5. 三列：拖中间窗的右边框向右挤压右窗，左边界保持不变、右边界钳位保护
    prev3 = [0, 768, 1792, 2560]
    rects3 = [Rect(0, 0, 768, 1392), Rect(768, 0, 2000, 1392), Rect(1792, 0, 2560, 1392)]
    nb5, ch5, mover5, _ = compute_linked_boundaries(wa, prev3, rects3)
    assert nb5 == [0, 768, 2000, 2560]
    assert ch5 == {2} and mover5 == 1


def test_linked_watcher_state_file_stop_and_stale_cleanup(tmp_path: Path):
    wp = tmp_path / "tile_watcher.json"
    assert get_linked_watcher_status(wp)["active"] is False

    # 写入一个已不存在的陈旧 PID，查询时应自动判定为非活跃并清理残留文件
    wp.write_text(
        json.dumps({"run_id": "old", "pid": 999999, "layout": "vscode_gemini", "hwnds": [1, 2], "started_at": 1.0}),
        encoding="utf-8",
    )
    assert get_linked_watcher_status(wp)["active"] is False
    assert not wp.exists()

    # 模拟当前进程活跃状态，并验证 stop_linked_watcher 可清理
    wp.write_text(
        json.dumps({"run_id": "live", "pid": os.getpid(), "layout": "triple", "hwnds": [1, 2, 3], "started_at": 1.0}),
        encoding="utf-8",
    )
    st = get_linked_watcher_status(wp)
    assert st["active"] is True and st["layout"] == "triple"
    assert stop_linked_watcher(wp) is True
    assert get_linked_watcher_status(wp)["active"] is False


def test_browser_gemini_preset_custom_slots_and_bilingual_labels(tmp_path: Path):
    assert "browser_gemini" in LAYOUT_PRESETS
    assert LAYOUT_PRESETS["browser_gemini"]["slots"] == ("browser", "gemini")

    assert parse_slots("gemini,browser") == ("gemini", "browser")
    assert parse_slots(["vscode", "browser", "gemini"]) == ("vscode", "browser", "gemini")

    with pytest.raises(ValueError):
        parse_slots("browser")
    with pytest.raises(ValueError):
        parse_slots("browser,browser")
    with pytest.raises(ValueError):
        parse_slots("browser,unknown")

    # 反向双屏刷题（左 Gemini 侧窗 + 右浏览器）窗口分配应互不冲突
    windows = [
        WindowEntry(hwnd=11, pid=201, exe_name="chrome.exe", class_name="Chrome_WidgetWin_1", title="两数之和 - 力扣 (LeetCode) - Google Chrome"),
        WindowEntry(hwnd=12, pid=202, exe_name="chrome.exe", class_name="Chrome_WidgetWin_1", title="Google Gemini"),
    ]
    picked = pick_windows_for_slots(windows, ("gemini", "browser"), preferred_browser_exe="chrome.exe")
    assert picked["gemini"].hwnd == 12
    assert picked["browser"].hwnd == 11

    assert "Browser + Gemini" in _format_layout_label("browser_gemini", ("browser", "gemini"), "en")
    assert _format_layout_label("browser_gemini", ("gemini", "browser"), "en") == "Custom: Gemini Side Window | Browser"
    assert _format_layout_label("browser_gemini", ("gemini", "browser"), "zh") == "自定义顺序：Gemini 侧窗 | 浏览器"

    prefs_file = tmp_path / "mcp-switch-prefs.json"
    prefs_file.write_text(
        json.dumps({"tile_layout": "browser_gemini", "tile_slots": ["gemini", "browser"], "ui_lang": "en"}),
        encoding="utf-8",
    )
    loaded = load_switch_prefs(prefs_file)
    assert loaded["tile_layout"] == "browser_gemini"
    assert loaded["tile_slots"] == ["gemini", "browser"]
    assert loaded["ui_lang"] == "en"
