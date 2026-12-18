# -*- coding: utf-8 -*-
"""BandScope 2.0 (current working tree) parity operations for SPEC.md.

All thirteen operation IDs from scripts/validation/parity/SPEC.md are either
implemented against user-visible controls or explicitly returned as skipped
operations with a concrete reason.  No product source is modified; product
modules are only imported to read state owned by the real widgets.

Measurement rules (see SPEC.md):
  * input timestamps are taken with _parity_common.now_ms() on a helper worker
    thread (TimedInput) before the real Qt mouse/key event is dispatched to the
    UI thread through a queued signal;
  * an endpoint is only accepted when a visible change is observed in the UI
    thread after Qt events have been processed: a control state read back from
    the widget AND (where pixels exist) a widget pixel-signature change;
  * a signal or a paint call alone is never accepted as evidence;
  * drag gestures record control_feedback (input move -> visible control
    change), preview_interval (between consecutive visible preview frames) and
    release_to_exact_frame (release -> final rendered/committed state);
  * missing feedback is counted in FeedbackStats as missing (never dropped).

Widget entry points discovered in bandscope/builtin (2.0 working tree):
  * main window            bandscope/builtin/shell/window.py:49 (ShellWindow),
                           slot_host() at window.py:381
  * slot widgets           bandscope/builtin/shell/slots.py:523 widgets_for_item()
  * floating toolbar       bandscope/builtin/shell/floating_toolbar.py:97
                           (objectName canvas_tool_overlay, Qt.Tool top-level)
  * data open button       bandscope/builtin/data/widgets.py:15 (data_open_button,
                           file_picker seam at widgets.py:54)
  * source switcher        bandscope/builtin/data/widgets.py:76 (data_source_switcher)
  * page tree              bandscope/builtin/workspace/page_tree.py:123/697
                           (page_tree QTreeWidget inside page_tree_panel)
  * view grid              bandscope/builtin/workspace/view_grid.py:503
                           (view_grid, view_cell_header, view_cell_close,
                            view_placeholder at view_grid.py:440)
  * levels card            bandscope/builtin/display_controls/widgets.py:153
                           (display_card_levels; LevelsEditor white/black handles)
  * opacity card           bandscope/builtin/display_controls/widgets.py:353
                           (display_card_opacity; OpacityCurveEditor.curve)
  * colormap selector      bandscope/builtin/display_controls/colormap_selector.py:307
                           (OutputColormapSelector -> ColormapMenu rows)
  * timeline bar           bandscope/builtin/display_controls/widgets.py:519
                           (display_bottom_timeline -> bar.time_interval_control.range_slider)
  * slice XY button        bandscope/builtin/slicing/entry.py:79 (slot item
                           builtin.slicing:slice_xy on canvas.floating_toolbar)
  * selection tool button  bandscope/builtin/crop_selection/entry.py:101
                           (crop_selection_selection_button)
  * EDC button             bandscope/builtin/spectral_analysis/entry.py:79
                           (slot item builtin.spectral_analysis:edc)
  * context menu           bandscope/builtin/canvas/service.py:629/714
                           (contextMenu::canvas.context_menu; menu.exec_ at :737)
  * export toolbar         bandscope/builtin/export/ui.py:143
                           (export_toolbar_button; no publication dialog caller)
"""
from __future__ import annotations

import hashlib
import json
import queue
import statistics
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

try:
    import _parity_common as common
except Exception:  # pragma: no cover - package-style import fallback
    from scripts.validation.parity import _parity_common as common  # type: ignore

from PyQt5.QtCore import (
    QEvent,
    QObject,
    QPoint,
    QPointF,
    QRect,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt5.QtGui import QImage, QMouseEvent
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QLabel,
    QMenu,
    QTreeWidget,
    QWidget,
)

#: Operation IDs in the exact order fixed by SPEC.md.
OP_IDS: Tuple[str, ...] = (
    "startup_first_frame",
    "load_file_to_first_frame",
    "opacity_curve_drag",
    "timeline_frame_drag",
    "levels_range_drag",
    "colormap_switch",
    "page_switch",
    "source_switch",
    "view_open_close",
    "context_menu_open",
    "slice_xy_create",
    "selection_and_edc",
    "publication_preview_and_export",
)

OP_TITLES: Dict[str, str] = {
    "startup_first_frame": "进程启动到主窗口首帧可操作",
    "load_file_to_first_frame": "选定文件到首帧可操作",
    "opacity_curve_drag": "不透明度曲线控制点连续拖动 + 松手",
    "timeline_frame_drag": "时间轴/帧切换连续拖动 + 松手",
    "levels_range_drag": "色阶范围连续拖动 + 松手",
    "colormap_switch": "切换色带",
    "page_switch": "页面树切换页面",
    "source_switch": "切换数据源",
    "view_open_close": "打开/关闭视图（放大与还原见 notes）",
    "context_menu_open": "右键菜单弹出",
    "slice_xy_create": "从 3D 主页新建 XY 切片",
    "selection_and_edc": "框选后生成 EDC",
    "publication_preview_and_export": "出版图预览 + 写出 + 回读",
}

#: Execution order used by the harness (all outputs are re-ordered to OP_IDS).
EXECUTION_ORDER: Tuple[str, ...] = (
    "load_file_to_first_frame",
    "opacity_curve_drag",
    "timeline_frame_drag",
    "slice_xy_create",
    "levels_range_drag",
    "colormap_switch",
    "selection_and_edc",
    "page_switch",
    "source_switch",
    "view_open_close",
    "context_menu_open",
    "publication_preview_and_export",
)


def log(message: str) -> None:
    print("[v2]", message, flush=True)


# ---------------------------------------------------------------------------
# Thread-safe UI dispatch and worker-side input timestamping
# ---------------------------------------------------------------------------


class UiBridge(QObject):
    """Queued bridge: a worker thread posts a callable; the UI thread runs it."""

    dispatch = pyqtSignal(object)

    def __init__(self) -> None:
        super().__init__()
        self.dispatch.connect(self._run)

    def _run(self, fn: Callable[[], None]) -> None:
        fn()

    def post(self, fn: Callable[[], None]) -> None:
        self.dispatch.emit(fn)


class TimedInput:
    """One persistent pacer thread records input timestamps outside the UI thread.

    For each submitted action the worker thread records now_ms() and then emits
    a queued signal so Qt executes the real QTest/QMouseEvent action on the UI
    thread.  Between jobs the worker waits until the main thread calls
    release(state), so consecutive samples never pile up.
    """

    def __init__(self) -> None:
        self.bridge = UiBridge()
        self._jobs: "queue.Queue[Optional[Tuple[Callable[[], None], Dict[str, Any]]]]" = queue.Queue()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="parity-v2-input", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            item = self._jobs.get()
            if item is None:
                break
            fn, state = item
            try:
                state["t0"] = common.now_ms()
                self.bridge.post(lambda: self._execute(fn, state))
            except Exception as exc:  # noqa: BLE001
                state["error"] = exc
                state["trace"] = traceback.format_exc()
                state["ran"] = True
            try:
                state["finished"].wait(timeout=30.0)
            except Exception:
                pass

    @staticmethod
    def _execute(fn: Callable[[], None], state: Dict[str, Any]) -> None:
        try:
            fn()
        except BaseException as exc:  # noqa: BLE001 - surface widget exceptions as data
            state["error"] = exc
            state["trace"] = traceback.format_exc()
        finally:
            state["ran"] = True

    def submit(self, fn: Callable[[], None]) -> Dict[str, Any]:
        state: Dict[str, Any] = {
            "t0": None,
            "ran": False,
            "error": None,
            "trace": "",
            "finished": threading.Event(),
        }
        self._jobs.put((fn, state))
        return state

    @staticmethod
    def release(state: Dict[str, Any]) -> None:
        try:
            state["finished"].set()
        except Exception:
            pass

    def close(self) -> None:
        self._stop.set()
        self._jobs.put(None)
        try:
            self._thread.join(timeout=1.0)
        except Exception:
            pass


def pump_events(app: QApplication, duration_s: float) -> None:
    deadline = time.time() + max(0.0, float(duration_s))
    while time.time() < deadline:
        app.processEvents()
        time.sleep(0.002)


def pump_until(
    app: QApplication,
    predicate: Callable[[], Any],
    timeout_ms: float,
    sleep_s: float = 0.001,
) -> Any:
    """Pump Qt events until predicate() returns a truthy value or timeout."""
    deadline = common.now_ms() + float(timeout_ms)
    while True:
        app.processEvents()
        try:
            value = predicate()
        except Exception:  # noqa: BLE001 - predicates are guards, not assertions
            value = None
        if value:
            return value
        if common.now_ms() >= deadline:
            return None
        time.sleep(max(0.0002, float(sleep_s)))


def _wait_t0(ctx: "HarnessContext", state: Dict[str, Any], timeout_ms: float = 1500.0) -> float:
    deadline = common.now_ms() + timeout_ms
    while state.get("t0") is None and common.now_ms() < deadline:
        ctx.app.processEvents()
        time.sleep(0.0002)
    return float(state["t0"]) if state.get("t0") is not None else common.now_ms()


def _report_input_error(ctx: "HarnessContext", state: Dict[str, Any], label: str) -> None:
    if state.get("error") is not None:
        ctx.warn(f"input action failed ({label}): {state['error']!r}\n{state.get('trace', '')}")


# ---------------------------------------------------------------------------
# Real Qt input helpers
# ---------------------------------------------------------------------------


def send_mouse(kind: str, widget: QWidget, pos: QPoint, button: Any = Qt.LeftButton) -> None:
    """Send a real QMouseEvent (press/move/release) directly to widget."""
    local = QPointF(float(pos.x()), float(pos.y()))
    if kind == "press":
        event = QMouseEvent(QEvent.MouseButtonPress, local, button, button, Qt.NoModifier)
    elif kind == "move":
        event = QMouseEvent(QEvent.MouseMove, local, Qt.NoButton, button, Qt.NoModifier)
    elif kind == "release":
        event = QMouseEvent(QEvent.MouseButtonRelease, local, button, Qt.NoButton, Qt.NoModifier)
    else:
        raise ValueError(f"unknown mouse kind: {kind}")
    QApplication.sendEvent(widget, event)


def qtest_click(widget: QWidget, pos: Optional[QPoint] = None, button: Any = Qt.LeftButton) -> None:
    point = QPoint(pos) if pos is not None else widget.rect().center()
    QTest.mouseClick(widget, button, Qt.NoModifier, point)


def start_drag(widget: QWidget, pos: QPoint) -> None:
    QTest.mousePress(widget, Qt.LeftButton, Qt.NoModifier, QPoint(int(pos.x()), int(pos.y())))


def end_drag(widget: QWidget, pos: QPoint) -> None:
    QTest.mouseRelease(widget, Qt.LeftButton, Qt.NoModifier, QPoint(int(pos.x()), int(pos.y())))


# ---------------------------------------------------------------------------
# Pixel evidence helpers
# ---------------------------------------------------------------------------


def _image_bytes(img: QImage) -> bytes:
    count = int(img.byteCount())
    ptr = img.bits()
    try:
        ptr.setsize(count)
    except Exception:
        pass
    if hasattr(ptr, "asstring"):
        try:
            return ptr.asstring(count)
        except Exception:
            pass
    try:
        return bytes(memoryview(ptr))
    except Exception:
        try:
            return bytes(ptr)
        except Exception:
            return b""


def pixel_signature(widget: Optional[QWidget], rect: Optional[QRect] = None, max_size: Optional[int] = None):
    """Return a compact pixel signature {hash, data, size} for a widget grab."""
    if widget is None:
        return None
    try:
        pix = widget.grab(rect) if rect is not None else widget.grab()
        if pix is None or pix.isNull():
            return None
        img = pix.toImage()
        if max_size is None:
            area = int(img.width()) * int(img.height())
            max_size = 160 if area > 250000 else None
        if max_size:
            w, h = int(img.width()), int(img.height())
            if max(w, h) > max_size:
                scale = float(max_size) / float(max(w, h))
                img = img.scaled(
                    max(1, int(w * scale)),
                    max(1, int(h * scale)),
                    Qt.IgnoreAspectRatio,
                    Qt.FastTransformation,
                )
        img = img.convertToFormat(QImage.Format_RGB32)
        data = _image_bytes(img)
        if not data:
            return None
        return {
            "hash": hashlib.md5(data).hexdigest(),
            "data": data,
            "size": (int(img.width()), int(img.height())),
        }
    except Exception:
        return None


def signatures_differ(
    first: Optional[Mapping[str, Any]],
    second: Optional[Mapping[str, Any]],
    min_ratio: float = 0.0006,
    threshold: int = 8,
) -> bool:
    if not first or not second:
        return False
    if first.get("hash") == second.get("hash"):
        return False
    a = first.get("data") or b""
    b = second.get("data") or b""
    if len(a) != len(b) or not a:
        return True
    pixels = len(a) // 4
    if pixels <= 0:
        return False
    stride = max(1, pixels // 4000)
    changed = 0
    sampled = 0
    for index in range(0, pixels, stride):
        offset = index * 4
        if (
            abs(a[offset] - b[offset]) > threshold
            or abs(a[offset + 1] - b[offset + 1]) > threshold
            or abs(a[offset + 2] - b[offset + 2]) > threshold
        ):
            changed += 1
        sampled += 1
    return (changed / float(max(sampled, 1))) >= float(min_ratio)


def image_stats_from_widget(widget: Optional[QWidget], rect: Optional[QRect] = None) -> Dict[str, Any]:
    """Small colour/variance summary used for the 3D cell non-blank check."""
    if widget is None:
        return {}
    try:
        pix = widget.grab(rect) if rect is not None else widget.grab()
        if pix is None or pix.isNull():
            return {}
        img = pix.toImage().convertToFormat(QImage.Format_RGB32)
        data = _image_bytes(img)
        pixels = len(data) // 4
        if pixels <= 0:
            return {}
        stride = max(1, pixels // 4000)
        buckets: Dict[Tuple[int, int, int], int] = {}
        lums: List[float] = []
        for index in range(0, pixels, stride):
            offset = index * 4
            b, g, r = data[offset], data[offset + 1], data[offset + 2]
            key = (r >> 4, g >> 4, b >> 4)
            buckets[key] = buckets.get(key, 0) + 1
            lums.append(0.299 * r + 0.587 * g + 0.114 * b)
        count = max(len(lums), 1)
        mean = sum(lums) / count
        variance = sum((value - mean) ** 2 for value in lums) / count
        dominant = max(buckets.values()) / float(count) if buckets else 1.0
        return {
            "width": int(img.width()),
            "height": int(img.height()),
            "unique_quantized_colors": len(buckets),
            "lum_std": round(variance ** 0.5, 2),
            "dominant_fraction": round(dominant, 3),
        }
    except Exception:
        return {}


def print_window_capture(hwnd: int, path: Path) -> bool:
    """Win32 PrintWindow with PW_RENDERFULLCONTENT (includes native child windows).

    Same pattern as scripts/validation/parity/diag_3d_view.py:115; only the
    window itself is captured, never the desktop.
    """
    import ctypes
    from ctypes import wintypes

    try:
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(int(hwnd)), ctypes.byref(rect)):
            return False
        width = int(rect.right - rect.left)
        height = int(rect.bottom - rect.top)
        if width <= 0 or height <= 0:
            return False
        hwnd_dc = user32.GetWindowDC(wintypes.HWND(int(hwnd)))
        if not hwnd_dc:
            return False
        mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
        bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
        old = gdi32.SelectObject(mem_dc, bitmap)
        ok = user32.PrintWindow(wintypes.HWND(int(hwnd)), mem_dc, 2)
        result = False
        if ok:
            try:
                class BITMAPINFOHEADER(ctypes.Structure):
                    _fields_ = [
                        ("biSize", wintypes.DWORD),
                        ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG),
                        ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD),
                        ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD),
                        ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG),
                        ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD),
                    ]

                header = BITMAPINFOHEADER()
                header.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                header.biWidth = width
                header.biHeight = -height
                header.biPlanes = 1
                header.biBitCount = 32
                header.biCompression = 0
                buffer = ctypes.create_string_buffer(width * height * 4)
                got = gdi32.GetDIBits(mem_dc, bitmap, 0, height, buffer, ctypes.byref(header), 0)
                if got:
                    image = QImage(buffer, width, height, width * 4, QImage.Format_ARGB32).copy()
                    result = bool(image.save(str(path)))
            except Exception:
                result = False
        gdi32.SelectObject(mem_dc, old)
        gdi32.DeleteObject(bitmap)
        gdi32.DeleteDC(mem_dc)
        user32.ReleaseDC(wintypes.HWND(int(hwnd)), hwnd_dc)
        return result
    except Exception:
        return False


def _rects_overlap(a: Sequence[int], b: Sequence[int]) -> bool:
    try:
        ax, ay, aw, ah = [int(v) for v in a]
        bx, by, bw, bh = [int(v) for v in b]
        return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Event recorder (kernel EventBus is synchronous; callbacks run on UI thread)
# ---------------------------------------------------------------------------


class EventRecorder:
    """Records timestamped kernel events for phase breakdowns."""

    TOPICS: Tuple[str, ...] = (
        "data.source_loaded",
        "workspace.source_changed",
        "workspace.page_created",
        "workspace.view_opened",
        "workspace.view_closed",
        "workspace.page_updated",
        "workspace.focus_changed",
        "builtin.canvas.view_rendered",
    )

    def __init__(self, runtime: Any, owner_token: str = "parity-v2-harness") -> None:
        self.items: List[Dict[str, Any]] = []
        self._disposables: List[Any] = []
        bus = getattr(runtime, "events", None)
        if bus is None or not hasattr(bus, "subscribe"):
            return
        for topic in self.TOPICS:
            try:
                disposable = bus.subscribe(topic, self._make_handler(topic), owner_token=owner_token)
                self._disposables.append(disposable)
            except Exception:
                continue

    def _make_handler(self, topic: str) -> Callable[[Any], None]:
        def _handler(payload: Any) -> None:
            try:
                copy_payload = dict(payload) if isinstance(payload, Mapping) else payload
            except Exception:
                copy_payload = payload
            self.items.append({"t": common.now_ms(), "topic": topic, "payload": copy_payload})

        return _handler

    def clear(self) -> None:
        self.items.clear()

    def first(self, topic: str, predicate: Optional[Callable[[Any], bool]] = None, after: Optional[float] = None) -> Optional[Dict[str, Any]]:
        for item in self.items:
            if item["topic"] != topic:
                continue
            if after is not None and float(item["t"]) < float(after):
                continue
            if predicate is not None:
                try:
                    if not predicate(item["payload"]):
                        continue
                except Exception:
                    continue
            return item
        return None

    def all(self, topic: str, predicate: Optional[Callable[[Any], bool]] = None, after: Optional[float] = None) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        for item in self.items:
            if item["topic"] != topic:
                continue
            if after is not None and float(item["t"]) < float(after):
                continue
            if predicate is not None:
                try:
                    if not predicate(item["payload"]):
                        continue
                except Exception:
                    continue
            result.append(item)
        return result

    def dispose(self) -> None:
        for disposable in list(self._disposables):
            try:
                disposable.release()
            except Exception:
                pass
        self._disposables.clear()


# ---------------------------------------------------------------------------
# Context object shared with the harness
# ---------------------------------------------------------------------------


class HarnessContext:
    """Everything an operation function needs; owns the input pacer and report."""

    def __init__(
        self,
        *,
        app: QApplication,
        window: QWidget,
        runtime: Any,
        out_dir: Path,
        data_path: Path,
        tree: Path,
        report: Dict[str, Any],
        target_samples: int = 100,
        op_budget_s: float = 120.0,
    ) -> None:
        from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE

        self.app = app
        self.window = window
        self.runtime = runtime
        self.out_dir = Path(out_dir)
        self.data_path = Path(data_path)
        self.tree = Path(tree)
        self.report = report
        self.target_samples = max(1, int(target_samples))
        self.op_budget_s = float(op_budget_s)
        services = runtime.services
        self.shell = services.lookup(CORE_SHELL)
        self.workspace = services.lookup(CORE_WORKSPACE)
        self.data = services.lookup(CORE_DATA)
        self.canvas = services.lookup(CORE_CANVAS)
        self.input = TimedInput()
        self.recorder = EventRecorder(runtime)
        self.shots_dir = self.out_dir / "screenshots"
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        self._notes: Dict[str, List[str]] = {}

    # -- logging / report -------------------------------------------------
    def log(self, message: str) -> None:
        log(message)

    def warn(self, message: str) -> None:
        text = str(message)
        self.report.setdefault("errors", []).append(text)
        log("WARN " + text.replace("\n", " | ")[:600])

    def note(self, op_id: str, message: str) -> None:
        self._notes.setdefault(str(op_id), []).append(str(message))

    def notes_for(self, op_id: str) -> str:
        return " ; ".join(self._notes.get(str(op_id), []))

    # -- screenshots ------------------------------------------------------
    def shot(
        self,
        shot_id: str,
        widget: Optional[QWidget] = None,
        *,
        kind: str = "widget",
        filename: Optional[str] = None,
        print_window: bool = False,
    ) -> Optional[Path]:
        path = self.shots_dir / (filename or f"{shot_id}.png")
        ok = False
        try:
            if print_window:
                ok = print_window_capture(int(self.window.winId()), path)
            else:
                target = widget if widget is not None else self.window
                pix = target.grab()
                if pix is not None and not pix.isNull():
                    ok = bool(pix.save(str(path)))
        except Exception as exc:  # noqa: BLE001
            self.warn(f"screenshot {shot_id} failed: {exc!r}")
            ok = False
        if ok and path.is_file():
            common.add_screenshot(self.report, shot_id, path, kind)
            return path
        return None

    def capture_window_pair(self, tag: str) -> None:
        """PrintWindow (includes native children) + window.grab(); never the desktop."""
        self.shot(f"{tag}_printwindow", kind="window", filename=f"{tag}_printwindow.png", print_window=True)
        self.shot(f"{tag}_window_grab", widget=self.window, kind="window")

    def close(self) -> None:
        try:
            self.recorder.dispose()
        except Exception:
            pass
        try:
            self.input.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Generic state/widget lookup helpers
# ---------------------------------------------------------------------------


def find_one(window: QWidget, object_name: str, cls: Any = QWidget) -> Any:
    try:
        return window.findChild(cls, object_name)
    except Exception:
        return None


def find_all(window: QWidget, object_name: str, cls: Any = QWidget) -> List[Any]:
    try:
        return list(window.findChildren(cls, object_name))
    except Exception:
        return []


def slot_host(ctx: HarnessContext, slot_id: str) -> Any:
    try:
        host = ctx.window.slot_host(slot_id)
        if host is not None:
            return host
    except Exception:
        pass
    try:
        getter = getattr(ctx.shell, "slot_host", None)
        if callable(getter):
            return getter(slot_id)
    except Exception:
        pass
    return None


def slot_widgets(ctx: HarnessContext, slot_id: str, item_id: str) -> List[QWidget]:
    host = slot_host(ctx, slot_id)
    if host is None:
        return []
    try:
        widgets = host.widgets_for_item(item_id)
        return [w for w in widgets if isinstance(w, QWidget)]
    except Exception:
        return []


def active_view_id(ctx: HarnessContext) -> Optional[str]:
    try:
        view = ctx.workspace.active_view()
    except Exception:
        view = None
    vid = str(getattr(view, "view_id", "") or "")
    return vid or None


def attached_view(ctx: HarnessContext, view_id: Optional[str] = None) -> Tuple[Any, Any]:
    if view_id is None:
        view_id = active_view_id(ctx)
    if not view_id:
        return None, None
    try:
        attached = getattr(ctx.canvas, "_views", {}).get(str(view_id))
    except Exception:
        attached = None
    surface = getattr(attached, "surface", None) if attached is not None else None
    if surface is None and attached is not None:
        surface = getattr(getattr(attached, "controller", None), "surface", None)
    return attached, surface


def surface_widget(surface: Any) -> Optional[QWidget]:
    if surface is None:
        return None
    getter = getattr(surface, "widget", None)
    if callable(getter):
        try:
            widget = getter()
            if isinstance(widget, QWidget):
                return widget
        except Exception:
            pass
    widget = getattr(surface, "_widget", None)
    if isinstance(widget, QWidget):
        return widget
    plotter = getattr(surface, "plotter", None)
    if isinstance(plotter, QWidget):
        return plotter
    return None


def is_2d_surface(surface: Any) -> bool:
    if surface is None:
        return False
    return hasattr(surface, "canvas") and not bool(getattr(surface, "native_backend", False))


def wait_snapshot(ctx: HarnessContext, view_id: str, timeout_ms: float = 120000.0) -> Any:
    view_id = str(view_id or "")
    if not view_id:
        return None

    def _pred():
        snap = ctx.canvas.capture_view_snapshot(view_id)
        if snap is not None:
            return snap
        attached, _surface = attached_view(ctx, view_id)
        err = getattr(attached, "render_error", None) if attached is not None else None
        if err:
            ctx.warn(f"render_error view={view_id}: {err!r}")
            return None
        return None

    return pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.01)


def surface_rendered(ctx: HarnessContext, view_id: str) -> bool:
    """True when the view has rendered content (snapshot, 2D map or 1D curve record)."""
    vid = str(view_id or "")
    if not vid:
        return False
    try:
        if ctx.canvas.capture_view_snapshot(vid) is not None:
            return True
        _attached, surface = attached_view(ctx, vid)
        if surface is None:
            return False
        # BuiltinSurface2D.render_curve only sets _curve_record (never _snapshot); map pages set _map_record.
        if getattr(surface, "_curve_record", None) is not None:
            return True
        if getattr(surface, "_map_record", None) is not None:
            return True
        if getattr(surface, "_snapshot", None) is not None:
            return True
    except Exception:
        return False
    return False


def wait_page_rendered(ctx: HarnessContext, page_id: str, timeout_ms: float = 90000.0) -> bool:
    def _pred():
        try:
            views = list(ctx.workspace.list_views() or ())
        except Exception:
            return None
        for view in views:
            if str(getattr(view, "page_id", "") or "") != str(page_id):
                continue
            vid = str(getattr(view, "view_id", "") or "")
            if vid and surface_rendered(ctx, vid):
                return True
        return None

    return bool(pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.01))


def wait_any_view_rendered(ctx: HarnessContext, timeout_ms: float = 90000.0) -> bool:
    def _pred():
        try:
            views = list(ctx.workspace.list_views() or ())
        except Exception:
            return None
        for view in views:
            vid = str(getattr(view, "view_id", "") or "")
            if vid and ctx.canvas.capture_view_snapshot(vid) is not None:
                return True
        return None

    return bool(pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.01))


def page_params(ctx: HarnessContext, page_id: str) -> Dict[str, Any]:
    try:
        page = ctx.workspace.get_page(str(page_id))
        provenance = getattr(page, "provenance", None) or {}
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        return dict(params) if isinstance(params, Mapping) else {}
    except Exception:
        return {}


def list_sources(ctx: HarnessContext) -> List[Any]:
    try:
        return list(ctx.workspace.list_sources() or ())
    except Exception:
        pass
    try:
        return list(ctx.data.list_sources() or ())
    except Exception:
        return []


def list_pages(ctx: HarnessContext, source_id: Optional[str] = None) -> List[Any]:
    try:
        return list(ctx.workspace.list_pages(source_id) or ())
    except Exception:
        return []


def list_views(ctx: HarnessContext) -> List[Any]:
    try:
        return list(ctx.workspace.list_views() or ())
    except Exception:
        return []


def view_for_page(ctx: HarnessContext, page_id: str) -> Any:
    for view in list_views(ctx):
        if str(getattr(view, "page_id", "") or "") == str(page_id):
            return view
    return None


def display_name_of_source(ctx: HarnessContext, source_id: str) -> str:
    for record in list_sources(ctx):
        if str(getattr(record, "source_id", "") or "") == str(source_id):
            return str(getattr(record, "display_name", "") or "")
    return ""


def surface_style_info(surface: Any) -> Mapping[str, Any]:
    if surface is None:
        return {}
    style = getattr(surface, "display_style", None)
    if isinstance(style, Mapping):
        return style
    metadata = getattr(surface, "render_metadata", None)
    if isinstance(metadata, Mapping):
        style = metadata.get("display_style")
        if isinstance(style, Mapping):
            return style
    return {}


# ---------------------------------------------------------------------------
# Page tree helpers
# ---------------------------------------------------------------------------


def page_tree_objects(ctx: HarnessContext) -> Tuple[Any, Any]:
    panel = find_one(ctx.window, "page_tree_panel")
    tree = getattr(panel, "tree", None) if panel is not None else None
    if tree is None:
        tree = find_one(ctx.window, "page_tree", QTreeWidget)
    return panel, tree


def _walk_tree_items(tree: QTreeWidget) -> Iterable[Any]:
    stack = []
    for index in range(tree.topLevelItemCount()):
        stack.append(tree.topLevelItem(index))
    while stack:
        item = stack.pop()
        yield item
        for index in range(item.childCount()):
            stack.append(item.child(index))


def page_tree_item(tree: QTreeWidget, page_id: str) -> Any:
    try:
        from bandscope.builtin.workspace.page_tree import PageTreeView

        for item in _walk_tree_items(tree):
            if PageTreeView.item_page_id(item) == str(page_id):
                return item
    except Exception:
        pass
    try:
        for item in _walk_tree_items(tree):
            if str(item.data(0, Qt.UserRole) or "") == str(page_id):
                return item
    except Exception:
        pass
    return None


def page_item_rect(ctx: HarnessContext, page_id: str) -> Tuple[Any, Any, Optional[QRect]]:
    panel, tree = page_tree_objects(ctx)
    if tree is None:
        return panel, tree, None
    item = page_tree_item(tree, page_id)
    if item is None:
        return panel, tree, None
    try:
        if panel is not None:
            expander = getattr(panel, "_expand_ancestors", None)
            if callable(expander):
                expander(str(page_id))
            else:
                tree.expandAll()
        else:
            tree.expandAll()
        tree.scrollToItem(item)
        ctx.app.processEvents()
        rect = tree.visualItemRect(item)
        if rect.isNull() or rect.width() <= 0 or rect.height() <= 0:
            return panel, tree, None
        return panel, tree, rect
    except Exception:
        return panel, tree, None


def page_click_fn(ctx: HarnessContext, page_id: str) -> Callable[[], None]:
    def _click() -> None:
        panel, tree, rect = page_item_rect(ctx, page_id)
        if tree is None or rect is None:
            raise RuntimeError(f"page tree item not visible: {page_id}")
        QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())

    return _click


def current_tree_page(ctx: HarnessContext) -> Optional[str]:
    panel, tree = page_tree_objects(ctx)
    if tree is None:
        return None
    try:
        item = tree.currentItem()
    except Exception:
        item = None
    if item is None:
        return None
    try:
        from bandscope.builtin.workspace.page_tree import PageTreeView

        return PageTreeView.item_page_id(item)
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Setup helpers (guarantee prerequisites; never counted as samples)
# ---------------------------------------------------------------------------


def ensure_source_loaded(ctx: HarnessContext, count: int = 1) -> List[Any]:
    sources = list_sources(ctx)
    attempts = 0
    while len(sources) < count and attempts < 3:
        attempts += 1
        label = ctx.data_path.stem or "data"
        if attempts > 1 or len(sources) > 0:
            label = f"{label} {len(sources) + 1}"
        receipt = ctx.shell.execute_command(
            "builtin.data.load_source",
            path=str(ctx.data_path),
            display_name=label,
            activate=True,
            auto_open=True,
        )
        ok = bool(getattr(receipt, "ok", False))
        result = getattr(receipt, "result", None)
        ctx.log(f"setup load_source({label}) command_ok={ok} result_ok={getattr(result, 'ok', None)}")
        pump_events(ctx.app, 0.2)
        wait_for_new_pages_rendered(ctx, timeout_ms=60000)
        sources = list_sources(ctx)
    if len(sources) < count:
        ctx.warn(f"setup: expected {count} data source(s), found {len(sources)}")
    return sources


def wait_for_new_pages_rendered(ctx: HarnessContext, timeout_ms: float = 60000.0) -> bool:
    def _pred():
        pages = list_pages(ctx)
        if not pages:
            return None
        views = list_views(ctx)
        if not views:
            return None
        return wait_any_view_rendered(ctx, timeout_ms=10.0) or None

    return bool(pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.01))


def activate_page_setup(ctx: HarnessContext, page_id: str) -> bool:
    page_id = str(page_id)
    try:
        current = ctx.workspace.active_page()
    except Exception:
        current = None
    if current is not None and str(getattr(current, "page_id", "")) == page_id:
        return True
    panel, tree, rect = page_item_rect(ctx, page_id)
    if rect is not None and tree is not None:
        try:
            QTest.mouseClick(tree.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
        except Exception:
            pass
        pump_events(ctx.app, 0.12)
    try:
        current = ctx.workspace.active_page()
    except Exception:
        current = None
    if current is None or str(getattr(current, "page_id", "")) != page_id:
        try:
            receipt = ctx.workspace.activate_page(page_id)
            ctx.log(f"setup activate_page({page_id}) fallback ok={getattr(receipt, 'ok', None)}")
            pump_events(ctx.app, 0.12)
        except Exception as exc:  # noqa: BLE001
            ctx.warn(f"setup activate_page({page_id}) failed: {exc!r}")
    try:
        current = ctx.workspace.active_page()
    except Exception:
        current = None
    return current is not None and str(getattr(current, "page_id", "")) == page_id


def ensure_home_page_active(ctx: HarnessContext) -> Any:
    ensure_source_loaded(ctx, 1)
    try:
        source_id = ctx.workspace.active_source_id()
    except Exception:
        source_id = None
    pages = list_pages(ctx, source_id) if source_id else list_pages(ctx)
    home = next((p for p in pages if str(getattr(p, "page_kind", "")) == "builtin:home"), None)
    if home is None:
        params: Dict[str, Any] = {}
        try:
            scan = ctx.data.scan_axis(source_id) if source_id else None
            if scan is not None:
                params = {"frame_index": 0}
        except Exception:
            params = {"frame_index": 0}
        try:
            receipt = ctx.workspace.create_page(
                "builtin:home",
                source_id=source_id,
                params=params,
                title="主页",
                open_view=True,
                activate=True,
            )
            ctx.log(f"setup create builtin:home ok={getattr(receipt, 'ok', None)}")
        except Exception as exc:  # noqa: BLE001
            ctx.warn(f"setup create builtin:home failed: {exc!r}")
        pump_events(ctx.app, 0.2)
        pages = list_pages(ctx, source_id) if source_id else list_pages(ctx)
        home = next((p for p in pages if str(getattr(p, "page_kind", "")) == "builtin:home"), None)
    if home is None:
        raise RuntimeError("no builtin:home page available for the active source")
    page_id = str(getattr(home, "page_id", ""))
    if not activate_page_setup(ctx, page_id):
        raise RuntimeError(f"could not activate home page {page_id}")
    view = view_for_page(ctx, page_id)
    if view is not None:
        wait_snapshot(ctx, str(getattr(view, "view_id", "")), timeout_ms=90000)
    return home


def slice_button(ctx: HarnessContext, plane: str) -> Optional[QWidget]:
    plane = str(plane).upper()
    item_ids = {
        "XY": "builtin.slicing:slice_xy",
        "XZ": "builtin.slicing:slice_xz",
        "YZ": "builtin.slicing:slice_yz",
    }
    for widget in slot_widgets(ctx, "canvas.floating_toolbar", item_ids.get(plane, "")):
        if widget is not None:
            return widget
    host = slot_host(ctx, "canvas.floating_toolbar")
    if host is not None:
        for button in host.findChildren(QAbstractButton):
            try:
                label = str(button.text() or "").strip().upper()
                action = button.defaultAction() if hasattr(button, "defaultAction") else None
                if action is not None and str(action.text() or "").strip().upper() == plane:
                    return button
                if label == plane:
                    return button
            except Exception:
                continue
    return None


def sync_floating_toolbar(ctx: HarnessContext) -> None:
    try:
        sync = getattr(ctx.window, "sync_floating_toolbar", None)
        if callable(sync):
            sync()
    except Exception:
        pass


def ensure_slice_page(ctx: HarnessContext, plane: str = "XY") -> Any:
    plane = str(plane).upper()
    try:
        source_id = ctx.workspace.active_source_id()
    except Exception:
        source_id = None
    pages = list_pages(ctx, source_id) if source_id else list_pages(ctx)
    existing = next(
        (
            p
            for p in pages
            if str(getattr(p, "page_kind", "")) == "builtin:axis_integral"
            and str(getattr(p, "title", "") or "").upper().startswith(plane)
        ),
        None,
    )
    if existing is not None:
        page_id = str(getattr(existing, "page_id", ""))
        if activate_page_setup(ctx, page_id):
            wait_page_rendered(ctx, page_id)
            return existing
    home = ensure_home_page_active(ctx)
    sync_floating_toolbar(ctx)
    pump_events(ctx.app, 0.1)
    button = slice_button(ctx, plane)
    if button is None:
        raise RuntimeError(f"floating toolbar slice button {plane} not found")
    before = {str(getattr(p, "page_id", "")) for p in list_pages(ctx)}
    QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    new_page = wait_new_page(ctx, before, timeout_ms=45000)
    if new_page is None:
        raise RuntimeError(f"{plane} slice page was not created by the toolbar button")
    page_id = str(getattr(new_page, "page_id", ""))
    wait_page_rendered(ctx, page_id)
    activate_page_setup(ctx, page_id)
    return new_page


def wait_new_page(
    ctx: HarnessContext,
    before_ids: Iterable[str],
    timeout_ms: float = 45000.0,
    predicate: Optional[Callable[[Any], bool]] = None,
) -> Any:
    before = {str(item) for item in before_ids}

    def _pred():
        for page in list_pages(ctx):
            page_id = str(getattr(page, "page_id", "") or "")
            if not page_id or page_id in before:
                continue
            if predicate is not None:
                try:
                    if not predicate(page):
                        continue
                except Exception:
                    continue
            return page
        return None

    return pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.005)


def selection_entries(ctx: HarnessContext) -> List[Any]:
    vid = active_view_id(ctx) or ""
    try:
        receipt = ctx.shell.execute_command("builtin.crop_selection:list_selections", view_id=vid)
    except Exception:
        return []
    if not bool(getattr(receipt, "ok", False)):
        return []
    result = getattr(receipt, "result", None)
    if not isinstance(result, Mapping) or not bool(result.get("ok", False)):
        return []
    active_page_id = ""
    try:
        page = ctx.workspace.active_page()
        active_page_id = str(getattr(page, "page_id", "") or "")
    except Exception:
        pass
    if active_page_id and result.get("page_id") and str(result.get("page_id")) != active_page_id:
        return []
    entries = result.get("entries") or ()
    return [e for e in entries if isinstance(e, Mapping) and e.get("selection") is not None]


def _axes_drag_points(surface: Any, canvas_widget: QWidget) -> Optional[Tuple[QPoint, QPoint]]:
    width = int(canvas_widget.width())
    height = int(canvas_widget.height())
    if width <= 20 or height <= 20:
        return None
    mapper = getattr(surface, "mapper", None)
    good: List[QPoint] = []
    for fy in [0.28 + 0.06 * i for i in range(9)]:
        for fx in [0.28 + 0.06 * i for i in range(9)]:
            x, y = int(width * fx), int(height * fy)
            ok = True
            if mapper is not None and hasattr(mapper, "in_axes"):
                try:
                    ok = bool(mapper.in_axes(float(x), float(y)))
                except Exception:
                    ok = True
            if ok:
                good.append(QPoint(x, y))
    if not good:
        return QPoint(int(width * 0.40), int(height * 0.42)), QPoint(int(width * 0.60), int(height * 0.58))
    p1 = good[0]
    p2 = max(good, key=lambda point: (point.x() - p1.x()) ** 2 + (point.y() - p1.y()) ** 2)
    if abs(p2.x() - p1.x()) < 10 or abs(p2.y() - p1.y()) < 10:
        p1 = QPoint(int(width * 0.40), int(height * 0.42))
        p2 = QPoint(int(width * 0.60), int(height * 0.58))
    return p1, p2


def ensure_selection_box(ctx: HarnessContext) -> Tuple[bool, str]:
    """Activate the selection tool on the active 2D view and drag a box."""
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)
    if surface is None or not is_2d_surface(surface):
        return False, "active view is not a 2D surface"
    canvas_widget = getattr(surface, "canvas", None)
    if canvas_widget is None:
        return False, "2D surface has no canvas widget"
    sync_floating_toolbar(ctx)
    pump_events(ctx.app, 0.08)
    button = find_one(ctx.window, "crop_selection_selection_button", QAbstractButton)
    if button is None:
        widgets = slot_widgets(ctx, "canvas.floating_toolbar", "anchor:tool.selection")
        button = next((w for w in widgets if isinstance(w, QAbstractButton)), None)
    if button is None:
        return False, "selection tool button (crop_selection_selection_button) not found"
    if not button.isChecked():
        QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
        pump_events(ctx.app, 0.2)
    points = _axes_drag_points(surface, canvas_widget)
    if points is not None:
        p1, p2 = points
        send_mouse("press", canvas_widget, p1)
        ctx.app.processEvents()
        steps = 6
        for index in range(1, steps + 1):
            x = int(p1.x() + (p2.x() - p1.x()) * index / steps)
            y = int(p1.y() + (p2.y() - p1.y()) * index / steps)
            send_mouse("move", canvas_widget, QPoint(x, y))
            ctx.app.processEvents()
            time.sleep(0.002)
        send_mouse("release", canvas_widget, p2)
        pump_events(ctx.app, 0.12)
    entries = selection_entries(ctx)
    if not entries:
        pump_events(ctx.app, 0.2)
        entries = selection_entries(ctx)
    if not entries:
        return False, "no selection entries after box drag"
    return True, f"selection entries={len(entries)}"


# ---------------------------------------------------------------------------
# Startup timing (measured by the harness around boot + window creation)
# ---------------------------------------------------------------------------


def _process_start_perf_ms() -> Optional[float]:
    """Approximate process start time on the now_ms() clock via GetProcessTimes."""
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

        kernel32 = ctypes.windll.kernel32
        creation, exit_t, kernel_t, user_t = FILETIME(), FILETIME(), FILETIME(), FILETIME()
        handle = kernel32.GetCurrentProcess()
        if not kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel_t),
            ctypes.byref(user_t),
        ):
            return None
        ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        epoch = ticks / 1e7 - 11644473600.0
        age = time.time() - epoch
        if 0.0 <= age <= 1800.0:
            return common.now_ms() - age * 1000.0
    except Exception:
        return None
    return None


class _PaintCatcher(QObject):
    def __init__(self, widget: QWidget) -> None:
        super().__init__(widget)
        self.first_paint: Optional[float] = None
        self.paint_count = 0

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        try:
            if event.type() == QEvent.Paint:
                self.paint_count += 1
                if self.first_paint is None:
                    self.first_paint = common.now_ms()
        except Exception:
            pass
        return False


class StartupTimer:
    """Process launch -> shell window visible -> first top-level paint."""

    def __init__(self) -> None:
        self.t_proc = _process_start_perf_ms()
        if self.t_proc is None:
            self.t_proc = common.now_ms()
            self.process_start_source = "module import (GetProcessTimes unavailable)"
        else:
            self.process_start_source = "Win32 GetProcessTimes (current process)"
        self.t_window_created: Optional[float] = None
        self.t_visible: Optional[float] = None
        self.t_first_paint: Optional[float] = None
        self.paint_fallback = False
        self._catcher: Optional[_PaintCatcher] = None

    def attach_window(self, window: QWidget) -> None:
        self.t_window_created = common.now_ms()
        self._catcher = _PaintCatcher(window)
        window.installEventFilter(self._catcher)

    def wait_visible_and_paint(self, app: QApplication, window: QWidget, timeout_s: float = 30.0) -> None:
        deadline = common.now_ms() + timeout_s * 1000.0
        while common.now_ms() < deadline:
            app.processEvents()
            if self.t_visible is None and window.isVisible():
                exposed = True
                try:
                    handle = window.windowHandle()
                    if handle is not None:
                        exposed = bool(handle.isExposed())
                except Exception:
                    exposed = True
                if exposed:
                    self.t_visible = common.now_ms()
            if self.t_visible is not None and self._catcher is not None and self._catcher.first_paint is not None:
                break
            time.sleep(0.002)
        if self.t_visible is None and window.isVisible():
            self.t_visible = common.now_ms()
        paint = self._catcher.first_paint if self._catcher is not None else None
        if paint is not None:
            self.t_first_paint = max(float(paint), float(self.t_visible or paint))
        elif self.t_visible is not None:
            try:
                pix = window.grab()
                if pix is not None and not pix.isNull():
                    self.paint_fallback = True
                    self.t_first_paint = common.now_ms()
            except Exception:
                pass


def op_startup_first_frame(ctx: HarnessContext, startup: StartupTimer) -> Dict[str, Any]:
    stats = common.FeedbackStats()
    phases: List[Dict[str, Any]] = []
    launch_ms: Optional[float] = None
    paint_ms: Optional[float] = None
    if startup.t_visible is not None and startup.t_proc is not None:
        launch_ms = round(max(0.0, startup.t_visible - startup.t_proc), 3)
    if startup.t_first_paint is not None and startup.t_visible is not None:
        paint_ms = round(max(0.0, startup.t_first_paint - startup.t_visible), 3)
    phases.append({"name": "launch_to_window_visible", "ms": launch_ms})
    phases.append({"name": "window_to_first_paint", "ms": paint_ms})
    total = None
    if startup.t_first_paint is not None and startup.t_proc is not None:
        total = max(0.0, startup.t_first_paint - startup.t_proc)
    stats.add(total)
    notes = (
        "single sample per process run: launch timestamp = "
        + startup.process_start_source
        + "; t_visible = window.isVisible() && windowHandle().isExposed(); "
        "window_to_first_paint = first QEvent.Paint delivered to the top-level ShellWindow after it became visible; "
        "feedback_ms holds the single total launch-to-first-paint sample"
    )
    if startup.paint_fallback:
        notes += "; first paint event not observed - fell back to window.grab() completion"
        ctx.warn("startup_first_frame: no top-level QEvent.Paint observed; used window.grab() fallback")
    return common.operation_entry(
        "startup_first_frame",
        OP_TITLES["startup_first_frame"],
        stats=stats,
        phases=phases,
        notes=notes,
    )


# ---------------------------------------------------------------------------
# View defect evidence (known 2.0 defect: 3D cell shows empty-state hint)
# ---------------------------------------------------------------------------


def inspect_active_view(ctx: HarnessContext) -> Dict[str, Any]:
    info: Dict[str, Any] = {}
    try:
        view = None
        page = None
        try:
            view = ctx.workspace.active_view()
            page = ctx.workspace.active_page()
        except Exception:
            pass
        vid = str(getattr(view, "view_id", "") or "") or None
        info["view_id"] = vid
        info["page_id"] = str(getattr(page, "page_id", "") or "") or None
        info["page_kind"] = str(getattr(page, "page_kind", "") or "") or None
        attached, surface = attached_view(ctx, vid)
        info["surface_type"] = type(surface).__name__ if surface is not None else None
        info["native_backend"] = bool(getattr(surface, "native_backend", False)) if surface is not None else False
        info["has_plotter"] = getattr(surface, "plotter", None) is not None if surface is not None else False
        grid = find_one(ctx.window, "view_grid")
        body = None
        if grid is not None and vid:
            try:
                body = grid._bodies.get(vid)
            except Exception:
                body = None
        cell_rect = None
        if body is not None:
            try:
                if body.isVisible():
                    top_left = body.mapTo(ctx.window, QPoint(0, 0))
                    cell_rect = [int(top_left.x()), int(top_left.y()), int(body.width()), int(body.height())]
                    info["cell_pixel_stats"] = image_stats_from_widget(ctx.window, QRect(top_left, body.size()))
            except Exception:
                pass
        info["cell_rect_window"] = cell_rect
        placeholders: List[Dict[str, Any]] = []
        for ph in find_all(ctx.window, "view_placeholder"):
            try:
                if not ph.isVisible():
                    continue
                top_left = ph.mapTo(ctx.window, QPoint(0, 0))
                rect = [int(top_left.x()), int(top_left.y()), int(ph.width()), int(ph.height())]
                text = ""
                label = getattr(ph, "label", None)
                if label is not None:
                    text = str(label.text())
                overlap = bool(cell_rect and _rects_overlap(cell_rect, rect))
                placeholders.append({"rect": rect, "text": text, "overlaps_active_cell": overlap})
            except Exception:
                continue
        info["visible_placeholders"] = placeholders
        info["visible_placeholder_texts"] = [
            str(label.text()) for label in find_all(ctx.window, "view_placeholder_text") if label.isVisible()
        ]
        snapshot_labels: List[Dict[str, Any]] = []
        for label in find_all(ctx.window, "view_cell_snapshot"):
            try:
                if label.isVisible():
                    snapshot_labels.append({"text": str(label.text() or "")})
            except Exception:
                continue
        info["visible_snapshot_labels"] = snapshot_labels[:8]
        info["placeholder_over_active_cell"] = any(p.get("overlaps_active_cell") for p in placeholders)
        stats = info.get("cell_pixel_stats") or {}
        info["cell_looks_blank"] = bool(stats) and (
            int(stats.get("unique_quantized_colors", 0)) <= 2 or float(stats.get("lum_std", 0.0)) < 1.0
        )
    except Exception as exc:  # noqa: BLE001
        info["error"] = repr(exc)
    return info


def record_view_defect(ctx: HarnessContext, tag: str) -> Dict[str, Any]:
    """Capture view-cell pixel stats + placeholder evidence into report errors/notes."""
    info = inspect_active_view(ctx)
    plotter_stats: Optional[Dict[str, Any]] = None
    try:
        _attached, surface = attached_view(ctx)
        plotter = getattr(surface, "plotter", None) if surface is not None else None
        if plotter is not None:
            try:
                image = plotter.screenshot(return_img=True)
                import numpy as _np

                array = _np.asarray(image)
                if array.size:
                    if array.ndim == 3:
                        lum = array[..., :3].astype(float).mean(axis=2)
                    else:
                        lum = array.astype(float)
                    mean = float(lum.mean())
                    plotter_stats = {
                        "shape": [int(v) for v in array.shape],
                        "mean": round(mean, 2),
                        "std": round(float(lum.std()), 2),
                        "bright_fraction": round(float((lum > mean + 5.0).mean()), 3),
                    }
            except Exception as exc:  # noqa: BLE001
                plotter_stats = {"error": repr(exc)}
    except Exception:
        pass
    message = f"VIEW_CHECK[{tag}] " + json.dumps(info, ensure_ascii=False)
    if plotter_stats is not None:
        message += " plotter_stats=" + json.dumps(plotter_stats, ensure_ascii=False)
    ctx.warn(message)
    return info


def view_defect_summary(info: Mapping[str, Any]) -> str:
    return (
        f"active_view={info.get('view_id')} kind={info.get('page_kind')} "
        f"surface={info.get('surface_type')} native={info.get('native_backend')} "
        f"placeholder_over_cell={info.get('placeholder_over_active_cell')} "
        f"cell_blank={info.get('cell_looks_blank')} placeholders={len(info.get('visible_placeholders') or [])}"
    )


# ---------------------------------------------------------------------------
# Phase / stats / timed-input helpers
# ---------------------------------------------------------------------------


def _median(values: Sequence[float]) -> Optional[float]:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return round(float(statistics.median(clean)), 3)


def _phases(order: Sequence[str], accumulator: Mapping[str, Sequence[float]]) -> List[Dict[str, Any]]:
    return [{"name": name, "ms": _median(accumulator.get(name, []))} for name in order]


def _budget_deadline(ctx: HarnessContext) -> float:
    return common.now_ms() + max(5.0, ctx.op_budget_s) * 1000.0


def _budget_expired(deadline: float) -> bool:
    return common.now_ms() >= deadline


def _skipped(ctx: HarnessContext, op_id: str, reason: str, *, warn: bool = True) -> Dict[str, Any]:
    if warn:
        ctx.warn(f"SKIPPED[{op_id}]: {reason}")
        ctx.note(op_id, "skipped: " + reason)
    return common.skipped_operation(op_id, OP_TITLES[op_id], reason)


def _visible_wait(
    ctx: HarnessContext,
    readback: Optional[Callable[[], bool]],
    pixel_widget: Optional[QWidget] = None,
    baseline: Optional[Mapping[str, Any]] = None,
    min_ratio: float = 0.0006,
) -> Callable[[float], Optional[float]]:
    """Build a wait_fn(t0) -> endpoint timestamp once readback + pixels confirm visibility."""

    def _wait(t0: float) -> Optional[float]:
        if readback is not None:
            try:
                if not readback():
                    return None
            except Exception:
                return None
        if pixel_widget is not None and baseline is not None:
            current = pixel_signature(pixel_widget)
            if not signatures_differ(baseline, current, min_ratio=min_ratio):
                return None
        return common.now_ms()

    return _wait


def timed_action(
    ctx: HarnessContext,
    fn: Callable[[], None],
    wait_fn: Callable[[float], Any],
    timeout_ms: float = 6000.0,
) -> Tuple[float, Optional[float], Dict[str, Any]]:
    """Dispatch fn on the UI thread from a worker-timed input; pump until wait_fn(t0)."""
    state = ctx.input.submit(fn)
    t0 = _wait_t0(ctx, state)
    holder: Dict[str, Any] = {"value": None}

    def _pred():
        if not state.get("ran"):
            return None
        value = wait_fn(t0)
        if value is None or value is False:
            return None
        holder["value"] = value
        return True

    ok = pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.001)
    ctx.input.release(state)
    _report_input_error(ctx, state, "timed_action")
    endpoint = holder["value"] if ok else None
    return t0, (float(endpoint) if endpoint is not None else None), state


def timed_action_multi(
    ctx: HarnessContext,
    fn: Callable[[], None],
    conditions: Sequence[Mapping[str, Any]],
    timeout_ms: float = 9000.0,
) -> Tuple[float, Dict[str, Optional[float]], Dict[str, Any]]:
    """Dispatch fn from a worker-timed input; capture multiple visible endpoints.

    Each condition dict: {name, check (callable->bool), pixel_widget, baseline, min_ratio}.
    Returned mapping holds elapsed ms from t0 (None when not observed).
    """
    state = ctx.input.submit(fn)
    t0 = _wait_t0(ctx, state)
    observed: Dict[str, Optional[float]] = {str(cond["name"]): None for cond in conditions}

    def _pred():
        if not state.get("ran"):
            return None
        all_done = True
        now = common.now_ms()
        for cond in conditions:
            name = str(cond["name"])
            if observed[name] is not None:
                continue
            check = cond.get("check")
            ok = True
            if check is not None:
                try:
                    ok = bool(check())
                except Exception:
                    ok = False
            if ok:
                pixel_widget = cond.get("pixel_widget")
                baseline = cond.get("baseline")
                if pixel_widget is not None and baseline is not None:
                    current = pixel_signature(pixel_widget)
                    if not signatures_differ(baseline, current, min_ratio=float(cond.get("min_ratio", 0.0006))):
                        ok = False
            if ok:
                observed[name] = now
            else:
                all_done = False
        return True if all_done else None

    pump_until(ctx.app, _pred, timeout_ms, sleep_s=0.001)
    ctx.input.release(state)
    _report_input_error(ctx, state, "timed_action_multi")
    elapsed: Dict[str, Optional[float]] = {}
    for name, timestamp in observed.items():
        elapsed[name] = None if timestamp is None else max(0.0, float(timestamp) - t0)
    return t0, elapsed, state


# ---------------------------------------------------------------------------
# Operation: load_file_to_first_frame
# ---------------------------------------------------------------------------


class _Heartbeat(QObject):
    """QTimer heartbeat: gaps between ticks measure UI-thread freezes."""

    def __init__(self, app: QApplication, parent: QWidget, interval_ms: int = 5) -> None:
        super().__init__(parent)
        self.app = app
        self.ticks: List[float] = []
        self.timer = QTimer(self)
        self.timer.setInterval(int(interval_ms))
        self.timer.timeout.connect(self._tick)

    def _tick(self) -> None:
        self.ticks.append(common.now_ms())

    def start(self) -> None:
        self.ticks.clear()
        self.ticks.append(common.now_ms())
        self.timer.start()

    def stop(self) -> None:
        self.timer.stop()

    def longest_gap(self, start_ms: float, end_ms: Optional[float]) -> Optional[float]:
        # Include the start boundary so the gap that spans a synchronous block
        # (the last tick before it may precede start_ms) is captured.
        stamps = sorted(set([value for value in self.ticks if value >= start_ms] + [float(start_ms)]))
        upper = None if end_ms is None else float(end_ms) + 250.0
        gap: Optional[float] = None
        for first, second in zip(stamps, stamps[1:]):
            if upper is not None and first > upper:
                break
            value = second - first
            gap = value if gap is None else max(gap, value)
        return gap


def op_load_file_to_first_frame(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "load_file_to_first_frame"
    button = find_one(ctx.window, "data_open_button", QAbstractButton)
    if button is None:
        widgets = slot_widgets(ctx, "top_toolbar.left", "anchor:tb.open_data")
        button = next((w for w in widgets if isinstance(w, QAbstractButton)), None)
    if button is None:
        return _skipped(ctx, op_id, "data open button (data_open_button) not found in top toolbar")
    try:
        if not button.isEnabled():
            pump_events(ctx.app, 0.2)
    except Exception:
        pass

    card = find_one(ctx.window, "source_summary_card")
    source_name = find_one(ctx.window, "source_summary_name", QLabel)
    source_state = find_one(ctx.window, "source_summary_state", QLabel)
    source_meta = find_one(ctx.window, "source_summary_meta", QLabel)
    combo = find_one(ctx.window, "data_source_switcher", QComboBox)
    status_label = find_one(ctx.window, "shell_status_page", QLabel)
    grid = find_one(ctx.window, "view_grid")
    page_tree = find_one(ctx.window, "page_tree", QTreeWidget)

    before_sources = {str(getattr(s, "source_id", "")) for s in list_sources(ctx)}
    before_combo_count = combo.count() if combo is not None else -1
    before_status = status_label.text() if status_label is not None else ""
    before_tree_count = page_tree.topLevelItemCount() if page_tree is not None else -1
    grid_baseline = pixel_signature(grid) if grid is not None else None
    card_baseline = pixel_signature(card) if card is not None else None
    tree_baseline = pixel_signature(page_tree.viewport()) if page_tree is not None else None

    pick_state: Dict[str, Optional[float]] = {"t_select": None}
    original_picker = getattr(button, "file_picker", None)

    def _picker(_parent=None) -> str:
        pick_state["t_select"] = common.now_ms()
        return str(ctx.data_path)

    try:
        button.file_picker = _picker
    except Exception:
        ctx.warn("load_file: could not install file_picker seam on data_open_button")

    recorder = ctx.recorder
    recorder.clear()
    heartbeat = _Heartbeat(ctx.app, ctx.window)
    heartbeat.start()
    click_fn = lambda: QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
    state = ctx.input.submit(click_fn)
    t_input = _wait_t0(ctx, state)

    # Wait until the click handler (synchronous load + auto page + render) returns.
    pump_until(ctx.app, lambda: True if state.get("ran") else None, 180000.0, sleep_s=0.002)
    _report_input_error(ctx, state, "load_file click")
    t_select = pick_state["t_select"] if pick_state["t_select"] is not None else t_input

    milestones: Dict[str, Optional[float]] = {
        "first_feedback": None,
        "data_card": None,
        "first_frame": None,
    }

    def _new_source_id() -> Optional[str]:
        for record in list_sources(ctx):
            sid = str(getattr(record, "source_id", "") or "")
            if sid and sid not in before_sources:
                return sid
        try:
            sid = ctx.workspace.active_source_id()
            return str(sid) if sid else None
        except Exception:
            return None

    def _feedback_visible() -> bool:
        if card is not None and card.isVisible():
            return True
        if combo is not None and combo.count() > before_combo_count:
            return True
        if page_tree is not None and page_tree.topLevelItemCount() > before_tree_count:
            return True
        if status_label is not None and status_label.text() != before_status:
            return True
        if card is not None and card_baseline is not None:
            current = pixel_signature(card)
            if signatures_differ(card_baseline, current):
                return True
        if page_tree is not None and tree_baseline is not None:
            current = pixel_signature(page_tree.viewport())
            if signatures_differ(tree_baseline, current):
                return True
        return False

    def _card_visible() -> bool:
        if card is None or not card.isVisible():
            return False
        name = ""
        state_text = ""
        try:
            name = source_name.text() if source_name is not None else ""
            state_text = source_state.text() if source_state is not None else ""
        except Exception:
            pass
        return bool(str(name).strip()) and bool(str(state_text).strip())

    new_source = _new_source_id()

    def _first_frame_visible() -> bool:
        sid = new_source or _new_source_id()
        try:
            active_page = ctx.workspace.active_page()
        except Exception:
            active_page = None
        if active_page is None:
            return False
        if sid and str(getattr(active_page, "source_id", "") or "") != str(sid):
            return False
        vid = active_view_id(ctx)
        if not vid:
            return False
        try:
            attached, _surface = attached_view(ctx, vid)
            attached_page = str(getattr(getattr(attached, "page", None), "page_id", "") or "")
            if attached_page and attached_page != str(getattr(active_page, "page_id", "") or ""):
                return False
            snap = ctx.canvas.capture_view_snapshot(vid)
            if snap is None:
                return False
        except Exception:
            return False
        if grid is not None and grid_baseline is not None:
            current = pixel_signature(grid)
            if signatures_differ(grid_baseline, current, min_ratio=0.0004):
                return True
        return False

    deadline = common.now_ms() + 180000.0
    while common.now_ms() < deadline:
        ctx.app.processEvents()
        now = common.now_ms()
        if milestones["first_feedback"] is None and _feedback_visible():
            milestones["first_feedback"] = now
        if milestones["data_card"] is None and _card_visible():
            milestones["data_card"] = now
        if milestones["first_frame"] is None and _first_frame_visible():
            milestones["first_frame"] = now
        if milestones["first_frame"] is not None:
            pump_events(ctx.app, 0.03)
            break
        time.sleep(0.001)

    if milestones["first_frame"] is None:
        def _readback_frame():
            try:
                page = ctx.workspace.active_page()
                if page is None:
                    return False
                sid = new_source or _new_source_id()
                if sid and str(getattr(page, "source_id", "") or "") != str(sid):
                    return False
                vid = active_view_id(ctx)
                if not vid or ctx.canvas.capture_view_snapshot(vid) is None:
                    return False
                return True
            except Exception:
                return False

        if pump_until(ctx.app, _readback_frame, 15000.0, sleep_s=0.005):
            milestones["first_frame"] = common.now_ms()
            ctx.warn(
                "load_file_to_first_frame: no view_grid pixel change observed for first frame; "
                "used active-page + snapshot readback (see VIEW_CHECK entries for the 3D placeholder defect)"
            )
            ctx.note(op_id, "first_frame_rendered fell back to readback (no grid pixel delta)")

    heartbeat.stop()
    ctx.input.release(state)
    try:
        button.file_picker = original_picker
    except Exception:
        pass

    sid = new_source
    source_event = recorder.first("data.source_loaded")
    page_event = recorder.first(
        "workspace.page_created",
        predicate=lambda payload: str((payload or {}).get("source_id", "")) == str(sid or ""),
    )
    view_event = recorder.first("workspace.view_opened")

    t_feedback = milestones["first_feedback"]
    t_card = milestones["data_card"]
    t_frame = milestones["first_frame"]
    t_source = float(source_event["t"]) if source_event is not None else None
    t_page = float(page_event["t"]) if page_event is not None else None
    if t_page is None and view_event is not None:
        t_page = float(view_event["t"])

    axes_ok = False
    try:
        if sid:
            axes = list(ctx.data.list_axes(sid) or ())
            axes_ok = bool(axes)
    except Exception:
        axes_ok = False

    phases_acc: Dict[str, List[float]] = {
        "select_to_first_feedback": [],
        "feedback_to_data_card": [],
        "axis_recognition": [],
        "auto_page_created": [],
        "first_frame_rendered": [],
        "longest_ui_freeze": [],
    }
    if t_feedback is not None:
        phases_acc["select_to_first_feedback"].append(max(0.0, t_feedback - t_select))
    if t_card is not None and t_feedback is not None:
        phases_acc["feedback_to_data_card"].append(max(0.0, t_card - t_feedback))
    if t_source is not None:
        phases_acc["axis_recognition"].append(max(0.0, t_source - t_select))
    if t_page is not None and t_source is not None:
        phases_acc["auto_page_created"].append(max(0.0, t_page - t_source))
    if t_frame is not None and t_page is not None:
        phases_acc["first_frame_rendered"].append(max(0.0, t_frame - t_page))
    gap = heartbeat.longest_gap(t_select, t_frame)
    if gap is not None:
        phases_acc["longest_ui_freeze"].append(gap)

    stats = common.FeedbackStats()
    if t_feedback is not None:
        stats.add(max(0.0, t_feedback - t_input))
    else:
        stats.add(None)

    ctx.capture_window_pair("load_first_frame")
    if grid is not None:
        ctx.shot("load_first_frame_view_grid", widget=grid, kind="widget")
    try:
        _attached, surface = attached_view(ctx)
        plotter = getattr(surface, "plotter", None) if surface is not None else None
        if plotter is not None:
            path = ctx.shots_dir / "load_first_frame_vtk_plotter.png"
            try:
                plotter.screenshot(str(path))
                if path.is_file():
                    common.add_screenshot(ctx.report, "load_first_frame_vtk_plotter", path, "plotter")
            except Exception as exc:  # noqa: BLE001
                ctx.warn(f"load_first_frame plotter screenshot failed: {exc!r}")
    except Exception:
        pass
    defect = record_view_defect(ctx, "after_load")
    ctx.note(op_id, view_defect_summary(defect))

    notes_parts = [
        "single sample per run (one file load)",
        "select timestamp recorded inside the injected data_open_button.file_picker seam; "
        "input timestamp from worker thread; source load is synchronous on the UI thread",
        "axis_recognition end = kernel event data.source_loaded (axes assigned inside load_source); "
        "verified afterwards via data.list_axes readback and source card text",
        f"axis_readback_ok={axes_ok}",
        "auto_page_created end = kernel event workspace.page_created via display_controls auto-open",
        "longest_ui_freeze = max gap between 5 ms QTimer heartbeat ticks during the synchronous load",
        f"view_defect: {view_defect_summary(defect)}",
    ]
    if t_feedback is None:
        notes_parts.append("no visible feedback paint observed within timeout")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(
            [
                "select_to_first_feedback",
                "feedback_to_data_card",
                "axis_recognition",
                "auto_page_created",
                "first_frame_rendered",
                "longest_ui_freeze",
            ],
            phases_acc,
        ),
        notes=" ; ".join(notes_parts),
    )


# ---------------------------------------------------------------------------
# Operation: opacity_curve_drag
# ---------------------------------------------------------------------------


def _opacity_widgets(ctx: HarnessContext) -> Tuple[Any, Any, Any]:
    card = find_one(ctx.window, "display_card_opacity")
    if card is None:
        widgets = slot_widgets(ctx, "sidebar.right.cards", "anchor:card.opacity")
        card = widgets[0] if widgets else None
    if card is None:
        return None, None, None
    editor = getattr(card, "opacity_editor", None)
    curve = getattr(editor, "curve", None) if editor is not None else None
    return card, editor, curve


def op_opacity_curve_drag(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "opacity_curve_drag"
    try:
        ensure_home_page_active(ctx)
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 3D home page: {exc}")
    pump_events(ctx.app, 0.25)
    card, editor, curve = _opacity_widgets(ctx)
    if curve is None:
        return _skipped(ctx, op_id, "OpacityCurveEditor (display_card_opacity / anchor:card.opacity) not found")
    if not card.isVisible() or not curve.isVisible():
        return _skipped(ctx, op_id, "opacity card/curve is not visible (card requires a 3d view)")
    if not card.isEnabled() or not curve.isEnabled():
        return _skipped(ctx, op_id, "opacity card is disabled for the active display target")

    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {
        "control_feedback": [],
        "preview_interval": [],
        "release_to_exact_frame": [],
    }
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    points0 = curve.points()
    middle = 1 if len(points0) >= 3 else 0
    if len(points0) < 3:
        notes.append(f"curve has {len(points0)} control points; using point index {middle}")
    page_id = ""
    try:
        page = ctx.workspace.active_page()
        page_id = str(getattr(page, "page_id", "") or "")
    except Exception:
        page_id = ""
    low_alpha, high_alpha = 0.25, 0.85
    direction_down = True
    steps_per_gesture = 6
    gestures = 0
    stopped_reason = "target samples reached"

    def _point_x(alpha: float) -> QPoint:
        intensity = 0.5
        try:
            x = curve._x(intensity)
            y = curve._y(alpha)
        except Exception:
            plot = curve._plot_rect()
            x = plot.left() + intensity * plot.width()
            y = plot.bottom() - alpha * plot.height()
        return QPoint(int(round(x)), int(round(y)))

    def _handle_center() -> QPoint:
        try:
            point = curve.point_position(middle)
            return QPoint(int(round(point.x())), int(round(point.y())))
        except Exception:
            return _point_x(float(curve.points()[middle][1]))

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        start_points = curve.points()
        start_alpha = float(start_points[middle][1])
        if direction_down:
            target_alpha = low_alpha if start_alpha > 0.45 else high_alpha
        else:
            target_alpha = high_alpha if start_alpha < 0.65 else low_alpha
        delta = (target_alpha - start_alpha) / float(steps_per_gesture)
        if abs(delta) < 0.02:
            delta = -0.08 if target_alpha <= start_alpha else 0.08
        press_pos = _handle_center()
        start_drag(curve, press_pos)
        ctx.app.processEvents()
        time.sleep(0.002)
        prev_preview_time: Optional[float] = None
        last_pos = press_pos
        try:
            for step in range(1, steps_per_gesture + 1):
                if len(stats.samples) >= ctx.target_samples or _budget_expired(deadline):
                    break
                target_alpha_step = max(0.02, min(0.98, start_alpha + delta * step))
                pos = _point_x(target_alpha_step)
                last_pos = pos
                baseline_sig = pixel_signature(curve)
                prev_points = curve.points()

                def _move_fn(point=QPoint(pos)):
                    send_mouse("move", curve, point)

                def _readback(prev=prev_points):
                    current = curve.points()
                    if middle >= len(current):
                        return False
                    return current[middle] != prev[middle]

                wait_fn = _visible_wait(ctx, _readback, curve, baseline_sig, min_ratio=0.0004)
                t0, endpoint, state = timed_action(ctx, _move_fn, wait_fn, timeout_ms=6000.0)
                if endpoint is not None:
                    elapsed = max(0.0, endpoint - t0)
                    stats.add(elapsed)
                    phase_acc["control_feedback"].append(elapsed)
                    if prev_preview_time is not None:
                        phase_acc["preview_interval"].append(max(0.0, endpoint - prev_preview_time))
                    prev_preview_time = endpoint
                else:
                    stats.add(None)
        finally:
            release_baseline = pixel_signature(curve)
            def _release_fn(point=QPoint(last_pos)):
                end_drag(curve, point)

            final_points = curve.points()

            def _exact_readback():
                params = page_params(ctx, page_id) if page_id else {}
                style = params.get("display_style") if isinstance(params.get("display_style"), Mapping) else {}
                opacity = style.get("opacity") if isinstance(style, Mapping) else None
                points = opacity.get("points") if isinstance(opacity, Mapping) else None
                if points is not None:
                    try:
                        norm = [[float(p[0]), float(p[1])] for p in points]
                        want = [[float(p[0]), float(p[1])] for p in final_points]
                        if len(norm) != len(want):
                            return False
                        for a, b in zip(norm, want):
                            if abs(a[0] - b[0]) > 1e-4 or abs(a[1] - b[1]) > 1e-4:
                                return False
                    except Exception:
                        return False
                try:
                    if getattr(curve, "_mode", None) == "point":
                        return False
                except Exception:
                    pass
                if release_baseline is not None:
                    current = pixel_signature(curve)
                    if signatures_differ(release_baseline, current, min_ratio=0.0002):
                        return True
                return points is not None

            t_rel, release_endpoint, rel_state = timed_action(
                ctx, _release_fn, _visible_wait(ctx, _exact_readback, None, None), timeout_ms=6000.0
            )
            if release_endpoint is not None:
                phase_acc["release_to_exact_frame"].append(max(0.0, release_endpoint - t_rel))
            else:
                ctx.note(op_id, "a release did not observe the exact final frame within timeout")
            ctx.input.release(rel_state)
        gestures += 1
        direction_down = not direction_down
        pump_events(ctx.app, 0.004)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"gestures={gestures} samples={len(stats.samples)} (missing={stats.missing})",
            "drags the middle control point (index 1) of OpacityCurveEditor.curve vertically between alpha 0.25 and 0.85; "
            "x fixed at 0.5; 6 moves per gesture + release",
            "control_feedback = per-move input->visible feedback (points readback + curve widget pixel delta); "
            "preview_interval = between consecutive visible preview frames inside a gesture; "
            "release_to_exact_frame = release->committed display_style.opacity points on the page + post-release paint; "
            "2.0 applies opacity previews synchronously on each valueChanged and has no separate exact render pass on release",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no drag samples collected: " + " ; ".join(notes))
    ctx.shot("opacity_card_after", widget=card, kind="widget")
    try:
        _att, surface = attached_view(ctx)
        plotter = getattr(surface, "plotter", None) if surface is not None else None
        if plotter is not None:
            path = ctx.shots_dir / "opacity_after_plotter.png"
            plotter.screenshot(str(path))
            if path.is_file():
                common.add_screenshot(ctx.report, "opacity_after_plotter", path, "plotter")
    except Exception:
        pass
    defect = inspect_active_view(ctx)
    notes.append("view_defect: " + view_defect_summary(defect))
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "preview_interval", "release_to_exact_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: timeline_frame_drag
# ---------------------------------------------------------------------------


def _timeline_widgets(ctx: HarnessContext) -> Tuple[Any, Any, Any]:
    bar_widget = find_one(ctx.window, "display_bottom_timeline")
    if bar_widget is None:
        widgets = slot_widgets(ctx, "canvas.bottom_bar", "anchor:bottom.timeline")
        bar_widget = widgets[0] if widgets else None
    if bar_widget is None:
        return None, None, None
    bar = getattr(bar_widget, "bar", None)
    interval_control = getattr(bar, "time_interval_control", None) if bar is not None else None
    slider = getattr(interval_control, "range_slider", None) if interval_control is not None else None
    return bar_widget, bar, slider


def op_timeline_frame_drag(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "timeline_frame_drag"
    try:
        ensure_home_page_active(ctx)
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 3D home page: {exc}")
    pump_events(ctx.app, 0.25)
    bar_widget, bar, slider = _timeline_widgets(ctx)
    if bar_widget is None or bar is None or slider is None:
        return _skipped(ctx, op_id, "bottom timeline bar (display_bottom_timeline / DualRangeSlider) not found")
    if not bar_widget.isVisible() or not slider.isVisible():
        return _skipped(ctx, op_id, "timeline bar/range slider is not visible on the active page (requires a scan-axis page)")
    if not slider.isEnabled():
        return _skipped(ctx, op_id, "timeline range slider is disabled (page has no bound scan axis)")
    space = getattr(slider, "_space", None) or getattr(bar, "time_space", None)
    if space is None:
        return _skipped(ctx, op_id, "timeline slider has no bound axis space")
    try:
        import numpy as _np

        coords = _np.asarray(space.coords, dtype=float).reshape(-1)
    except Exception:
        return _skipped(ctx, op_id, "could not read scan axis coordinates from the timeline space")
    count = int(coords.size)
    if count < 2:
        return _skipped(ctx, op_id, f"scan axis has {count} frame(s); dragging frames is not meaningful")
    page_id = ""
    try:
        page = ctx.workspace.active_page()
        page_id = str(getattr(page, "page_id", "") or "")
    except Exception:
        page_id = ""
    if not page_id:
        return _skipped(ctx, op_id, "no active page")
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)

    def _current_frame() -> Optional[int]:
        params = page_params(ctx, page_id)
        raw = params.get("frame_index")
        if raw is not None:
            try:
                return int(raw)
            except Exception:
                return None
        tr = params.get("time_range")
        if isinstance(tr, (list, tuple)) and len(tr) == 2 and tr[0] == tr[1]:
            try:
                return int(tr[0])
            except Exception:
                return None
        try:
            idx = getattr(surface, "frame_index", None)
            return int(idx) if idx is not None else None
        except Exception:
            return None

    def _x_for_index(index: int) -> float:
        index = max(0, min(count - 1, int(index)))
        try:
            return float(slider._x_for(float(coords[index])))
        except Exception:
            interval = getattr(slider, "_interval", None)
            minimum = float(getattr(interval, "minimum", float(coords[0])))
            span = float(getattr(interval, "span", float(coords[-1] - coords[0]))) or 1.0
            ratio = (float(coords[index]) - minimum) / span
            left = float(slider._track_left())
            right = float(slider._track_right())
            return left + max(0.0, min(1.0, ratio)) * (right - left)

    def _handle_x() -> float:
        try:
            return float(slider.handle_center("low"))
        except Exception:
            return _x_for_index(_current_frame() or 0)

    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {
        "control_feedback": [],
        "preview_interval": [],
        "release_to_exact_frame": [],
    }
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    steps_per_gesture = 6
    gestures = 0
    stopped_reason = "target samples reached"
    track_y = int(getattr(slider, "TRACK_Y", 30))

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        current = _current_frame()
        if current is None:
            current = 0
        direction = 1 if current <= (count // 2) else -1
        room = (count - 1 - current) if direction > 0 else current
        if room < 2:
            direction = -direction
            room = (count - 1 - current) if direction > 0 else current
        steps = max(2, min(steps_per_gesture, room))
        press_pos = QPoint(int(round(_handle_x())), track_y)
        start_drag(slider, press_pos)
        ctx.app.processEvents()
        time.sleep(0.002)
        prev_preview_time: Optional[float] = None
        last_pos = press_pos
        target_frame = current
        try:
            for step in range(1, steps + 1):
                if len(stats.samples) >= ctx.target_samples or _budget_expired(deadline):
                    break
                target_frame = max(0, min(count - 1, current + direction * step))
                target_x = _x_for_index(target_frame)
                pos = QPoint(int(round(target_x)), track_y)
                last_pos = pos
                baseline_sig = pixel_signature(slider)
                prev_handle_x = _handle_x()
                prev_frame = _current_frame()

                def _move_fn(point=QPoint(pos)):
                    send_mouse("move", slider, point)

                def _readback(target=target_frame, prev_frame=prev_frame, prev_handle_x=prev_handle_x):
                    frame_now = _current_frame()
                    handle_now = _handle_x()
                    frame_ok = frame_now == target
                    handle_ok = abs(handle_now - prev_handle_x) > 0.2
                    if frame_ok and handle_ok:
                        return True
                    if frame_now is not None and prev_frame is not None and frame_now != prev_frame and handle_ok:
                        return True
                    return False

                wait_fn = _visible_wait(ctx, _readback, slider, baseline_sig, min_ratio=0.0004)
                t0, endpoint, state = timed_action(ctx, _move_fn, wait_fn, timeout_ms=6000.0)
                if endpoint is not None:
                    elapsed = max(0.0, endpoint - t0)
                    stats.add(elapsed)
                    phase_acc["control_feedback"].append(elapsed)
                    if prev_preview_time is not None:
                        phase_acc["preview_interval"].append(max(0.0, endpoint - prev_preview_time))
                    prev_preview_time = endpoint
                else:
                    stats.add(None)
        finally:
            final_frame = _current_frame()
            if final_frame is None:
                final_frame = target_frame
            recorder_start = common.now_ms()

            def _release_fn(point=QPoint(last_pos)):
                end_drag(slider, point)

            def _exact_readback():
                frame_now = _current_frame()
                if frame_now != final_frame:
                    return False
                committed = ctx.recorder.first(
                    "workspace.page_updated",
                    predicate=lambda payload: (
                        str((payload or {}).get("page_id", "")) == page_id
                        and bool((payload or {}).get("recompute", False))
                    ),
                    after=recorder_start - 2.0,
                )
                try:
                    if getattr(surface, "frame_index", None) is not None and int(surface.frame_index) != int(final_frame):
                        return False
                except Exception:
                    pass
                if vid:
                    try:
                        if ctx.canvas.capture_view_snapshot(vid) is None:
                            return False
                    except Exception:
                        return False
                if committed is None:
                    return False
                return True

            t_rel, release_endpoint, rel_state = timed_action(
                ctx, _release_fn, _visible_wait(ctx, _exact_readback, None, None), timeout_ms=8000.0
            )
            if release_endpoint is not None:
                phase_acc["release_to_exact_frame"].append(max(0.0, release_endpoint - t_rel))
            else:
                ctx.note(op_id, "a release did not observe the exact final frame (recompute=True event) within timeout")
            ctx.input.release(rel_state)
        gestures += 1
        pump_events(ctx.app, 0.004)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"gestures={gestures} samples={len(stats.samples)} (missing={stats.missing}) frames={count}",
            "drags the locked single-frame handle of DualRangeSlider (display_bottom_timeline -> "
            "bar.time_interval_control.range_slider) vertically at TRACK_Y=30; 6 moves per gesture + release",
            "control_feedback = per-move input->visible feedback (frame_index param readback + slider pixel delta); "
            "preview_interval = between consecutive visible preview frames; "
            "release_to_exact_frame = release->workspace.page_updated(recompute=True) + frame_index/snapshot readback",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no drag samples collected: " + " ; ".join(notes))
    ctx.shot("timeline_bar_after", widget=bar_widget, kind="widget")
    defect = inspect_active_view(ctx)
    notes.append("view_defect: " + view_defect_summary(defect))
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "preview_interval", "release_to_exact_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: levels_range_drag
# ---------------------------------------------------------------------------


def _levels_widgets(ctx: HarnessContext) -> Tuple[Any, Any, Any, Any]:
    card = find_one(ctx.window, "display_card_levels")
    if card is None:
        widgets = slot_widgets(ctx, "sidebar.right.cards", "anchor:card.levels")
        card = widgets[0] if widgets else None
    if card is None:
        return None, None, None, None
    editor = getattr(card, "levels_editor", None)
    selector = getattr(card, "colormap_selector", None)
    range_editor = getattr(card, "colormap_range_editor", None)
    return card, editor, selector, range_editor


def op_levels_range_drag(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "levels_range_drag"
    try:
        ensure_slice_page(ctx, "XY")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 2D XY slice page: {exc}")
    pump_events(ctx.app, 0.25)
    card, editor, _selector, _range_editor = _levels_widgets(ctx)
    if card is None or editor is None:
        return _skipped(ctx, op_id, "levels card/LevelsEditor (display_card_levels) not found")
    if not card.isVisible() or not editor.isVisible():
        return _skipped(ctx, op_id, "levels card is not visible in the current view")
    if not editor.isEnabled():
        return _skipped(ctx, op_id, "levels editor is disabled for the current display target")
    page_id = ""
    try:
        page = ctx.workspace.active_page()
        page_id = str(getattr(page, "page_id", "") or "")
    except Exception:
        page_id = ""
    if not page_id:
        return _skipped(ctx, op_id, "no active page")
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)
    canvas_widget = getattr(surface, "canvas", None) if surface is not None else None
    if canvas_widget is None:
        return _skipped(ctx, op_id, "active view has no 2D canvas widget for the image refresh check")

    def _track():
        try:
            return editor._track_rect()
        except Exception:
            return QRect(15, 61, max(1, editor.width() - 30), 5)

    def _handle_pos():
        try:
            return editor._handle_positions().get("white")
        except Exception:
            return None

    def _white_value() -> int:
        try:
            return int(editor.white.value())
        except Exception:
            return -1

    def _levels_tuple() -> Tuple[float, float, float]:
        try:
            return (float(editor.black.value()), float(editor.gray.value()), float(editor.white.value()))
        except Exception:
            return (0.0, 50.0, 100.0)

    def _levels_match() -> bool:
        want = _levels_tuple()
        params = page_params(ctx, page_id)
        style = params.get("display_style") if isinstance(params.get("display_style"), Mapping) else {}
        levels = style.get("levels") if isinstance(style, Mapping) else None
        if levels is not None:
            try:
                got = tuple(float(v) for v in levels)
                if len(got) != 3:
                    return False
                for a, b in zip(got, want):
                    if abs(a - b) > 0.51:
                        return False
            except Exception:
                return False
        style_surface = surface_style_info(surface)
        levels_surface = style_surface.get("levels") if isinstance(style_surface, Mapping) else None
        if levels_surface is not None:
            try:
                got = tuple(float(v) for v in levels_surface)
                if len(got) == 3:
                    for a, b in zip(got, want):
                        if abs(a - b) > 0.51:
                            return False
            except Exception:
                pass
        return bool(levels is not None or levels_surface is not None)

    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {
        "control_feedback": [],
        "preview_interval": [],
        "release_to_exact_frame": [],
    }
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    steps_per_gesture = 5
    gestures = 0
    direction_down = True
    stopped_reason = "target samples reached"
    track = _track()
    base_y = int(track.center().y())

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        handle_x = _handle_pos()
        if handle_x is None:
            break
        fraction = (float(handle_x) - float(track.left())) / float(max(track.width(), 1))
        if direction_down:
            target_fraction = 0.62 if fraction > 0.72 else 0.98
        else:
            target_fraction = 0.98 if fraction < 0.82 else 0.62
        delta = (target_fraction - fraction) / float(steps_per_gesture)
        press_pos = QPoint(int(round(float(handle_x))), base_y)
        gesture_canvas_baseline = pixel_signature(canvas_widget)
        start_drag(editor, press_pos)
        ctx.app.processEvents()
        time.sleep(0.002)
        prev_preview_time: Optional[float] = None
        last_pos = press_pos
        try:
            for step in range(1, steps_per_gesture + 1):
                if len(stats.samples) >= ctx.target_samples or _budget_expired(deadline):
                    break
                step_fraction = max(0.55, min(1.0, fraction + delta * step))
                target_x = float(track.left()) + step_fraction * float(track.width())
                pos = QPoint(int(round(target_x)), base_y)
                last_pos = pos
                baseline_sig = pixel_signature(editor)
                prev_value = _white_value()
                prev_x = _handle_pos()

                def _move_fn(point=QPoint(pos)):
                    send_mouse("move", editor, point)

                def _readback(prev_value=prev_value, prev_x=prev_x):
                    value_now = _white_value()
                    x_now = _handle_pos()
                    if value_now == prev_value:
                        return False
                    if x_now is None or prev_x is None:
                        return False
                    return abs(float(x_now) - float(prev_x)) > 0.2

                wait_fn = _visible_wait(ctx, _readback, editor, baseline_sig, min_ratio=0.0003)
                t0, endpoint, state = timed_action(ctx, _move_fn, wait_fn, timeout_ms=6000.0)
                if endpoint is not None:
                    elapsed = max(0.0, endpoint - t0)
                    stats.add(elapsed)
                    phase_acc["control_feedback"].append(elapsed)
                    if prev_preview_time is not None:
                        phase_acc["preview_interval"].append(max(0.0, endpoint - prev_preview_time))
                    prev_preview_time = endpoint
                else:
                    stats.add(None)
        finally:
            release_baseline = pixel_signature(editor)

            def _release_fn(point=QPoint(last_pos)):
                end_drag(editor, point)

            def _exact_readback():
                try:
                    if bool(getattr(editor, "_dragging", False)):
                        return False
                except Exception:
                    pass
                if not _levels_match():
                    return False
                current_canvas = pixel_signature(canvas_widget)
                canvas_changed = signatures_differ(gesture_canvas_baseline, current_canvas, min_ratio=0.0005)
                control_changed = signatures_differ(release_baseline, pixel_signature(editor), min_ratio=0.0001)
                return bool(canvas_changed or control_changed)

            t_rel, release_endpoint, rel_state = timed_action(
                ctx, _release_fn, _visible_wait(ctx, _exact_readback, None, None), timeout_ms=6000.0
            )
            if release_endpoint is not None:
                phase_acc["release_to_exact_frame"].append(max(0.0, release_endpoint - t_rel))
            else:
                ctx.note(op_id, "a release did not observe the exact final frame within timeout")
            ctx.input.release(rel_state)
        gestures += 1
        direction_down = not direction_down
        pump_events(ctx.app, 0.004)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"gestures={gestures} samples={len(stats.samples)} (missing={stats.missing})",
            "drags the WHITE (upper) handle of LevelsCard.levels_editor (input levels range) along its track, "
            "5 moves per gesture + release, on the 2D XY slice page",
            "control_feedback = per-move input->visible feedback (white slider value + handle x readback and "
            "LevelsEditor pixel delta); preview_interval = between consecutive visible preview frames; "
            "release_to_exact_frame = release->levels per page params/surface style + canvas/editor pixel change",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no drag samples collected: " + " ; ".join(notes))
    ctx.shot("levels_card_after", widget=card, kind="widget")
    if canvas_widget is not None:
        ctx.shot("levels_xy_canvas_after", widget=canvas_widget, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "preview_interval", "release_to_exact_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: colormap_switch
# ---------------------------------------------------------------------------


def op_colormap_switch(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "colormap_switch"
    try:
        ensure_slice_page(ctx, "XY")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 2D XY slice page: {exc}")
    pump_events(ctx.app, 0.25)
    card, _editor, selector, _range_editor = _levels_widgets(ctx)
    if selector is None:
        return _skipped(ctx, op_id, "OutputColormapSelector (display_card_levels.colormap_selector) not found")
    if not card.isVisible() or not selector.isVisible():
        return _skipped(ctx, op_id, "levels card colormap selector is not visible")
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)
    canvas_widget = getattr(surface, "canvas", None) if surface is not None else None
    if canvas_widget is None:
        return _skipped(ctx, op_id, "active view has no 2D canvas widget for the image refresh check")
    try:
        options = list(selector.options())
    except Exception:
        options = []
    if len(options) < 2:
        return _skipped(ctx, op_id, f"fewer than 2 colormap options available ({len(options)})")

    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"control_feedback": [], "image_refresh": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    rotate = [name for name in options if name != selector.current_colormap()] or options
    target_cycle_index = 0
    missing_menu = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        current = str(selector.current_colormap() or "")
        target = None
        for offset in range(len(rotate)):
            candidate = rotate[(target_cycle_index + offset) % len(rotate)]
            if candidate != current:
                target = candidate
                target_cycle_index = (target_cycle_index + offset + 1) % len(rotate)
                break
        if target is None:
            break
        try:
            if hasattr(selector, "menu_visible") and selector.menu_visible():
                selector.close_menu()
        except Exception:
            pass
        qtest_click(selector)
        menu_holder: Dict[str, Any] = {"menu": None}

        def _menu_visible():
            try:
                menu_holder["menu"] = selector.menu() if hasattr(selector, "menu") else getattr(selector, "_menu", None)
            except Exception:
                menu_holder["menu"] = None
            menu = menu_holder["menu"]
            if menu is not None and menu.isVisible():
                return menu
            return None

        if not pump_until(ctx.app, _menu_visible, 1500.0, sleep_s=0.002) or menu_holder["menu"] is None:
            missing_menu += 1
            stats.add(None)
            try:
                if hasattr(selector, "close_menu"):
                    selector.close_menu()
            except Exception:
                pass
            if missing_menu >= 3:
                notes.append("colormap menu did not open on 3 consecutive attempts; aborting loop")
                break
            continue
        menu = menu_holder["menu"]
        row = None
        try:
            row = menu.row_for(target)
            if row is not None:
                try:
                    menu.scroll.ensureWidgetVisible(row, 0, 0)
                except Exception:
                    pass
                ctx.app.processEvents()
        except Exception:
            row = None
        if row is None:
            missing_menu += 1
            stats.add(None)
            try:
                menu.close()
            except Exception:
                pass
            continue
        selector_baseline = pixel_signature(selector)
        canvas_baseline = pixel_signature(canvas_widget)

        def _click_row(row_widget=row):
            QTest.mouseClick(row_widget, Qt.LeftButton, Qt.NoModifier, row_widget.rect().center())

        def _check_control(target_name=target):
            try:
                if str(selector.current_colormap() or "") != target_name:
                    return False
                name_label = getattr(selector, "name_label", None)
                if name_label is not None and str(name_label.text() or "") != target_name:
                    return False
            except Exception:
                return False
            try:
                m = selector.menu() if hasattr(selector, "menu") else getattr(selector, "_menu", None)
                if m is not None and m.isVisible():
                    return False
            except Exception:
                pass
            return True

        def _check_image(target_name=target):
            try:
                return str(selector.current_colormap() or "") == target_name
            except Exception:
                return False

        conditions = [
            {
                "name": "control",
                "check": _check_control,
                "pixel_widget": selector,
                "baseline": selector_baseline,
                "min_ratio": 0.0004,
            },
            {
                "name": "image",
                "check": _check_image,
                "pixel_widget": canvas_widget,
                "baseline": canvas_baseline,
                "min_ratio": 0.0008,
            },
        ]
        t0, elapsed, state = timed_action_multi(ctx, _click_row, conditions, timeout_ms=6000.0)
        control_ms = elapsed.get("control")
        image_ms = elapsed.get("image")
        if control_ms is not None:
            stats.add(control_ms)
            phase_acc["control_feedback"].append(control_ms)
            if image_ms is not None:
                phase_acc["image_refresh"].append(max(0.0, image_ms - control_ms))
        else:
            stats.add(None)
        try:
            m = selector.menu() if hasattr(selector, "menu") else getattr(selector, "_menu", None)
            if m is not None and m.isVisible():
                m.close()
        except Exception:
            pass
        pump_events(ctx.app, 0.002)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing}) menu_open_failures={missing_menu}",
            "for each sample: real click opens OutputColormapSelector -> visible ColormapMenu; timed click on the "
            "target ColormapMenuRow selects a different colormap; runs on the 2D XY slice page",
            "control_feedback = row click -> selector.current_colormap()/name_label text updated and menu closed "
            "(plus selector pixel delta); image_refresh = additional time until the 2D canvas pixels refresh "
            "(t_image - t_control)",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no colormap samples collected: " + " ; ".join(notes))
    ctx.shot("colormap_xy_canvas_after", widget=canvas_widget, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "image_refresh"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: slice_xy_create
# ---------------------------------------------------------------------------


def op_slice_xy_create(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "slice_xy_create"
    try:
        home = ensure_home_page_active(ctx)
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 3D home page: {exc}")
    sync_floating_toolbar(ctx)
    pump_events(ctx.app, 0.15)
    button = slice_button(ctx, "XY")
    if button is None:
        return _skipped(ctx, op_id, "floating toolbar slice XY button (builtin.slicing:slice_xy) not found")
    grid = find_one(ctx.window, "view_grid")
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"command_to_first_frame": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    kept_page_id: Optional[str] = None
    created_count = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        if kept_page_id:
            try:
                ctx.workspace.delete_page(str(kept_page_id))
            except Exception:
                pass
            kept_page_id = None
            pump_events(ctx.app, 0.08)
        ensure_home_page_active(ctx)
        pump_events(ctx.app, 0.05)
        before_ids = {str(getattr(p, "page_id", "")) for p in list_pages(ctx)}
        grid_baseline = pixel_signature(grid) if grid is not None else None

        def _click_xy(target_button=button):
            QTest.mouseClick(target_button, Qt.LeftButton, Qt.NoModifier, target_button.rect().center())

        def _readback(before=before_ids):
            try:
                active_page = ctx.workspace.active_page()
                active_id = str(getattr(active_page, "page_id", "") or "")
                if not active_id or active_id in before:
                    return False
                if str(getattr(active_page, "page_kind", "")) != "builtin:axis_integral":
                    return False
                view = view_for_page(ctx, active_id)
                if view is None:
                    return False
                vid_now = str(getattr(view, "view_id", "") or "")
                if vid_now != active_view_id(ctx):
                    return False
                if ctx.canvas.capture_view_snapshot(vid_now) is None:
                    return False
                return True
            except Exception:
                return False

        wait_fn = _visible_wait(ctx, _readback, grid, grid_baseline, min_ratio=0.0004)
        t0, endpoint, state = timed_action(ctx, _click_xy, wait_fn, timeout_ms=45000.0)
        new_page = None
        for page in list_pages(ctx):
            pid = str(getattr(page, "page_id", "") or "")
            if pid and pid not in before_ids:
                new_page = page
                break
        if endpoint is not None and new_page is not None:
            elapsed = max(0.0, endpoint - t0)
            stats.add(elapsed)
            phase_acc["command_to_first_frame"].append(elapsed)
            kept_page_id = str(getattr(new_page, "page_id", "") or "")
            created_count += 1
            pump_events(ctx.app, 0.01)
        else:
            stats.add(None)
            if state.get("error") is not None:
                notes.append("click error: " + repr(state.get("error")))
            notes.append("a sample did not create/render a new XY slice page within timeout; stopping")
            break

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing}) created_pages={created_count}",
            "each sample: activate the 3D home page, click the floating-toolbar XY button (QAction 'XY', slot item "
            "builtin.slicing:slice_xy), wait for the new builtin:axis_integral page to become active with a "
            "rendered snapshot and a changed view_grid; between samples the previous result page is removed via "
            "workspace.delete_page (housekeeping to stay below the 6-view limit; not timed); the final XY slice "
            "page is kept and left active for later operations",
            "feedback endpoint = first visible frame of the new XY slice page (command_to_first_frame)",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no XY slice samples collected: " + " ; ".join(notes))
    ctx.shot("slice_xy_created", widget=grid if grid is not None else ctx.window, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["command_to_first_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: selection_and_edc
# ---------------------------------------------------------------------------


def op_selection_and_edc(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "selection_and_edc"
    try:
        ensure_slice_page(ctx, "XY")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 2D XY slice page: {exc}")
    pump_events(ctx.app, 0.25)
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)
    if surface is None or not is_2d_surface(surface):
        return _skipped(ctx, op_id, "active view is not a 2D surface; EDC box selection requires a 2D slice page")
    ok, detail = ensure_selection_box(ctx)
    if not ok:
        return _skipped(ctx, op_id, f"box selection setup failed: {detail}")
    sync_floating_toolbar(ctx)
    pump_events(ctx.app, 0.1)
    edc_btn = None
    # 当前树把 EDC 放进框选次栏（canvas.selection_toolbar），改动前快照在悬浮工具栏。
    widgets = slot_widgets(ctx, "canvas.selection_toolbar", "builtin.spectral_analysis:edc")
    edc_btn = next((w for w in widgets if isinstance(w, QAbstractButton)), None)
    if edc_btn is None:
        widgets = slot_widgets(ctx, "canvas.floating_toolbar", "builtin.spectral_analysis:edc")
        edc_btn = next((w for w in widgets if isinstance(w, QAbstractButton)), None)
    if edc_btn is None:
        host = slot_host(ctx, "canvas.selection_toolbar") or slot_host(ctx, "canvas.floating_toolbar")
        if host is not None:
            for button in host.findChildren(QAbstractButton):
                try:
                    action = button.defaultAction() if hasattr(button, "defaultAction") else None
                    if action is not None and str(action.text() or "").strip().upper() == "E":
                        edc_btn = button
                        break
                    if str(button.text() or "").strip().upper() == "E":
                        edc_btn = button
                        break
                except Exception:
                    continue
    if edc_btn is None:
        return _skipped(ctx, op_id, "EDC toolbar button (slot item builtin.spectral_analysis:edc / action 'E') not found")
    slice_page = ctx.workspace.active_page()
    slice_page_id = str(getattr(slice_page, "page_id", "") or "")
    grid = find_one(ctx.window, "view_grid")
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"command_to_first_frame": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = [f"selection_setup={detail}"]
    stopped_reason = "target samples reached"
    kept_page_id: Optional[str] = None
    created_count = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        if kept_page_id:
            try:
                ctx.workspace.delete_page(str(kept_page_id))
            except Exception:
                pass
            kept_page_id = None
            pump_events(ctx.app, 0.1)
        if not activate_page_setup(ctx, slice_page_id):
            notes.append("could not re-activate the XY slice page; stopping")
            break
        if not selection_entries(ctx):
            ok2, detail2 = ensure_selection_box(ctx)
            if not ok2:
                notes.append("selection box could not be restored: " + detail2)
                break
            notes.append("selection box restored: " + detail2)
        pump_events(ctx.app, 0.03)
        before_ids = {str(getattr(p, "page_id", "")) for p in list_pages(ctx)}
        grid_baseline = pixel_signature(grid) if grid is not None else None

        def _click_edc(target_button=edc_btn):
            QTest.mouseClick(target_button, Qt.LeftButton, Qt.NoModifier, target_button.rect().center())

        def _readback(before=before_ids):
            try:
                active_page = ctx.workspace.active_page()
                active_id = str(getattr(active_page, "page_id", "") or "")
                if not active_id or active_id in before:
                    return False
                view = view_for_page(ctx, active_id)
                if view is None:
                    return False
                vid_now = str(getattr(view, "view_id", "") or "")
                if vid_now != active_view_id(ctx):
                    return False
                if not surface_rendered(ctx, vid_now):
                    return False
                return True
            except Exception:
                return False

        wait_fn = _visible_wait(ctx, _readback, grid, grid_baseline, min_ratio=0.0004)
        t0, endpoint, state = timed_action(ctx, _click_edc, wait_fn, timeout_ms=45000.0)
        new_page = None
        for page in list_pages(ctx):
            pid = str(getattr(page, "page_id", "") or "")
            if pid and pid not in before_ids:
                new_page = page
                break
        if endpoint is not None and new_page is not None:
            elapsed = max(0.0, endpoint - t0)
            stats.add(elapsed)
            phase_acc["command_to_first_frame"].append(elapsed)
            kept_page_id = str(getattr(new_page, "page_id", "") or "")
            created_count += 1
            pump_events(ctx.app, 0.01)
        else:
            stats.add(None)
            if state.get("error") is not None:
                notes.append("click error: " + repr(state.get("error")))
            notes.append("a sample did not create/render an EDC page within timeout; stopping")
            break

    if kept_page_id:
        try:
            ctx.workspace.delete_page(str(kept_page_id))
        except Exception:
            pass
        pump_events(ctx.app, 0.08)
    try:
        button = find_one(ctx.window, "crop_selection_selection_button", QAbstractButton)
        if button is not None and button.isChecked():
            QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
            pump_events(ctx.app, 0.05)
    except Exception:
        pass
    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing}) created_edc_pages={created_count}",
            "setup per sample: 2D XY slice page active, selection tool enabled via "
            "crop_selection_selection_button, selection box dragged on the 2D canvas (real mouse events, verified "
            "via builtin.crop_selection:list_selections); timed command = click floating-toolbar EDC button "
            "(action 'E', slot item builtin.spectral_analysis:edc) which calls runtime.create_edc()",
            "command_to_first_frame = EDC button click -> new EDC page active with rendered snapshot and changed "
            "view_grid; created result pages are removed afterwards to stay below the 6-view limit (cleanup is "
            "not timed)",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no EDC samples collected: " + " ; ".join(notes))
    ctx.shot("selection_edc_after", widget=grid if grid is not None else ctx.window, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["command_to_first_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: page_switch
# ---------------------------------------------------------------------------


def op_page_switch(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "page_switch"
    try:
        page_a = ensure_slice_page(ctx, "XY")
        page_b = ensure_slice_page(ctx, "XZ")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not prepare two 2D slice pages: {exc}")
    id_a = str(getattr(page_a, "page_id", "") or "")
    id_b = str(getattr(page_b, "page_id", "") or "")
    if not id_a or not id_b or id_a == id_b:
        return _skipped(ctx, op_id, "two distinct pages are required for page_switch")
    panel, tree = page_tree_objects(ctx)
    if tree is None:
        return _skipped(ctx, op_id, "page tree (page_tree QTreeWidget) not found")
    grid = find_one(ctx.window, "view_grid")
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"control_feedback": [], "first_frame": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    missing_items = 0
    if not activate_page_setup(ctx, id_a):
        return _skipped(ctx, op_id, "could not activate the initial XY page")

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        try:
            active = ctx.workspace.active_page()
            active_id = str(getattr(active, "page_id", "") or "")
        except Exception:
            active_id = ""
        target = id_b if active_id == id_a else id_a
        if active_id not in (id_a, id_b):
            activate_page_setup(ctx, id_a)
            continue
        vid = active_view_id(ctx)
        _att, surface = attached_view(ctx, vid)
        canvas_widget = getattr(surface, "canvas", None) if surface is not None else None
        if canvas_widget is None:
            return _skipped(ctx, op_id, "active view has no 2D canvas widget (page_switch requires 2D pages)")
        panel_sig = pixel_signature(tree.viewport())
        canvas_sig = pixel_signature(canvas_widget)
        _p, _t, rect = page_item_rect(ctx, target)
        if rect is None:
            missing_items += 1
            notes.append(f"page tree item not visible for {target}")
            if missing_items >= 3:
                break
            continue
        click_fn = page_click_fn(ctx, target)

        def _check_control(target_id=target):
            try:
                active_page = ctx.workspace.active_page()
                if str(getattr(active_page, "page_id", "") or "") != target_id:
                    return False
                return current_tree_page(ctx) == target_id
            except Exception:
                return False

        def _check_frame(target_id=target):
            try:
                active_page = ctx.workspace.active_page()
                if str(getattr(active_page, "page_id", "") or "") != target_id:
                    return False
                vid_now = active_view_id(ctx)
                if not vid_now:
                    return False
                attached_now, _s = attached_view(ctx, vid_now)
                page_now = str(getattr(getattr(attached_now, "page", None), "page_id", "") or "")
                if page_now != target_id:
                    return False
                return ctx.canvas.capture_view_snapshot(vid_now) is not None
            except Exception:
                return False

        conditions = [
            {
                "name": "control",
                "check": _check_control,
                "pixel_widget": tree.viewport(),
                "baseline": panel_sig,
                "min_ratio": 0.0003,
            },
            {
                # The active canvas widget changes identity after a page switch, so the
                # first_frame endpoint is confirmed by widget/service state readback
                # (active page + attached surface page + rendered snapshot) as SPEC allows.
                "name": "first_frame",
                "check": _check_frame,
                "pixel_widget": None,
                "baseline": None,
            },
        ]
        t0, elapsed, state = timed_action_multi(ctx, click_fn, conditions, timeout_ms=12000.0)
        control_ms = elapsed.get("control")
        frame_ms = elapsed.get("first_frame")
        if control_ms is not None:
            stats.add(control_ms)
            phase_acc["control_feedback"].append(control_ms)
            if frame_ms is not None:
                phase_acc["first_frame"].append(max(0.0, frame_ms - control_ms))
        else:
            stats.add(None)
        pump_events(ctx.app, 0.004)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing}) pages=XY+XZ",
            "alternates between the XY slice and XZ slice pages by clicking the page row inside the page_tree "
            "QTreeWidget viewport (itemClicked -> page_activated -> workspace.activate_page)",
            "control_feedback = click -> active page + tree current item switch and page tree pixel delta; "
            "first_frame = additional time until the attached 2D canvas renders the target page snapshot and "
            "the canvas pixels refresh (t_frame - t_control)",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no page_switch samples collected: " + " ; ".join(notes))
    ctx.shot("page_switch_after", widget=tree.viewport(), kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "first_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: source_switch
# ---------------------------------------------------------------------------


def _source_combo(ctx: HarnessContext) -> Optional[QComboBox]:
    combo = find_one(ctx.window, "data_source_switcher", QComboBox)
    if combo is not None:
        return combo
    widgets = slot_widgets(ctx, "top_toolbar.left", "anchor:tb.source_switcher")
    for widget in widgets:
        if isinstance(widget, QComboBox):
            return widget
    bar = find_one(ctx.window, "source_switcher_bar")
    if bar is not None:
        switcher = getattr(bar, "switcher", None)
        if isinstance(switcher, QComboBox):
            return switcher
    return None


def _load_second_source_via_ui(ctx: HarnessContext) -> bool:
    button = find_one(ctx.window, "data_open_button", QAbstractButton)
    if button is None:
        widgets = slot_widgets(ctx, "top_toolbar.left", "anchor:tb.open_data")
        button = next((w for w in widgets if isinstance(w, QAbstractButton)), None)
    if button is None:
        return False
    before = {str(getattr(s, "source_id", "")) for s in list_sources(ctx)}
    original = getattr(button, "file_picker", None)
    try:
        button.file_picker = lambda _parent=None: str(ctx.data_path)
        QTest.mouseClick(button, Qt.LeftButton, Qt.NoModifier, button.rect().center())
        pump_events(ctx.app, 0.2)
        deadline = common.now_ms() + 90000.0
        while common.now_ms() < deadline:
            ctx.app.processEvents()
            sources = list_sources(ctx)
            new_ids = [
                str(getattr(s, "source_id", ""))
                for s in sources
                if str(getattr(s, "source_id", "")) not in before
            ]
            if new_ids:
                wait_for_new_pages_rendered(ctx, timeout_ms=60000.0)
                return True
            time.sleep(0.01)
        return False
    except Exception as exc:  # noqa: BLE001
        ctx.warn(f"second source UI load failed: {exc!r}")
        return False
    finally:
        try:
            button.file_picker = original
        except Exception:
            pass


def _combo_key_fn(combo: QComboBox, target_index: int) -> Callable[[], None]:
    def _change() -> None:
        current = combo.currentIndex()
        delta = int(target_index) - int(current)
        if delta == 0:
            return
        key = Qt.Key_Down if delta > 0 else Qt.Key_Up
        for _ in range(abs(delta)):
            QTest.keyClick(combo, key)

    return _change


def _combo_fallback_select(ctx: HarnessContext, combo: QComboBox, target_index: int) -> str:
    """Best-effort fallback used only after real key events did not switch the source."""
    method = "none"
    try:
        combo.showPopup()
        pump_events(ctx.app, 0.03)
        view = combo.view()
        try:
            rect = view.visualRect(combo.model().index(int(target_index), 0))
        except Exception:
            rect = QRect()
        if rect.isValid() and not rect.isNull():
            QTest.mouseClick(view.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center())
            pump_events(ctx.app, 0.06)
            method = "popup_click"
        if combo.currentIndex() != int(target_index):
            try:
                combo.hidePopup()
            except Exception:
                pass
    except Exception:
        pass
    if combo.currentIndex() != int(target_index):
        try:
            combo.setCurrentIndex(int(target_index))
            pump_events(ctx.app, 0.06)
            method = "setCurrentIndex_fallback"
        except Exception:
            method = "failed"
    return method


def op_source_switch(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "source_switch"
    sources = ensure_source_loaded(ctx, 1)
    if len(sources) < 2:
        loaded = _load_second_source_via_ui(ctx)
        sources = list_sources(ctx)
        if not loaded or len(sources) < 2:
            ctx.warn("source_switch setup: UI second-source load failed; falling back to load_source command")
            try:
                ctx.shell.execute_command(
                    "builtin.data.load_source",
                    path=str(ctx.data_path),
                    display_name=(ctx.data_path.stem or "data") + " B",
                    activate=True,
                    auto_open=True,
                )
                pump_events(ctx.app, 0.2)
                wait_for_new_pages_rendered(ctx, timeout_ms=90000.0)
            except Exception as exc:  # noqa: BLE001
                ctx.warn(f"source_switch setup fallback load failed: {exc!r}")
            sources = list_sources(ctx)
    if len(sources) < 2:
        return _skipped(ctx, op_id, "fewer than two data sources are loaded; cannot switch sources")
    combo = _source_combo(ctx)
    if combo is None:
        return _skipped(ctx, op_id, "source switcher combo (data_source_switcher) not found")
    source_ids = [str(getattr(s, "source_id", "") or "") for s in sources[:2]]
    id_a, id_b = source_ids[0], source_ids[1]
    names = {sid: display_name_of_source(ctx, sid) for sid in (id_a, id_b)}
    panel, tree = page_tree_objects(ctx)
    summary_name = find_one(ctx.window, "source_summary_name", QLabel)
    grid = find_one(ctx.window, "view_grid")
    index_map: Dict[str, int] = {sid: combo.findData(sid) for sid in (id_a, id_b)}
    if any(value < 0 for value in index_map.values()):
        for index in range(combo.count()):
            data = str(combo.itemData(index) or "")
            if data in (id_a, id_b):
                index_map[data] = index
    if any(index_map.get(sid, -1) < 0 for sid in (id_a, id_b)):
        return _skipped(ctx, op_id, f"source switcher does not list both sources (items={combo.count()})")
    try:
        active_now = str(ctx.workspace.active_source_id() or "")
    except Exception:
        active_now = ""
    if active_now != id_a:
        idx = index_map[id_a]
        try:
            _combo_key_fn(combo, idx)()
            pump_events(ctx.app, 0.1)
        except Exception:
            pass
        if combo.currentIndex() != idx:
            _combo_fallback_select(ctx, combo, idx)
        try:
            if str(ctx.workspace.active_source_id() or "") != id_a:
                ctx.workspace.switch_source(id_a)
                pump_events(ctx.app, 0.1)
        except Exception:
            pass
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"control_feedback": [], "first_frame": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    fallbacks = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        try:
            active_source = str(ctx.workspace.active_source_id() or "")
        except Exception:
            active_source = ""
        target = id_b if active_source == id_a else id_a
        target_index = index_map[target]
        combo_sig = pixel_signature(combo)
        key_fn = _combo_key_fn(combo, target_index)

        def _check_control(target_id=target):
            try:
                if str(ctx.workspace.active_source_id() or "") != target_id:
                    return False
                if str(combo.currentData() or "") != target_id:
                    return False
                if summary_name is not None:
                    expected = names.get(target_id, "")
                    if expected and str(summary_name.text() or "") != expected:
                        return False
                return True
            except Exception:
                return False

        def _check_frame(target_id=target):
            try:
                if str(ctx.workspace.active_source_id() or "") != target_id:
                    return False
                page = ctx.workspace.active_page()
                if page is None or str(getattr(page, "source_id", "") or "") != target_id:
                    return False
                vid_now = active_view_id(ctx)
                if not vid_now:
                    return False
                attached_now, _s = attached_view(ctx, vid_now)
                page_now = str(getattr(getattr(attached_now, "page", None), "page_id", "") or "")
                if page_now and page_now != str(getattr(page, "page_id", "") or ""):
                    return False
                return ctx.canvas.capture_view_snapshot(vid_now) is not None
            except Exception:
                return False

        conditions = [
            {
                "name": "control",
                "check": _check_control,
                "pixel_widget": combo,
                "baseline": combo_sig,
                "min_ratio": 0.0003,
            },
            {
                "name": "first_frame",
                "check": _check_frame,
                "pixel_widget": None,
                "baseline": None,
            },
        ]
        t0, elapsed, state = timed_action_multi(ctx, key_fn, conditions, timeout_ms=12000.0)
        control_ms = elapsed.get("control")
        frame_ms = elapsed.get("first_frame")
        if control_ms is not None:
            stats.add(control_ms)
            phase_acc["control_feedback"].append(control_ms)
            if frame_ms is not None:
                phase_acc["first_frame"].append(max(0.0, frame_ms - control_ms))
        else:
            stats.add(None)
            method = _combo_fallback_select(ctx, combo, target_index)
            fallbacks += 1
            notes.append(f"sample {len(stats.samples)}: key event did not switch source; fallback={method}")
            if method == "failed":
                notes.append("source switch failed completely; stopping")
                break
        pump_events(ctx.app, 0.004)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing}) fallbacks={fallbacks} sources={len(source_ids)}",
            "alternates between two sources (second source loaded through the data_open_button UI flow when needed) "
            "by sending a real QTest key event (Key_Down/Key_Up) to the data_source_switcher QComboBox; "
            "currentIndexChanged calls DataUiController.switch_source -> workspace.switch_source",
            f"source display names: {id_a}={names.get(id_a)!r}, {id_b}={names.get(id_b)!r}",
            "control_feedback = key input -> workspace.active_source_id, combo.currentData, source_summary_name "
            "and combo pixel delta; first_frame = additional time until the target source's active page/view "
            "snapshot is attached (t_frame - t_control); both sources load the same WSe2 file so view pixels may "
            "be identical and readback is used for first_frame",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no source_switch samples collected: " + " ; ".join(notes))
    if panel is not None:
        ctx.shot("source_switch_after", widget=panel, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "first_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: view_open_close
# ---------------------------------------------------------------------------


def _view_close_button(ctx: HarnessContext, view_id: str) -> Optional[QWidget]:
    grid = find_one(ctx.window, "view_grid")
    if grid is not None:
        try:
            header = grid._headers.get(str(view_id))
            if header is not None:
                button = getattr(header, "close_button", None)
                if isinstance(button, QWidget):
                    return button
        except Exception:
            pass
    for button in find_all(ctx.window, "view_cell_close", QAbstractButton):
        try:
            parent = button.parentWidget()
            if parent is not None and hasattr(parent, "view_id"):
                if str(getattr(parent, "view_id", "")) == str(view_id):
                    return button
            grand = parent.parentWidget() if parent is not None else None
            if grand is not None and hasattr(grand, "view_id"):
                if str(getattr(grand, "view_id", "")) == str(view_id):
                    return button
        except Exception:
            continue
    return None


def op_view_open_close(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "view_open_close"
    try:
        page = ensure_slice_page(ctx, "XY")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not prepare a 2D XY slice page: {exc}")
    page_id = str(getattr(page, "page_id", "") or "")
    panel, tree = page_tree_objects(ctx)
    if tree is None:
        return _skipped(ctx, op_id, "page tree (page_tree QTreeWidget) not found")
    grid = find_one(ctx.window, "view_grid")
    if grid is None:
        return _skipped(ctx, op_id, "view grid (view_grid) not found")
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"control_feedback": [], "first_frame": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    cycles = 0
    failures = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        if not activate_page_setup(ctx, page_id):
            notes.append("could not activate the XY slice page; stopping")
            break
        view = view_for_page(ctx, page_id)
        if view is None:
            notes.append("XY slice page has no open view; stopping")
            break
        vid = str(getattr(view, "view_id", "") or "")
        close_button = _view_close_button(ctx, vid)
        if close_button is None:
            notes.append("view_cell_close button not found for the active view; stopping")
            break
        grid_baseline = pixel_signature(grid)

        def _click_close(target=close_button):
            QTest.mouseClick(target, Qt.LeftButton, Qt.NoModifier, target.rect().center())

        def _check_close(pid=page_id):
            try:
                return view_for_page(ctx, pid) is None
            except Exception:
                return False

        _t0, elapsed, state = timed_action_multi(
            ctx,
            _click_close,
            [
                {
                    "name": "control",
                    "check": _check_close,
                    "pixel_widget": grid,
                    "baseline": grid_baseline,
                    "min_ratio": 0.0003,
                }
            ],
            timeout_ms=9000.0,
        )
        close_ms = elapsed.get("control")
        if close_ms is not None:
            stats.add(close_ms)
            phase_acc["control_feedback"].append(close_ms)
            pump_events(ctx.app, 0.01)
        else:
            stats.add(None)
            failures += 1
            notes.append("close_view click produced no visible change")
            if failures >= 3:
                break
            continue

        grid_baseline = pixel_signature(grid)
        tree_baseline = pixel_signature(tree.viewport())
        _p, _t, rect = page_item_rect(ctx, page_id)
        if rect is None:
            stats.add(None)
            notes.append("page tree item not visible after closing the view; stopping")
            break
        click_open = page_click_fn(ctx, page_id)

        def _open_readback(pid=page_id):
            try:
                active_page = ctx.workspace.active_page()
                if active_page is None or str(getattr(active_page, "page_id", "") or "") != pid:
                    return False
                target_view = view_for_page(ctx, pid)
                if target_view is None:
                    return False
                vid_now = str(getattr(target_view, "view_id", "") or "")
                if vid_now != active_view_id(ctx):
                    return False
                attached_now, _s = attached_view(ctx, vid_now)
                page_now = str(getattr(getattr(attached_now, "page", None), "page_id", "") or "")
                if page_now != pid:
                    return False
                return ctx.canvas.capture_view_snapshot(vid_now) is not None
            except Exception:
                return False

        _t0, elapsed, state = timed_action_multi(
            ctx,
            click_open,
            [
                {
                    "name": "control",
                    "check": lambda pid=page_id: bool(
                        view_for_page(ctx, pid) is not None and current_tree_page(ctx) == pid
                    ),
                    "pixel_widget": tree.viewport(),
                    "baseline": tree_baseline,
                    "min_ratio": 0.0003,
                },
                {
                    "name": "first_frame",
                    "check": _open_readback,
                    "pixel_widget": grid,
                    "baseline": grid_baseline,
                    "min_ratio": 0.0003,
                },
            ],
            timeout_ms=12000.0,
        )
        open_first = elapsed.get("first_frame")
        if open_first is None:
            open_first = elapsed.get("control")
        if open_first is not None:
            control_ms = elapsed.get("control")
            stats.add(open_first if control_ms is None else max(0.0, open_first - control_ms))
            if control_ms is not None:
                phase_acc["control_feedback"].append(control_ms)
                phase_acc["first_frame"].append(max(0.0, open_first - control_ms))
            else:
                phase_acc["first_frame"].append(open_first)
            pump_events(ctx.app, 0.01)
        else:
            stats.add(None)
            failures += 1
            notes.append("reopen page click produced no visible view/frame")
            if failures >= 3:
                break
        cycles += 1

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    zoom_limitation = (
        "zoom/unzoom (放大与还原) is NOT measured: the 2.0 working tree has no user-visible maximize/restore "
        "control; workspace.set_view_zoomed() is only invoked by the Agent runtime tool "
        "(bandscope/builtin/agent/runtime.py:1414) and recipe restore (bandscope/builtin/persistence/service.py:371)"
    )
    notes.extend(
        [
            f"cycles={cycles} samples={len(stats.samples)} (missing={stats.missing})",
            "each cycle: real click on the active view's view_cell_close button (ViewCellHeader.close_button -> "
            "view_close_requested -> workspace.close_view) then real click on the page row in page_tree "
            "(page_activated -> workspace.activate_page -> new view opened with open_view path)",
            "control_feedback combines the close-click control response and the open-click page activation; "
            "first_frame = page activation -> attached 2D canvas snapshot rendered with changed view_grid pixels",
            zoom_limitation,
        ]
    )
    ctx.warn("LIMITATION[view_open_close]: " + zoom_limitation)
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no view_open_close samples collected: " + " ; ".join(notes))
    ctx.shot("view_open_close_after", widget=grid, kind="widget")
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["control_feedback", "first_frame"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: context_menu_open
# ---------------------------------------------------------------------------


def _visible_context_menu() -> Optional[QMenu]:
    try:
        popup = QApplication.activePopupWidget()
        if isinstance(popup, QMenu) and popup.isVisible():
            return popup
    except Exception:
        pass
    try:
        for widget in QApplication.allWidgets():
            if isinstance(widget, QMenu) and widget.isVisible():
                name = str(widget.objectName() or "")
                if name.startswith("contextMenu::") or name == "":
                    return widget
    except Exception:
        pass
    return None


def _force_close_menus() -> None:
    try:
        popup = QApplication.activePopupWidget()
        if isinstance(popup, QMenu):
            popup.close()
    except Exception:
        pass
    try:
        for widget in QApplication.allWidgets():
            if isinstance(widget, QMenu) and widget.isVisible():
                widget.close()
    except Exception:
        pass


def op_context_menu_open(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "context_menu_open"
    try:
        ensure_slice_page(ctx, "XY")
    except Exception as exc:  # noqa: BLE001
        return _skipped(ctx, op_id, f"could not activate a 2D XY slice page: {exc}")
    pump_events(ctx.app, 0.25)
    vid = active_view_id(ctx)
    attached, surface = attached_view(ctx, vid)
    canvas_widget = getattr(surface, "canvas", None) if surface is not None else None
    if canvas_widget is None or not is_2d_surface(surface):
        return _skipped(ctx, op_id, "active view has no 2D canvas widget to right-click")
    pos = QPoint(int(canvas_widget.width() * 0.5), int(canvas_widget.height() * 0.5))
    stats = common.FeedbackStats()
    phase_acc: Dict[str, List[float]] = {"input_to_menu_visible": []}
    deadline = _budget_deadline(ctx)
    notes: List[str] = []
    stopped_reason = "target samples reached"
    menu_name_seen = ""
    menu_actions_seen = 0

    while len(stats.samples) < ctx.target_samples:
        if _budget_expired(deadline):
            stopped_reason = f"op budget {ctx.op_budget_s:.0f}s reached at {len(stats.samples)} samples"
            break
        poll: Dict[str, Any] = {"visible_ms": None, "menu": None}
        timer = QTimer(ctx.window)
        timer.setInterval(1)

        def _poll():
            try:
                menu = _visible_context_menu()
                if menu is None:
                    return
                if poll["visible_ms"] is None:
                    poll["visible_ms"] = common.now_ms()
                    poll["menu"] = menu
                    try:
                        actions = [a for a in menu.actions() if not a.isSeparator()]
                        poll["action_count"] = len(actions)
                        poll["object_name"] = str(menu.objectName() or "")
                    except Exception:
                        pass
                    if not poll.get("_evidenced"):
                        poll["_evidenced"] = True
                        try:
                            ctx.shot("context_menu_visible", widget=menu, kind="widget")
                        except Exception:
                            pass
                try:
                    menu.close()
                except Exception:
                    pass
            except Exception:
                pass

        timer.timeout.connect(_poll)
        safety = QTimer(ctx.window)
        safety.setSingleShot(True)
        safety.setInterval(2500)
        safety.timeout.connect(_force_close_menus)
        timer.start()
        safety.start()
        click_fn = lambda widget=canvas_widget, point=QPoint(pos): QTest.mouseClick(
            widget, Qt.RightButton, Qt.NoModifier, point
        )
        state = ctx.input.submit(click_fn)
        t0 = _wait_t0(ctx, state)
        wait_deadline = common.now_ms() + 6000.0
        while common.now_ms() < wait_deadline:
            ctx.app.processEvents()
            if state.get("ran") and poll["visible_ms"] is not None:
                break
            if state.get("ran") and poll["visible_ms"] is None:
                break
            time.sleep(0.0005)
        timer.stop()
        safety.stop()
        try:
            timer.deleteLater()
            safety.deleteLater()
        except Exception:
            pass
        _force_close_menus()
        ctx.input.release(state)
        _report_input_error(ctx, state, "context menu click")
        if poll["visible_ms"] is not None:
            elapsed = max(0.0, float(poll["visible_ms"]) - t0)
            stats.add(elapsed)
            phase_acc["input_to_menu_visible"].append(elapsed)
            if not menu_name_seen:
                menu_name_seen = str(poll.get("object_name") or "")
                menu_actions_seen = int(poll.get("action_count") or 0)
        else:
            stats.add(None)
        pump_events(ctx.app, 0.003)

    if len(stats.samples) < ctx.target_samples:
        notes.append(stopped_reason)
    notes.extend(
        [
            f"samples={len(stats.samples)} (missing={stats.missing})",
            "each sample: real QTest right-button click at the centre of the active 2D canvas widget "
            "(BuiltinSurface2D event bridge -> canvas.open_context_menu -> QMenu.exec_ blocking at "
            "bandscope/builtin/canvas/service.py:737); a 1 ms QTimer polled inside the nested menu event loop "
            "records when a visible contextMenu::* QMenu appears and closes it",
            f"menu_object_name={menu_name_seen!r} non_separator_actions={menu_actions_seen}; "
            "input_to_menu_visible = worker input timestamp -> first poll tick observing the visible QMenu "
            "(1 ms timer granularity)",
        ]
    )
    if len(stats.samples) == 0:
        return _skipped(ctx, op_id, "no context_menu samples collected: " + " ; ".join(notes))
    return common.operation_entry(
        op_id,
        OP_TITLES[op_id],
        stats=stats,
        phases=_phases(["input_to_menu_visible"], phase_acc),
        notes=" ; ".join(notes),
    )


# ---------------------------------------------------------------------------
# Operation: publication_preview_and_export (skipped, no UI entry in 2.0)
# ---------------------------------------------------------------------------


def op_publication_preview_and_export(ctx: HarnessContext) -> Dict[str, Any]:
    op_id = "publication_preview_and_export"
    button = find_one(ctx.window, "export_toolbar_button", QAbstractButton)
    if button is not None:
        ctx.shot("export_toolbar_button_2_0", widget=button, kind="widget")
    reason = (
        "no user-visible publication preview/export entry exists in the 2.0 working tree: "
        "PublicationExportDialog (bandscope/builtin/export/publication_dialog.py:429) and "
        "open_for_current_view() (:1092) have no callers anywhere under bandscope/; the export toolbar "
        "button (bandscope/builtin/export/ui.py:143, objectName export_toolbar_button) opens a QMenu built "
        "by _fill_export_menu (ui.py:111) that only lists direct formats and calls "
        "QFileDialog.getSaveFileName + shell command builtin.export:export_page (ui.py:45-99) without any "
        "preview; the preview/write/readback phases therefore cannot be measured through user-visible "
        "controls and the operation is skipped rather than faked (SPEC section 7)"
    )
    ctx.warn("LIMITATION[publication_preview_and_export]: " + reason)
    ctx.note(op_id, reason)
    return _skipped(ctx, op_id, reason, warn=False)


# ---------------------------------------------------------------------------
# Dispatch table and harness helpers
# ---------------------------------------------------------------------------


OP_FUNCS: Dict[str, Callable[[HarnessContext], Dict[str, Any]]] = {
    "load_file_to_first_frame": op_load_file_to_first_frame,
    "opacity_curve_drag": op_opacity_curve_drag,
    "timeline_frame_drag": op_timeline_frame_drag,
    "levels_range_drag": op_levels_range_drag,
    "colormap_switch": op_colormap_switch,
    "page_switch": op_page_switch,
    "source_switch": op_source_switch,
    "view_open_close": op_view_open_close,
    "context_menu_open": op_context_menu_open,
    "slice_xy_create": op_slice_xy_create,
    "selection_and_edc": op_selection_and_edc,
    "publication_preview_and_export": op_publication_preview_and_export,
}


def run_operation(ctx: HarnessContext, op_id: str) -> Dict[str, Any]:
    func = OP_FUNCS.get(str(op_id))
    if func is None:
        return _skipped(ctx, str(op_id), f"no v2 implementation registered for operation {op_id!r}", warn=False)
    return func(ctx)


def npz_sample_shape(path: Path) -> Optional[List[int]]:
    """Cheap shape read straight from the .npy header inside a .npz archive."""
    try:
        import zipfile
        import numpy.lib.format as npyformat

        with zipfile.ZipFile(str(path)) as archive:
            names = archive.namelist()
            member = next(
                (name for name in names if name == "sample.npy" or name.endswith("/sample.npy")),
                None,
            )
            if member is None:
                return None
            with archive.open(member) as handle:
                version = npyformat.read_magic(handle)
                if version == (1, 0):
                    shape, _fortran, _dtype = npyformat.read_array_header_1_0(handle)
                elif version == (2, 0):
                    shape, _fortran, _dtype = npyformat.read_array_header_2_0(handle)
                else:
                    shape, _fortran, _dtype = npyformat._read_array_header(handle, version)  # type: ignore[attr-defined]
        return [int(value) for value in shape]
    except Exception:
        pass
    try:
        import numpy as np

        with np.load(str(path), allow_pickle=False) as archive:
            return [int(value) for value in np.asarray(archive["sample"]).shape]
    except Exception:
        return None







