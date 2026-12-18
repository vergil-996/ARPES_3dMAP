# -*- coding: utf-8 -*-
"""v1.28.0 (1.x) parity operation implementations.

Used by ``v128_harness.py``; contract in ``SPEC.md``. This module never imports
``bandscope`` at import time: the harness first chdirs into the 1.x tree, puts it on
``sys.path`` and applies isolation, then imports this module. All ``bandscope``
imports therefore resolve to the 1.x tree.

Measurement rules (SPEC.md):
  * input timestamps are taken in a feeder thread with ``_parity_common.now_ms()``;
  * the endpoint of every sample is a visible state change read back from the
    control (slider value / control point / label text / active page id / menu
    visibility) or a pixel difference of a window capture (Win32 PrintWindow with
    PW_RENDERFULLCONTENT, which includes native VTK child windows);
  * drags coalesce intermediate frames and time the first frame that reaches or
    passes the target position; preview frame intervals and release->exact frame
    are recorded separately;
  * missing feedback is counted in the denominator (FeedbackStats.add(None)).
"""
from __future__ import annotations

import ctypes
import statistics
import threading
import time
import traceback
from ctypes import wintypes
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PyQt5.QtCore import (
    QEvent,
    QMimeData,
    QObject,
    QPoint,
    QPointF,
    QSignalBlocker,
    Qt,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt5.QtGui import QContextMenuEvent, QDropEvent, QImage, QMouseEvent
from PyQt5.QtWidgets import QApplication, QMenu

import _parity_common as common
from _parity_common import FeedbackStats, now_ms, operation_entry


def _log(message: str) -> None:
    print('[v128-ops] ' + str(message), flush=True)


# ---------------------------------------------------------------------------
# Fixed operation metadata (SPEC.md)
# ---------------------------------------------------------------------------
OP_ORDER: Tuple[str, ...] = (
    'startup_first_frame',
    'load_file_to_first_frame',
    'opacity_curve_drag',
    'timeline_frame_drag',
    'levels_range_drag',
    'colormap_switch',
    'page_switch',
    'source_switch',
    'view_open_close',
    'context_menu_open',
    'slice_xy_create',
    'selection_and_edc',
    'publication_preview_and_export',
)

OP_TITLES: Dict[str, str] = {
    'startup_first_frame': 'Startup to first interactive frame',
    'load_file_to_first_frame': 'Select data file to first interactive frame',
    'opacity_curve_drag': 'Opacity curve control point drag + release',
    'timeline_frame_drag': 'Timeline / frame handle drag + release',
    'levels_range_drag': 'Levels range handle drag + release',
    'colormap_switch': 'Switch output colormap',
    'page_switch': 'Page tree page switch',
    'source_switch': 'Data source switch',
    'view_open_close': 'Open / close view, zoom and restore',
    'context_menu_open': 'Canvas context menu popup',
    'slice_xy_create': 'Create XY slice from 3D home',
    'selection_and_edc': 'Box selection then create EDC',
    'publication_preview_and_export': 'Publication preview + export + readback',
}

OP_PHASES: Dict[str, Tuple[str, ...]] = {
    'startup_first_frame': ('launch_to_window_visible', 'window_to_first_paint'),
    'load_file_to_first_frame': (
        'select_to_first_feedback', 'feedback_to_data_card', 'axis_recognition',
        'auto_page_created', 'first_frame_rendered', 'longest_ui_freeze',
    ),
    'opacity_curve_drag': ('control_feedback', 'preview_interval', 'release_to_exact_frame'),
    'timeline_frame_drag': ('control_feedback', 'preview_interval', 'release_to_exact_frame'),
    'levels_range_drag': ('control_feedback', 'preview_interval', 'release_to_exact_frame'),
    'colormap_switch': ('control_feedback', 'image_refresh'),
    'page_switch': ('control_feedback', 'first_frame'),
    'source_switch': ('control_feedback', 'first_frame'),
    'view_open_close': ('control_feedback', 'first_frame'),
    'context_menu_open': ('input_to_menu_visible',),
    'slice_xy_create': ('command_to_first_frame',),
    'selection_and_edc': ('command_to_first_frame',),
    'publication_preview_and_export': ('preview_refresh', 'write', 'readback'),
}

#: Operations that are inherently heavy / single-shot in one native-window run.
OP_SAMPLE_CAPS: Dict[str, int] = {
    'startup_first_frame': 1,
    'load_file_to_first_frame': 3,          # 450 MB dataset per load
    'publication_preview_and_export': 3,    # full off-screen publication render
}

PIXEL_CHANGE_FRACTION = 0.0002  # >0.02% pixels changed => visible frame change


class OpSkipped(Exception):
    """Raised when an operation genuinely cannot be implemented on 1.x."""


# ---------------------------------------------------------------------------
# Win32 window capture (PrintWindow with PW_RENDERFULLCONTENT)
# ---------------------------------------------------------------------------
class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ('biSize', wintypes.DWORD),
        ('biWidth', wintypes.LONG),
        ('biHeight', wintypes.LONG),
        ('biPlanes', wintypes.WORD),
        ('biBitCount', wintypes.WORD),
        ('biCompression', wintypes.DWORD),
        ('biSizeImage', wintypes.DWORD),
        ('biXPelsPerMeter', wintypes.LONG),
        ('biYPelsPerMeter', wintypes.LONG),
        ('biClrUsed', wintypes.DWORD),
        ('biClrImportant', wintypes.DWORD),
    ]


_WIN32: Dict[str, Any] = {}
_WIN32_INIT = False


def _win32_api() -> Dict[str, Any]:
    """ctypes prototypes with explicit 64-bit-safe types (diag_3d_view pattern)."""
    global _WIN32_INIT
    if _WIN32_INIT:
        return _WIN32
    _WIN32_INIT = True
    try:
        user32 = ctypes.WinDLL('user32', use_last_error=True)
        gdi32 = ctypes.WinDLL('gdi32', use_last_error=True)
        hgdiobj = getattr(wintypes, 'HGDIOBJ', wintypes.HANDLE)
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        user32.GetWindowRect.restype = wintypes.BOOL
        user32.GetWindowDC.argtypes = [wintypes.HWND]
        user32.GetWindowDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        user32.ReleaseDC.restype = ctypes.c_int
        user32.PrintWindow.argtypes = [wintypes.HWND, wintypes.HDC, wintypes.UINT]
        user32.PrintWindow.restype = wintypes.BOOL
        gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
        gdi32.CreateCompatibleDC.restype = wintypes.HDC
        gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
        gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP
        gdi32.SelectObject.argtypes = [wintypes.HDC, hgdiobj]
        gdi32.SelectObject.restype = hgdiobj
        gdi32.GetDIBits.argtypes = [
            wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
            ctypes.c_void_p, ctypes.c_void_p, wintypes.UINT,
        ]
        gdi32.GetDIBits.restype = ctypes.c_int
        gdi32.DeleteObject.argtypes = [hgdiobj]
        gdi32.DeleteObject.restype = wintypes.BOOL
        gdi32.DeleteDC.argtypes = [wintypes.HDC]
        gdi32.DeleteDC.restype = wintypes.BOOL
        _WIN32.update({
            'user32': user32, 'gdi32': gdi32, 'hgdiobj': hgdiobj,
        })
    except Exception:  # pragma: no cover - non-Windows / unavailable GDI
        _WIN32.clear()
    return _WIN32


def win32_capture_image(hwnd: int) -> Optional[QImage]:
    """Grab one top-level window by HWND, including native child windows."""
    api = _win32_api()
    if not api or not hwnd:
        return None
    user32 = api['user32']
    gdi32 = api['gdi32']
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return None
    hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not hwnd_dc:
        return None
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bitmap)
    image = None
    try:
        ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 2)  # PW_RENDERFULLCONTENT
        if ok:
            header = _BITMAPINFOHEADER()
            header.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
            header.biWidth = width
            header.biHeight = -height
            header.biPlanes = 1
            header.biBitCount = 32
            header.biCompression = 0
            buffer = ctypes.create_string_buffer(width * height * 4)
            got = gdi32.GetDIBits(
                mem_dc, bitmap, 0, height, buffer, ctypes.byref(header), 0
            )
            if got:
                # QImage keeps the buffer reference; copy() detaches before it dies.
                image = QImage(
                    buffer, width, height, width * 4, QImage.Format_ARGB32
                ).copy()
    finally:
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)
    return image


def qimage_to_array(image: Optional[QImage]) -> Optional[np.ndarray]:
    if image is None or image.isNull():
        return None
    try:
        img = image.convertToFormat(QImage.Format_ARGB32)
        width, height = int(img.width()), int(img.height())
        if width <= 0 or height <= 0:
            return None
        ptr = img.constBits()
        ptr.setsize(img.byteCount())
        rows = img.bytesPerLine() // 4
        arr = np.frombuffer(ptr, dtype=np.uint8).reshape((height, rows, 4))[:, :width, :]
        return arr.copy()
    except Exception:
        try:
            img = image.convertToFormat(QImage.Format_ARGB32)
            data = img.bits().asstring(img.byteCount())
            rows = img.bytesPerLine() // 4
            arr = np.frombuffer(data, dtype=np.uint8).reshape((img.height(), rows, 4))
            return arr[:, :img.width(), :].copy()
        except Exception:
            return None


def changed_fraction(image_a: Optional[np.ndarray], image_b: Optional[np.ndarray]) -> Optional[float]:
    """Fraction of pixels whose channel difference exceeds a small tolerance."""
    if image_a is None or image_b is None:
        return None
    if image_a.shape != image_b.shape:
        return 1.0
    try:
        diff = np.abs(
            image_a.astype(np.int16) - image_b.astype(np.int16)
        ).max(axis=2)
        changed = int(np.count_nonzero(diff > 12))
        return float(changed) / float(diff.size)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Qt synthetic input helpers (real mouse/keyboard events)
# ---------------------------------------------------------------------------
def send_mouse_event(widget, event_type, pos, button=Qt.NoButton,
                     buttons=Qt.NoButton, modifiers=Qt.NoModifier) -> None:
    local = QPointF(float(pos.x()), float(pos.y()))
    glob = widget.mapToGlobal(QPoint(int(round(local.x())), int(round(local.y()))))
    event = QMouseEvent(event_type, local, QPointF(glob), button, buttons, modifiers)
    QApplication.sendEvent(widget, event)


def mouse_press(widget, pos, button=Qt.LeftButton) -> None:
    send_mouse_event(widget, QEvent.MouseButtonPress, pos, button, button)


def mouse_move(widget, pos, buttons=Qt.LeftButton) -> None:
    send_mouse_event(widget, QEvent.MouseMove, pos, Qt.NoButton, buttons)


def mouse_release(widget, pos, button=Qt.LeftButton) -> None:
    send_mouse_event(widget, QEvent.MouseButtonRelease, pos, button, Qt.NoButton)


def click_widget(widget, pos=None, button=Qt.LeftButton) -> None:
    if pos is None:
        pos = widget.rect().center()
    mouse_press(widget, pos, button)
    mouse_release(widget, pos, button)


def click_center(widget) -> None:
    if not widget.isEnabled():
        raise RuntimeError('widget is disabled: %s' % widget.objectName())
    click_widget(widget, widget.rect().center())


def safe_bool(fn: Callable[[], Any], default: bool = False) -> bool:
    try:
        return bool(fn())
    except Exception:
        return default


# ---------------------------------------------------------------------------
# Cross-thread input bridge + timed input helper
# ---------------------------------------------------------------------------
class _InputBridge(QObject):
    """Delivers a callable from the feeder thread to the GUI thread (queued)."""

    job = pyqtSignal(object, object)

    def __init__(self):
        super().__init__()
        self.job.connect(self._deliver, Qt.QueuedConnection)

    @pyqtSlot(object, object)
    def _deliver(self, fn, rec):
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            rec['error'] = repr(exc)
        finally:
            rec['fired'] = now_ms()
            ack = rec.get('ack')
            if ack is not None:
                ack.set()


def _emit_and_wait(bridge: _InputBridge, fn: Callable[[], Any],
                   timeout: float = 12.0) -> Tuple[bool, Optional[str]]:
    rec: Dict[str, Any] = {'ack': threading.Event(), 'error': None}
    bridge.job.emit(fn, rec)
    if not rec['ack'].wait(timeout):
        return False, 'timeout waiting for UI thread to run input'
    return rec.get('error') is None, rec.get('error')


class TimedInputs:
    """Records input timestamps off the UI thread and waits for visible state."""

    def __init__(self, app):
        self.app = app
        self.bridge = _InputBridge()

    def wait(self, predicate: Callable[[], Any], timeout_s: float,
             poll_s: float = 0.0015) -> Tuple[bool, float]:
        deadline = time.perf_counter() + max(0.0, float(timeout_s))
        while True:
            try:
                self.app.processEvents()
            except Exception:
                pass
            t = now_ms()
            if safe_bool(predicate):
                return True, t
            if time.perf_counter() >= deadline:
                return False, now_ms()
            if poll_s > 0:
                time.sleep(poll_s)

    def single(self, action: Callable[[], Any], predicate: Callable[[], Any],
               timeout_s: float, poll_s: float = 0.0015):
        """Run one input action from the feeder thread; return (elapsed, ok, rec)."""
        rec: Dict[str, Any] = {'t0': None, 'error': None, 'ack': None}

        def worker():
            rec['t0'] = now_ms()
            self.bridge.job.emit(action, rec)

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        ok, end_t = self.wait(predicate, timeout_s, poll_s)
        thread.join(0.5)
        t0 = rec.get('t0')
        if rec.get('error') and not ok:
            # Surface action errors only when the predicate did not succeed.
            pass
        elapsed = None
        if ok and t0 is not None:
            elapsed = max(0.0, end_t - t0)
        return elapsed, ok, rec


# ---------------------------------------------------------------------------
# Pixel probe
# ---------------------------------------------------------------------------
class PixelProbe:
    """Compares a region/window frame against a baseline capture.

    PrintWindow (PW_RENDERFULLCONTENT) can omit native OpenGL child windows on
    some drivers (see the diag_* capture scripts). A flat baseline crop (almost
    zero colour variance) is therefore treated as "pixel evidence unusable":
    operations then confirm the visible result through control/status readback
    and record that pixel diff was not observed, instead of waiting for pixels
    that can never change.
    """

    FLAT_STD_THRESHOLD = 0.5

    def __init__(self, capture_fn: Callable[[], Optional[np.ndarray]],
                 threshold: float = PIXEL_CHANGE_FRACTION):
        self._capture_fn = capture_fn
        self.threshold = float(threshold)
        self.baseline: Optional[np.ndarray] = None
        self.available = False
        self.pixel_usable = False
        self.last_fraction = 0.0

    def capture(self) -> Optional[np.ndarray]:
        arr = None
        try:
            arr = self._capture_fn()
        except Exception:
            arr = None
        if arr is not None:
            self.available = True
        return arr

    def reset(self) -> Optional[np.ndarray]:
        self.baseline = self.capture()
        self.last_fraction = 0.0
        self.pixel_usable = False
        if self.baseline is not None and self.baseline.size:
            try:
                std = float(self.baseline[..., :3].std())
                self.pixel_usable = std > self.FLAT_STD_THRESHOLD
            except Exception:
                self.pixel_usable = False
        return self.baseline

    def changed(self) -> bool:
        if not self.pixel_usable or self.baseline is None:
            return False
        arr = self.capture()
        if arr is None:
            return False
        frac = changed_fraction(self.baseline, arr)
        if frac is None:
            return False
        self.last_fraction = float(frac)
        return frac > self.threshold


# ---------------------------------------------------------------------------
# Operation result accumulator
# ---------------------------------------------------------------------------
class OpResult:
    def __init__(self, op_id: str, title: str):
        self.op_id = op_id
        self.title = title
        self.stats = FeedbackStats()
        self.phase_values: Dict[str, List[float]] = {}
        self.notes: List[str] = []
        self.skipped = False
        self.reason = ''
        self.samples_attempted = 0

    def phase(self, name: str, ms: Optional[float]) -> None:
        if ms is None:
            return
        try:
            value = float(ms)
        except (TypeError, ValueError):
            return
        if not (value == value):  # NaN guard
            return
        self.phase_values.setdefault(name, []).append(value)

    def note(self, text: str) -> None:
        text = str(text).strip()
        if text and text not in self.notes:
            self.notes.append(text)

    def phases(self) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        for name in OP_PHASES.get(self.op_id, ()):
            values = self.phase_values.get(name) or []
            ms = round(statistics.median(values), 3) if values else None
            out.append({'name': name, 'ms': ms})
        return out

    def to_entry(self) -> Dict[str, Any]:
        notes = '; '.join(self.notes)
        if self.skipped:
            return operation_entry(
                self.op_id, self.title, None, [], notes, True, self.reason
            )
        return operation_entry(
            self.op_id, self.title, self.stats, self.phases(), notes, False, ''
        )


class _Heartbeat(QObject):
    """QTimer-based UI-thread heartbeat; the largest inter-tick gap approximates
    the longest synchronous UI freeze while an input is being handled."""

    def __init__(self, interval_ms: int = 5):
        super().__init__()
        self.max_gap = 0.0
        self._last = now_ms()
        self.timer = QTimer(self)
        self.timer.setInterval(int(interval_ms))
        self.timer.timeout.connect(self._tick)

    def start(self) -> None:
        self._last = now_ms()
        self.max_gap = 0.0
        self.timer.start()

    def _tick(self) -> None:
        t = now_ms()
        gap = t - self._last
        self._last = t
        if gap > self.max_gap:
            self.max_gap = gap

    def stop(self) -> float:
        self.timer.stop()
        t = now_ms()
        gap = t - self._last
        if gap > self.max_gap:
            self.max_gap = gap
        return float(self.max_gap)


# ---------------------------------------------------------------------------
# Main driver: 1.x operation implementations
# ---------------------------------------------------------------------------
class V128Ops:
    def __init__(self, app, window, out_dir, data_path, paths, report, config=None):
        self.app = app
        self.window = window
        self.out_dir = Path(out_dir)
        self.captures_dir = self.out_dir / 'captures'
        self.captures_dir.mkdir(parents=True, exist_ok=True)
        self.data_path = Path(data_path)
        self.paths = paths or {}
        self.report = report
        self.inputs = TimedInputs(app)
        cfg = dict(config or {})
        self.max_samples = max(1, int(cfg.get('max_samples', 100)))
        self.budget_sec = max(1.0, float(cfg.get('budget_sec', 180.0)))
        self.startup_info: Dict[str, Any] = {}
        self.errors: List[Tuple[str, str]] = []
        self._messages: List[Tuple[str, str]] = []
        self._shots: set = set()
        self._refresh_seq = 0
        try:
            self.window.refreshFinished.connect(self._on_refresh_finished)
        except Exception:
            pass

    # -- refresh sequence hook ------------------------------------------------
    def _on_refresh_finished(self, *_args) -> None:
        self._refresh_seq += 1

    # -- capture helpers ------------------------------------------------------
    def capture_qwidget(self, widget) -> Optional[np.ndarray]:
        try:
            pixmap = widget.grab()
            if pixmap is None or pixmap.isNull():
                return None
            return qimage_to_array(pixmap.toImage())
        except Exception:
            return None

    def capture_window_cropped(self, crop_widget=None) -> Optional[np.ndarray]:
        image = None
        try:
            image = win32_capture_image(int(self.window.winId()))
        except Exception:
            image = None
        if image is not None and crop_widget is not None:
            try:
                frame = self.window.frameGeometry()
                sx = float(image.width()) / max(1.0, float(frame.width()))
                sy = float(image.height()) / max(1.0, float(frame.height()))
                origin = crop_widget.mapToGlobal(QPoint(0, 0))
                x = int(round((origin.x() - frame.x()) * sx))
                y = int(round((origin.y() - frame.y()) * sy))
                w = int(round(crop_widget.width() * sx))
                h = int(round(crop_widget.height() * sy))
                x = max(0, min(image.width() - 1, x))
                y = max(0, min(image.height() - 1, y))
                w = max(1, min(image.width() - x, w))
                h = max(1, min(image.height() - y, h))
                if w > 2 and h > 2:
                    image = image.copy(x, y, w, h)
            except Exception:
                pass
        if image is None:
            try:
                pixmap = self.window.grab()
                if pixmap is not None and not pixmap.isNull():
                    image = pixmap.toImage()
            except Exception:
                image = None
        return qimage_to_array(image)

    def save_shot(self, shot_id: str, kind: str = 'window', name: Optional[str] = None) -> None:
        if shot_id in self._shots:
            return
        self._shots.add(shot_id)
        filename = name or (shot_id + '.png')
        path = self.captures_dir / filename
        pix = None
        try:
            if kind == 'widget':
                dialog = self.window.__dict__.get('_publication_dialog')
                if dialog is None:
                    return
                pix = dialog.grab()
            elif kind == 'printwindow':
                image = win32_capture_image(int(self.window.winId()))
                pix = None
                if image is not None:
                    image.save(str(path))
            else:
                pix = self.window.grab()
            if pix is not None and not pix.isNull():
                pix.save(str(path))
            if path.exists():
                common.add_screenshot(self.report, shot_id, path, 'window' if kind != 'widget' else 'widget')
        except Exception:
            pass

    # -- Qt state helpers -----------------------------------------------------
    @property
    def workspace(self):
        return self.window.left_workspace

    def _status_text(self) -> str:
        try:
            return str(self.window.status_state.text())
        except Exception:
            return ''

    def _ready(self) -> bool:
        return bool(getattr(self.window, '_render_exact_ready', False)) and self._status_text() == '● 就绪'

    def _pump_short(self, seconds: float) -> None:
        deadline = time.perf_counter() + max(0.0, float(seconds))
        while time.perf_counter() < deadline:
            try:
                self.app.processEvents()
            except Exception:
                pass
            time.sleep(0.003)

    def wait_ready(self, timeout_s: float = 12.0, settle_s: float = 0.04) -> bool:
        ok, _ = self.inputs.wait(self._ready, timeout_s, 0.004)
        if settle_s > 0:
            self._pump_short(settle_s)
        return ok

    def _wait_deadline(self, predicate: Callable[[], Any], deadline_abs_ms: float,
                       poll_s: float = 0.004) -> Optional[float]:
        while True:
            try:
                self.app.processEvents()
            except Exception:
                pass
            t = now_ms()
            if safe_bool(predicate):
                return t
            if t >= deadline_abs_ms:
                return None
            time.sleep(poll_s)

    def _active_surfaces(self):
        try:
            vid = self.workspace.active_view_id
            if vid is None:
                return None
            return self.window.view_surfaces(vid)
        except Exception:
            return None

    def _active_plotter(self):
        surfaces = self._active_surfaces()
        return getattr(surfaces, 'plotter', None) if surfaces is not None else None

    def _active_overlay(self):
        surfaces = self._active_surfaces()
        overlay = getattr(surfaces, 'canvas_tool_overlay', None) if surfaces is not None else None
        if overlay is None:
            try:
                overlay = self.window.canvas_tool_overlay
            except Exception:
                overlay = None
        return overlay

    def _ensure_overlay_visible(self):
        overlay = self._active_overlay()
        if overlay is None:
            return None
        if not safe_bool(lambda: overlay.isVisible()):
            setter = getattr(overlay, 'set_focused', None)
            if callable(setter):
                try:
                    setter(True, animate=False)
                except TypeError:
                    try:
                        setter(True)
                    except Exception:
                        pass
                except Exception:
                    pass
            self._pump_short(0.2)
        return overlay

    def _find_tree_item(self, panel, page_id: str):
        tree = getattr(panel, 'tree', None)
        if tree is None:
            return None
        try:
            stack = [tree.topLevelItem(i) for i in range(tree.topLevelItemCount())]
            while stack:
                item = stack.pop()
                if tree.item_page_id(item) == str(page_id):
                    return item
                stack.extend(item.child(i) for i in range(item.childCount()))
        except Exception:
            return None
        return None

    def _page_in_tree(self, page_id: str) -> bool:
        panel = getattr(self.workspace, 'page_tree', None)
        return self._find_tree_item(panel, page_id) is not None

    def _click_page_tree_row(self, page_id: str) -> bool:
        panel = self.workspace.page_tree
        tree = panel.tree
        item = self._find_tree_item(panel, page_id)
        if item is None:
            return False
        parent = item.parent()
        while parent is not None:
            parent.setExpanded(True)
            parent = parent.parent()
        tree.scrollToItem(item)
        self._pump_short(0.08)
        rect = tree.visualItemRect(item)
        if rect.isEmpty() or rect.width() <= 1 or rect.height() <= 1:
            return False
        click_widget(tree.viewport(), rect.center())
        return True

    def _close_all_sources(self) -> None:
        manager = getattr(self.window, 'source_manager', None)
        if manager is None:
            return
        try:
            items = list(manager.source_items())
        except Exception:
            items = []
        for sid, _alias in items:
            try:
                self.window.close_source(sid)
            except Exception:
                pass
        self._pump_short(0.25)

    def ensure_data_loaded(self) -> bool:
        try:
            raw = getattr(self.window.core, 'raw_data', None)
        except Exception:
            raw = None
        if raw is not None:
            self.wait_ready(15.0)
            return True
        try:
            ok = bool(self.window.load_data(str(self.data_path)))
        except Exception:
            self.errors.append(('prelude', traceback.format_exc()))
            return False
        self.wait_ready(40.0)
        return ok

    def _is_home_3d(self, home_id: Optional[str] = None) -> bool:
        try:
            ws = self.workspace
            if home_id is not None and ws.current_page_id != home_id:
                return False
            ctx = getattr(self.window, 'current_render_context', None)
            if not isinstance(ctx, dict) or ctx.get('view') != '3d':
                return False
            stack = self.window.left_display_stack
            return int(stack.currentIndex()) == 0
        except Exception:
            return False

    def _ensure_home_3d(self) -> str:
        self.ensure_data_loaded()
        ws = self.workspace
        home_id = ws.home_page_id
        if home_id is None:
            raise OpSkipped('1.x workspace has no home page after loading data')
        if ws.current_page_id != home_id or not self._is_home_3d(home_id):
            try:
                ws.activate_page(home_id)
            except Exception:
                pass
            ok, _ = self.inputs.wait(lambda: self._is_home_3d(home_id), 5.0, 0.005)
            if not ok:
                refresh = getattr(self.window, 'global_refresh', None)
                if callable(refresh):
                    try:
                        refresh()
                    except Exception:
                        pass
                self.inputs.wait(lambda: self._is_home_3d(home_id), 10.0, 0.005)
        self.wait_ready(12.0)
        return home_id

    def _ensure_second_page(self) -> Tuple[str, str]:
        """Ensure at least two non-group pages exist (home + one result page)."""
        home_id = self._ensure_home_3d()
        ws = self.workspace
        others = [
            pid for pid, spec in ws.page_specs.items()
            if pid != home_id and getattr(spec, 'group_id', None) is None
        ]
        if others:
            return home_id, others[0]
        # Create an XY slice through the real overlay button; fallback to the slot.
        overlay = self._ensure_overlay_visible()
        created = None
        if overlay is not None:
            button = getattr(overlay, 'preset_buttons', {}).get('xy')
            if button is not None and safe_bool(lambda: button.isEnabled() and button.isVisible()):
                try:
                    click_center(button)
                except Exception:
                    pass
                ok, _ = self.inputs.wait(lambda: len(ws.page_specs) >= 2, 8.0, 0.005)
                if ok:
                    created = next((pid for pid in ws.page_specs if pid != home_id), None)
        if created is None:
            try:
                self.window.on_canvas_axis_slice('xy')
            except Exception:
                pass
            ok, _ = self.inputs.wait(lambda: len(ws.page_specs) >= 2, 8.0, 0.005)
            if ok:
                created = next((pid for pid in ws.page_specs if pid != home_id), None)
        if created is None:
            raise OpSkipped('could not create a second page on 1.x (XY slice button and slot both failed)')
        self.wait_ready(12.0)
        return home_id, created

    def _run_cleanup(self, new_page_id: str, home_id: str) -> None:
        ws = self.workspace
        try:
            ws.delete_page(new_page_id)
        except Exception:
            pass
        self._pump_short(0.15)
        if ws.current_page_id != home_id:
            try:
                ws.activate_page(home_id)
            except Exception:
                pass
            self.inputs.wait(lambda: ws.current_page_id == home_id, 5.0, 0.005)
        self.inputs.wait(lambda: self._is_home_3d(home_id), 10.0, 0.005)
        self.wait_ready(12.0)

    def _exact_after_release(self, rec: Dict[str, Any]) -> bool:
        """Visible exact-frame completion after a drag release.

        Evidence: status label is back at '● 就绪' AND (exact was pending before
        release, or the status label text changed, or a new refresh finished while
        the release event was handled).
        """
        if not self._ready():
            return False
        if rec.get('status_before') != self._status_text():
            return True
        if not rec.get('exact_before', False):
            return True
        if int(rec.get('refresh_seq_after_handler', 0)) > int(rec.get('refresh_seq_before', 0)):
            return True
        return False

    # -- generic drag runner ---------------------------------------------------
    def run_drag(self, *, press_fn, move_fns, release_fn, state_fn,
                 target_fn, exact_fn, timeout_s: float = 9.0,
                 gap_ms: float = 14.0) -> Dict[str, Any]:
        bridge = self.inputs.bridge
        rec: Dict[str, Any] = {
            'done': False, 'error': None, 'release_t': None,
            'exact_before': None, 'status_before': None, 'release_fired': False,
            'refresh_seq_before': 0, 'refresh_seq_after_handler': 0,
        }
        press_t: Dict[str, Any] = {'t': None}
        gap_s = max(0.001, float(gap_ms) / 1000.0)

        def wrapped_release():
            rec['exact_before'] = bool(getattr(self.window, '_render_exact_ready', False))
            rec['status_before'] = self._status_text()
            rec['refresh_seq_before'] = self._refresh_seq
            rec['release_fired'] = True
            release_fn()
            rec['refresh_seq_after_handler'] = self._refresh_seq

        def worker():
            try:
                press_t['t'] = now_ms()
                ok, err = _emit_and_wait(bridge, press_fn)
                if err:
                    rec['error'] = err
                    return
                for fn in move_fns:
                    time.sleep(gap_s)
                    ok, err = _emit_and_wait(bridge, fn)
                    if err:
                        rec['error'] = err
                        return
                time.sleep(gap_s)
                rec['release_t'] = now_ms()
                ok, err = _emit_and_wait(bridge, wrapped_release)
                if err:
                    rec['error'] = err
            except Exception as exc:  # noqa: BLE001
                rec['error'] = repr(exc)
            finally:
                rec['done'] = True

        base_state = state_fn()
        last_state = base_state
        first_change_t = None
        last_change_t = None
        target_t = None
        preview_deltas: List[float] = []
        exact_t = None
        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        deadline = time.perf_counter() + max(0.2, float(timeout_s))
        while True:
            try:
                self.app.processEvents()
            except Exception:
                pass
            t = now_ms()
            p_t = press_t.get('t')
            try:
                st = state_fn()
            except Exception:
                st = last_state
            if st != last_state:
                if p_t is not None and t >= p_t:
                    if first_change_t is None:
                        first_change_t = t
                    if last_change_t is not None:
                        preview_deltas.append(max(0.0, t - last_change_t))
                    last_change_t = t
                    if target_t is None and safe_bool(lambda: target_fn(st, base_state)):
                        target_t = t
                last_state = st
            if rec['release_fired'] and exact_t is None:
                try:
                    if exact_fn(rec):
                        exact_t = t
                except Exception:
                    pass
            if rec['done'] and (rec['release_t'] is None or exact_t is not None):
                break
            if time.perf_counter() >= deadline:
                break
            time.sleep(0.0008)
        thread.join(0.5)
        p_t = press_t.get('t')
        out: Dict[str, Any] = {'press_t': p_t, 'error': rec.get('error')}
        out['first_change_ms'] = (
            max(0.0, first_change_t - p_t) if (p_t is not None and first_change_t is not None) else None
        )
        out['last_change_ms'] = (
            max(0.0, last_change_t - p_t) if (p_t is not None and last_change_t is not None) else None
        )
        out['target_ms'] = (
            max(0.0, target_t - p_t) if (p_t is not None and target_t is not None) else None
        )
        out['preview_deltas'] = preview_deltas
        out['release_to_exact_ms'] = (
            max(0.0, exact_t - rec['release_t'])
            if (exact_t is not None and rec.get('release_t') is not None) else None
        )
        out['exact_found'] = exact_t is not None
        out['timeout'] = time.perf_counter() >= deadline
        return out

    # -- generic first-frame waiter -------------------------------------------
    def await_first_frame(self, t0_abs: float, probe: Optional[PixelProbe],
                          state_pred: Callable[[], Any], timeout_s: float,
                          pixel_grace_s: float = 1.5) -> Tuple[Optional[float], bool, bool]:
        """Returns (elapsed_ms_from_t0, state_ok, pixel_confirmed).

        The visible-state readback (control/label/status) is the primary endpoint.
        A pixel diff is checked as extra visible evidence; when pixel evidence is
        unusable (flat crop / capture unsupported) or does not arrive within a
        short grace window after the state is already true, the state-confirmed
        time is returned with pixel_confirmed=False and the caller notes it.
        """
        deadline = time.perf_counter() + max(0.05, float(timeout_s))
        state_ok_t: Optional[float] = None
        state_ok_perf: Optional[float] = None
        while True:
            try:
                self.app.processEvents()
            except Exception:
                pass
            t = now_ms()
            if safe_bool(state_pred):
                if state_ok_t is None:
                    state_ok_t = t
                    state_ok_perf = time.perf_counter()
                if probe is None or not probe.pixel_usable:
                    return max(0.0, state_ok_t - t0_abs), True, False
                if probe.changed():
                    return max(0.0, t - t0_abs), True, True
                if state_ok_perf is not None and (time.perf_counter() - state_ok_perf) >= pixel_grace_s:
                    return max(0.0, state_ok_t - t0_abs), True, False
            if time.perf_counter() >= deadline:
                if state_ok_t is not None:
                    return max(0.0, state_ok_t - t0_abs), True, False
                return None, False, False
            time.sleep(0.012)

    def _sample_limit(self, op_id: str) -> int:
        cap = OP_SAMPLE_CAPS.get(op_id)
        limit = self.max_samples
        if cap is not None:
            limit = min(limit, int(cap))
        return max(1, int(limit))

    # =====================================================================
    # 1. startup_first_frame
    # =====================================================================
    def op_startup_first_frame(self, result: OpResult) -> None:
        info = self.startup_info or {}
        p0 = info.get('process_start_ms')
        visible = info.get('window_visible_ms')
        paint = info.get('first_paint_ms')
        if p0 is None or visible is None:
            raise OpSkipped('startup timestamps were not captured by the harness prelude')
        result.samples_attempted = 1
        launch_ms = max(0.0, float(visible) - float(p0))
        result.phase('launch_to_window_visible', launch_ms)
        if paint is not None:
            paint_ms = max(0.0, float(paint) - float(visible))
            result.phase('window_to_first_paint', paint_ms)
            result.stats.add(max(0.0, float(paint) - float(p0)))
        else:
            result.stats.add(None)
            result.note('first paint was not confirmed within the startup prelude timeout')
        result.note(
            'Measured once in this single native-window harness run: PROCESS_START_MS '
            '(taken at harness module import, before PyQt5/product imports) -> window '
            'shown/maximized and exposed -> first painted non-uniform frame. Interpreter '
            'startup before the script import is excluded and no extra fresh processes '
            'were launched (single-window constraint), so 1 sample.'
        )

    # =====================================================================
    # 2. load_file_to_first_frame
    # =====================================================================
    def op_load_file_to_first_frame(self, result: OpResult) -> None:
        import bandscope.app.refactored_app as refactored_app

        class _StubFileDialog:
            @staticmethod
            def getOpenFileName(*_args, **_kwargs):
                return (str(self.data_path), 'NumPy Files (*.npz)')

            @staticmethod
            def getSaveFileName(*_args, **_kwargs):
                return ('', '')

            @staticmethod
            def getOpenFileNames(*_args, **_kwargs):
                return ([], '')

            @staticmethod
            def getExistingDirectory(*_args, **_kwargs):
                return ''

        orig_qfd = getattr(refactored_app, 'QFileDialog', None)
        had_show = '_show_message' in self.window.__dict__
        orig_show = self.window._show_message

        def _quiet_show(title, text, icon=0):
            self._messages.append((str(title), str(text)))

        refactored_app.QFileDialog = _StubFileDialog
        self.window._show_message = _quiet_show
        heartbeat = _Heartbeat(5)
        try:
            limit = self._sample_limit('load_file_to_first_frame')
            started = time.perf_counter()
            timeout_s = 90.0
            for index in range(limit):
                if index > 0 and (time.perf_counter() - started) > self.budget_sec:
                    result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                        index, limit, self.budget_sec))
                    break
                # fresh load from the empty state, like launching and choosing a file
                self._close_all_sources()
                self._pump_short(0.35)
                panel = self.workspace.page_tree
                btn = self.window.btn_tb_load
                if not safe_bool(lambda: btn.isEnabled() and btn.isVisible()):
                    result.note('打开数据 button is not visible/enabled before sample %d' % index)
                    break
                base = {
                    'status_state': self._status_text(),
                    'status_page': str(self.window.status_page.text()),
                    'status_info': str(self.window.status_info.text()),
                    'card_visible': bool(panel.source_card.isVisible()),
                    'tree_count': int(panel.tree.topLevelItemCount()),
                    'home_id': self.workspace.home_page_id,
                }
                probe = PixelProbe(lambda: self.capture_window_cropped(None))
                probe.reset()
                heartbeat.start()
                result.samples_attempted += 1
                action = lambda: click_center(btn)

                def feedback_pred():
                    if self._status_text() != base['status_state']:
                        return True
                    if str(self.window.status_page.text()) != base['status_page']:
                        return True
                    if str(self.window.status_info.text()) != base['status_info']:
                        return True
                    if bool(panel.source_card.isVisible()) != base['card_visible']:
                        return True
                    if int(panel.tree.topLevelItemCount()) != base['tree_count']:
                        return True
                    if self.workspace.home_page_id != base['home_id']:
                        return True
                    return getattr(self.window.core, 'raw_data', None) is not None

                feedback_ms, ok, rec = self.inputs.single(action, feedback_pred, timeout_s, 0.004)
                if not ok or feedback_ms is None or rec.get('t0') is None:
                    result.stats.add(None)
                    result.note('sample %d: no visible feedback after 打开数据 click (timeout %.0fs)' % (
                        index, timeout_s))
                    self._messages and result.note('dialogs: %r' % (self._messages[-2:],))
                    heartbeat.stop()
                    break
                result.stats.add(feedback_ms)
                result.phase('select_to_first_feedback', feedback_ms)
                t0_abs = rec['t0']
                t_fb_abs = t0_abs + feedback_ms
                deadline_abs = t0_abs + timeout_s * 1000.0

                def card_pred():
                    state_text = str(panel.source_state.text() or '')
                    return (
                        self.workspace.home_page_id != base['home_id']
                        and getattr(self.window.core, 'raw_data', None) is not None
                        and panel.source_card.isVisible()
                        # 本数据文件的 E 轴是索引坐标：1.x 载入后停在「待确认」直到用户确认轴分配，
                        # 首帧在确认前就已渲染。这里把「待确认」也视为数据卡已填充，否则该阶段会
                        # 空等到超时，后面各阶段的时刻都被盖成超时时刻。
                        and (state_text.endswith('已载入') or state_text.endswith('待确认'))
                        and bool(panel.source_name.text().strip())
                        and bool(panel.source_meta.text().strip())
                    )

                t_card = self._wait_deadline(card_pred, deadline_abs)
                if t_card is not None:
                    result.phase('feedback_to_data_card', max(0.0, t_card - t_fb_abs))
                    if str(panel.source_state.text() or '').endswith('待确认'):
                        result.note(
                            'sample %d: source card shows 待确认 (axis confirmation pending); '
                            'first frame measured before any axis dialog' % index
                        )
                else:
                    result.note('sample %d: data card not populated before timeout' % index)

                def axis_pred():
                    bar = self.window.timeline_bar
                    slider = bar.slider_time
                    core = self.window.core
                    coords = getattr(core, 'coords', None) or {}
                    has_axes = all(
                        key in coords and coords[key] is not None and len(coords[key]) > 0
                        for key in ('X', 'Y', 'E', 'delay')
                    )
                    return (
                        bar.isVisible()
                        and slider.isEnabled()
                        and int(slider.maximum()) >= 1
                        and bar.time_interval_control.range_slider.isEnabled()
                        and getattr(core, 'axis_assignment', None) is not None
                        and has_axes
                    )

                t_axis = self._wait_deadline(axis_pred, deadline_abs)
                if t_axis is not None:
                    result.phase('axis_recognition', max(0.0, t_axis - t0_abs))
                else:
                    result.note('sample %d: axis/timeline recognition not observed' % index)

                def page_pred():
                    home = self.workspace.home_spec()
                    if home is None or home.page_id == base['home_id']:
                        return False
                    return (
                        self.workspace.view_for_page(home.page_id) is not None
                        and self._find_tree_item(panel, home.page_id) is not None
                    )

                t_page = self._wait_deadline(page_pred, deadline_abs)
                if t_page is not None:
                    result.phase('auto_page_created', max(0.0, t_page - t0_abs))
                else:
                    result.note('sample %d: automatic home page not observed' % index)

                def frame_pred():
                    home = self.workspace.home_spec()
                    if home is None:
                        return False
                    ctx = getattr(self.window, 'current_render_context', None)
                    return (
                        self._ready()
                        and getattr(self.window, '_render_context_page_id', None) == home.page_id
                        and isinstance(ctx, dict) and ctx.get('view') == '3d'
                    )

                remaining_s = max(0.5, (deadline_abs - now_ms()) / 1000.0)
                frame_ms, frame_ok, pixel_ok = self.await_first_frame(
                    t0_abs, probe, frame_pred, remaining_s
                )
                if frame_ms is not None:
                    result.phase('first_frame_rendered', frame_ms)
                    if not pixel_ok:
                        result.note('sample %d: first frame confirmed via status/page readback (pixel diff not observed)' % index)
                else:
                    result.note('sample %d: first rendered frame not observed' % index)
                freeze_ms = heartbeat.stop()
                result.phase('longest_ui_freeze', freeze_ms)
                if index == 0:
                    self.save_shot('load_first_frame', 'window')
                if self._messages:
                    result.note('non-modal messages recorded during load: %r' % (self._messages[-3:],))
                _log('load sample %d: feedback=%.1fms freeze=%.1fms frame=%s' % (
                    index, feedback_ms, freeze_ms, ('%.1fms' % frame_ms) if frame_ms is not None else 'missing'))
            result.note(
                'Timeline milestones measured from the 打开数据 click input timestamp; '
                'feedback_to_data_card is the delta from first feedback. The 450 MB NPZ '
                'load runs synchronously in the Qt slot, so first visible feedback arrives '
                'only when the slot returns (UI freeze included). Sources are closed between '
                'samples to bound memory; the last loaded source is kept for later operations.'
            )
        finally:
            try:
                heartbeat.stop()
            except Exception:
                pass
            if orig_qfd is not None:
                refactored_app.QFileDialog = orig_qfd
            if had_show:
                self.window._show_message = orig_show
            else:
                try:
                    del self.window._show_message
                except AttributeError:
                    pass

    # =====================================================================
    # 3. opacity_curve_drag
    # =====================================================================
    def op_opacity_curve_drag(self, result: OpResult) -> None:
        self._ensure_home_3d()
        page = self.window.page_render
        curve = page.opacity_editor.curve
        if not safe_bool(lambda: curve.isVisible()):
            raise OpSkipped('opacity curve widget is not visible on the 3D home page')
        limit = self._sample_limit('opacity_curve_drag')
        started = time.perf_counter()
        default_points = [(0.0, 0.0), (0.5, 0.5), (1.0, 1.0)]
        unreached = 0
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            # Reset to the default three-point curve before every gesture (prep).
            try:
                curve.set_points(default_points)
                self._pump_short(0.03)
            except Exception:
                pass
            if len(curve.points()) < 3:
                result.note('curve has fewer than 3 control points; cannot drag internal point')
                break
            plot = curve._plot_rect()
            start = curve.point_position(1)
            direction = 1 if index % 2 == 0 else -1
            dx = plot.width() * 0.24 * direction
            dy = -plot.height() * 0.24 * direction
            target_x = float(np.clip(start.x() + dx, plot.left() + 2, plot.right() - 2))
            target_y = float(np.clip(start.y() + dy, plot.top() + 2, plot.bottom() - 2))
            target_intensity = float(np.clip((target_x - plot.left()) / max(1.0, plot.width()), 0.0, 1.0))
            target_alpha = float(np.clip((plot.bottom() - target_y) / max(1.0, plot.height()), 0.0, 1.0))
            steps = 8
            sx, sy = float(start.x()), float(start.y())
            move_positions = [
                QPointF(sx + (target_x - sx) * k / steps, sy + (target_y - sy) * k / steps)
                for k in range(1, steps + 1)
            ]
            press_pos = QPointF(sx, sy)
            release_pos = QPointF(target_x, target_y)

            def state_fn():
                pts = tuple((round(float(x), 5), round(float(a), 5)) for x, a in curve.points())
                return (pts, curve.selected_index())

            def target_fn(st, _base):
                pts = st[0]
                if len(pts) < 2:
                    return False
                ix, alpha = pts[1]
                if direction > 0:
                    return ix >= target_intensity - 0.02 and alpha >= target_alpha - 0.02
                return ix <= target_intensity + 0.02 and alpha <= target_alpha + 0.02

            move_fns = []
            for pos in move_positions:
                move_fns.append(lambda p=pos: mouse_move(curve, p))
            out = self.run_drag(
                press_fn=lambda: mouse_press(curve, press_pos),
                move_fns=move_fns,
                release_fn=lambda: mouse_release(curve, release_pos),
                state_fn=state_fn,
                target_fn=target_fn,
                exact_fn=self._exact_after_release,
                timeout_s=10.0,
                gap_ms=14.0,
            )
            result.samples_attempted += 1
            first_ms = out.get('first_change_ms')
            if first_ms is None:
                result.stats.add(None)
                result.note('sample %d: no visible opacity curve change (error=%s)' % (
                    index, out.get('error')))
                if index == 0:
                    break
                continue
            result.stats.add(first_ms)
            result.phase('control_feedback', first_ms)
            if out.get('target_ms') is None:
                unreached += 1
            for delta in out.get('preview_deltas') or ():
                if delta > 0.05:
                    result.phase('preview_interval', delta)
            if out.get('release_to_exact_ms') is not None:
                result.phase('release_to_exact_frame', out['release_to_exact_ms'])
            if index == 0:
                self.save_shot('opacity_after_drag', 'window')
        if unreached:
            result.note('%d gestures did not reach the scripted target (feedback still counted via first visible change)' % unreached)
        result.note(
            'OpacityCurveCanvas (page_render.opacity_editor.curve): middle control point '
            'dragged with real mouse press/move/release; curve points reset to defaults before '
            'each gesture (prep). Visible state readback = curve.points() + selected_index(). '
            'release_to_exact_frame = release input -> exact refresh finished (status label 就绪 '
            '+ refreshFinished/ready transition).'
        )

    # =====================================================================
    # 4. timeline_frame_drag
    # =====================================================================
    def op_timeline_frame_drag(self, result: OpResult) -> None:
        self._ensure_home_3d()
        bar = self.window.timeline_bar
        slider = bar.slider_time
        rs = bar.time_interval_control.range_slider
        if self.window.time_space is None or self.window.time_interval is None:
            raise OpSkipped('loaded data has no 4th time/scan axis on the 3D home page')
        if int(slider.maximum()) < 3:
            raise OpSkipped('time axis has fewer than 3 frames (maximum=%s)' % slider.maximum())
        coords = np.asarray(self.window.time_space.coords, dtype=float)
        max_frame = int(slider.maximum())
        target_frame = max(1, int(round(max_frame * 0.45)))
        target_phys = float(coords[min(target_frame, len(coords) - 1)])
        step_phys = abs(float(coords[1] - coords[0])) if len(coords) > 1 else 1.0
        limit = self._sample_limit('timeline_frame_drag')
        started = time.perf_counter()
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            # Reset to frame 0 (locked single frame) before each gesture (prep).
            try:
                slider.setValue(0)
            except Exception:
                pass
            self.wait_ready(8.0)
            self._pump_short(0.05)
            if not safe_bool(lambda: rs.isEnabled() and rs.isVisible() and bar.isVisible()):
                result.note('timeline range slider is not visible/enabled; stopping')
                break
            start_x = float(rs.handle_center('low'))
            y = float(rs.TRACK_Y)
            try:
                target_x = float(rs._x_for(target_phys))
            except Exception:
                left = float(rs._track_left()); right = float(rs._track_right())
                span = float(self.window.time_space.physical_span) or 1.0
                ratio = (target_phys - float(self.window.time_space.minimum)) / span
                target_x = left + max(0.0, min(1.0, ratio)) * (right - left)
            steps = 8
            move_fns = []
            for k in range(1, steps + 1):
                x = start_x + (target_x - start_x) * k / steps
                move_fns.append(lambda p=QPointF(x, y): mouse_move(rs, p))
            press_pos = QPointF(start_x, y)
            release_pos = QPointF(target_x, y)

            def state_fn():
                interval = self.window.time_interval
                center = float(interval.center) if interval is not None else None
                hx = round(float(rs.handle_center('low')), 1)
                return (int(slider.value()), round(center, 6) if center is not None else None, hx)

            def target_fn(st, base):
                frame = st[0]
                center = st[1]
                if frame >= target_frame:
                    return True
                if center is None or base[1] is None:
                    return False
                if target_phys >= base[1]:
                    return center >= target_phys - 0.35 * step_phys
                return center <= target_phys + 0.35 * step_phys

            out = self.run_drag(
                press_fn=lambda: mouse_press(rs, press_pos),
                move_fns=move_fns,
                release_fn=lambda: mouse_release(rs, release_pos),
                state_fn=state_fn,
                target_fn=target_fn,
                exact_fn=self._exact_after_release,
                timeout_s=10.0,
                gap_ms=14.0,
            )
            result.samples_attempted += 1
            first_ms = out.get('first_change_ms')
            if first_ms is None:
                result.stats.add(None)
                result.note('sample %d: no visible timeline change (error=%s)' % (
                    index, out.get('error')))
                if index == 0:
                    break
                continue
            result.stats.add(first_ms)
            result.phase('control_feedback', first_ms)
            for delta in out.get('preview_deltas') or ():
                if delta > 0.05:
                    result.phase('preview_interval', delta)
            if out.get('release_to_exact_ms') is not None:
                result.phase('release_to_exact_frame', out['release_to_exact_ms'])
            if out.get('target_ms') is None:
                result.note('sample %d did not reach target frame %d' % (index, target_frame))
            if index == 0:
                self.save_shot('timeline_after_drag', 'window')
            if index % 10 == 0:
                _log('timeline sample %d: first=%.1fms exact=%s' % (
                    index, first_ms, out.get('release_to_exact_ms')))
        result.note(
            'DualRangeSlider (timeline_bar.time_interval_control.range_slider): collapsed '
            'single-frame handle dragged right from frame 0 to ~45% of the scan axis with '
            'real mouse press/move/release; slider_time.setValue(0) resets the frame between '
            'gestures (prep, untimed). Readback = slider_time.value(), time_interval.center, '
            'handle x. Release -> interactionFinished -> exact refresh.'
        )

    # =====================================================================
    # 5. levels_range_drag
    # =====================================================================
    def _reset_levels(self) -> None:
        page = self.window.page_render
        blockers = [QSignalBlocker(page.s_low), QSignalBlocker(page.s_gamma), QSignalBlocker(page.s_up)]
        try:
            page.s_low.setValue(0)
            page.s_gamma.setValue(50)
            page.s_up.setValue(100)
        finally:
            del blockers
        try:
            page.levels_editor.sync_from_proxies()
        except Exception:
            pass
        try:
            self.window.flush_render_levels_refresh()
        except Exception:
            pass
        self.wait_ready(12.0)

    def op_levels_range_drag(self, result: OpResult) -> None:
        self._ensure_home_3d()
        page = self.window.page_render
        editor = page.levels_editor
        if not safe_bool(lambda: editor.isVisible()):
            raise OpSkipped('levels editor widget is not visible on the 3D home page')
        limit = self._sample_limit('levels_range_drag')
        started = time.perf_counter()
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            self._reset_levels()
            self._pump_short(0.04)
            try:
                positions = editor._handle_positions()
                y = float(editor._handle_center_y())
                track = editor._track_rect()
            except Exception as exc:
                result.note('cannot read levels geometry: %r' % (exc,))
                break
            if 'white' not in positions:
                result.note('levels editor has no white handle')
                break
            start_x = float(positions['white'])
            target_x = float(track.left() + track.width() * 0.60)
            start_up = int(page.s_up.value())
            steps = 8
            move_fns = []
            for k in range(1, steps + 1):
                x = start_x + (target_x - start_x) * k / steps
                move_fns.append(lambda p=QPointF(x, y): mouse_move(editor, p))
            press_pos = QPointF(start_x, y)
            release_pos = QPointF(target_x, y)

            def state_fn():
                pos = editor._handle_positions()
                return (
                    int(page.s_low.value()), int(page.s_gamma.value()), int(page.s_up.value()),
                    round(float(pos.get('white', 0.0)), 1),
                )

            def target_fn(st, _base):
                if st[3] <= target_x + 1.5:
                    return True
                return st[2] <= start_up - 10

            out = self.run_drag(
                press_fn=lambda: mouse_press(editor, press_pos),
                move_fns=move_fns,
                release_fn=lambda: mouse_release(editor, release_pos),
                state_fn=state_fn,
                target_fn=target_fn,
                exact_fn=self._exact_after_release,
                timeout_s=10.0,
                gap_ms=14.0,
            )
            result.samples_attempted += 1
            first_ms = out.get('first_change_ms')
            if first_ms is None:
                result.stats.add(None)
                result.note('sample %d: no visible levels change (error=%s)' % (
                    index, out.get('error')))
                if index == 0:
                    break
                continue
            result.stats.add(first_ms)
            result.phase('control_feedback', first_ms)
            for delta in out.get('preview_deltas') or ():
                if delta > 0.05:
                    result.phase('preview_interval', delta)
            if out.get('release_to_exact_ms') is not None:
                result.phase('release_to_exact_frame', out['release_to_exact_ms'])
            if out.get('target_ms') is None:
                result.note('sample %d did not reach target white handle position' % index)
            if index == 0:
                self.save_shot('levels_after_drag', 'window')
        result.note(
            'LevelsEditor white (upper) handle dragged left from ~right edge to 60% of the '
            'track with real mouse press/move/release; proxy sliders reset to 0/50/100 with '
            'signals blocked + flush_render_levels_refresh before each gesture (prep, untimed). '
            'Readback = s_low/s_gamma/s_up values + white handle x. Release -> sliderReleased '
            '-> flush_render_levels_refresh exact refresh.'
        )

    # =====================================================================
    # 6. colormap_switch
    # =====================================================================
    def op_colormap_switch(self, result: OpResult) -> None:
        self._ensure_home_3d()
        page = self.window.page_render
        selector = page.colormap_selector
        if not safe_bool(lambda: selector.isVisible()):
            raise OpSkipped('output colormap selector is not visible on the 3D home page')
        cycle = [name for name in ('viridis', 'magma', 'plasma', 'coolwarm', 'inferno')]
        limit = self._sample_limit('colormap_switch')
        started = time.perf_counter()
        fallbacks = 0
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            current = str(selector.current_colormap())
            target = next((name for name in cycle if name != current), None)
            if target is None:
                result.note('no alternative colormap available')
                break
            self._ensure_home_3d()
            # open the menu (non-timed prep)
            if selector.menu_visible():
                selector.close_menu()
                self._pump_short(0.05)
            try:
                click_center(selector)
            except Exception:
                pass
            ok, _ = self.inputs.wait(lambda: selector.menu_visible(), 1.5, 0.004)
            if not ok:
                fallbacks += 1
                try:
                    selector.open_menu()
                except Exception:
                    pass
                ok, _ = self.inputs.wait(lambda: selector.menu_visible(), 1.5, 0.004)
            if not ok:
                result.note('sample %d: colormap menu did not open' % index)
                result.samples_attempted += 1
                result.stats.add(None)
                if fallbacks > 2 and index > 2:
                    break
                continue
            menu = selector.menu()
            row = menu.row_for(target) if menu is not None else None
            if row is None:
                result.note('sample %d: menu row for %s missing' % (index, target))
                try:
                    selector.close_menu()
                except Exception:
                    pass
                result.samples_attempted += 1
                result.stats.add(None)
                continue
            try:
                menu.scroll.ensureWidgetVisible(row)
                self._pump_short(0.05)
            except Exception:
                pass
            if not safe_bool(lambda: row.isVisible()):
                result.note('sample %d: menu row %s not visible after scroll' % (index, target))
            row_pos = QPoint(int(row.width() // 2), int(row.height() // 2))
            plotter = self._active_plotter()
            probe = PixelProbe(lambda: self.capture_window_cropped(plotter))
            # baseline: capture after menu overlay is open, but crop to the plotter
            # region of the main window so menu pixels are outside the probe.
            probe.reset()
            result.samples_attempted += 1

            def control_pred():
                return (
                    str(selector.current_colormap()) == target
                    and str(selector.name_label.text()) == target
                )

            action = lambda: click_widget(row, row_pos)
            control_ms, ok, rec = self.inputs.single(action, control_pred, 4.0, 0.0015)
            try:
                if selector.menu_visible():
                    selector.close_menu()
            except Exception:
                pass
            if not ok or control_ms is None:
                result.stats.add(None)
                result.note('sample %d: colormap label did not change to %s' % (index, target))
                continue
            result.stats.add(control_ms)
            result.phase('control_feedback', control_ms)
            t0_abs = rec['t0']

            def image_pred():
                return self._ready() and str(selector.current_colormap()) == target

            image_ms, image_ok, pixel_ok = self.await_first_frame(t0_abs, probe, image_pred, 12.0)
            if image_ms is not None:
                result.phase('image_refresh', image_ms)
                if not pixel_ok:
                    result.note('sample %d: image refresh confirmed via ready/label readback (pixel diff not observed)' % index)
            else:
                result.note('sample %d: image refresh not observed after colormap change' % index)
            if index == 0:
                self.save_shot('colormap_after_switch', 'window')
            if index % 10 == 0:
                _log('colormap sample %d -> %s: control=%.1fms image=%s' % (
                    index, target, control_ms, image_ms))
        if fallbacks:
            result.note('%d menu opens used selector.open_menu() fallback after selector click' % fallbacks)
        result.note(
            'OutputColormapSelector (page_render.colormap_selector): menu opened by clicking '
            'the selector row, target ColormapMenuRow clicked with real mouse press/release '
            '(row activated -> colormap_changed -> exact TRANSFER_FUNCTION refresh). Readback '
            '= selector.current_colormap()/name_label text; image_refresh = plotter-cropped '
            'PrintWindow pixel diff + ready status.'
        )

    # =====================================================================
    # 7. page_switch
    # =====================================================================
    def op_page_switch(self, result: OpResult) -> None:
        home_id, extra_id = self._ensure_second_page()
        ws = self.workspace
        panel = ws.page_tree
        tree = panel.tree
        limit = self._sample_limit('page_switch')
        started = time.perf_counter()
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            current = ws.current_page_id
            target = home_id if current != home_id else extra_id
            spec = ws.page_by_id(target)
            if spec is None:
                result.note('target page %s no longer exists; stopping' % target)
                break
            item = self._find_tree_item(panel, target)
            if item is None:
                result.note('target page %s not in page tree; stopping' % target)
                break
            parent = item.parent()
            while parent is not None:
                parent.setExpanded(True)
                parent = parent.parent()
            tree.scrollToItem(item)
            self._pump_short(0.08)
            rect = tree.visualItemRect(item)
            if rect.isEmpty() or rect.width() <= 1 or rect.height() <= 1:
                result.note('page tree row for %s is not visible (rect empty)' % target)
                break
            click_pos = rect.center()
            old_page = ws.current_page_id
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()
            result.samples_attempted += 1

            def control_pred():
                if ws.current_page_id != target:
                    return False
                if str(self.window.status_page.text()) != str(spec.title):
                    return False
                panel_current = getattr(panel, '_current_page_id', None)
                if panel_current is not None and panel_current != target:
                    return False
                return True

            action = lambda: click_widget(tree.viewport(), click_pos)
            control_ms, ok, rec = self.inputs.single(action, control_pred, 3.0, 0.002)
            if not ok or control_ms is None:
                result.stats.add(None)
                result.note('sample %d: page did not switch to %s' % (index, str(spec.title)))
                continue
            result.stats.add(control_ms)
            result.phase('control_feedback', control_ms)
            t0_abs = rec['t0']

            def frame_pred():
                if ws.current_page_id != target:
                    return False
                if not self._ready():
                    return False
                rid = getattr(self.window, '_render_context_page_id', None)
                if rid is not None and rid != target:
                    return False
                return str(self.window.status_page.text()) == str(spec.title)

            frame_ms, frame_ok, pixel_ok = self.await_first_frame(t0_abs, probe, frame_pred, 12.0)
            if frame_ms is not None:
                result.phase('first_frame', frame_ms)
                if not pixel_ok:
                    result.note('sample %d: first frame confirmed via status/page readback (pixel diff not observed)' % index)
            else:
                result.note('sample %d: first frame after page switch not observed' % index)
            if index == 0:
                self.save_shot('page_after_switch', 'window')
        result.note(
            'PageTreeView row clicked with real mouse press/release on the tree viewport '
            '(expanding parents and scrolling the row into view first). Readback = '
            'workspace.current_page_id + tree.currentItem() + status_page title; first_frame '
            '= render context page id + ready status + whole-window PrintWindow pixel diff.'
        )

    # =====================================================================
    # 8. source_switch
    # =====================================================================
    def _ensure_second_source(self) -> Optional[str]:
        """Load a second source with the real load path (same file, no 450 MB copy)."""
        manager = getattr(self.window, 'source_manager', None)
        if manager is None:
            raise OpSkipped('source manager is not available on this 1.x window')
        try:
            items = list(manager.source_items())
        except Exception:
            items = []
        if len(items) > 1:
            active_id = manager.active_id
            for sid, _alias in items:
                if sid != active_id:
                    try:
                        self.window.close_source(sid)
                    except Exception:
                        pass
            self._pump_short(0.2)
        added_id = None
        try:
            before_ids = {sid for sid, _alias in manager.source_items()}
        except Exception:
            before_ids = set()
        try:
            self.window.load_data(str(self.data_path))
        except Exception:
            return None
        self.wait_ready(45.0)
        self._pump_short(0.15)
        try:
            after = list(manager.source_items())
        except Exception:
            after = []
        for sid, _alias in after:
            if sid not in before_ids:
                added_id = sid
                break
        if len(after) < 2 or added_id is None:
            return None
        bar = self.window.source_switcher_bar
        self.inputs.wait(lambda: bar.isVisible() and not bar.is_animating(), 2.0, 0.005)
        self._pump_short(0.1)
        return added_id

    def op_source_switch(self, result: OpResult) -> None:
        self._ensure_home_3d()
        manager = getattr(self.window, 'source_manager', None)
        if manager is None:
            raise OpSkipped('source manager is not available on this 1.x window')
        added_id = self._ensure_second_source()
        if added_id is None:
            raise OpSkipped('could not register a second data source via load_data')
        ws = self.workspace
        bar = self.window.source_switcher_bar
        switcher = bar.switcher
        try:
            items = [sid for sid, _alias in bar.items()]
        except Exception:
            items = []
        if len(items) < 2:
            raise OpSkipped('source switcher does not list two sources')
        limit = self._sample_limit('source_switch')
        started = time.perf_counter()
        fallbacks = 0
        try:
            for index in range(limit):
                if (time.perf_counter() - started) > self.budget_sec:
                    result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                        index, limit, self.budget_sec))
                    break
                active_id = manager.active_id
                target_id = next((sid for sid in items if sid != active_id), None)
                if target_id is None:
                    result.note('no other source to switch to; stopping')
                    break
                try:
                    target_index = int(switcher.findData(str(target_id)))
                except Exception:
                    target_index = -1
                if target_index < 0:
                    try:
                        target_index = [str(switcher.itemData(i)) for i in range(switcher.count())].index(str(target_id))
                    except Exception:
                        target_index = -1
                if target_index < 0:
                    result.note('target source not found in switcher model; stopping')
                    break
                old_page = ws.current_page_id
                probe = PixelProbe(lambda: self.capture_window_cropped(None))
                probe.reset()
                result.samples_attempted += 1

                # Open combo popup and click the target row like a user.
                popup_ready = False
                try:
                    switcher.showPopup()
                    self._pump_short(0.12)
                    view = switcher.view()
                    if view is not None and view.isVisible():
                        model_index = view.model().index(target_index, 0)
                        view.scrollTo(model_index)
                        self._pump_short(0.04)
                        rect = view.visualRect(model_index)
                        if not rect.isEmpty() and rect.width() > 1 and rect.height() > 1:
                            click_pos = rect.center()
                            popup_ready = True
                except Exception:
                    view = None
                if popup_ready:
                    action = lambda: click_widget(view.viewport(), click_pos)
                else:
                    fallbacks += 1
                    action = lambda: switcher.setCurrentIndex(target_index)

                def control_pred():
                    try:
                        idx = int(switcher.currentIndex())
                    except Exception:
                        idx = -1
                    try:
                        active = str(manager.active_id)
                    except Exception:
                        active = ''
                    return idx == target_index and active == str(target_id)

                control_ms, ok, rec = self.inputs.single(action, control_pred, 6.0, 0.002)
                try:
                    if switcher.view() is not None and switcher.view().isVisible():
                        switcher.hidePopup()
                except Exception:
                    pass
                if not ok or control_ms is None:
                    # Fallback: programmatic combo selection through the same signal path.
                    if popup_ready:
                        fallbacks += 1
                        control_ms, ok, rec = self.inputs.single(
                            lambda: switcher.setCurrentIndex(target_index), control_pred, 6.0, 0.002)
                if not ok or control_ms is None or rec.get('t0') is None:
                    result.stats.add(None)
                    result.note('sample %d: source switch to index %d not observed' % (index, target_index))
                    continue
                result.stats.add(control_ms)
                result.phase('control_feedback', control_ms)
                t0_abs = rec['t0']
                target_spec = ws.current_spec()
                target_title = str(target_spec.title) if target_spec is not None else ''

                def frame_pred():
                    if str(manager.active_id) != str(target_id):
                        return False
                    if not self._ready():
                        return False
                    spec = ws.current_spec()
                    if spec is None or spec.page_id == old_page:
                        return False
                    if str(spec.title) != target_title:
                        return False
                    rid = getattr(self.window, '_render_context_page_id', None)
                    if rid is not None and rid != spec.page_id:
                        return False
                    return True

                frame_ms, frame_ok, pixel_ok = self.await_first_frame(t0_abs, probe, frame_pred, 12.0)
                if frame_ms is not None:
                    result.phase('first_frame', frame_ms)
                    if not pixel_ok:
                        result.note('sample %d: first frame confirmed via active source/page/title/ready readback (pixel diff not observed)' % index)
                else:
                    result.note('sample %d: first frame after source switch not observed' % index)
                if index == 0:
                    self.save_shot('source_after_switch', 'window')
        finally:
            # close the temporarily added source to bound memory for later operations
            try:
                still = [sid for sid, _alias in manager.source_items()]
                if added_id in still and len(still) > 1:
                    self.window.close_source(added_id)
                    self.wait_ready(15.0)
            except Exception:
                pass
        if fallbacks:
            result.note('%d switches used combo/selection fallbacks (popup click unavailable/failed)' % fallbacks)
        result.note(
            'Second source loaded from the same dataset via load_data (avoids a 450 MB copy; '
            'both sources render identical images, so first_frame is confirmed by active '
            'source session + home page id/title + ready status, with pixel diff reported when '
            'present). Source switched by opening QComboBox popup and clicking the item row '
            '(fallbacks counted). Temporarily added source closed afterwards.'
        )

    # =====================================================================
    # 9. view_open_close
    # =====================================================================
    def _ensure_single_view_home(self, home_id: str) -> None:
        ws = self.workspace
        if len(ws.view_order) > 1:
            active = ws.active_view_id
            for vid in list(ws.view_order):
                if vid != active:
                    try:
                        ws.close_view(vid)
                    except Exception:
                        pass
            self._pump_short(0.15)
        if ws.current_page_id != home_id:
            try:
                ws.activate_page(home_id)
            except Exception:
                pass
            self.inputs.wait(lambda: ws.current_page_id == home_id, 5.0, 0.005)
        if ws.view_for_page(home_id) is None:
            try:
                ws.open_view_for_page(home_id)
            except Exception:
                pass
            self._pump_short(0.15)
        self.inputs.wait(lambda: self._is_home_3d(home_id), 10.0, 0.005)
        self.wait_ready(12.0)

    def op_view_open_close(self, result: OpResult) -> None:
        home_id, extra_id = self._ensure_second_page()
        ws = self.workspace
        grid = ws.view_grid
        self._ensure_single_view_home(home_id)
        limit = self._sample_limit('view_open_close')
        started = time.perf_counter()
        counts = {'open': 0, 'zoom': 0, 'restore': 0, 'close': 0}
        misses = 0

        def record_sample(control_ms: Optional[float], frame_ms: Optional[float], label: str, pixel_ok: bool = True):
            nonlocal misses
            result.samples_attempted += 1
            counts[label] = counts.get(label, 0) + 1
            if control_ms is None:
                misses += 1
                result.stats.add(None)
                result.note('%s: no visible feedback' % label)
                return False
            misses = 0
            result.stats.add(control_ms)
            result.phase('control_feedback', control_ms)
            if frame_ms is not None:
                result.phase('first_frame', frame_ms)
                if not pixel_ok:
                    result.note('%s: first frame confirmed via control readback (pixel diff not observed)' % label)
            else:
                result.note('%s: first frame not observed' % label)
            return True

        while result.samples_attempted < limit:
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    result.samples_attempted, limit, self.budget_sec))
                break
            if misses >= 3:
                result.note('stopped after %d consecutive missing-feedback actions' % misses)
                break
            # ---- 1) open a view for the page that has none (drop PAGE_MIME on grid) ----
            open_target = None
            for pid, spec in ws.page_specs.items():
                if getattr(spec, 'group_id', None) is not None:
                    continue
                if ws.view_for_page(pid) is None:
                    open_target = pid
                    break
            if open_target is None:
                # all pages already have views; create an extra page through the XY button
                old_ids = set(ws.page_specs)
                try:
                    overlay = self._ensure_overlay_visible()
                    button = getattr(overlay, 'preset_buttons', {}).get('xy') if overlay is not None else None
                    if button is not None and safe_bool(lambda: button.isEnabled()):
                        click_center(button)
                        self.inputs.wait(lambda: len(ws.page_specs) > len(old_ids), 6.0, 0.005)
                except Exception:
                    pass
                new_ids = set(ws.page_specs) - old_ids
                if not new_ids:
                    result.note('no page without a view for opening; stopping')
                    break
                open_target = next(iter(new_ids))
                self.wait_ready(10.0)
            old_ids = list(ws.view_order)
            old_active = ws.active_view_id
            old_page = ws.current_page_id
            old_page_spec = ws.current_spec()
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()

            def drop_action(target=open_target):
                mime = QMimeData()
                mime.setData('application/x-bandscope-page', str(target).encode('utf-8'))
                mime.setText(str(target))
                pos = QPointF(grid.width() / 2.0, grid.height() / 2.0)
                event = QDropEvent(QPointF(pos), Qt.CopyAction, mime, Qt.LeftButton, Qt.NoModifier, QEvent.Drop)
                QApplication.sendEvent(grid, event)

            def open_control_pred():
                return (
                    ws.view_for_page(open_target) is not None
                    and len(ws.view_order) == len(old_ids) + 1
                    and ws.active_view_id != old_active
                    and len(grid.view_ids()) == len(old_ids) + 1
                    and ws.current_page_id == open_target
                )

            control_ms, ok, rec = self.inputs.single(drop_action, open_control_pred, 4.0, 0.002)
            t0_abs = rec.get('t0') if rec.get('t0') is not None else now_ms()
            new_view_id = ws.view_for_page(open_target)

            def open_frame_pred():
                return (
                    ws.view_for_page(open_target) is not None
                    and ws.active_view_id == ws.view_for_page(open_target)
                    and self._ready()
                    and (getattr(self.window, '_render_context_page_id', None) in (None, open_target))
                )

            if ok:
                frame_ms, _, pixel_ok = self.await_first_frame(t0_abs, probe, open_frame_pred, 10.0)
            else:
                frame_ms, pixel_ok = None, False
            if not record_sample(control_ms if ok else None, frame_ms, 'open', pixel_ok):
                break

            # ---- 2) zoom (专注画布) ----
            active_view = ws.active_view_id
            overlay = self._ensure_overlay_visible()
            focus_btn = getattr(overlay, 'focus_button', None) if overlay is not None else None
            if focus_btn is None:
                result.note('active view has no focus_button; cannot zoom')
                break
            self.inputs.wait(lambda: focus_btn.isVisible() and focus_btn.isEnabled(), 2.0, 0.004)
            if not safe_bool(lambda: focus_btn.isVisible() and focus_btn.isEnabled()):
                result.note('focus_button not visible/enabled with %d views' % len(ws.view_order))
                break
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()

            def zoom_control_pred():
                return (
                    grid.is_zoomed() is True
                    and bool(focus_btn.isChecked())
                    and list(grid.visible_view_ids()) == [active_view]
                )

            control_ms, ok, rec = self.inputs.single(lambda: click_center(focus_btn), zoom_control_pred, 3.0, 0.002)
            t0_abs = rec.get('t0') if rec.get('t0') is not None else now_ms()
            frame_ms, pixel_ok = None, False
            if ok:
                frame_ms, _, pixel_ok = self.await_first_frame(
                    t0_abs, probe, lambda: grid.is_zoomed() is True and bool(focus_btn.isChecked()), 3.0)
            if not record_sample(control_ms if ok else None, frame_ms, 'zoom', pixel_ok):
                break

            # ---- 3) restore multi-view layout ----
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()
            old_view_count = len(ws.view_order)

            def restore_control_pred():
                return (
                    grid.is_zoomed() is False
                    and not bool(focus_btn.isChecked())
                    and len(grid.visible_view_ids()) == old_view_count
                )

            control_ms, ok, rec = self.inputs.single(lambda: click_center(focus_btn), restore_control_pred, 3.0, 0.002)
            t0_abs = rec.get('t0') if rec.get('t0') is not None else now_ms()
            frame_ms, pixel_ok = None, False
            if ok:
                frame_ms, _, pixel_ok = self.await_first_frame(
                    t0_abs, probe, lambda: grid.is_zoomed() is False and not bool(focus_btn.isChecked()), 3.0)
            if not record_sample(control_ms if ok else None, frame_ms, 'restore', pixel_ok):
                break

            # ---- 4) close a non-active view via its header × button ----
            active_view = ws.active_view_id
            close_vid = next((vid for vid in ws.view_order if vid != active_view), None)
            if close_vid is None:
                result.note('no non-active view to close; stopping')
                break
            header = None
            try:
                header = (getattr(grid, '_headers', {}) or {}).get(close_vid)
            except Exception:
                header = None
            close_btn = getattr(header, 'close_button', None) if header is not None else None
            if close_btn is None:
                # fallback: locate by objectName and header's view_id
                for child in grid.findChildren(QObject):
                    if getattr(child, 'objectName', lambda: '')() == 'view_cell_close':
                        parent = child.parentWidget()
                        if getattr(parent, 'view_id', None) == close_vid:
                            close_btn = child
                            break
            if close_btn is None or not safe_bool(lambda: close_btn.isVisible()):
                result.note('close button of non-active view is not visible; stopping')
                break
            old_count = len(ws.view_order)
            old_page_ids = set(ws.page_specs)
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()

            def close_control_pred():
                return (
                    close_vid not in ws.view_order
                    and len(ws.view_order) == old_count - 1
                    and len(grid.view_ids()) == old_count - 1
                    and set(ws.page_specs) == old_page_ids
                )

            control_ms, ok, rec = self.inputs.single(lambda: click_center(close_btn), close_control_pred, 3.0, 0.002)
            t0_abs = rec.get('t0') if rec.get('t0') is not None else now_ms()
            frame_ms, pixel_ok = None, False
            if ok:
                frame_ms, _, pixel_ok = self.await_first_frame(
                    t0_abs, probe, lambda: close_vid not in ws.view_order, 3.0)
            if not record_sample(control_ms if ok else None, frame_ms, 'close', pixel_ok):
                break
            self._pump_short(0.1)
            if result.samples_attempted == 4:
                self.save_shot('view_cycles', 'window')
        breakdown = ', '.join('%s=%d' % (k, v) for k, v in counts.items() if v)
        result.note(
            'Actions cycled open -> zoom -> restore -> close (%s). Open = synthetic QDropEvent '
            'carrying PAGE_MIME on view_grid (same signal path as dragging a page row from the '
            'page tree); zoom/restore = clicking the floating toolbar focus_button; close = '
            'clicking the non-active view header view_cell_close button. Readback = '
            'workspace.view_order / view_grid.view_ids()/is_zoomed()/visible_view_ids() + '
            'focus_button.isChecked(), with whole-window PrintWindow pixel diff.'
        )

    # =====================================================================
    # 10. context_menu_open
    # =====================================================================
    def op_context_menu_open(self, result: OpResult) -> None:
        self._ensure_home_3d()
        try:
            overlay = self._ensure_overlay_visible()
            for name in ('crop_button', 'selection_button'):
                button = getattr(overlay, name, None) if overlay is not None else None
                if button is not None and safe_bool(lambda b=button: b.isChecked()):
                    try:
                        click_center(button)
                    except Exception:
                        pass
                    self._pump_short(0.08)
            if safe_bool(lambda: self.window._box_mode() != 'none'):
                try:
                    self.window._set_canvas_box_mode('none')
                except Exception:
                    pass
                self._pump_short(0.08)
        except Exception:
            pass
        plotter = self._active_plotter()
        if plotter is None or not safe_bool(lambda: plotter.isVisible()):
            raise OpSkipped('3D plotter widget is not visible for the context menu test')
        limit = self._sample_limit('context_menu_open')
        started = time.perf_counter()
        misses = 0
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            # make sure no popup is lingering
            try:
                active_popup = QApplication.activePopupWidget()
                if active_popup is not None:
                    active_popup.close()
            except Exception:
                pass
            self._pump_short(0.03)
            pos = QPoint(plotter.width() // 2, plotter.height() // 2)
            global_pos = plotter.mapToGlobal(pos)
            rec: Dict[str, Any] = {'t0': None, 'found': None, 'elapsed': None, 'error': None}
            result.samples_attempted += 1

            def post_ctx():
                event = QContextMenuEvent(QContextMenuEvent.Mouse, pos, global_pos)
                QApplication.postEvent(plotter, event)

            timer = QTimer()
            timer.setInterval(2)

            def poll_popup():
                try:
                    popup = QApplication.activePopupWidget()
                except Exception:
                    popup = None
                if isinstance(popup, QMenu) and popup.isVisible():
                    t = now_ms()
                    rec['found'] = True
                    if rec.get('t0') is not None:
                        rec['elapsed'] = max(0.0, t - rec['t0'])
                    timer.stop()
                    try:
                        popup.close()
                    except Exception:
                        pass
                    return
                if rec.get('t0') is not None and (now_ms() - rec['t0']) > 2500.0 and rec.get('found') is None:
                    rec['found'] = False
                    timer.stop()
                    try:
                        if popup is not None:
                            popup.close()
                    except Exception:
                        pass

            timer.timeout.connect(poll_popup)
            timer.start()

            def worker():
                rec['t0'] = now_ms()
                job = {'ack': None, 'error': None}
                self.inputs.bridge.job.emit(post_ctx, job)
                rec['error'] = job.get('error')

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            # Outer wait: poll_popup runs inside QMenu.exec_ nested loop as well.
            deadline = time.perf_counter() + 4.0
            while rec.get('found') is None and time.perf_counter() < deadline:
                try:
                    self.app.processEvents()
                except Exception:
                    pass
                if rec.get('found') is None:
                    time.sleep(0.002)
            thread.join(0.5)
            timer.stop()
            try:
                timer.deleteLater()
            except Exception:
                pass
            elapsed = rec.get('elapsed')
            if rec.get('found') is True and elapsed is not None:
                result.stats.add(elapsed)
                result.phase('input_to_menu_visible', elapsed)
                misses = 0
            else:
                misses += 1
                result.stats.add(None)
                result.note('sample %d: context menu did not become visible (found=%r error=%s)' % (
                    index, rec.get('found'), rec.get('error')))
                if misses >= 2:
                    result.note('stopping after %d consecutive context-menu misses' % misses)
                    break
            if index == 0:
                self.save_shot('context_menu_after', 'window')
            if index % 10 == 0:
                _log('context menu sample %d: %s' % (
                    index, ('%.1fms' % elapsed) if elapsed is not None else 'missing'))
        result.note(
            'QContextMenuEvent posted to the plotter widget (CustomContextMenu policy -> '
            'customContextMenuRequested -> _show_main_context_menu -> QMenu.exec_). A 2 ms '
            'QTimer poller runs inside the menu nested event loop, records the first frame '
            'where QApplication.activePopupWidget() is a visible QMenu, then closes the menu '
            'with QMenu.close() so the outermost event loop returns.'
        )

    # =====================================================================
    # 11. slice_xy_create
    # =====================================================================
    def op_slice_xy_create(self, result: OpResult) -> None:
        home_id = self._ensure_home_3d()
        ws = self.workspace
        limit = self._sample_limit('slice_xy_create')
        started = time.perf_counter()
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            self._ensure_home_3d()
            overlay = self._ensure_overlay_visible()
            button = getattr(overlay, 'preset_buttons', {}).get('xy') if overlay is not None else None
            if button is None:
                raise OpSkipped('floating canvas toolbar has no XY preset button in this 1.x tree')
            self.inputs.wait(lambda: button.isEnabled() and button.isVisible(), 2.0, 0.004)
            if not safe_bool(lambda: button.isEnabled() and button.isVisible()):
                result.note('XY preset button is not visible/enabled on the 3D home page; stopping')
                result.samples_attempted += 1
                result.stats.add(None)
                break
            old_page = ws.current_page_id
            old_count = len(ws.page_specs)
            plotter = self._active_plotter()
            probe = PixelProbe(lambda: self.capture_window_cropped(plotter))
            probe.reset()
            result.samples_attempted += 1

            def control_pred():
                spec = ws.current_spec()
                if spec is None or ws.current_page_id == old_page:
                    return False
                if len(ws.page_specs) <= old_count:
                    return False
                if str(getattr(spec, 'page_kind', '')) not in ('axis_integral', 'axis_integral_crop'):
                    return False
                try:
                    return int((spec.params or {}).get('axis_index', -1)) == 2
                except Exception:
                    return False

            control_ms, ok, rec = self.inputs.single(lambda: click_center(button), control_pred, 8.0, 0.002)
            if not ok or control_ms is None:
                result.stats.add(None)
                result.note('sample %d: XY slice page was not created/activated' % index)
                if index == 0:
                    break
                continue
            result.stats.add(control_ms)
            t0_abs = rec['t0']
            new_page = ws.current_page_id

            def frame_pred():
                if ws.current_page_id != new_page:
                    return False
                if not self._ready():
                    return False
                rid = getattr(self.window, '_render_context_page_id', None)
                if rid is not None and rid != new_page:
                    return False
                return True

            frame_ms, frame_ok, pixel_ok = self.await_first_frame(t0_abs, probe, frame_pred, 15.0)
            if frame_ms is not None:
                result.phase('command_to_first_frame', frame_ms)
                if not pixel_ok:
                    result.note('sample %d: slice frame confirmed via page/ready readback (pixel diff not observed)' % index)
            else:
                result.note('sample %d: slice first frame not observed' % index)
            if index == 0:
                self.save_shot('slice_xy_created', 'window')
            self._run_cleanup(new_page, home_id)
            if index % 10 == 0:
                _log('slice xy sample %d: control=%.1fms frame=%s' % (
                    index, control_ms, frame_ms))
        result.note(
            'Clicked overlay.preset_buttons["xy"] (QSG slice_requested -> on_canvas_axis_slice("xy") '
            '-> axis_integral page with axis_index=2). Each sample creates a new active page/view; '
            'cleanup deletes it via workspace.delete_page and reactivates the home page (untimed). '
            'Feedback = active page kind/axis_index + page count; command_to_first_frame adds '
            'ready status + render context page id + plotter-cropped pixel diff.'
        )

    # =====================================================================
    # 12. selection_and_edc
    # =====================================================================
    def _ensure_selection_ready(self, home_id: str):
        """Enable box select on the home page and return (overlay, entries, panel_visible)."""
        ws = self.workspace
        controller = getattr(self.window, 'selection_controller', None)
        if controller is None:
            return None, [], False
        overlay = self._ensure_overlay_visible()
        entries = []
        try:
            entries = list(controller.entries_for_page(home_id))
        except Exception:
            entries = []
        if not entries or not getattr(controller, 'enabled', False):
            button = getattr(overlay, 'selection_button', None) if overlay is not None else None
            if button is not None:
                try:
                    if button.isChecked():
                        click_center(button)      # toggle off
                        self._pump_short(0.1)
                    click_center(button)          # toggle on -> _set_canvas_box_mode + add_selection
                    self._pump_short(0.15)
                except Exception:
                    pass
            try:
                entries = list(controller.entries_for_page(home_id))
            except Exception:
                entries = []
            if not entries and overlay is not None:
                # product fallback keeps the real mode entry point
                try:
                    self.window._set_canvas_box_mode('box_select')
                    self._pump_short(0.15)
                    entries = list(controller.entries_for_page(home_id))
                except Exception:
                    entries = entries
        # make sure the secondary selection bar is on screen
        panel_visible = False
        if overlay is not None:
            panel_visible = safe_bool(lambda: overlay.selection_panel.isVisible())
            if not panel_visible:
                setter = getattr(overlay, 'set_selection_panel_visible', None)
                if callable(setter):
                    try:
                        setter(True)
                    except Exception:
                        pass
                    self._pump_short(0.15)
                panel_visible = safe_bool(lambda: overlay.selection_panel.isVisible())
        return overlay, entries, panel_visible

    def op_selection_and_edc(self, result: OpResult) -> None:
        home_id = self._ensure_home_3d()
        ws = self.workspace
        limit = self._sample_limit('selection_and_edc')
        started = time.perf_counter()
        fallbacks = 0
        for index in range(limit):
            if (time.perf_counter() - started) > self.budget_sec:
                result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                    index, limit, self.budget_sec))
                break
            self._ensure_home_3d()
            overlay, entries, panel_visible = self._ensure_selection_ready(home_id)
            if overlay is None:
                raise OpSkipped('canvas overlay is not available for the box-select/EDC test')
            if not entries:
                result.note('no selection box could be created on the home page; stopping')
                result.samples_attempted += 1
                result.stats.add(None)
                break
            edc_btn = getattr(overlay, 'edc_button', None)
            use_click = panel_visible and edc_btn is not None and safe_bool(lambda: edc_btn.isVisible())
            old_page = ws.current_page_id
            old_count = len(ws.page_specs)
            probe = PixelProbe(lambda: self.capture_window_cropped(None))
            probe.reset()
            result.samples_attempted += 1
            if use_click:
                action = lambda: click_center(edc_btn)
            else:
                fallbacks += 1
                action = lambda: self.window._create_edc_result_from_selections()

            def control_pred():
                spec = ws.current_spec()
                if spec is None or ws.current_page_id == old_page:
                    return False
                if len(ws.page_specs) <= old_count:
                    return False
                kind = str(getattr(spec, 'page_kind', ''))
                module = str(getattr(spec, 'source_module', ''))
                return kind == 'edc_curve' or 'edc' in kind.lower() or 'edc' in module.lower()

            control_ms, ok, rec = self.inputs.single(action, control_pred, 12.0, 0.002)
            if not ok or control_ms is None:
                result.stats.add(None)
                result.note('sample %d: EDC page was not created/activated (fallback=%s)' % (
                    index, not use_click))
                if index == 0:
                    break
                continue
            result.stats.add(control_ms)
            t0_abs = rec['t0']
            new_page = ws.current_page_id

            def frame_pred():
                if ws.current_page_id != new_page:
                    return False
                if not self._ready():
                    return False
                rid = getattr(self.window, '_render_context_page_id', None)
                if rid is not None and rid != new_page:
                    return False
                return True

            frame_ms, frame_ok, pixel_ok = self.await_first_frame(t0_abs, probe, frame_pred, 15.0)
            if frame_ms is not None:
                result.phase('command_to_first_frame', frame_ms)
                if not pixel_ok:
                    result.note('sample %d: EDC frame confirmed via page/ready readback (pixel diff not observed)' % index)
            else:
                result.note('sample %d: EDC first frame not observed' % index)
            if index == 0:
                self.save_shot('selection_edc_created', 'window')
            self._run_cleanup(new_page, home_id)
            if index % 10 == 0:
                _log('edc sample %d: control=%.1fms frame=%s' % (
                    index, control_ms, frame_ms))
        if fallbacks:
            result.note('%d samples invoked _create_edc_result_from_selections directly because the selection secondary bar was hidden' % fallbacks)
        result.note(
            'Box select enabled via overlay.selection_button (adds the default selection box for '
            'the 3D home page); selection secondary bar edc_button ("E") clicked with real mouse '
            'press/release -> edc_requested -> _create_edc_result_from_selections. Feedback = '
            'new active edc_curve page; command_to_first_frame adds ready status + render '
            'context page id + whole-window PrintWindow pixel diff. Created page deleted via '
            'workspace.delete_page and home page reactivated between samples (untimed).'
        )

    # =====================================================================
    # 13. publication_preview_and_export
    # =====================================================================
    def op_publication_preview_and_export(self, result: OpResult) -> None:
        self._ensure_home_3d()
        btn = self.window.btn_main_export
        self.inputs.wait(lambda: btn.isEnabled() and btn.isVisible(), 15.0, 0.005)
        if not safe_bool(lambda: btn.isEnabled() and btn.isVisible()):
            raise OpSkipped('toolbar 导出 button (btn_main_export) is not enabled/visible')
        try:
            import bandscope.app.refactored_app as refactored_app
            import bandscope.exporting.publication_dialog as pub_mod
        except Exception as exc:
            raise OpSkipped('publication dialog module unavailable: %r' % (exc,))
        exports_dir = self.out_dir / 'exports'
        exports_dir.mkdir(parents=True, exist_ok=True)
        state: Dict[str, Any] = {'save_path': ''}

        class _StubFileDialog:
            @staticmethod
            def getOpenFileName(*_args, **_kwargs):
                return (str(self.data_path), 'NumPy Files (*.npz)')

            @staticmethod
            def getSaveFileName(*_args, **_kwargs):
                return (state['save_path'], 'PNG (*.png)')

            @staticmethod
            def getOpenFileNames(*_args, **_kwargs):
                return ([], '')

            @staticmethod
            def getExistingDirectory(*_args, **_kwargs):
                return ''

        orig_ra_qfd = getattr(refactored_app, 'QFileDialog', None)
        orig_pub_qfd = getattr(pub_mod, 'QFileDialog', None)
        had_show = '_show_message' in self.window.__dict__
        orig_show = self.window._show_message
        self._messages = []

        def _quiet_show(title, text, icon=0):
            self._messages.append((str(title), str(text)))

        refactored_app.QFileDialog = _StubFileDialog
        pub_mod.QFileDialog = _StubFileDialog
        self.window._show_message = _quiet_show
        try:
            limit = self._sample_limit('publication_preview_and_export')
            started = time.perf_counter()
            for index in range(limit):
                if (time.perf_counter() - started) > self.budget_sec:
                    result.note('stopped at %d/%d samples: per-op budget %.0fs reached' % (
                        index, limit, self.budget_sec))
                    break
                self._ensure_home_3d()
                dialog = self.window.__dict__.get('_publication_dialog')
                if dialog is not None and safe_bool(lambda d=dialog: d.isVisible()):
                    try:
                        dialog.close()
                    except Exception:
                        pass
                    self._pump_short(0.2)
                self._messages = []
                result.samples_attempted += 1

                def preview_feedback_pred():
                    dlg = self.window.__dict__.get('_publication_dialog')
                    return dlg is not None and safe_bool(lambda: dlg.isVisible())

                open_ms, ok, rec = self.inputs.single(
                    lambda: click_center(btn), preview_feedback_pred, 45.0, 0.004)
                dialog = self.window.__dict__.get('_publication_dialog')
                if not ok or open_ms is None or dialog is None or rec.get('t0') is None:
                    result.stats.add(None)
                    result.note('sample %d: publication dialog did not become visible' % index)
                    if self._messages:
                        result.note('messages: %r' % (self._messages[-2:],))
                    break
                result.stats.add(open_ms)
                t0_abs = rec['t0']

                def preview_ready_pred():
                    try:
                        pix = dialog.preview_label.pixmap()
                        return (
                            bool(getattr(dialog, '_big_ready', False))
                            and pix is not None and not pix.isNull()
                            and str(dialog.status_label.text()).startswith('预览就绪')
                        )
                    except Exception:
                        return False

                deadline = t0_abs + 60000.0
                t_prev = self._wait_deadline(
                    preview_ready_pred, deadline, poll_s=0.01)
                if t_prev is None:
                    result.note('sample %d: preview did not become ready (%s)' % (
                        index, safe_bool(lambda: False) or str(getattr(dialog, 'status_label', None) and dialog.status_label.text())))
                else:
                    result.phase('preview_refresh', max(0.0, t_prev - t0_abs))
                if index == 0:
                    self.save_shot('pub_dialog_preview', 'widget')
                # --- export ---
                out_path = exports_dir / ('pub_export_%03d.png' % index)
                try:
                    if out_path.exists():
                        out_path.unlink()
                except Exception:
                    pass
                state['save_path'] = str(out_path)
                self._pump_short(0.1)
                if not safe_bool(lambda: dialog.btn_export.isEnabled()):
                    result.note('sample %d: export button disabled (preview/editor not ready)' % index)
                    result.stats.add(None)
                    try:
                        dialog.close()
                    except Exception:
                        pass
                    continue

                def export_pred():
                    label = str(dialog.status_label.text())
                    if label.startswith('导出失败'):
                        return True
                    exists = out_path.exists() and out_path.stat().st_size > 0
                    return exists and label.startswith('已导出')

                write_ms, write_ok, write_rec = self.inputs.single(
                    lambda: click_center(dialog.btn_export), export_pred, 60.0, 0.004)
                label_now = ''
                try:
                    label_now = str(dialog.status_label.text())
                except Exception:
                    pass
                if label_now.startswith('导出失败') or not write_ok or write_ms is None:
                    result.note('sample %d: export failed or timed out (status=%r messages=%r)' % (
                        index, label_now, self._messages[-2:]))
                else:
                    result.phase('write', write_ms)
                    # --- readback ---
                    t_rb = now_ms()
                    rb_ok = False
                    rb_info = ''
                    try:
                        image = QImage(str(out_path))
                        if not image.isNull():
                            arr = qimage_to_array(image)
                            if arr is not None and arr.size:
                                std = float(arr[..., :3].std())
                                rb_ok = std > 1.0 and image.width() > 0 and image.height() > 0
                                rb_info = '%dx%d std=%.2f' % (image.width(), image.height(), std)
                            else:
                                rb_info = 'pixel array unavailable'
                        else:
                            rb_info = 'QImage failed to load file'
                    except Exception as exc:
                        rb_info = 'readback error: %r' % (exc,)
                    readback_ms = max(0.0, now_ms() - t_rb)
                    result.phase('readback', readback_ms)
                    if not rb_ok:
                        result.note('sample %d: exported PNG readback check failed (%s)' % (index, rb_info))
                    else:
                        result.note('sample %d: exported %s (%s, %d bytes)' % (
                            index, out_path.name, rb_info, out_path.stat().st_size))
                try:
                    dialog.close()
                except Exception:
                    pass
                self._pump_short(0.15)
                if index % 1 == 0:
                    _log('publication sample %d: open=%.1fms preview=%s write=%s readback=%s' % (
                        index, open_ms,
                        result.phase_values.get('preview_refresh', [None])[-1],
                        write_ms, result.phase_values.get('readback', [None])[-1]))
            result.note(
                'Capped at %d samples (full off-screen publication preview render per sample). '
                'QFileDialog was stubbed at module level to return a temp path under out_dir/'
                'exports (native save dialog cannot be automated unattended); window._show_message '
                'was silenced to prevent modal blocks. Preview = clicking toolbar 导出 '
                '(btn_main_export) -> dialog visible -> _big_ready + preview_label pixmap + '
                'status 预览就绪; export = clicking dialog.btn_export -> file written + status '
                '已导出; readback = harness re-loads PNG with QImage and checks size/std.'
                % limit
            )
        finally:
            if orig_ra_qfd is not None:
                refactored_app.QFileDialog = orig_ra_qfd
            if orig_pub_qfd is not None:
                pub_mod.QFileDialog = orig_pub_qfd
            if had_show:
                self.window._show_message = orig_show
            else:
                try:
                    del self.window._show_message
                except AttributeError:
                    pass
            try:
                dlg = self.window.__dict__.get('_publication_dialog')
                if dlg is not None and dlg.isVisible():
                    dlg.close()
            except Exception:
                pass

    # =====================================================================
    # Dispatch
    # =====================================================================
    def run_operation(self, op_id: str) -> Dict[str, Any]:
        title = OP_TITLES.get(op_id, op_id)
        result = OpResult(op_id, title)
        method = getattr(self, 'op_' + op_id, None)
        if method is None:
            result.skipped = True
            result.reason = 'operation is not implemented for v1.28.0'
            return result.to_entry()
        started = time.perf_counter()
        _log('start ' + op_id)
        try:
            method(result)
        except OpSkipped as exc:
            result.skipped = True
            result.reason = str(exc)
        except Exception:
            tb = traceback.format_exc()
            last = tb.strip().splitlines()[-1] if tb.strip() else 'exception'
            result.note('aborted by exception: ' + last)
            self.errors.append((op_id, tb))
        entry = result.to_entry()
        _log('done %s: samples=%s skipped=%s elapsed=%.1fs' % (
            op_id, entry.get('samples'), entry.get('skipped'),
            time.perf_counter() - started))
        return entry
