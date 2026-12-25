# -*- coding: utf-8 -*-
"""真实窗口验收：路径切片结果页定标/裁剪/置空/框选，1D 曲线页三线定标，缩放与窄窗口浮框。

用法：
  .venv/Scripts/python.exe scripts/validation/verify_path_and_1d_calibration.py [data.npz]
      [--output-dir DIR] [--mode main|curves|scale150] [--no-spawn-scale]

默认数据 .local/data/WSe2_step.npz，默认输出 .local/outputs/path-and-1d-calibration。
curves 模式仅验证六类 1D 曲线结果页的三线定标。
main 模式结束后会自动启动一个 QT_SCALE_FACTOR=1.5 的子进程执行缩放/窄窗口检查并合并结果。
退出码：0 全部通过；1 有失败；2 仅有未验证项。
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import traceback
import warnings
from ctypes import wintypes
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

SCRIPT_PATH = Path(__file__).resolve()
RESULTS = []
LOG_LINES = []
OUT_DIR = None
DATA_PATH = None
MODE = "main"
STATE = {}
APP = None
WINDOW = None
RUNTIME = None
QT = None
QtCore = None
QtGui = None
QtWidgets = None
QtTest = None


def log_line(text):
    line = str(text)
    LOG_LINES.append(line)
    print(line, flush=True)


def rel_evidence(paths):
    out = []
    for item in paths or ():
        if item is None:
            continue
        try:
            p = Path(item)
            rel = p.resolve().relative_to(OUT_DIR.resolve())
            out.append(str(rel).replace("\\", "/"))
        except Exception:
            out.append(str(item))
    return out


def json_safe(value):
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items() if str(k) != "_evidence"}
    if isinstance(value, (list, tuple, set)):
        return [json_safe(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    item = getattr(value, "item", None)
    if callable(item):
        try:
            return json_safe(item())
        except Exception:
            pass
    return str(value)


def record(item_id, item, method, ok, detail="", evidence=None, status=None):
    if status is None:
        status = "通过" if ok else "失败"
    entry = {
        "id": str(item_id),
        "item": str(item),
        "method": str(method),
        "status": str(status),
        "detail": json_safe(detail) if isinstance(detail, (dict, list, tuple)) else str(detail),
        "evidence": rel_evidence(evidence),
    }
    RESULTS.append(entry)
    detail_text = json.dumps(entry["detail"], ensure_ascii=False) if isinstance(entry["detail"], (dict, list)) else str(entry["detail"])
    if len(detail_text) > 600:
        detail_text = detail_text[:600] + "..."
    log_line(f"[{entry['id']}] {entry['status']} {entry['item']} | {detail_text}")
    return entry


def check(item_id, item, method, condition, detail="", evidence=None):
    return record(item_id, item, method, bool(condition), detail, evidence=evidence)


def unverified(item_id, item, method, detail="", evidence=None):
    return record(item_id, item, method, False, detail, evidence=evidence, status="未验证")


def pump(seconds):
    end = time.time() + float(seconds)
    app = QtWidgets.QApplication.instance()
    while time.time() < end:
        if app is not None:
            app.processEvents()
        time.sleep(0.02)


def process_events(rounds=3):
    app = QtWidgets.QApplication.instance()
    if app is None:
        return
    for _ in range(rounds):
        app.processEvents()
        time.sleep(0.01)


def wait_until(predicate, timeout=12.0, step=0.05):
    deadline = time.time() + float(timeout)
    while time.time() < deadline:
        process_events(1)
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(step)
    process_events(1)
    try:
        return bool(predicate())
    except Exception:
        return False


# --------------------------------------------------------------------------- Win32 前台/遮挡
def _win32():
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.argtypes = []
    return user32, kernel32


def _hwnd_int(handle):
    if handle is None:
        return 0
    value = getattr(handle, "value", handle)
    return 0 if value is None else int(value)


def _pid_of_hwnd(user32, hwnd):
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _main_hwnd():
    try:
        return int(WINDOW.winId())
    except Exception:
        return 0


def _foreground_info():
    try:
        user32, _ = _win32()
    except Exception as exc:
        return {"available": False, "error": repr(exc)}
    fg = _hwnd_int(user32.GetForegroundWindow())
    return {
        "available": True,
        "foreground_hwnd": fg,
        "foreground_pid": _pid_of_hwnd(user32, fg),
        "app_pid": os.getpid(),
        "main_hwnd": _main_hwnd(),
    }


def _is_foreground_app():
    info = _foreground_info()
    if not info.get("available"):
        return False
    return bool(info.get("foreground_hwnd")) and int(info.get("foreground_pid") or 0) == os.getpid()


def _base_transforms(window, app):
    return window, app


def _occlusion_status():
    user32, _ = _win32()
    hwnd = _main_hwnd()
    detail = {"main_hwnd": hwnd, "app_pid": os.getpid(), "occluded": [], "points": 0}
    if not hwnd:
        detail["error"] = "no window hwnd"
        return False, detail
    if not bool(user32.IsWindowVisible(hwnd)):
        detail["error"] = "window not visible"
        return False, detail
    if bool(user32.IsIconic(hwnd)):
        detail["error"] = "window minimized"
        return False, detail
    rect = wintypes.RECT()
    if not bool(user32.GetClientRect(hwnd, ctypes.byref(rect))):
        detail["error"] = "GetClientRect failed"
        return False, detail
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    detail["client_physical"] = [width, height]
    if width < 50 or height < 50:
        detail["error"] = "client rect too small"
        return False, detail
    origin = wintypes.POINT(int(rect.left), int(rect.top))
    user32.ClientToScreen(hwnd, ctypes.byref(origin))
    fractions = (0.15, 0.35, 0.5, 0.65, 0.85)
    for fy in fractions:
        for fx in fractions:
            px = int(origin.x + width * fx)
            py = int(origin.y + height * fy)
            hit = _hwnd_int(user32.WindowFromPoint(wintypes.POINT(px, py)))
            detail["points"] += 1
            if not hit:
                detail["occluded"].append({"point": [px, py], "reason": "no hwnd"})
                continue
            root = _hwnd_int(user32.GetAncestor(hit, 2)) or hit
            pid = _pid_of_hwnd(user32, root)
            if pid != os.getpid():
                detail["occluded"].append({"point": [px, py], "hwnd": root, "pid": pid})
    detail["ok"] = not detail["occluded"]
    return bool(detail["ok"]), detail


def _try_foreground():
    try:
        user32, kernel32 = _win32()
    except Exception:
        return False
    hwnd = _main_hwnd()
    if not hwnd:
        return False
    try:
        WINDOW.showNormal()
        WINDOW.raise_()
        WINDOW.activateWindow()
    except Exception:
        pass
    process_events(2)
    try:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = _hwnd_int(user32.GetForegroundWindow())
        pid = wintypes.DWORD(0)
        target_thread = int(user32.GetWindowThreadProcessId(fg, ctypes.byref(pid))) if fg else 0
        current_thread = int(kernel32.GetCurrentThreadId())
        attached = False
        if target_thread and target_thread != current_thread:
            attached = bool(user32.AttachThreadInput(current_thread, target_thread, True))
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        if attached:
            user32.AttachThreadInput(current_thread, target_thread, False)
    except Exception:
        pass
    process_events(2)
    return _is_foreground_app()


def trust_status():
    fg = _foreground_info()
    occ_ok, occ = _occlusion_status()
    return {
        "ok": bool(_is_foreground_app() and occ_ok),
        "foreground": fg,
        "occlusion": occ,
    }


def _user_idle_ms():
    try:
        class _LII(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]
        user32, kernel32 = _win32()
        user32.GetLastInputInfo.restype = wintypes.BOOL
        user32.GetLastInputInfo.argtypes = [ctypes.POINTER(_LII)]
        kernel32.GetTickCount.restype = wintypes.DWORD
        info = _LII()
        info.cbSize = ctypes.sizeof(_LII)
        if not user32.GetLastInputInfo(ctypes.byref(info)):
            return -1
        return int(kernel32.GetTickCount()) - int(info.dwTime)
    except Exception:
        return -1


def ensure_trusted(tag="", timeout=None):
    if timeout is None:
        try:
            timeout = float(os.environ.get("BANDSCOPE_VERIFY_FOREGROUND_WAIT", "8"))
        except Exception:
            timeout = 8.0
    deadline = time.time() + float(timeout)
    status = trust_status()
    if status["ok"]:
        return status
    attempts = 0
    last_try = 0.0
    last_note = 0.0
    while time.time() < deadline:
        attempts += 1
        now = time.time()
        if now - last_try >= 0.8:
            _try_foreground()
            last_try = now
        status = trust_status()
        if status["ok"]:
            status["attempts"] = attempts
            return status
        if now - last_note >= 15.0 and os.environ.get("BANDSCOPE_VERIFY_FOREGROUND_WAIT"):
            last_note = now
            log_line(f"[trust] 等待窗口到前台（{tag}）：idle={_user_idle_ms()}ms remaining={max(0.0, deadline-now):.0f}s")
        time.sleep(0.2)
        process_events(2)
    status = trust_status()
    status["attempts"] = attempts
    status["tag"] = tag
    status["idle_ms"] = _user_idle_ms()
    return status


def gate(item_specs, tag=""):
    """item_specs: list of (id, item, method). Returns (True, trust) or marks all unverified."""
    trust = ensure_trusted(tag)
    if trust.get("ok"):
        return True, trust
    for item_id, item, method in item_specs:
        unverified(
            item_id, item, method,
            "窗口未处于前台或被遮挡，无法取信：" + json.dumps(trust, ensure_ascii=False),
        )
    return False, trust


# --------------------------------------------------------------------------- Qt 控件与交互
def find_visible_button(obj_name=None, accessible_name=None, text=None):
    for widget in QtWidgets.QApplication.allWidgets():
        try:
            if not widget.isVisible():
                continue
            if obj_name is not None and widget.objectName() != obj_name:
                continue
            if accessible_name is not None and widget.accessibleName() != accessible_name:
                continue
            if text is not None:
                getter = getattr(widget, "text", None)
                if not callable(getter) or str(getter()) != text:
                    continue
            return widget
        except RuntimeError:
            continue
    return None


def find_button_flexible(obj_name=None, accessible_name=None, text=None, timeout=3.0):
    deadline = time.time() + float(timeout)
    while True:
        widget = find_visible_button(obj_name=obj_name, accessible_name=accessible_name, text=text)
        if widget is not None or time.time() >= deadline:
            return widget
        pump(0.1)


def click_widget(widget, desc=""):
    if widget is None:
        raise AssertionError(f"找不到可点击控件：{desc}")
    QtTest.QTest.mouseClick(widget, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, widget.rect().center())
    pump(0.12)


def type_into_edit(edit, text):
    QtTest.QTest.mouseClick(edit, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, edit.rect().center())
    pump(0.06)
    QtTest.QTest.keyClick(edit, QtCore.Qt.Key_A, QtCore.Qt.ControlModifier)
    pump(0.04)
    QtTest.QTest.keyClicks(edit, str(text))
    pump(0.15)


def active_page_id():
    page = STATE["ws"].active_page()
    return str(getattr(page, "page_id", "") or "") if page is not None else ""


def active_view_id():
    view = STATE["ws"].active_view()
    return str(getattr(view, "view_id", "") or "") if view is not None else ""


def get_page(page_id):
    return STATE["ws"].get_page(str(page_id))


def page_params(page_id):
    page = get_page(page_id)
    prov = getattr(page, "provenance", None)
    params = prov.get("params") if isinstance(prov, dict) else None
    return dict(params or {})


def views_for_page(page_id):
    return [v for v in (STATE["ws"].list_views() or ()) if str(getattr(v, "page_id", "") or "") == str(page_id)]


def close_views_except(keep_page_ids=()):
    keep = {str(x) for x in keep_page_ids}
    ws = STATE["ws"]
    for view in list(ws.list_views() or ()):
        pid = str(getattr(view, "page_id", "") or "")
        if pid in keep:
            continue
        try:
            ws.close_view(view.view_id)
        except Exception:
            pass
    pump(0.25)


def attached(view_id):
    return STATE["canvas"]._attached(str(view_id))


def overlay_items(view_id):
    att = attached(view_id)
    if att is None:
        return []
    surface = getattr(att, "surface", None)
    if surface is not None:
        return list(getattr(surface, "_overlay_items", ()) or ())
    comp = getattr(getattr(att, "controller", None), "controller", None)
    if comp is not None:
        return list(getattr(comp, "_overlay_items", ()) or ())
    return []


def handle_map(view_id):
    out = {}
    for item in overlay_items(view_id):
        hit_id = str(getattr(item, "hit_id", "") or "")
        data_xy = getattr(item, "data_xy", None)
        if hit_id and data_xy is not None:
            out[hit_id] = (float(data_xy[0]), float(data_xy[1]))
    return out


def view_event_widget(view_id):
    att = attached(view_id)
    if att is None:
        raise AssertionError(f"视图未挂载：{view_id}")
    surface = getattr(att, "surface", None)
    if surface is not None and hasattr(surface, "canvas"):
        return surface.canvas, "builtin"
    comp = getattr(getattr(att, "controller", None), "controller", None)
    if comp is not None and getattr(comp, "_canvas", None) is not None:
        return comp._canvas, "custom"
    host = getattr(att, "host", None)
    if host is not None and getattr(host, "content", None) is not None:
        return host.content, "other"
    raise AssertionError(f"找不到视图事件控件：{view_id}")


def map_data_to_viewport(view_id, x, y):
    att = attached(view_id)
    surface = getattr(att, "surface", None) if att is not None else None
    if surface is not None and hasattr(surface, "canvas"):
        return STATE["canvas"].map_2d_data_to_viewport(str(view_id), float(x), float(y))
    comp = getattr(getattr(att, "controller", None), "controller", None)
    if comp is not None and callable(getattr(comp, "map_data_to_viewport", None)):
        return comp.map_data_to_viewport(float(x), float(y))
    return None


def drag_handle_to(view_id, handle_ids, target_display_xy):
    """真实鼠标拖动叠加层手柄：从当前手柄数据坐标到目标显示数据坐标。"""
    if isinstance(handle_ids, str):
        handle_ids = (handle_ids,)
    handles = handle_map(view_id)
    used = None
    start_data = None
    for hid in handle_ids:
        if hid in handles:
            used = hid
            start_data = handles[hid]
            break
    if start_data is None:
        raise AssertionError(f"叠加层缺少手柄 {handle_ids}，现有：{sorted(handles)}")
    return _drag_overlay_to(view_id, used, start_data, target_display_xy)


def drag_vertical_line_to(view_id, line_id, target_x):
    """从偏离中点手柄的线身按下，斜向拖动，验证仅横向位置改变。"""
    line = next((item for item in overlay_items(view_id) if getattr(item, "id", None) == line_id), None)
    if line is None and line_id == "cal:line_zero":
        arrow = handle_map(view_id)["cal:zero_arrow"]
        return drag_handle_to(view_id, "cal:zero_arrow", (target_x, arrow[1]))
    if line is None or line.start[0] != line.end[0] or line.start[1] == line.end[1]:
        raise AssertionError(f"缺少竖向定标线 {line_id}")
    x, y0 = line.start
    span = line.end[1] - y0
    return _drag_overlay_to(view_id, line_id, (x, y0 + 0.25 * span), (target_x, y0 + 0.65 * span))


def _drag_overlay_to(view_id, used, start_data, target_display_xy):
    start_vp = map_data_to_viewport(view_id, start_data[0], start_data[1])
    target_vp = map_data_to_viewport(view_id, target_display_xy[0], target_display_xy[1])
    if start_vp is None or target_vp is None:
        raise AssertionError(f"手柄/目标无法映射到视口：{used} {start_data} -> {target_display_xy}")
    widget, kind = view_event_widget(view_id)
    w, h = widget.width(), widget.height()
    sx = int(round(min(max(float(start_vp[0]), 1.0), max(1.0, w - 2.0))))
    sy = int(round(min(max(float(start_vp[1]), 1.0), max(1.0, h - 2.0))))
    tx = int(round(min(max(float(target_vp[0]), 1.0), max(1.0, w - 2.0))))
    ty = int(round(min(max(float(target_vp[1]), 1.0), max(1.0, h - 2.0))))
    QtTest.QTest.mousePress(widget, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, QtCore.QPoint(sx, sy))
    pump(0.06)
    mid = QtCore.QPoint((sx + tx) // 2, (sy + ty) // 2)
    QtTest.QTest.mouseMove(widget, mid)
    pump(0.04)
    QtTest.QTest.mouseMove(widget, QtCore.QPoint(tx, ty))
    pump(0.05)
    QtTest.QTest.mouseRelease(widget, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, QtCore.QPoint(tx, ty))
    pump(0.28)
    return {"handle": used, "start_vp": [sx, sy], "target_vp": [tx, ty], "start_data": list(start_data), "target_data": list(target_display_xy)}


def display_x_for_source_index(ctx, source_index):
    if ctx.curve_page.get("base_matches_source"):
        return float(ctx.source_index_to_display_data(float(source_index), 0.0)[0])
    local = float(source_index) - float(ctx.h_range[0])
    local = min(max(local, 0.0), float(len(ctx.h_view_values) - 1))
    return float(ctx.h_view_values[int(round(local))])


def source_axis_values(source_id, role="E"):
    for axis in STATE["data"].list_axes(source_id) or ():
        if str(getattr(axis, "role", "") or "").upper() == str(role).upper():
            import numpy as np
            return np.asarray(axis.values, dtype=np.float64).reshape(-1).copy()
    return None


def source_axis_unit(source_id, role="E"):
    for axis in STATE["data"].list_axes(source_id) or ():
        if str(getattr(axis, "role", "") or "").upper() == str(role).upper():
            return str(getattr(axis, "unit", "") or "")
    return ""


def is_contiguous_subrange(values, full, tol=1e-6):
    import numpy as np
    vals = np.asarray(values, dtype=np.float64).reshape(-1)
    ful = np.asarray(full, dtype=np.float64).reshape(-1)
    if vals.size == 0 or ful.size < vals.size:
        return False
    for start in range(0, ful.size - vals.size + 1):
        seg = ful[start:start + vals.size]
        if np.allclose(seg, vals, rtol=0.0, atol=tol):
            return True
    return False


# --------------------------------------------------------------------------- 截图与几何
def capture_window(name):
    trust = ensure_trusted("capture:" + name)
    if not trust.get("ok"):
        return None, trust
    path = OUT_DIR / name
    pm = WINDOW.grab()
    if not pm.save(str(path)):
        raise AssertionError(f"截图保存失败：{path}")
    return path, trust


def capture_popup_combo(popup, name_base):
    trust = ensure_trusted("capture:" + name_base)
    if not trust.get("ok"):
        return [], trust
    paths = []
    popup_path = OUT_DIR / (name_base + "_popup.png")
    if not popup.grab().save(str(popup_path)):
        raise AssertionError(f"浮窗截图保存失败：{popup_path}")
    paths.append(popup_path)
    win_geom = WINDOW.frameGeometry()
    pop_geom = popup.frameGeometry()
    # 只截取浮窗周围一小块窗口区域并合成，避免高缩放下整窗像素图占用过大内存
    crop = win_geom.intersected(pop_geom.adjusted(-140, -140, 140, 140))
    if crop.isEmpty():
        crop = win_geom.intersected(pop_geom)
    if crop.isEmpty():
        crop = win_geom
    region = crop.united(pop_geom)
    ratio = float(WINDOW.devicePixelRatioF() or 1.0)
    canvas = QtGui.QPixmap(int(max(1, region.width() * ratio)), int(max(1, region.height() * ratio)))
    canvas.setDevicePixelRatio(ratio)
    canvas.fill(QtGui.QColor("#202124"))
    painter = QtGui.QPainter(canvas)
    local = crop.translated(-win_geom.topLeft())
    if local.width() > 0 and local.height() > 0 and win_geom.contains(crop):
        painter.drawPixmap(crop.topLeft() - region.topLeft(), WINDOW.grab(local))
    painter.drawPixmap(pop_geom.topLeft() - region.topLeft(), popup.grab())
    painter.end()
    combo_path = OUT_DIR / (name_base + ".png")
    if not canvas.save(str(combo_path)):
        raise AssertionError(f"合成截图保存失败：{combo_path}")
    paths.insert(0, combo_path)
    return paths, trust


def popup_geometry_ok(popup, label):
    detail = {"label": label}
    if popup is None:
        detail["error"] = "popup None"
        return False, detail
    detail["visible"] = bool(popup.isVisible())
    detail["object_name"] = str(popup.objectName())
    detail["accessible_name"] = str(popup.accessibleName())
    detail["geometry"] = [int(popup.x()), int(popup.y()), int(popup.width()), int(popup.height())]
    detail["size_hint"] = [int(popup.sizeHint().width()), int(popup.sizeHint().height())]
    if not popup.isVisible():
        detail["error"] = "popup not visible"
        return False, detail
    center = popup.frameGeometry().center()
    screen = QtWidgets.QApplication.screenAt(center) or QtWidgets.QApplication.primaryScreen()
    if screen is not None:
        area = screen.availableGeometry()
        detail["available_screen"] = [int(area.x()), int(area.y()), int(area.width()), int(area.height())]
        inside = area.contains(popup.frameGeometry())
        detail["inside_screen"] = bool(inside)
    else:
        detail["inside_screen"] = False
    # 所有可见输入/按钮/拖动手柄都要落在浮框自身矩形内
    overflow = []
    for child in popup.findChildren(QtWidgets.QWidget):
        try:
            if not child.isVisible():
                continue
            if type(child).__name__ not in ("QLineEdit", "QToolButton", "QPushButton", "QLabel", "_GripHandle"):
                continue
            top_left = child.mapTo(popup, QtCore.QPoint(0, 0))
            rect = QtCore.QRect(top_left, child.size())
            if not QtCore.QRect(0, 0, popup.width(), popup.height()).contains(rect):
                overflow.append({
                    "class": type(child).__name__,
                    "rect": [rect.x(), rect.y(), rect.width(), rect.height()],
                })
        except Exception:
            continue
    detail["child_overflow"] = overflow
    detail["ok"] = bool(detail["inside_screen"] and not overflow and popup.width() > 10 and popup.height() > 10)
    return bool(detail["ok"]), detail


# --------------------------------------------------------------------------- 环境启动
def configure_environment():
    global OUT_DIR, DATA_PATH, MODE
    parser = argparse.ArgumentParser(description="BandScope 路径页与 1D 页定标真实窗口验收")
    parser.add_argument("data", nargs="?", type=Path, default=REPO_ROOT / ".local/data/WSe2_step.npz")
    parser.add_argument("--output-dir", type=Path, default=REPO_ROOT / ".local/outputs/path-and-1d-calibration")
    parser.add_argument("--mode", choices=("main", "curves", "scale150"), default="main")
    parser.add_argument("--no-spawn-scale", action="store_true")
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error(f"数据文件不存在：{args.data}")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    OUT_DIR = args.output_dir.resolve()
    DATA_PATH = args.data.resolve()
    MODE = args.mode
    MODE = str(args.mode)
    os.environ["QT_QPA_PLATFORM"] = "windows" if sys.platform == "win32" else "xcb"
    os.environ["MPLBACKEND"] = "Agg"
    if MODE == "scale150":
        os.environ["QT_SCALE_FACTOR"] = "1.5"
    else:
        os.environ.setdefault("QT_SCALE_FACTOR", "1")
    STATE["args"] = args
    STATE["requested_scale_factor"] = os.environ.get("QT_SCALE_FACTOR")
    from bandscope.kernel.bootstrap import configure_qt_high_dpi, configure_qt_plugin_path
    configure_qt_high_dpi()
    configure_qt_plugin_path()
    warnings.filterwarnings("ignore", message="Glyph .* missing from font")
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    return args


def boot(args):
    global APP, WINDOW, RUNTIME, QT, QtCore, QtGui, QtWidgets, QtTest
    mode = str(args.mode)
    import PyQt5.QtCore as _QtCore
    import PyQt5.QtGui as _QtGui
    import PyQt5.QtTest as _QtTest
    import PyQt5.QtWidgets as _QtWidgets
    QtCore, QtGui, QtTest, QtWidgets = _QtCore, _QtGui, _QtTest, _QtWidgets
    QT = _QtCore.Qt
    APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv[:1])
    from bandscope.kernel.lifecycle import KernelRuntime
    from bandscope.contracts.services import CORE_SHELL, CORE_DATA, CORE_WORKSPACE, CORE_CANVAS
    stamp = time.strftime("%Y%m%d-%H%M%S")
    iso_root = OUT_DIR / "isolated" / f"{mode}-{stamp}-{os.getpid()}"
    data_root = iso_root / "data_root"
    settings = data_root / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    (settings / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(iso_root / "derived")}), encoding="utf-8"
    )
    RUNTIME = KernelRuntime(data_root=data_root)
    receipt = RUNTIME.boot()
    if not bool(getattr(receipt, "ok", False)):
        raise RuntimeError(f"内核启动失败：{getattr(receipt, 'to_dict', lambda: receipt)()}")
    try:
        from datetime import datetime as _dt, timezone as _tz
        from bandscope.builtin.updates.service import LAST_CHECK_SETTING
        updates_plugin = RUNTIME.active_instance("builtin.updates").plugin
        store = getattr(updates_plugin.service, "_settings", None)
        if store is not None:
            store.setValue(LAST_CHECK_SETTING, _dt.now(_tz.utc).isoformat().replace("+00:00", "Z"))
    except Exception:
        pass
    shell = RUNTIME.services.lookup(CORE_SHELL)
    data = RUNTIME.services.lookup(CORE_DATA)
    ws = RUNTIME.services.lookup(CORE_WORKSPACE)
    canvas = RUNTIME.services.lookup(CORE_CANVAS)
    if shell is None or data is None or ws is None or canvas is None:
        raise RuntimeError("核心服务缺失")
    STATE.update({"shell": shell, "data": data, "ws": ws, "canvas": canvas, "iso_root": iso_root})
    WINDOW = shell._ensure_window_raw()
    if WINDOW is None:
        raise RuntimeError("无法创建主窗口")
    WINDOW.resize(1480, 900)
    WINDOW.show()
    WINDOW.raise_()
    WINDOW.activateWindow()
    pump(0.8)
    try:
        startup_wait = float(os.environ.get("BANDSCOPE_VERIFY_STARTUP_WAIT", "8"))
    except Exception:
        startup_wait = 8.0
    startup_trust = ensure_trusted("startup", timeout=startup_wait)
    STATE["startup_trust"] = startup_trust
    log_line(f"[trust] startup ok={startup_trust.get('ok')} attempts={startup_trust.get('attempts')} idle={startup_trust.get('idle_ms')} fg={startup_trust.get('foreground', {}).get('foreground_pid')} app={startup_trust.get('foreground', {}).get('app_pid')}")
    return args


def load_source_via_ui(path, display_name=None):
    shell = STATE["shell"]
    kwargs = {"path": str(path)}
    if display_name:
        kwargs["display_name"] = str(display_name)
    receipt = shell.execute_command("builtin.data.load_source", **kwargs)
    ok = bool(getattr(receipt, "ok", False))
    if not ok:
        raise RuntimeError(f"加载数据源失败：{getattr(receipt, 'message', receipt)}")
    pump(0.5)
    # 等待自动主页与视图
    wait_until(lambda: STATE["ws"].active_page() is not None and STATE["ws"].active_page().page_kind == "builtin:home" and STATE["ws"].active_view() is not None, 30.0)
    pump(1.2)
    sid = str(STATE["ws"].active_source_id() or "")
    return sid, STATE["ws"].active_page(), STATE["ws"].active_view()


def active_snapshot(view_id=None):
    vid = str(view_id or active_view_id())
    if not vid:
        return None
    try:
        return STATE["canvas"].capture_view_snapshot(vid)
    except Exception:
        return None


def wait_snapshot_ready(view_id, timeout=15.0):
    return wait_until(lambda: active_snapshot(view_id) is not None, timeout)


def cal_plugin_and_controller():
    plugin = RUNTIME.active_instance("builtin.calibration").plugin
    return plugin, plugin.runtime.slice_controller


def sa_plugin_runtime():
    return RUNTIME.active_instance("builtin.spectral_analysis").plugin.runtime


def curve_service():
    from bandscope.contracts.services import CORE_SHELL as _CS
    # 服务通过上下文 get_service 暴露；直接从插件上下文或全局服务表查找
    ctx = TEXT.get("cal_ctx") if isinstance(TEXT, dict) else None
    return None


TEXT = {}


def get_curve_service():
    # 通过 calibration runtime 的 ctx 查找公开服务（与定标工具读取口径一致）
    cal_plugin = RUNTIME.active_instance("builtin.calibration").plugin
    rt = cal_plugin.runtime
    ctx = getattr(rt, "_ctx", None)
    if ctx is not None and callable(getattr(ctx, "get_service", None)):
        svc = ctx.get_service("builtin.spectral_analysis.curve_pages", required=False)
        if svc is not None:
            return svc
    try:
        entry = RUNTIME.services.entry("builtin.spectral_analysis.curve_pages")
        if entry is not None:
            return RUNTIME.services.lookup("builtin.spectral_analysis.curve_pages")
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------- A：路径切片页
def click_xy_and_create_path():
    """在真实窗口中经按钮与右键菜单创建路径切片页。"""
    home = STATE["ws"].active_page()
    if home is None or home.page_kind != "builtin:home":
        raise AssertionError("当前不是主页，无法创建 XY 切片")
    xy_btn = find_button_flexible(obj_name="slicing_slice_xy_button", timeout=4.0)
    if xy_btn is None:
        raise AssertionError("找不到 XY 切片按钮")
    click_widget(xy_btn, "XY")
    if not wait_until(lambda: active_page_id() and get_page(active_page_id()).page_kind == "builtin:axis_integral", 12.0):
        raise AssertionError("点击 XY 未创建轴切片页")
    pump(1.2)
    xy_page_id = active_page_id()
    xy_view_id = active_view_id()
    # 等快照
    if not wait_snapshot_ready(xy_view_id, 15.0):
        raise AssertionError("XY 切片渲染快照未就绪")
    snap = active_snapshot(xy_view_id)
    path_btn = find_button_flexible(obj_name="slicing_path_button", timeout=4.0)
    if path_btn is None:
        raise AssertionError("找不到折线路径切片按钮")
    click_widget(path_btn, "路径工具")
    if not wait_until(lambda: STATE["canvas"].active_tool(xy_view_id) is not None, 8.0):
        raise AssertionError("路径选点工具未激活")
    import numpy as np
    ax0 = np.asarray(snap.axes[0].values, dtype=np.float64)
    ax1 = np.asarray(snap.axes[1].values, dtype=np.float64)
    pts = [
        (float(ax0[int(ax0.size * 0.1)]), float(ax1[int(ax1.size * 0.1)])),
        (float(ax0[int(ax0.size * 0.9)]), float(ax1[int(ax1.size * 0.1)])),
        (float(ax0[int(ax0.size * 0.9)]), float(ax1[int(ax1.size * 0.9)])),
        (float(ax0[int(ax0.size * 0.1)]), float(ax1[int(ax1.size * 0.9)])),
    ]
    widget, kind = view_event_widget(xy_view_id)
    for x, y in pts:
        vp = map_data_to_viewport(xy_view_id, x, y)
        if vp is None:
            raise AssertionError("XY 节点无法映射视口")
        QtTest.QTest.mouseClick(
            widget, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier,
            QtCore.QPoint(int(round(vp[0])), int(round(vp[1]))),
        )
        pump(0.12)
    ok_draft = wait_until(lambda: len((page_params(xy_page_id).get("_path_draft") or ())) >= 4, 8.0)
    if not ok_draft:
        raise AssertionError(f"路径选点未写入草稿：{page_params(xy_page_id).get('_path_draft')}")
    # 右键菜单 -> 生成路径切片
    vp = map_data_to_viewport(xy_view_id, pts[1][0], pts[1][1])
    chosen = {"done": False}

    def pick_menu():
        popup = QtWidgets.QApplication.activePopupWidget()
        if isinstance(popup, QtWidgets.QMenu):
            action = None
            for act in popup.actions():
                if act.text() == "生成路径切片":
                    action = act
                    break
            if action is not None:
                chosen["done"] = True
                action.trigger()
            popup.close()

    QtCore.QTimer.singleShot(350, pick_menu)
    QtTest.QTest.mouseClick(
        widget, QtCore.Qt.RightButton, QtCore.Qt.NoModifier,
        QtCore.QPoint(int(round(vp[0])), int(round(vp[1]))),
    )
    pump(0.8)
    ok_page = wait_until(
        lambda: active_page_id() and get_page(active_page_id()).page_kind == "builtin:path_slice", 12.0
    )
    if not ok_page:
        raise AssertionError(f"右键菜单未生成路径切片页（菜单触发={chosen['done']}）")
    pump(1.5)
    path_page_id = active_page_id()
    path_view_id = active_view_id()
    wait_snapshot_ready(path_view_id, 15.0)
    return {
        "xy_page_id": xy_page_id,
        "xy_view_id": xy_view_id,
        "path_page_id": path_page_id,
        "path_view_id": path_view_id,
    }


def phase_a():
    log_line("=== 阶段 A：路径切片结果页 ===")
    import numpy as np
    from bandscope.builtin.calibration.slice_geometry import PATH_AXIS_DISABLED_REASON
    from bandscope.builtin.calibration import snapshot as snapshot_lib

    # 创建路径页（真实 UI）
    try:
        pages = click_xy_and_create_path()
    except Exception as exc:
        record("A0", "创建路径切片结果页", "真实鼠标点击 XY 切片、路径工具、画布节点与右键菜单", False, repr(exc))
        return
    path_page_id = pages["path_page_id"]
    path_view_id = pages["path_view_id"]
    xy_view_id = pages["xy_view_id"]
    # 保持路径页与 XY 页视图，关闭主页视图
    close_views_except([pages["xy_page_id"], path_page_id])
    # 激活路径页
    STATE["ws"].activate_page(path_page_id)
    pump(0.8)
    path_view_id = active_view_id()

    # 同源见证页：复制一个路径页（同源同页型，未激活），用于核对来源同步
    witness = {"page_id": None, "view_id": None}
    try:
        dup = STATE["ws"].duplicate_page(path_page_id, open_view=True, activate=False)
        if getattr(dup, "ok", False):
            witness["page_id"] = str(dup.page_id)
            witness["view_id"] = str(getattr(dup, "view_id", "") or "")
        STATE["ws"].activate_page(path_page_id)
        pump(0.6)
        path_view_id = active_view_id()
    except Exception as exc:
        log_line(f"[warn] 复制同源见证页失败：{exc!r}")

    # A1：切片定标按钮出现
    spec_a1 = [("A1", "路径页出现切片定标按钮", "悬浮工具栏真实控件检查 + 截图")]
    trusted, trust = gate(spec_a1, "A1")
    if trusted:
        cal_btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=4.0)
        shot, _ = capture_window("A1_path_page_calibration_button.png")
        ok = (
            cal_btn is not None
            and cal_btn.isVisible()
            and cal_btn.accessibleName() == "切片定标"
            and str(cal_btn.text()) == ""
            and cal_btn.isCheckable()
        )
        detail = {
            "visible": bool(cal_btn.isVisible()) if cal_btn is not None else False,
            "accessible_name": cal_btn.accessibleName() if cal_btn is not None else None,
            "text": str(cal_btn.text()) if cal_btn is not None else None,
            "checkable": bool(cal_btn.isCheckable()) if cal_btn is not None else False,
        }
        check("A1", "路径页出现切片定标按钮（无文字图标按钮，无障碍名「切片定标」）",
              "真实窗口控件检查 + 窗口截图", ok, detail, evidence=[shot])

    # A2/A3：激活定标、切轴禁用提示、三线定能量写回来源
    spec_a2 = [
        ("A2.1", "路径页定标工具进入三线模式且只启用纵轴", "真实鼠标点击定标按钮，读取会话状态与浮框"),
        ("A2.2", "横轴切轴按钮禁用并带原因提示，点击不切换", "真实鼠标点击禁用的切轴按钮，检查 tooltip/状态"),
    ]
    trusted, trust = gate(spec_a2, "A2")
    cal_ok = False
    a2_gated_out = not trusted
    if trusted:
        cal_btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=4.0)
        if cal_btn is None:
            check("A2.1", "路径页定标工具进入三线模式", "真实鼠标点击定标按钮", False, "找不到定标按钮")
        else:
            click_widget(cal_btn, "切片定标")
            plg, ctrl = cal_plugin_and_controller()
            TEXT["cal_plugin"] = plg
            TEXT["cal_ctrl"] = ctrl
            ready = wait_until(lambda: ctrl.session is not None and ctrl.session.view_id == path_view_id, 8.0)
            pump(0.5)
            session = ctrl.session
            ctx = getattr(session, "context", None) if session is not None else None
            ok1 = bool(
                ready and session is not None
                and str(session.mode) == "three_line"
                and str(session.active_axis) == "v"
                and ctx is not None
                and ctx.plane == "path"
                and bool(ctx.v_enabled) and not bool(ctx.h_enabled)
                and ctx.h_disabled_reason == PATH_AXIS_DISABLED_REASON
            )
            sp = getattr(ctrl, "spacing_popup", None)
            zp = getattr(ctrl, "zero_popup", None)
            handles = handle_map(path_view_id) if ready else {}
            handle_ok = all(k in handles for k in ("cal:l1", "cal:l2", "cal:zero_line"))
            shot_paths = []
            if sp is not None and zp is not None:
                sp_ok, sp_detail = popup_geometry_ok(sp, "spacing")
                zp_ok, zp_detail = popup_geometry_ok(zp, "zero")
                combo, _ = capture_popup_combo(sp, "A2_path_calibration_popups")
                shot_paths = list(combo) + list(_popup_shots(zp, "A2_path_zero_popup"))
            else:
                sp_ok = zp_ok = False
                sp_detail = zp_detail = {"error": "popup missing"}
            cal_ok = bool(ok1 and handle_ok and sp_ok and zp_ok)
            check("A2.1", "路径页定标工具进入三线模式，纵轴启用、横轴禁用，三线手柄存在",
                  "真实鼠标点击定标按钮；读取会话上下文、叠加层手柄与浮框几何",
                  cal_ok,
                  {"session_ready": ready, "mode": str(getattr(session, "mode", "")), "active_axis": str(getattr(session, "active_axis", "")),
                   "plane": getattr(ctx, "plane", None), "h_enabled": getattr(ctx, "h_enabled", None),
                   "v_enabled": getattr(ctx, "v_enabled", None), "h_disabled_reason": getattr(ctx, "h_disabled_reason", None),
                   "handles": sorted(handles), "spacing_popup": sp_detail, "zero_popup": zp_detail},
                  evidence=shot_paths)
            if sp is not None:
                toggle = sp.axis_toggle_button
                tip = str(toggle.toolTip() or "")
                disabled = bool(toggle.isVisible() and not toggle.isEnabled())
                tip_ok = (PATH_AXIS_DISABLED_REASON[:12] in tip) or ("横轴已禁用" in tip)
                before_axis = str(session.active_axis) if session is not None else ""
                # 真实鼠标尝试点击禁用的切轴按钮
                QtTest.QTest.mouseClick(toggle, QtCore.Qt.LeftButton, QtCore.Qt.NoModifier, toggle.rect().center())
                pump(0.25)
                after_axis = str(ctrl.session.active_axis) if ctrl.session is not None else ""
                check("A2.2", "横轴切轴按钮禁用并带原因提示，点击不切换",
                      "读取按钮 enabled/tooltip，真实鼠标点击后核对活动轴不变",
                      bool(disabled and tip_ok and before_axis == "v" and after_axis == "v"),
                      {"toggle_visible": bool(toggle.isVisible()), "toggle_enabled": bool(toggle.isEnabled()),
                       "tooltip": tip, "active_axis_before": before_axis, "active_axis_after": after_axis})

    # A3：间距与零点确认
    spec_a3 = [
        ("A3.1", "路径页三线拖动定间距并写回来源", "真实鼠标拖动手柄 + 真实键盘输入 + 点击确认；核对来源 E 轴数值"),
        ("A3.2", "路径页三线零点写回来源", "真实鼠标拖动手柄 + 点击确认；核对来源 E 轴数值"),
        ("A3.3", "路径页定标后同源页面 E 轴同步", "经画布快照与工作区同源副本页核对 E 轴"),
    ]
    if not cal_ok:
        if a2_gated_out:
            for iid, item, method in spec_a3:
                unverified(iid, item, method, "窗口未处于前台或被遮挡，未执行 A3")
        else:
            for iid, item, method in spec_a3:
                check(iid, item, method, False, "定标工具未成功激活，无法继续 A3")
        return
    plg = TEXT["cal_plugin"]
    ctrl = TEXT["cal_ctrl"]
    session = ctrl.session
    ctx = session.context
    sp = ctrl.spacing_popup
    zp = ctrl.zero_popup
    sid = STATE["ws"].active_source_id()
    E_before = source_axis_values(sid)
    # 拖 l1 / l2 到来源序号 20 / 60（路径页显示全集 E 0..199）
    target_l1, target_l2 = 20.0, 60.0
    h_mid = 0.5 * (float(ctx.h_range[0]) + float(ctx.h_range[1]))
    d1 = ctx.source_index_to_display_data(h_mid, target_l1)
    d2 = ctx.source_index_to_display_data(h_mid, target_l2)
    drag1 = drag_handle_to(path_view_id, "cal:l1", (float(d1[0]), float(d1[1])))
    drag2 = drag_handle_to(path_view_id, "cal:l2", (float(d2[0]), float(d2[1])))
    pump(0.3)
    draft = session.current_line_draft()
    l1_actual = float(draft.l1_src)
    l2_actual = float(draft.l2_src)
    drag_ok = abs(l1_actual - target_l1) < 1.5 and abs(l2_actual - target_l2) < 1.5
    # 真实键盘输入间距 5.0
    type_into_edit(sp.distance_edit, "5.0")
    typed_ok = str(draft.distance_text) == "5.0"
    sp_paths, _ = capture_popup_combo(sp, "A3_path_spacing_ready")
    # 记录确认前参数
    unit_text = str(draft.unit_text or "")
    confirmed_zero = float(draft.confirmed_zero_src)
    expected_coords, _units, _meta = snapshot_lib.slice_spacing_single_axis(
        E_before, l1_actual, l2_actual, 5.0, unit=unit_text, role="E", zero_index=confirmed_zero
    )
    expected_E1 = np.asarray(expected_coords["E"], dtype=np.float64)
    click_widget(sp.confirm_button, "确定间距")
    pump(0.5)
    source_synced = wait_until(lambda: np.allclose(source_axis_values(sid), expected_E1, rtol=0.0, atol=1e-6), 10.0)
    E_after_sp = source_axis_values(sid)
    # 路径页与同源副本页快照 E 轴
    pump(1.0)

    def path_axis_synced(view_id, expected):
        snap = active_snapshot(view_id)
        if snap is None or len(snap.axes) < 2:
            return False, None
        vals = np.asarray(snap.axes[1].values, dtype=np.float64)
        return is_contiguous_subrange(vals, expected, tol=1e-5), vals

    wait_until(lambda: path_axis_synced(path_view_id, expected_E1)[0], 8.0)
    path_ok1, path_vals1 = path_axis_synced(path_view_id, expected_E1)
    witness_ok1 = None
    witness_vals1 = None
    if witness["page_id"]:
        wviews = views_for_page(witness["page_id"])
        if wviews:
            witness["view_id"] = str(wviews[0].view_id)
            okw = wait_until(lambda: path_axis_synced(witness["view_id"], expected_E1)[0], 8.0)
            witness_ok1, witness_vals1 = path_axis_synced(witness["view_id"], expected_E1)
        else:
            witness_ok1 = False
    popup_closed = not sp.isVisible()
    shot_after, _ = capture_window("A3_path_after_spacing.png")
    check("A3.1", "路径页三线拖定间距并写回来源数据体 E 轴",
          "真实鼠标拖动 cal:l1/cal:l2 + 键盘输入目标间距 5.0 + 点击确定；数值核对来源 E 轴",
          bool(drag_ok and typed_ok and source_synced and popup_closed and path_ok1),
          {"targets": [target_l1, target_l2], "l1_src": l1_actual, "l2_src": l2_actual,
           "distance_text": str(draft.distance_text), "unit_text": unit_text,
           "zero_index_anchor": confirmed_zero,
           "expected_E_head": [float(v) for v in expected_E1[:3]],
           "source_E_head": [float(v) for v in E_after_sp[:3]],
           "source_matches": bool(source_synced), "spacing_popup_closed": bool(popup_closed),
           "path_page_axis_synced": bool(path_ok1),
           "path_page_axis_head": None if path_vals1 is None else [float(v) for v in path_vals1[:3]],
           "drag_l1": drag1, "drag_l2": drag2},
          evidence=shot_paths + ([shot_after] if shot_after else []))

    # 零点：实时刷新上下文后拖 zero_line 到来源序号 40
    session = ctrl.session
    ctx2 = session.context
    target_zero = 40.0
    h_mid2 = 0.5 * (float(ctx2.h_range[0]) + float(ctx2.h_range[1]))
    dzero = ctx2.source_index_to_display_data(h_mid2, target_zero)
    try:
        drag3 = drag_handle_to(path_view_id, "cal:zero_line", (float(dzero[0]), float(dzero[1])))
    except Exception as exc:
        drag3 = {"error": repr(exc)}
    pump(0.3)
    draft2 = session.current_line_draft()
    zero_actual = float(draft2.zero_src)
    expected_zero_coords, _u2, _m2 = snapshot_lib.slice_zero_single_axis(
        E_after_sp, zero_actual, role="E", unit=str(ctx2.h_unit or "")
    )
    expected_E2 = np.asarray(expected_zero_coords["E"], dtype=np.float64)
    zp_paths, _ = capture_popup_combo(zp, "A3_path_zero_ready")
    click_widget(zp.confirm_button, "确定零点")
    pump(0.5)
    zero_synced = wait_until(lambda: np.allclose(source_axis_values(sid), expected_E2, rtol=0.0, atol=1e-6), 10.0)
    E_after_zero = source_axis_values(sid)
    pump(1.0)
    path_ok2, path_vals2 = path_axis_synced(path_view_id, expected_E2)
    ok_wait2 = wait_until(lambda: path_axis_synced(path_view_id, expected_E2)[0], 8.0)
    path_ok2, path_vals2 = path_axis_synced(path_view_id, expected_E2)
    witness_ok2 = None
    if witness["page_id"] and witness["view_id"]:
        wait_until(lambda: path_axis_synced(witness["view_id"], expected_E2)[0], 8.0)
        witness_ok2, _wv = path_axis_synced(witness["view_id"], expected_E2)
    check("A3.2", "路径页三线零点写回来源数据体 E 轴",
          "真实鼠标拖动 cal:zero_line + 点击确定零点；数值核对来源 E 轴（零点落在目标采样）",
          bool(abs(zero_actual - target_zero) < 1.5 and zero_synced and not zp.isVisible() and path_ok2),
          {"target_index": target_zero, "zero_src": zero_actual,
           "source_matches": bool(zero_synced),
           "source_E_at_zero_index": float(E_after_zero[int(round(zero_actual))]),
           "expected_E_head": [float(v) for v in expected_E2[:3]],
           "source_E_head": [float(v) for v in E_after_zero[:3]],
           "path_page_axis_synced": bool(path_ok2),
           "zero_popup_closed": bool(not zp.isVisible()),
           "drag": drag3},
          evidence=zp_paths)
    check("A3.3", "路径页定标后来源与同源页面 E 轴同步",
          "核对路径页与工作区同源副本页的渲染快照 E 轴均跟随来源新 E 轴",
          bool(path_ok1 and path_ok2 and (witness_ok1 is not False) and (witness_ok2 is not False)
               and (witness_ok2 is True if witness["page_id"] else True)),
          {"path_after_spacing": bool(path_ok1), "path_after_zero": bool(path_ok2),
           "witness_page": witness["page_id"], "witness_after_spacing": witness_ok1,
           "witness_after_zero": witness_ok2},
          evidence=[shot_after] if shot_after else [])

    # A4：裁剪、置空、框选
    phase_a_crop_blank_select(path_page_id, path_view_id)


def _popup_shots(popup, name_base):
    trust = ensure_trusted("capture:" + name_base)
    if not trust.get("ok") or popup is None:
        return []
    path = OUT_DIR / (name_base + "_popup.png")
    try:
        if popup.grab().save(str(path)):
            return [path]
    except Exception:
        pass
    return []


def phase_a_crop_blank_select(path_page_id, path_view_id):
    import numpy as np
    from bandscope.ui import theme
    log_line("--- 路径页裁剪/置空/框选 ---")
    # 确保在路径页
    STATE["ws"].activate_page(path_page_id)
    pump(0.8)
    path_view_id = active_view_id()

    # A4.1 裁剪与框选按钮可用
    spec = [("A4.1", "路径页「裁剪」「框选范围」按钮可用", "真实窗口按钮状态检查 + 真实点击")]
    trusted, _ = gate(spec, "A4.1")
    if not trusted:
        pass
    else:
        crop_btn = find_button_flexible(obj_name="crop_selection_crop_button", accessible_name="裁剪", timeout=4.0)
        sel_btn = find_button_flexible(obj_name="crop_selection_selection_button", accessible_name="框选范围", timeout=4.0)
        both_enabled = bool(crop_btn is not None and sel_btn is not None and crop_btn.isEnabled() and sel_btn.isEnabled())
        check("A4.1", "路径页「裁剪」「框选范围」按钮出现且可用",
              "读取悬浮工具栏按钮 enabled 状态 + 截图",
              both_enabled,
              {"crop": {"found": crop_btn is not None, "enabled": bool(crop_btn.isEnabled()) if crop_btn is not None else None},
               "selection": {"found": sel_btn is not None, "enabled": bool(sel_btn.isEnabled()) if sel_btn is not None else False}},
              evidence=[capture_window("A4_path_toolbar.png")[0]])

    # 裁剪工具 + 置空
    spec = [
        ("A4.2", "路径页打开裁剪浮窗并执行置空，新子页聚焦", "真实鼠标点击裁剪按钮与浮窗「置空」；核对工作区活动页与父子关系"),
        ("A4.3", "置空区域数据为 NaN 且截图显示为画布背景色", "读取渲染快照数组 NaN 区域 + 读取截图 PNG 像素与画布背景色比对"),
        ("A4.4", "路径页裁剪生成新子页并聚焦", "真实鼠标点击「裁剪」；核对活动页、父页与参数"),
        ("A4.5", "路径页框选工具可用并新建 Z1 盒框", "真实鼠标点击「框选范围」与「新增框选范围」；核对框选条目与采样序号锚"),
    ]
    trusted, _ = gate([spec[0], spec[1]], "A4.2")
    blank_ok = False
    erase_page_id = None
    erase_view_id = None
    if trusted:
        crop_btn = find_button_flexible(obj_name="crop_selection_crop_button", accessible_name="裁剪", timeout=4.0)
        click_widget(crop_btn, "裁剪")
        mgr = RUNTIME.active_instance("builtin.crop_selection").plugin._manager
        crop_ctrl = mgr.crop_controller
        popup = crop_ctrl.popup
        opened = wait_until(lambda: bool(crop_ctrl.enabled and popup.isVisible()), 6.0)
        pump(0.3)
        selection = crop_ctrl.selection
        popup_ok, popup_detail = popup_geometry_ok(popup, "crop_popup")
        crop_shot, _ = capture_popup_combo(popup, "A4_crop_popup")
        check("A4.2a", "路径页裁剪浮窗打开且草稿存在",
              "真实鼠标点击「裁剪」按钮；核对浮窗标题、按钮与选区几何",
              bool(opened and selection is not None and popup.title_label.text() == "裁剪范围"
                   and popup.crop_button.text() == "裁剪" and popup.erase_button.text() == "置空"
                   and getattr(selection, "logical_bounds", None) is not None),
              {"opened": opened, "title": popup.title_label.text(),
               "buttons": [popup.crop_button.text(), popup.erase_button.text()],
               "selection_axes": list(getattr(selection, "axes", ()) or ()),
               "logical_bounds": getattr(selection, "logical_bounds", None),
               "bounds": list(getattr(selection, "bounds", ()) or ()),
               "popup": popup_detail},
              evidence=crop_shot)
        before_count = len(STATE["ws"].list_pages())
        # 点击置空
        click_widget(popup.erase_button, "置空")
        new_page_ok = wait_until(lambda: active_page_id() and active_page_id() != path_page_id and get_page(active_page_id()).parent_page_id == path_page_id, 10.0)
        pump(1.2)
        if new_page_ok:
            erase_page_id = active_page_id()
            erase_view_id = active_view_id()
            erase_page = get_page(erase_page_id)
            erase_params = page_params(erase_page_id)
            focused = (active_page_id() == erase_page_id and active_view_id() == erase_view_id)
            check("A4.2", "路径页置空生成新子页并立即聚焦",
                  "真实鼠标点击浮窗「置空」；核对新页面类型、标题、父子关系、活动页与焦点",
                  bool(str(erase_page.page_kind) == "builtin:path_slice"
                       and str(erase_page.title).startswith("置空 - ")
                       and focused and not crop_btn.isChecked() and not crop_ctrl.enabled and not popup.isVisible()
                       and len(STATE["ws"].list_pages()) > before_count),
                  {"source_page": path_page_id, "new_page": erase_page_id, "title": erase_page.title,
                   "parent_page_id": erase_page.parent_page_id, "active_page": active_page_id(),
                   "crop_exited": bool(not crop_ctrl.enabled and not popup.isVisible()),
                   "crop_regions": erase_params.get("crop_regions")},
                  evidence=[capture_window("A4_after_erase.png")[0]])
            # A4.3 数据 NaN 与像素
            blank_ok = verify_blank_page(erase_page_id, erase_view_id, erase_params)
        else:
            check("A4.2", "路径页置空生成新子页并聚焦", "真实鼠标点击「置空」", False,
                  {"error": "未生成置空子页或未聚焦", "active_page": active_page_id()},
                  evidence=[capture_window("A4_erase_failed.png")[0]])
            check("A4.3", "置空区域数据为 NaN 且截图显示为画布背景色", "数据/像素核对", False, "置空子页未生成")
    else:
        check("A4.2", "路径页置空生成新子页并聚焦", "真实鼠标点击「置空」", False, "窗口不可信")
        check("A4.3", "置空区域数据为 NaN 且截图显示为画布背景色", "数据/像素核对", False, "窗口不可信")

    # A4.4 裁剪：回到路径页再裁剪
    trusted, _ = gate([spec[2]], "A4.4")
    if trusted:
        STATE["ws"].activate_page(path_page_id)
        pump(0.8)
        crop_btn = find_button_flexible(obj_name="crop_selection_crop_button", accessible_name="裁剪", timeout=4.0)
        if crop_btn is not None:
            click_widget(crop_btn, "裁剪")
            mgr = RUNTIME.active_instance("builtin.crop_selection").plugin._manager
            crop_ctrl = mgr.crop_controller
            popup = crop_ctrl.popup
            opened = wait_until(lambda: bool(crop_ctrl.enabled and popup.isVisible() and crop_ctrl.selection is not None), 6.0)
            pump(0.3)
            click_widget(popup.crop_button, "裁剪")
            new_ok = wait_until(lambda: active_page_id() and active_page_id() != path_page_id and get_page(active_page_id()).parent_page_id == path_page_id, 10.0)
            pump(1.0)
            if new_ok:
                crop_page_id = active_page_id()
                crop_page = get_page(crop_page_id)
                crop_params = page_params(crop_page_id)
                crop_parent = crop_page.parent_page_id
                crop_focused = bool(active_page_id() == crop_page_id and active_view_id() == views_for_page(crop_page_id)[0].view_id if views_for_page(crop_page_id) else False)
                shot_crop, _ = capture_window("A4_after_crop.png")
                check("A4.4", "路径页裁剪生成新子页并立即聚焦",
                      "真实鼠标点击「裁剪」与浮窗「裁剪」；核对新页标题、父子关系、活动页与焦点",
                      bool(str(crop_page.page_kind) == "builtin:path_slice"
                           and str(crop_page.title).startswith("裁剪 - ")
                           and crop_parent == path_page_id and crop_focused
                           and not crop_ctrl.enabled and not popup.isVisible()),
                      {"source_page": path_page_id, "new_page": crop_page_id, "title": crop_page.title,
                       "parent_page_id": crop_parent, "active_page": active_page_id(),
                       "crop_regions": crop_params.get("crop_regions")},
                      evidence=[shot_crop])
            else:
                check("A4.4", "路径页裁剪生成新子页并立即聚焦", "真实鼠标点击「裁剪」", False,
                      {"opened": opened, "active_page": active_page_id()})
        else:
            check("A4.4", "路径页裁剪生成新子页并立即聚焦", "真实鼠标点击「裁剪」", False, "找不到裁剪按钮")
    else:
        check("A4.4", "路径页裁剪生成新子页并聚焦", "真实鼠标点击「裁剪」", False, "窗口不可信")

    # A4.5 框选
    trusted, _ = gate([spec[3]], "A4.5")
    if trusted:
        STATE["ws"].activate_page(path_page_id)
        pump(0.8)
        sel_btn = find_button_flexible(obj_name="crop_selection_selection_button", accessible_name="框选范围", timeout=4.0)
        click_widget(sel_btn, "框选范围")
        mgr = RUNTIME.active_instance("builtin.crop_selection").plugin._manager
        sel_ctrl = mgr.selection_controller
        enabled = wait_until(lambda: bool(sel_ctrl.enabled and sel_btn.isChecked()), 6.0)
        pump(0.4)
        add_btn = find_button_flexible(obj_name="crop_selection_new_region_button", accessible_name="新增框选范围", timeout=3.0)
        if add_btn is not None:
            click_widget(add_btn, "新增框选范围")
        pump(0.4)
        entries = list(sel_ctrl.entries_for_page(path_page_id))
        first = entries[0] if entries else None
        sel = getattr(first, "selection", None) if first is not None else None
        shot_sel, _ = capture_window("A4_selection_active.png")
        ok = bool(
            enabled and add_btn is not None and first is not None
            and int(getattr(first, "selection_id", 0)) == 1
            and sel is not None and str(getattr(sel, "view", "")) == "2d"
            and getattr(sel, "logical_bounds", None) is not None
            and float(getattr(sel, "rotation_angle", 0.0) or 0.0) == 0.0
        )
        check("A4.5", "路径页框选工具可用，新增 Z1 盒框以采样序号为锚",
              "真实鼠标点击「框选范围」「新增框选范围」；核对框选条目、logical_bounds 与旋转角",
              ok,
              {"enabled": enabled, "button_checked": bool(sel_btn.isChecked()),
               "entries": [int(getattr(e, "selection_id", 0)) for e in entries],
               "label": getattr(first, "label", None) if first is not None else None,
               "axes": list(getattr(sel, "axes", ()) or ()) if sel is not None else None,
               "logical_bounds": getattr(sel, "logical_bounds", None) if sel is not None else None,
               "rotation_angle": getattr(sel, "rotation_angle", None) if sel is not None else None},
              evidence=[shot_sel])
        # 关闭框选工具
        try:
            click_widget(sel_btn, "框选范围关闭")
        except Exception:
            pass
    else:
        check("A4.5", "路径页框选工具可用并新建 Z1", "真实鼠标点击", False, "窗口不可信")


def verify_blank_page(page_id, view_id, params):
    import numpy as np
    from bandscope.ui import theme
    snap = active_snapshot(view_id)
    if snap is None:
        wait_snapshot_ready(view_id, 8.0)
        snap = active_snapshot(view_id)
    array = np.asarray(snap.array, dtype=np.float64) if snap is not None else None
    meta = dict(getattr(snap, "metadata", {}) or {}) if snap is not None else {}
    regions = list(params.get("crop_regions") or ())
    erase_region = next((r for r in regions if isinstance(r, dict) and str(r.get("operation", "")) == "erase"), None)
    detail = {
        "page_id": page_id, "snapshot_shape": None if array is None else list(array.shape),
        "erase_region": erase_region, "meta_trim": [meta.get("path_k_trim"), meta.get("path_e_trim")],
    }
    if array is None or erase_region is None or snap is None:
        check("A4.3a", "置空区域数据为 NaN", "读取渲染快照数组与页面参数", False, detail)
        check("A4.3b", "置空区域像素为画布背景色", "读取截图 PNG 像素", False, "缺少快照或置空区域")
        return False
    lb = erase_region.get("logical_bounds")
    if not lb or len(lb) != 4:
        # 物理边界映射到网格序号
        bounds = erase_region.get("bounds") or []
        k_vals = np.asarray(snap.axes[0].values, dtype=np.float64)
        e_vals = np.asarray(snap.axes[1].values, dtype=np.float64)
        if len(bounds) >= 4:
            k_lo, k_hi = sorted((float(bounds[0]), float(bounds[1])))
            e_lo, e_hi = sorted((float(bounds[2]), float(bounds[3])))
            lb = [
                int(np.argmin(np.abs(k_vals - k_lo))), int(np.argmin(np.abs(k_vals - k_hi))),
                int(np.argmin(np.abs(e_vals - e_lo))), int(np.argmin(np.abs(e_vals - e_hi))),
            ]
    k_trim = meta.get("path_k_trim") or [0, int(snap.axes[0].values.size) - 1]
    e_trim = meta.get("path_e_trim") or [0, int(snap.axes[1].values.size) - 1]
    x_lo, x_up, y_lo, y_up = [int(v) for v in lb]
    # 数组按 (E, K) 存储
    col0, col1 = sorted((x_lo - int(k_trim[0]), x_up - int(k_trim[0])))
    row0, row1 = sorted((y_lo - int(e_trim[0]), y_up - int(e_trim[0])))
    col0 = max(0, min(col0, array.shape[1] - 1)); col1 = max(0, min(col1, array.shape[1] - 1))
    row0 = max(0, min(row0, array.shape[0] - 1)); row1 = max(0, min(row1, array.shape[0] - 1))
    region = array[row0:row1 + 1, col0:col1 + 1]
    nan_fraction = float(np.mean(np.isnan(region))) if region.size else 0.0
    outside = array.copy()
    outside[row0:row1 + 1, col0:col1 + 1] = np.nan
    finite_outside = int(np.sum(np.isfinite(outside)))
    data_ok = bool(region.size > 0 and nan_fraction >= 0.999 and finite_outside > 0)
    detail.update({
        "logical_bounds": [x_lo, x_up, y_lo, y_up],
        "array_region_rows_cols": [row0, row1, col0, col1],
        "region_cells": int(region.size), "nan_fraction": nan_fraction,
        "finite_outside_region": finite_outside,
    })
    check("A4.3a", "置空区域数据为 NaN（区域外仍有有效数据）",
          "读取置空子页渲染快照数组，按 crop_regions.logical_bounds 与 trim 核对 NaN",
          data_ok, detail)

    # 像素核对：保存画布截图并读取 PNG 像素
    spec_pix = [("A4.3b", "置空区域截图显示为画布背景色", "真实窗口截图 PNG 像素与主题画布背景色比对")]
    trusted, _ = gate(spec_pix, "A4.3b")
    if not trusted:
        return data_ok
    widget, kind = view_event_widget(view_id)
    trust = ensure_trusted("capture:A4_blank_canvas")
    if not trust.get("ok"):
        unverified("A4.3b", "置空区域截图显示为画布背景色", "真实窗口截图 PNG 像素比对",
                   "截图时窗口不可信：" + json.dumps(trust, ensure_ascii=False))
        return data_ok
    pixmap = widget.grab()
    shot_path = OUT_DIR / "A4_blank_canvas.png"
    if not pixmap.save(str(shot_path)):
        check("A4.3b", "置空区域截图显示为画布背景色", "保存画布截图", False, "保存 PNG 失败")
        return data_ok
    image = QtGui.QImage(str(shot_path))
    bg = QtGui.QColor(theme.CANVAS_BG)
    # 背景参照色：画布最左下角附近（避开轴）
    scale_x = float(image.width()) / max(1.0, float(widget.width()))
    scale_y = float(image.height()) / max(1.0, float(widget.height()))
    k_vals = np.asarray(snap.axes[0].values, dtype=np.float64)
    e_vals = np.asarray(snap.axes[1].values, dtype=np.float64)
    # 置空区域在显示轴上的采样点（9 点网格）
    k_fracs = (0.15, 0.35, 0.55, 0.75, 0.9)
    e_fracs = (0.2, 0.5, 0.8)
    blank_colors = []
    blank_match = 0
    blank_total = 0
    for fk in k_fracs:
        ki = int(round(col0 + (col1 - col0) * fk))
        ki = max(0, min(ki, k_vals.size - 1))
        for fe in e_fracs:
            ei = int(round(row0 + (row1 - row0) * fe))
            ei = max(0, min(ei, e_vals.size - 1))
            vp = map_data_to_viewport(view_id, float(k_vals[ki]), float(e_vals[ei]))
            if vp is None:
                continue
            px = int(round(float(vp[0]) * scale_x))
            py = int(round(float(vp[1]) * scale_y))
            if px < 0 or py < 0 or px >= image.width() or py >= image.height():
                continue
            color = image.pixelColor(px, py)
            blank_total += 1
            match = abs(color.red() - bg.red()) <= 3 and abs(color.green() - bg.green()) <= 3 and abs(color.blue() - bg.blue()) <= 3
            if match:
                blank_match += 1
            if len(blank_colors) < 12:
                blank_colors.append({"pixel": [px, py], "rgb": [color.red(), color.green(), color.blue()], "match": match})
    # 非置空参照点：在区域外找有限值格点
    nonblank = None
    finite_mask = np.isfinite(array)
    coords = np.argwhere(finite_mask)
    ref_rgb = None
    ref_diff = False
    if coords.size:
        # 取区域外一个有限值点：优先离空白中心最远的几行之一
        for row, col in coords[:: max(1, len(coords) // 25)]:
            if row0 <= row <= row1 and col0 <= col <= col1:
                continue
            vp = map_data_to_viewport(view_id, float(k_vals[col]), float(e_vals[row]))
            if vp is None:
                continue
            px = int(round(float(vp[0]) * scale_x)); py = int(round(float(vp[1]) * scale_y))
            if px < 0 or py < 0 or px >= image.width() or py >= image.height():
                continue
            c = image.pixelColor(px, py)
            if (abs(c.red() - bg.red()) > 12 or abs(c.green() - bg.green()) > 12 or abs(c.blue() - bg.blue()) > 12):
                nonblank = {"pixel": [px, py], "rgb": [c.red(), c.green(), c.blue()]}
                ref_diff = True
                break
    blank_ratio = float(blank_match) / float(blank_total) if blank_total else 0.0
    pix_ok = bool(blank_total >= 8 and blank_ratio >= 0.9 and ref_diff)
    detail_pix = {
        "background_rgb": [bg.red(), bg.green(), bg.blue()],
        "image_size": [image.width(), image.height()], "widget_size": [widget.width(), widget.height()],
        "blank_samples": blank_total, "blank_bg_match": blank_match, "blank_bg_ratio": blank_ratio,
        "sample_colors": blank_colors, "nonblank_reference": nonblank,
    }
    check("A4.3b", "置空区域截图显示为画布背景色（非置空处仍有图像）",
          "保存画布 PNG 截图并从 PNG 读取置空区域像素，与主题 CANVAS_BG 比对",
          pix_ok, detail_pix, evidence=[shot_path])
    return bool(data_ok and pix_ok)


# --------------------------------------------------------------------------- B：1D 曲线页
def axis_snapshot_bounds(source_id):
    import numpy as np
    axes = {str(a.role).upper(): np.asarray(a.values, dtype=np.float64) for a in STATE["data"].list_axes(source_id)}
    return axes


def add_3d_selection(home_view_id, x_pair, y_pair, e_pair):
    from bandscope.core.crop_model import CropSelection
    shell = STATE["shell"]
    added = shell.execute_command("builtin.crop_selection:add_selection", view_id=str(home_view_id))
    if not bool(getattr(added, "ok", False)) or not isinstance(getattr(added, "result", None), dict) or not added.result.get("ok"):
        raise RuntimeError(f"添加 3D 选区失败：{getattr(added, 'message', added)}")
    selection_id = int(added.result["selection_id"])
    mgr = RUNTIME.active_instance("builtin.crop_selection").plugin._manager
    ctrl = mgr.selection_controller
    bounds = (float(x_pair[0]), float(x_pair[1]), float(y_pair[0]), float(y_pair[1]), float(e_pair[0]), float(e_pair[1]))
    ok = ctrl.update_selection(selection_id, CropSelection("3d", ("X", "Y", "E"), bounds))
    if not ok:
        raise RuntimeError("更新 3D 选区失败")
    return selection_id


def window_start_for_source(E):
    import numpy as np
    n = int(E.size)
    arr = np.asarray(E, dtype=np.float64).reshape(-1)
    # 估算 0 在采样轴上的精确序号（可为小数）
    grid = np.arange(n, dtype=np.float64)
    if arr[0] <= arr[-1]:
        z_exact = float(np.interp(0.0, arr, grid)) if arr[0] <= 0.0 <= arr[-1] else float(np.argmin(np.abs(arr)))
    else:
        z_exact = float(np.interp(0.0, arr[::-1], grid[::-1])) if arr[-1] <= 0.0 <= arr[0] else float(np.argmin(np.abs(arr)))
    start = int(round(z_exact)) - 1
    start = max(0, min(start, max(0, n - 5)))
    return start, z_exact


def make_curve_dict(curve_id, x, y, *, label=None, is_base=False, curve_kind="builtin:edc_curve", x_axis_key=None, xlabel="E (eV)", source_id_override=None):
    curve = {
        "curve_kind": curve_kind,
        "curve_id": str(curve_id),
        "title": label or curve_id,
        "source_title": label or curve_id,
        "label": label or curve_id,
        "xlabel": str(xlabel),
        "x_data": [float(v) for v in x],
        "y_data": [float(v) for v in y],
        "is_base": bool(is_base),
        "palette_slot": 0,
    }
    if x_axis_key is not None:
        curve["x_axis_key"] = str(x_axis_key)
    if source_id_override is not None:
        curve["source_id"] = str(source_id_override)
    return curve


def create_page_via_api(page_kind, source_id, params, title, open_view=True, activate=True):
    receipt = STATE["ws"].create_page(
        page_kind, source_id=source_id, params=params, title=title,
        open_view=bool(open_view), activate=bool(activate),
    )
    if not bool(getattr(receipt, "ok", False)):
        raise RuntimeError(f"创建页面 {page_kind} 失败：{getattr(receipt, 'message', receipt)}")
    pump(0.6)
    return str(receipt.page_id), str(getattr(receipt, "view_id", "") or "")


def ensure_home_view():
    home = None
    views = []
    for p in STATE["ws"].list_pages() or ():
        if str(p.page_kind) != "builtin:home":
            continue
        if str(p.source_id or "") != str(STATE["ws"].active_source_id() or ""):
            continue
        candidate_views = views_for_page(p.page_id)
        if candidate_views:
            home = p
            views = candidate_views
            break
    if home is None:
        # 重新打开主页：用 open_view=True 新建视图
        receipt = STATE["ws"].create_page(
            "builtin:home", source_id=STATE["ws"].active_source_id(),
            params={"frame_index": 0}, title="主页", open_view=True, activate=True,
        )
        if not bool(getattr(receipt, "ok", False)):
            raise RuntimeError(f"重新打开主页失败：{getattr(receipt, 'message', receipt)}")
        home = get_page(str(receipt.page_id))
        pump(0.8)
        views = views_for_page(home.page_id)
    else:
        STATE["ws"].activate_page(home.page_id)
    pump(0.6)
    views = views_for_page(home.page_id)
    if not views:
        raise RuntimeError("主页视图仍不可用")
    return str(home.page_id), str(views[0].view_id)


def create_1d_page(page_key, source_id, E_cur, X, Y, window_start):
    """按页型创建 1D 页（EDC/energy_dos 经谱分析运行时；其他经工作区公开接口）。"""
    sa = sa_plugin_runtime()
    x_seg = [float(v) for v in E_cur[window_start:window_start + 5]]
    n_pts = len(x_seg)
    def _y(start, delta=1.0):
        return [float(start + delta * i) for i in range(n_pts)]
    if page_key == "edc":
        home_id, home_view = ensure_home_view()
        e_vals = [float(E_cur[window_start]), float(E_cur[window_start + 4])]
        add_3d_selection(home_view, (float(X[0]), float(X[-1])), (float(Y[0]), float(Y[-1])), (min(e_vals), max(e_vals)))
        receipt = sa.create_edc(home_id, open_view=True, activate=True)
        if not bool(getattr(receipt, "ok", False)):
            raise RuntimeError(f"create_edc 失败：{getattr(receipt, 'message', receipt)}")
        pump(0.8)
        page = STATE["ws"].get_page(receipt.page_id)
        return str(page.page_id), str(receipt.view_id or active_view_id()), str(page.page_kind)
    if page_key == "energy_dos":
        home_id, _home_view = ensure_home_view()
        receipt = sa.create_energy_dos(home_id, open_view=True, activate=True)
        if not bool(getattr(receipt, "ok", False)):
            raise RuntimeError(f"create_energy_dos 失败：{getattr(receipt, 'message', receipt)}")
        pump(0.8)
        page = STATE["ws"].get_page(receipt.page_id)
        return str(page.page_id), str(receipt.view_id or active_view_id()), str(page.page_kind)
    if page_key == "generic_curve":
        base = make_curve_dict("main", x_seg, _y(1.0), label="通用曲线", is_base=True,
                               curve_kind="builtin:generic_curve", x_axis_key=None)
        pid, vid = create_page_via_api("builtin:generic_curve", source_id, {"base_curve": base}, "通用曲线")
        return pid, vid, str(get_page(pid).page_kind)
    if page_key == "comparison":
        base = make_curve_dict("base", x_seg, _y(3.0), label="基准", is_base=True, curve_kind="builtin:edc_curve", x_axis_key="E")
        overlay = make_curve_dict("overlay-1", x_seg, _y(6.0), label="叠加1", is_base=False, curve_kind="builtin:edc_curve", x_axis_key="E")
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": "shared",
            "base_curve": base,
            "overlay_curves": [overlay],
        }
        pid, vid = create_page_via_api("builtin:curve_comparison_1d", source_id, params, "比较")
        return pid, vid, str(get_page(pid).page_kind)
    if page_key == "log":
        # 先建比较页，再由运行时生成对数曲线页（per_curve）
        base = make_curve_dict("base", x_seg, _y(3.0), label="基准", is_base=True, curve_kind="builtin:edc_curve", x_axis_key="E")
        overlay = make_curve_dict("overlay-1", x_seg, _y(6.0), label="叠加1", is_base=False, curve_kind="builtin:edc_curve", x_axis_key="E")
        params = {
            "comparison_kind": "builtin:edc_curve",
            "x_match_policy": "per_curve",
            "base_curve": base,
            "overlay_curves": [overlay],
        }
        cmp_page_id, cmp_view_id = create_page_via_api("builtin:curve_comparison_1d", source_id, params, "比较", open_view=True, activate=False)
        receipt = sa.apply_log_curve(cmp_page_id, open_view=True, activate=True)
        if not bool(getattr(receipt, "ok", False)):
            raise RuntimeError(f"apply_log_curve 失败：{getattr(receipt, 'message', receipt)}")
        pump(0.8)
        page = STATE["ws"].get_page(receipt.page_id)
        # 关闭比较页视图以节省视图数
        for v in views_for_page(cmp_page_id):
            try:
                STATE["ws"].close_view(v.view_id)
            except Exception:
                pass
        STATE["ws"].activate_page(str(page.page_id))
        pump(0.5)
        return str(page.page_id), str(receipt.view_id or active_view_id()), str(page.page_kind)
    if page_key == "generic_curves":
        series = [
            {"label": "A", "x_data": list(x_seg), "y_data": _y(2.0)},
            {"label": "B", "x_data": list(x_seg), "y_data": _y(3.0)},
        ]
        params = {"curves": {"xlabel": "E (eV)", "ylabel": "Intensity (a.u.)", "series": series}}
        pid, vid = create_page_via_api("builtin:generic_curves", source_id, params, "曲线组")
        return pid, vid, str(get_page(pid).page_kind)
    raise ValueError(f"未知页型键：{page_key}")


def service_curve_xs(service, page_id):
    payload = service.read_curve_axes(page_id)
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    out = []
    for curve in payload.get("curves") or ():
        try:
            out.append({
                "curve_id": str(curve.get("curve_id") or ""),
                "x_data": list(curve.get("x_data") or ()),
                "is_base": bool(curve.get("is_base", False)),
                "source_id": str(curve.get("source_id") or ""),
                "recomputable": bool(curve.get("recomputable", False)),
            })
        except Exception:
            pass
    return {
        "raw": payload,
        "curves": out,
        "recomputable": bool(payload.get("recomputable", False)),
        "x_unit": str(payload.get("x_unit") or ""),
        "x_match_policy": str(payload.get("x_match_policy") or ""),
        "e_flipped": bool(payload.get("e_flipped", False)),
        "source_id": str(payload.get("source_id") or ""),
        "base_curve_id": str(payload.get("base_curve_id") or ""),
    }


def test_1d_page(page_key, label, idx, window_start):
    import numpy as np
    from bandscope.builtin.calibration import snapshot as snapshot_lib
    from bandscope.builtin.calibration.slice_geometry import CURVE_PAGE_ONLY_NOTICE
    log_line(f"--- B{idx} {label} ---")
    item_prefix = f"B{idx}"
    sid = str(STATE["ws"].active_source_id() or "")
    axes = axis_snapshot_bounds(sid)
    E_cur = axes.get("E")
    X = axes.get("X"); Y = axes.get("Y")
    if E_cur is None:
        record(item_prefix, f"{label} 创建页面", "准备数据", False, "来源缺少 E 轴")
        return
    try:
        page_id, view_id, page_kind = create_1d_page(page_key, sid, E_cur, X, Y, window_start)
    except Exception as exc:
        record(item_prefix, f"{label} 创建页面", "经公开工作区/运行时接口建页", False, traceback.format_exc())
        return
    if not view_id:
        views = views_for_page(page_id)
        view_id = str(views[0].view_id) if views else ""
    STATE["ws"].activate_page(page_id)
    pump(0.8)
    view_id = active_view_id() or view_id
    # 单曲线与自定义曲线页共用曲线服务，画布不保证持有 DataSnapshot。
    service = get_curve_service()
    if service is not None:
        wait_until(lambda: service_curve_xs(service, page_id) is not None, 12.0)
    before = service_curve_xs(service, page_id) if service is not None else None
    spec_base = [
        (f"{item_prefix}.1", f"{label} 三线定标工具激活与浮框/手柄", "真实鼠标点击切片定标按钮；核对会话模式、浮框位置、三条竖线及手柄"),
    ]
    trusted, trust = gate(spec_base, f"B{idx}.1")
    if not trusted:
        return
    cal_btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=4.0)
    if cal_btn is None:
        check(f"{item_prefix}.1", f"{label} 三线定标工具激活与浮框/手柄", "真实鼠标点击定标按钮", False, "找不到定标按钮")
        return
    click_widget(cal_btn, "切片定标")
    plg, ctrl = cal_plugin_and_controller()
    TEXT["cal_plugin"] = plg
    TEXT["cal_ctrl"] = ctrl
    ready = wait_until(lambda: ctrl.session is not None and ctrl.session.view_id == view_id, 8.0)
    pump(0.5)
    session = ctrl.session
    ctx0 = getattr(session, "context", None) if session is not None else None
    sp = getattr(ctrl, "spacing_popup", None)
    zp = getattr(ctrl, "zero_popup", None)
    handles = handle_map(view_id) if ready else {}
    sp_ok, sp_detail = popup_geometry_ok(sp, f"{label}_spacing")
    zp_ok, zp_detail = popup_geometry_ok(zp, f"{label}_zero")
    popup_shot = []
    if sp is not None and zp is not None:
        combo, _ = capture_popup_combo(sp, f"B{idx}_{label}_spacing_popup")
        popup_shot = list(combo) + _popup_shots(zp, f"B{idx}_{label}_zero_popup")
    from bandscope.builtin.calibration.slice_geometry import MODE_THREE_LINE
    mode_ok = bool(
        ready and session is not None
        and str(getattr(session, "mode", "")) == str(MODE_THREE_LINE)
        and ctx0 is not None and str(ctx0.plane) == "1d"
        and bool(ctx0.h_enabled) and not bool(ctx0.v_enabled)
        and str(ctx0.h_role).upper() == "E"
    )
    handles_ok = all(k in handles for k in ("cal:l1", "cal:l2"))
    zero_handle_present = "cal:zero_line" in handles or "cal:zero_arrow" in handles
    from bandscope.contracts.canvas import Line2D
    lines = {obj.id: obj for obj in overlay_items(view_id) if isinstance(obj, Line2D)}
    expected_lines = {"cal:line_1", "cal:line_2"}
    if "cal:zero_line" in handles:
        expected_lines.add("cal:line_zero")
    lines_ok = set(lines) == expected_lines and all(
        line.start[0] == line.end[0] and line.start[1] < line.end[1] for line in lines.values()
    )
    line_shot, _ = capture_window(f"B{idx}_{label}_lines.png")
    if line_shot:
        popup_shot.append(line_shot)
    if "cal:zero_line" in handles:
        lines_ok = lines_ok and len({round(float(line.start[0]), 8) for line in lines.values()}) == 3
    base_matches = bool(getattr(ctx0, "curve_page", {}).get("base_matches_source", False)) if ctx0 is not None else False
    h_range = tuple(getattr(ctx0, "h_range", (0, 0))) if ctx0 is not None else (0, 0)
    check(f"{item_prefix}.1",
          f"{label} 三线定标工具激活：三线模式、浮框与手柄就绪（x 轴按 E 解析）",
          "真实鼠标点击定标按钮；读取会话模式/坐标轴角色、浮框几何与叠加层手柄；截图",
          bool(mode_ok and sp_ok and zp_ok and handles_ok and lines_ok and zero_handle_present and base_matches),
          {"page_id": page_id, "page_kind": page_kind, "session_ready": ready,
           "mode": str(getattr(session, "mode", "")), "plane": getattr(ctx0, "plane", None),
           "h_role": getattr(ctx0, "h_role", None), "h_enabled": getattr(ctx0, "h_enabled", None),
           "v_enabled": getattr(ctx0, "v_enabled", None), "h_unit": getattr(ctx0, "h_unit", None),
           "base_matches_source": base_matches, "h_range": list(h_range),
           "handles": sorted(handles), "lines": sorted(lines), "zero_handle_present": zero_handle_present,
           "spacing_popup": sp_detail, "zero_popup": zp_detail,
           "before_service": None if before is None else {
               "recomputable": before["recomputable"], "x_unit": before["x_unit"],
               "x_match_policy": before["x_match_policy"], "base_curve_id": before["base_curve_id"],
               "curves": [{"curve_id": c["curve_id"], "x_data": c["x_data"]} for c in before["curves"]]}},
          evidence=popup_shot)
    if not (ready and session is not None and ctx0 is not None):
        return

    target_spacing_text = f"{4.0 + float(idx):.1f}"
    target_spacing = float(target_spacing_text)
    start_idx, end_idx = map(int, h_range)
    # 在当前页取相互分离且有别于默认位置的目标，兼顾全长 DOS 与短区间曲线。
    span = end_idx - start_idx
    s1, s2 = start_idx + 0.15 * span, start_idx + 0.85 * span
    sz = int(round(start_idx + 0.5 * span))
    frozen = bool((before is not None and not before["recomputable"]) and base_matches)
    policy = str(before["x_match_policy"]) if before is not None else ""
    # ---------------- 零点线拖动 + 重置 + 再拖动
    zero_drag_ok = False
    zero_reset_ok = False
    zero_drag2_ok = False
    zero_tol = max(0.05, 0.003 * span)
    reset_detail = {}
    try:
        ctx = session.context
        target_dx = display_x_for_source_index(ctx, sz)
        drag_vertical_line_to(view_id, "cal:line_zero", target_dx)
        draft = session.current_line_draft()
        zero_drag_ok = abs(float(draft.zero_src) - sz) <= zero_tol
        zconf = float(draft.confirmed_zero_src)
        click_widget(zp.reset_button, "重置零点")
        pump(0.2)
        draft = session.current_line_draft()
        reset_detail = {
            "expected": zconf, "actual": float(draft.zero_src), "touched": bool(draft.zero_touched),
            "visible": zp.isVisible(), "open": draft.zero_open,
        }
        zero_reset_ok = bool(
            abs(float(draft.zero_src) - zconf) < 1e-6
            and not bool(draft.zero_touched)
            and not zp.isVisible()
        )
        # 再次拖动打开零点浮框
        drag_vertical_line_to(view_id, "cal:line_zero", target_dx)
        draft = session.current_line_draft()
        zero_drag2_ok = bool(abs(float(draft.zero_src) - sz) <= zero_tol and zp.isVisible())
    except Exception as exc:
        zero_detail_error = traceback.format_exc()
        log_line(f"[warn] B{idx} 零点拖动/重置异常：{exc!r}")
    # ---------------- 间距拖动 + 重置 + 确认
    spacing_drag_ok = False
    spacing_reset_ok = False
    spacing_reopened = False
    spacing_typed_ok = False
    spacing_confirm_ok = False
    source_sync_sp = False
    page_sync_sp = False
    spacing_info = {}
    try:
        ctx = session.context
        dx1 = display_x_for_source_index(ctx, s1)
        dx2 = display_x_for_source_index(ctx, s2)
        drag_vertical_line_to(view_id, "cal:line_1", dx1)
        drag_vertical_line_to(view_id, "cal:line_2", dx2)
        draft = session.current_line_draft()
        l1_actual = float(draft.l1_src); l2_actual = float(draft.l2_src)
        spacing_drag_ok = bool(abs(l1_actual - s1) <= zero_tol and abs(l2_actual - s2) <= zero_tol)
        # 真实键盘输入一个非目标值再点重置
        type_into_edit(sp.distance_edit, "123.456")
        typed_bogus = str(draft.distance_text) == "123.456"
        click_widget(sp.reset_button, "重置间距")
        pump(0.2)
        draft = session.current_line_draft()
        baseline = str(draft.distance_baseline_text)
        spacing_reset_ok = bool(
            typed_bogus and str(draft.distance_text) == baseline
            and not bool(draft.distance_touched) and not sp.isVisible()
        )
        # 重新拖第一条间距线打开浮框
        drag_vertical_line_to(view_id, "cal:line_1", dx1)
        pump(0.2)
        draft = session.current_line_draft()
        l1_actual = float(draft.l1_src); l2_actual = float(draft.l2_src)
        spacing_reopened = bool(sp.isVisible())
        type_into_edit(sp.distance_edit, target_spacing_text)
        draft = session.current_line_draft()
        spacing_typed_ok = bool(str(draft.distance_text) == target_spacing_text and bool(draft.distance_touched))
        unit_text = str(draft.unit_text or "")
        zero_anchor = float(draft.confirmed_zero_src)
        E_pre = source_axis_values(sid)
        expected_coords, _u, _m = snapshot_lib.slice_spacing_single_axis(
            E_pre, l1_actual, l2_actual, target_spacing, unit=unit_text, role="E", zero_index=zero_anchor
        )
        expected_E1 = np.asarray(expected_coords["E"], dtype=np.float64)
        shot_ready, _ = capture_popup_combo(sp, f"B{idx}_{label}_spacing_ready")
        click_widget(sp.confirm_button, "确定间距")
        pump(0.5)
        source_sync_sp = wait_until(lambda: np.allclose(source_axis_values(sid), expected_E1, rtol=0.0, atol=1e-6), 10.0)
        E_after_sp = source_axis_values(sid)
        # 页面横轴应跟随来源（冻结副本同步；可重算页随后重算跟随）
        expected_seg1 = expected_E1[start_idx:end_idx + 1]
        if before is not None and start_idx == 0 and end_idx == E_pre.size - 1:
            expected_seg1 = expected_E1
        def page_base_matches(expected_seg):
            info = service_curve_xs(service, page_id)
            if info is None or not info["curves"]:
                return False, None
            base = next((c for c in info["curves"] if c["is_base"]), info["curves"][0])
            return bool(np.allclose(np.asarray(base["x_data"], dtype=np.float64), expected_seg, rtol=0.0, atol=1e-5)), info
        page_sync_sp = wait_until(lambda: page_base_matches(expected_seg1)[0], 10.0)
        _, after_sp_info = page_base_matches(expected_seg1)
        # 多曲线页策略核对
        policy_ok = True
        policy_detail = {}
        if after_sp_info is not None and before is not None and len(before["curves"]) > 1:
            if policy == "per_curve":
                base_id = before["base_curve_id"]
                for pre_c in before["curves"]:
                    post_c = next((c for c in after_sp_info["curves"] if c["curve_id"] == pre_c["curve_id"]), None)
                    if post_c is None:
                        policy_ok = False
                        continue
                    if pre_c["curve_id"] == base_id:
                        if not np.allclose(np.asarray(post_c["x_data"], dtype=np.float64), expected_seg1, rtol=0.0, atol=1e-5):
                            policy_ok = False
                        policy_detail[pre_c["curve_id"]] = "base_updated"
                    else:
                        same = np.allclose(np.asarray(post_c["x_data"], dtype=np.float64), np.asarray(pre_c["x_data"], dtype=np.float64), rtol=0.0, atol=1e-9)
                        if not same:
                            policy_ok = False
                        policy_detail[pre_c["curve_id"]] = "unchanged" if same else "changed"
            else:
                for post_c in after_sp_info["curves"]:
                    same = np.allclose(np.asarray(post_c["x_data"], dtype=np.float64), expected_seg1, rtol=0.0, atol=1e-5)
                    policy_detail[post_c["curve_id"]] = "updated" if same else "mismatch"
                    if not same:
                        policy_ok = False
        spacing_confirm_ok = bool(source_sync_sp and page_sync_sp and policy_ok and not sp.isVisible())
        spacing_info = {
            "targets": [s1, s2], "l1_src": l1_actual, "l2_src": l2_actual,
            "distance_text": target_spacing_text, "unit_text": unit_text, "zero_anchor": zero_anchor,
            "spacing_drag_ok": spacing_drag_ok, "spacing_reset_ok": spacing_reset_ok,
            "spacing_reopened": spacing_reopened, "spacing_typed_ok": spacing_typed_ok,
            "source_matches_expected": bool(source_sync_sp),
            "source_E_head": [float(v) for v in E_after_sp[:3]],
            "expected_E_head": [float(v) for v in expected_E1[:3]],
            "page_base_matches_expected_segment": bool(page_sync_sp),
            "expected_segment": [float(v) for v in expected_seg1],
            "policy": policy, "policy_ok": policy_ok, "policy_detail": policy_detail,
            "spacing_popup_closed": bool(not sp.isVisible()),
            "frozen_copy": frozen, "recomputable_before": None if before is None else before["recomputable"],
            "page_x_before": None if before is None or not before["curves"] else before["curves"][0]["x_data"],
            "page_x_after": None if after_sp_info is None or not after_sp_info["curves"] else [c["x_data"] for c in after_sp_info["curves"]],
        }
        shot_after_sp, _ = capture_window(f"B{idx}_{label}_after_spacing.png")
        spacing_info["_evidence"] = list(shot_ready) + ([shot_after_sp] if shot_after_sp else [])
    except Exception:
        spacing_info = {"error": traceback.format_exc()}
        log_line(f"[warn] B{idx} 间距流程异常：\n{spacing_info['error']}")
    check(f"{item_prefix}.2",
          f"{label} 间距浮框拖动/键盘输入/重置/确认，来源 E 轴同段同步",
          "真实鼠标拖动两条间距线的线身；真实键盘输入并点击重置/确定；数值核对来源 E 轴与页面横轴",
          bool(spacing_drag_ok and spacing_reset_ok and spacing_reopened and spacing_typed_ok and spacing_confirm_ok),
          spacing_info, evidence=spacing_info.get("_evidence") if isinstance(spacing_info, dict) else None)

    # ---------------- 零点确认（间距之后上下文实时）
    zero_confirm_ok = False
    zero_info = {}
    try:
        session = ctrl.session
        ctx2 = session.context if session is not None else None
        if ctx2 is None:
            raise RuntimeError("间距确认后会话丢失")
        E_mid = source_axis_values(sid)
        base_matches2 = bool(ctx2.curve_page.get("base_matches_source", False))
        # 目标零点：来源序号 sz（若页面已与来源同批，映射到当前显示 x）
        if base_matches2:
            target_dx2 = display_x_for_source_index(ctx2, sz)
        else:
            local = min(max(sz - int(ctx2.h_range[0]), 0), int(len(ctx2.h_view_values) - 1))
            target_dx2 = float(ctx2.h_view_values[local])
        drag_vertical_line_to(view_id, "cal:line_zero", target_dx2)
        draft2 = session.current_line_draft()
        zero_actual2 = float(draft2.zero_src)
        zero_popup_reopened = bool(zp.isVisible())
        shot_zero_ready, _ = capture_popup_combo(zp, f"B{idx}_{label}_zero_ready")
        if base_matches2 and str(ctx2.source_id or ""):
            expected_zero_coords, _uz, _mz = snapshot_lib.slice_zero_single_axis(
                ctx2.h_values, zero_actual2, role="E", unit=str(ctx2.h_unit or "")
            )
            expected_E2 = np.asarray(expected_zero_coords["E"], dtype=np.float64)
            click_widget(zp.confirm_button, "确定零点")
            pump(0.5)
            source_sync_zero = wait_until(lambda: np.allclose(source_axis_values(sid), expected_E2, rtol=0.0, atol=1e-6), 10.0)
            E_after_zero = source_axis_values(sid)
            expected_seg2 = expected_E2[start_idx:end_idx + 1]
            if start_idx == 0 and end_idx == E_after_zero.size - 1:
                expected_seg2 = expected_E2
            def page_base_matches2(expected_seg):
                info = service_curve_xs(service, page_id)
                if info is None or not info["curves"]:
                    return False, None
                base = next((c for c in info["curves"] if c["is_base"]), info["curves"][0])
                return bool(np.allclose(np.asarray(base["x_data"], dtype=np.float64), expected_seg, rtol=0.0, atol=1e-5)), info
            page_sync_zero = wait_until(lambda: page_base_matches2(expected_seg2)[0], 10.0)
            _, after_zero_info = page_base_matches2(expected_seg2)
            zero_confirm_ok = bool(
                abs(zero_actual2 - sz) <= zero_tol and zero_popup_reopened
                and source_sync_zero and page_sync_zero and not zp.isVisible()
            )
            zero_info = {
                "base_matches_source_before_confirm": base_matches2,
                "target_source_index": sz, "zero_src": zero_actual2,
                "zero_popup_reopened": zero_popup_reopened,
                "source_matches_expected": bool(source_sync_zero),
                "source_E_head": [float(v) for v in E_after_zero[:3]],
                "expected_E_head": [float(v) for v in expected_E2[:3]],
                "source_E_at_zero_index": float(E_after_zero[int(round(min(max(zero_actual2, 0), E_after_zero.size - 1)))]),
                "page_base_matches_expected_segment": bool(page_sync_zero),
                "expected_segment": [float(v) for v in expected_seg2],
                "page_x_after": None if after_zero_info is None or not after_zero_info["curves"] else [c["x_data"] for c in after_zero_info["curves"]],
                "zero_popup_closed": bool(not zp.isVisible()),
                "frozen_copy": frozen,
            }
        else:
            # 非同批/无来源：只改本页并提示
            click_widget(zp.confirm_button, "确定零点")
            pump(0.5)
            notices = list(getattr(plg.runtime, "notices", ()) or ())
            notice_ok = any(str(level) == "warning" and str(msg) == CURVE_PAGE_ONLY_NOTICE for level, msg in notices)
            zero_confirm_ok = bool(notice_ok and not zp.isVisible())
            zero_info = {
                "base_matches_source_before_confirm": False,
                "page_only_notice": notice_ok, "notices_tail": [str(m)[:120] for _l, m in notices[-3:]],
                "frozen_copy": frozen,
            }
        if isinstance(shot_zero_ready, list):
            zero_info["_evidence"] = list(shot_zero_ready)
    except Exception:
        zero_info = {"error": traceback.format_exc()}
        log_line(f"[warn] B{idx} 零点流程异常：\n{zero_info['error']}")
    check(f"{item_prefix}.3",
          f"{label} 零点浮框拖动/确认，来源与本页横轴同步（零点落在目标采样）",
          "真实鼠标拖动零点线 并点击确定零点；数值核对来源 E 轴、页面横轴与零点位置",
          bool(zero_drag_ok and zero_reset_ok and zero_drag2_ok and zero_confirm_ok),
          {"zero_drag_ok": zero_drag_ok, "zero_reset_ok": zero_reset_ok, "reset": reset_detail,
           "zero_drag2_ok": zero_drag2_ok, "zero_confirm_ok": zero_confirm_ok, **zero_info},
          evidence=zero_info.get("_evidence") if isinstance(zero_info, dict) else None)

    check(f"{item_prefix}.4",
          f"{label} 冻结副本与来源同步（页面横轴跟随来源新 E 轴）",
          "核对服务 read_curve_axes 的 recomputable 语义与确认前后页面/来源横轴数值",
          bool(frozen and source_sync_sp and page_sync_sp and zero_confirm_ok),
          {"frozen_copy": frozen, "recomputable_before": None if before is None else before["recomputable"],
           "source_sync_spacing": bool(source_sync_sp), "page_sync_spacing": bool(page_sync_sp),
           "zero_confirm_ok": bool(zero_confirm_ok)})

    # Esc 两级退出（仅通用曲线组页做一次）
    if page_key == "generic_curves":
        try:
            # 零点确认后两个浮框已关闭；先真实拖动第一条间距线重新打开间距浮框，再按 Esc：先收浮框，再退出工具
            widget, _kind = view_event_widget(view_id)
            session_now = ctrl.session
            if session_now is None:
                cal_btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=3.0)
                if cal_btn is not None and not cal_btn.isChecked():
                    click_widget(cal_btn, "切片定标重新激活")
                wait_until(lambda: ctrl.session is not None, 5.0)
                session_now = ctrl.session
            pump(0.3)
            sp = ctrl.spacing_popup
            zp = ctrl.zero_popup
            ctx_esc = session_now.context
            dx_open = display_x_for_source_index(ctx_esc, sz)
            drag_open = drag_vertical_line_to(view_id, "cal:line_1", dx_open)
            pump(0.3)
            before_vis = bool(sp.isVisible())
            QtTest.QTest.keyClick(widget, QtCore.Qt.Key_Escape)
            pump(0.35)
            after_first = {"session": ctrl.session is not None, "popups_visible": bool(sp.isVisible() or zp.isVisible()),
                           "spacing_visible": bool(sp.isVisible()), "zero_visible": bool(zp.isVisible())}
            after_second = None
            levels = 1
            if after_first["session"]:
                levels = 2
                QtTest.QTest.keyClick(widget, QtCore.Qt.Key_Escape)
                pump(0.35)
                after_second = {"session": ctrl.session is not None, "popups_visible": bool(sp.isVisible() or zp.isVisible())}
            esc_effective = bool(
                before_vis and not after_first["popups_visible"]
                and not (ctrl.session is not None)
                and (after_second is None or (not after_second["popups_visible"] and not after_second["session"]))
            )
            check(f"{item_prefix}.5", f"{label} 自定义页 Esc 通道：收起浮框并退出工具",
                  "真实鼠标拖动第一条间距线打开浮框后，向曲线页画布发送真实 Esc 键盘事件，核对浮框与工具会话状态",
                  esc_effective,
                  {"drag_open": drag_open, "before": {"spacing_visible": before_vis}, "after_first": after_first,
                   "after_second": after_second, "esc_levels_observed": levels,
                   "note": "首次 Esc 即收起浮框并退出工具" if levels == 1 else "两级退出：首次只收浮框，第二次退出工具"})
        except Exception:
            check(f"{item_prefix}.5", f"{label} 自定义页 Esc 两级退出", "真实 Esc 按键", False, traceback.format_exc())


def phase_b():
    log_line("=== 阶段 B：1D 曲线页三线定标 ===")
    from bandscope.builtin.calibration import snapshot as snapshot_lib
    sid = str(STATE["ws"].active_source_id() or "")
    # 先清空 A 的 3D 视图，只保留主页视图，避免视图网格与 6 视图上限干扰
    home_id, home_view = ensure_home_view()
    close_views_except([home_id])
    STATE["ws"].activate_page(home_id)
    pump(0.5)
    pages = [
        ("edc", "EDC 曲线", 1),
        ("energy_dos", "能级态密度", 2),
        ("generic_curve", "通用曲线", 3),
        ("comparison", "曲线比较", 4),
        ("log", "对数曲线", 5),
        ("generic_curves", "通用曲线组", 6),
    ]
    for page_key, label, idx in pages:
        # 清掉上一页的视图（保留主页）
        close_views_except([home_id])
        STATE["ws"].activate_page(home_id)
        pump(0.5)
        sid_now = str(STATE["ws"].active_source_id() or "")
        E_now = source_axis_values(sid_now)
        if E_now is None:
            record(f"B{idx}", f"{label} 准备来源", "准备数据", False, "来源缺少 E 轴")
            continue
        window_start, zero_idx = window_start_for_source(E_now)
        try:
            test_1d_page(page_key, label, idx, window_start)
        except Exception:
            record(f"B{idx}", f"{label} 页面验收流程", "真实窗口交互", False, traceback.format_exc())
        # 关闭本页视图并回主页，等待界面稳定
        try:
            for v in list(STATE["ws"].list_views() or ()):
                if str(getattr(v, "page_id", "") or "") != str(home_id):
                    STATE["ws"].close_view(v.view_id)
        except Exception:
            pass
        pump(0.4)
        STATE["ws"].activate_page(home_id)
        pump(0.4)


# --------------------------------------------------------------------------- C：缩放与窄窗口浮框
def make_scale_page_and_activate_calibration(prefix, scale_label):
    """创建/激活一个 1D 曲线页并打开定标浮框，返回 (page_id, view_id, ctrl, items)。"""
    import numpy as np
    sid = str(STATE["ws"].active_source_id() or "")
    E_now = source_axis_values(sid)
    if E_now is None:
        raise RuntimeError("来源缺少 E 轴")
    window_start, _ = window_start_for_source(E_now)
    x_seg = [float(v) for v in E_now[window_start:window_start + 5]]
    base = make_curve_dict("main", x_seg, [float(1.0 + i) for i in range(len(x_seg))], label="缩放检查", is_base=True,
                           curve_kind="builtin:generic_curve", x_axis_key=None)
    close_views_except([])
    pump(0.3)
    page_id, view_id = create_page_via_api("builtin:generic_curve", sid, {"base_curve": base}, "缩放检查")
    STATE["ws"].activate_page(page_id)
    pump(0.8)
    view_id = active_view_id() or view_id
    wait_snapshot_ready(view_id, 10.0)
    cal_btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=4.0)
    if cal_btn is None:
        raise RuntimeError("找不到切片定标按钮")
    if not cal_btn.isChecked():
        click_widget(cal_btn, "切片定标")
    plg, ctrl = cal_plugin_and_controller()
    ok = wait_until(lambda: ctrl.session is not None and ctrl.session.view_id == view_id, 8.0)
    pump(0.5)
    if not ok:
        raise RuntimeError("定标工具未激活")
    return page_id, view_id, ctrl, plg


def check_scale_popups(item_id, label, prefix, ctrl):
    import json as _json
    sp = ctrl.spacing_popup
    zp = ctrl.zero_popup
    sp_ok, sp_detail = popup_geometry_ok(sp, f"{prefix}_spacing")
    zp_ok, zp_detail = popup_geometry_ok(zp, f"{prefix}_zero")
    paths = []
    if sp is not None:
        combo, trust = capture_popup_combo(sp, f"{prefix}_spacing_popup")
        paths.extend(combo)
    if zp is not None:
        combo, trust = capture_popup_combo(zp, f"{prefix}_zero_popup")
        paths.extend(combo)
    ok = bool(sp_ok and zp_ok)
    check(item_id, label,
          "真实鼠标激活定标后，在真实窗口截图与浮窗几何上核对：浮窗完整位于可用屏幕内、全部控件未被截断",
          ok,
          {"spacing": sp_detail, "zero": zp_detail,
           "qapp_screen": [int(QtWidgets.QApplication.primaryScreen().availableGeometry().width()),
                           int(QtWidgets.QApplication.primaryScreen().availableGeometry().height())],
           "window_geometry": [int(WINDOW.x()), int(WINDOW.y()), int(WINDOW.width()), int(WINDOW.height())],
           "device_pixel_ratio": float(WINDOW.devicePixelRatioF())},
          evidence=paths)
    return ok


def run_scale_checks(prefix, scale_label):
    log_line(f"=== 缩放/窄窗口检查 {scale_label} ===")
    item_normal = f"C-{prefix}-1"
    item_narrow = f"C-{prefix}-2"
    ensure_trusted(f"{prefix} normal")
    try:
        page_id, view_id, ctrl, plg = make_scale_page_and_activate_calibration(prefix, scale_label)
    except Exception:
        record(item_normal, f"{scale_label} 正常窗口下浮框不被截断", "真实窗口激活定标并检查浮框几何", False, traceback.format_exc())
        record(item_narrow, f"{scale_label} 窄窗口下浮框不被截断", "真实窗口激活定标并检查浮框几何", False, "页面/定标激活失败")
        return
    check_scale_popups(item_normal, f"{scale_label} 正常窗口下间距与零点浮框不被截断", f"{prefix}_normal", ctrl)
    # 退出定标后把窗口缩窄，再重新激活定标（真实鼠标）
    btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=3.0)
    if btn is not None and btn.isChecked():
        click_widget(btn, "关闭定标")
        pump(0.3)
    screen = QtWidgets.QApplication.primaryScreen()
    area = screen.availableGeometry() if screen is not None else None
    max_w = int(area.width() * 0.72) if area is not None else 900
    max_h = int(area.height() * 0.72) if area is not None else 620
    narrow_w = max(680, min(880, max_w))
    narrow_h = max(480, min(600, max_h))
    WINDOW.showNormal()
    WINDOW.resize(narrow_w, narrow_h)
    pump(0.8)
    ensure_trusted(f"{prefix} narrow")
    try:
        btn = find_button_flexible(obj_name="slice_calibration_toolbar_button", timeout=4.0)
        if btn is None:
            raise RuntimeError("窄窗口下找不到定标按钮")
        click_widget(btn, "切片定标")
        ok = wait_until(lambda: ctrl.session is not None and ctrl.spacing_popup is not None and ctrl.spacing_popup.isVisible()
                        and ctrl.zero_popup is not None and ctrl.zero_popup.isVisible(), 8.0)
        pump(0.5)
        if not ok:
            raise RuntimeError("窄窗口下定标浮框未出现")
        check_scale_popups(item_narrow, f"{scale_label} 窄窗口（{narrow_w}x{narrow_h}）下间距与零点浮框不被截断", f"{prefix}_narrow", ctrl)
        # 恢复窗口大小
        WINDOW.showNormal()
        WINDOW.resize(1480, 900)
        pump(0.6)
    except Exception:
        record(item_narrow, f"{scale_label} 窄窗口下浮框不被截断", "真实窗口激活定标并检查浮框几何", False, traceback.format_exc())


# --------------------------------------------------------------------------- 报告
def build_summary_text():
    lines = []
    lines.append("BandScope 路径切片与 1D 曲线定标真实窗口验收摘要")
    lines.append(f"模式：{MODE}")
    lines.append(f"数据：{DATA_PATH}")
    lines.append(f"输出目录：{OUT_DIR}")
    for key, value in (STATE.get("env_summary") or {}).items():
        lines.append(f"{key}: {value}")
    lines.append("")
    lines.append("| 验收项 | 状态 | 方法 | 证据 | 备注 |")
    lines.append("|---|---|---|---|---|")
    for item in RESULTS:
        detail = item.get("detail")
        if isinstance(detail, (dict, list)):
            d = json.dumps(detail, ensure_ascii=False)
        else:
            d = str(detail or "")
        if len(d) > 160:
            d = d[:157] + "..."
        d = d.replace("|", "\\|").replace("\n", " ")
        ev = ", ".join(item.get("evidence") or ())
        item_name = str(item.get("item", "")).replace("|", "\\|")
        method = str(item.get("method", "")).replace("|", "\\|")
        lines.append(f"| {item['id']} {item_name} | {item['status']} | {method} | {ev} | {d} |")
    counts = {"通过": 0, "失败": 0, "未验证": 0}
    for item in RESULTS:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    lines.append("")
    lines.append(f"合计：通过 {counts.get('通过', 0)}，失败 {counts.get('失败', 0)}，未验证 {counts.get('未验证', 0)}")
    return "\n".join(lines)


def write_reports(output_dir=None):
    out = Path(output_dir or OUT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    env = STATE.get("env_summary") or {}
    report = {
        "mode": MODE,
        "data": str(DATA_PATH),
        "output_dir": str(OUT_DIR),
        "environment": env,
        "results": RESULTS,
        "counts": {
            "total": len(RESULTS),
            "passed": sum(1 for r in RESULTS if r["status"] == "通过"),
            "failed": sum(1 for r in RESULTS if r["status"] == "失败"),
            "unverified": sum(1 for r in RESULTS if r["status"] == "未验证"),
        },
        "log": LOG_LINES[-400:],
        "outputs": sorted(str(p.relative_to(out)).replace("\\", "/") for p in out.rglob("*") if p.is_file() and "isolated" not in p.parts),
    }
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "summary.txt").write_text(build_summary_text(), encoding="utf-8")
    try:
        logs_dir = REPO_ROOT / ".local" / "logs"
        logs_dir.mkdir(parents=True, exist_ok=True)
        (logs_dir / f"verify_path_and_1d_calibration-{MODE}.log").write_text("\n".join(LOG_LINES), encoding="utf-8")
    except Exception:
        pass
    return report


def exit_code_for_results(results):
    if any(r["status"] == "失败" for r in results):
        return 1
    if any(r["status"] == "未验证" for r in results):
        return 2
    return 0


def run_main_suite():
    phase_a()
    phase_b()
    run_scale_checks("100", "100% 缩放")


def spawn_scale150(data_arg, out_arg):
    child_out = OUT_DIR / "scale150"
    child_out.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["QT_SCALE_FACTOR"] = "1.5"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        sys.executable, str(SCRIPT_PATH), str(data_arg),
        "--output-dir", str(child_out), "--mode", "scale150",
    ]
    log_line(f"[spawn] QT_SCALE_FACTOR=1.5 {' '.join(cmd)}")
    try:
        completed = subprocess.run(cmd, env=env, cwd=str(REPO_ROOT), capture_output=True, text=True,
                                   encoding="utf-8", errors="replace", timeout=300)
    except Exception:
        record("C-150-1", "150% 缩放下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False, traceback.format_exc())
        record("C-150-2", "150% 缩放窄窗口下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False, "子进程启动失败")
        return
    log_line(f"[spawn] child exit={completed.returncode}")
    if completed.stdout:
        tail = "\n".join(completed.stdout.splitlines()[-15:])
        log_line("[child stdout tail]\n" + tail)
    if completed.stderr:
        tail = "\n".join(completed.stderr.splitlines()[-10:])
        log_line("[child stderr tail]\n" + tail)
    child_report_path = child_out / "report.json"
    if not child_report_path.is_file():
        record("C-150-1", "150% 缩放下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False,
               f"子进程未生成报告（exit={completed.returncode}）：{completed.stderr[-500:] if completed.stderr else ''}")
        record("C-150-2", "150% 缩放窄窗口下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False, "缺少子进程报告")
        return
    try:
        child_report = json.loads(child_report_path.read_text(encoding="utf-8"))
    except Exception:
        record("C-150-1", "150% 缩放下浮框不被截断", "读取子进程报告", False, traceback.format_exc())
        record("C-150-2", "150% 缩放窄窗口下浮框不被截断", "读取子进程报告", False, "子进程报告解析失败")
        return
    for res in child_report.get("results") or ():
        entry = dict(res)
        entry["evidence"] = ["scale150/" + p for p in (entry.get("evidence") or ())]
        if not entry.get("id", "").startswith("C-150"):
            entry["id"] = "C-150-" + str(entry.get("id", ""))
        RESULTS.append(entry)
        detail = entry.get("detail")
        detail_text = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
        if len(detail_text) > 600:
            detail_text = detail_text[:600] + "..."
        log_line(f"[{entry['id']}] {entry['status']} {entry['item']} | {detail_text}")


def run_scale150_suite():
    run_scale_checks("150", "150% 缩放")


def main():
    args = configure_environment()
    mode = MODE
    try:
        boot(args)
    except Exception:
        record("ENV", "启动真实窗口环境", "启动内核与 ShellWindow", False, traceback.format_exc())
        report = write_reports(OUT_DIR)
        return 1
    env_summary = {
        "app": "BandScope ShellWindow (KernelRuntime)",
        "qt_platform": str(APP.platformName()),
        "qt_scale_factor": STATE.get("requested_scale_factor"),
        "qt_scale_factor_env_after_boot": os.environ.get("QT_SCALE_FACTOR"),
        "device_pixel_ratio": float(WINDOW.devicePixelRatioF()),
        "window_size": [int(WINDOW.width()), int(WINDOW.height())],
        "screen_available": [int(QtWidgets.QApplication.primaryScreen().availableGeometry().width()),
                             int(QtWidgets.QApplication.primaryScreen().availableGeometry().height())],
        "os": os.name,
    }
    STATE["env_summary"] = env_summary
    log_line(f"[env] platform={env_summary['qt_platform']} QT_SCALE_FACTOR={env_summary['qt_scale_factor']} dpr={env_summary['device_pixel_ratio']} window={env_summary['window_size']} screen={env_summary['screen_available']}")
    exit_code = 1
    try:
        if mode == "main":
            # 载入真实数据
            try:
                load_source_via_ui(DATA_PATH, display_name=DATA_PATH.stem)
            except Exception:
                record("ENV", "加载真实数据并打开主页", "经外壳命令 builtin.data.load_source", False, traceback.format_exc())
                report = write_reports(OUT_DIR)
                return 1
            run_main_suite()
            if not args.no_spawn_scale:
                spawn_scale150(DATA_PATH, OUT_DIR)
            else:
                record("C-150-1", "150% 缩放下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False, "已用 --no-spawn-scale 跳过", status="未验证")
                record("C-150-2", "150% 缩放窄窗口下浮框不被截断", "独立进程 QT_SCALE_FACTOR=1.5", False, "已用 --no-spawn-scale 跳过", status="未验证")
        else:
            try:
                load_source_via_ui(DATA_PATH, display_name=DATA_PATH.stem)
            except Exception:
                record("ENV", "加载真实数据并打开主页", "经外壳命令 builtin.data.load_source", False, traceback.format_exc())
                report = write_reports(OUT_DIR)
                return 1
            if mode == "curves":
                phase_b()
            else:
                run_scale150_suite()
        exit_code = exit_code_for_results(RESULTS)
    except Exception:
        record("FATAL", "验收脚本未捕获异常", "脚本主流程", False, traceback.format_exc())
        exit_code = 1
    finally:
        try:
            write_reports(OUT_DIR)
        except Exception:
            pass
        try:
            if WINDOW is not None:
                WINDOW.close()
                process_events(4)
        except Exception:
            pass
        try:
            if RUNTIME is not None:
                RUNTIME.shutdown()
                process_events(4)
        except Exception:
            pass
    log_line(f"[result] FAIL={any(r['status']=='失败' for r in RESULTS)} UNVERIFIED={any(r['status']=='未验证' for r in RESULTS)} exit={exit_code}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
