# -*- coding: utf-8 -*-
"""Shared helpers for the v1.28.0 <-> 2.0 parity measurement harnesses.

Contract: see SPEC.md in this directory. Both harnesses MUST use these helpers so the
two reports are directly comparable. Do not fork or modify this module from a harness;
put version-specific code in the harness' own module instead.
"""
from __future__ import annotations

import json
import os
import statistics
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

FEEDBACK_BUDGET_MS = 50.0


def now_ms() -> float:
    """Monotonic clock in milliseconds (input timestamps are taken with this)."""
    return time.perf_counter() * 1000.0


def prepare_isolation(out_dir: Path, platform_name: str) -> Dict[str, Path]:
    """Redirect every user-state location into a fresh directory under out_dir."""
    stamp = time.strftime('%Y%m%d-%H%M%S')
    root = Path(out_dir) / 'isolated' / stamp
    paths = {
        'root': root,
        'data_root': root / 'data_root',
        'localappdata': root / 'localappdata',
        'appdata': root / 'appdata',
        'temp': root / 'temp',
        'agent': root / 'agent',
        'personal': root / 'personal',
        'projects': root / 'projects',
        'extensions': root / 'extensions',
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    os.environ['QT_QPA_PLATFORM'] = platform_name
    os.environ['MPLBACKEND'] = 'Agg'
    os.environ['LOCALAPPDATA'] = str(paths['localappdata'])
    os.environ['APPDATA'] = str(paths['appdata'])
    os.environ['TEMP'] = str(paths['temp'])
    os.environ['TMP'] = str(paths['temp'])
    os.environ['BANDSCOPE_AGENT_HOME'] = str(paths['agent'])
    os.environ['BANDSCOPE_PERSONAL_ROOT'] = str(paths['personal'])
    os.environ['BANDSCOPE_PROJECT_ROOT'] = str(paths['projects'])
    os.environ['BANDSCOPE_EXTENSION_ROOT'] = str(paths['extensions'])
    os.environ['HTTP_PROXY'] = 'http://127.0.0.1:9'
    os.environ['HTTPS_PROXY'] = 'http://127.0.0.1:9'
    return paths


def setup_qt_isolation(paths: Dict[str, Path], QSettings) -> None:
    """Force QSettings onto an INI file inside the isolated tree (no registry writes)."""
    QSettings.setDefaultFormat(QSettings.IniFormat)
    settings_dir = Path(paths['appdata']) / 'settings'
    settings_dir.mkdir(parents=True, exist_ok=True)
    for scope in (QSettings.UserScope, QSettings.SystemScope):
        QSettings.setPath(QSettings.IniFormat, scope, str(settings_dir))
    original_init = QSettings.__init__

    def patched(self, *args, **kwargs):
        if len(args) == 2 and all(isinstance(arg, str) for arg in args):
            args = (QSettings.IniFormat, QSettings.UserScope) + args
        original_init(self, *args, **kwargs)

    QSettings.__init__ = patched


def pump(app, seconds: float, step: float = 0.02) -> None:
    """Process Qt events for a while (measurement runs must never block the UI thread)."""
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(step)


class FeedbackStats:
    """Collects input->visible-feedback samples for one operation."""

    def __init__(self) -> None:
        self.samples: List[float] = []
        self.missing = 0

    def add(self, elapsed_ms: Optional[float]) -> None:
        if elapsed_ms is None:
            self.missing += 1
        else:
            self.samples.append(float(elapsed_ms))

    def summary(self) -> Dict[str, Any]:
        total = len(self.samples) + self.missing
        if not self.samples:
            return {
                'p50': None,
                'p95': None,
                'max': None,
                'within_50ms_ratio': 0.0 if total else None,
                'missing_feedback': self.missing,
            }
        ordered = sorted(self.samples)
        p95_index = max(0, min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1)))))
        within = sum(1 for value in ordered if value <= FEEDBACK_BUDGET_MS)
        return {
            'p50': round(statistics.median(ordered), 3),
            'p95': round(ordered[p95_index], 3),
            'max': round(ordered[-1], 3),
            'within_50ms_ratio': round(within / total, 4) if total else None,
            'missing_feedback': self.missing,
        }


def operation_entry(
    op_id: str,
    title: str,
    stats: Optional[FeedbackStats] = None,
    phases: Optional[Sequence[Dict[str, Any]]] = None,
    notes: str = '',
    skipped: bool = False,
    reason: str = '',
) -> Dict[str, Any]:
    """Build one operations[] entry following SPEC.md."""
    return {
        'id': op_id,
        'title': title,
        'samples': 0 if stats is None else len(stats.samples) + stats.missing,
        'feedback_ms': stats.summary() if stats is not None else None,
        'phases': list(phases or []),
        'notes': notes,
        'skipped': bool(skipped),
        'reason': reason,
    }


def skipped_operation(op_id: str, title: str, reason: str) -> Dict[str, Any]:
    return operation_entry(op_id, title, skipped=True, reason=reason)


def report_skeleton(version: str, commit: str) -> Dict[str, Any]:
    return {
        'version': version,
        'commit': commit,
        'started_at': time.strftime('%Y-%m-%dT%H:%M:%S'),
        'finished_at': '',
        'environment': {},
        'operations': [],
        'screenshots': [],
        'errors': [],
    }


def add_screenshot(report: Dict[str, Any], shot_id: str, path: Path, kind: str) -> None:
    report['screenshots'].append({'id': shot_id, 'path': str(path), 'kind': kind})


def write_report(out_dir: Path, report: Dict[str, Any], name: str = 'report.json') -> Path:
    report['finished_at'] = time.strftime('%Y-%m-%dT%H:%M:%S')
    path = Path(out_dir) / name
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')
    return path


def environment_block(app, window, data_path: Path, data_shape: Optional[Iterable[int]], extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Environment facts that must match between the two versions."""
    import platform as _platform

    block: Dict[str, Any] = {
        'qt_platform': str(app.platformName()),
        'window': {'width': int(window.width()), 'height': int(window.height())},
        'device_pixel_ratio': float(window.devicePixelRatioF()),
        'theme': '',
        'python': _platform.python_version(),
        'data_path': str(data_path),
        'data_shape': list(data_shape) if data_shape is not None else None,
    }
    screen = app.primaryScreen()
    if screen is not None:
        block['screen'] = {
            'width': int(screen.geometry().width()),
            'height': int(screen.geometry().height()),
            'dpr': float(screen.devicePixelRatio()),
        }
    try:
        import vtk  # noqa: WPS433

        block['vtk'] = str(vtk.vtkVersion.GetVTKVersion())
    except Exception:  # noqa: BLE001
        block['vtk'] = None
    if extra:
        block.update(extra)
    return block


def start_modal_watchdog(app, log, interval_ms: int = 500):
    """Log every modal widget that appears.

    A modal ``exec_()`` blocks the harness' own ``processEvents`` wait loops (they run
    inside the nested event loop), so without this the run just hangs with no trace.
    """
    from PyQt5.QtCore import QTimer
    from PyQt5.QtWidgets import QApplication, QLabel, QPushButton

    seen = set()
    # Parent the timer to the application so it is not garbage collected when the
    # caller ignores the return value.
    timer = QTimer(app)
    timer.setInterval(int(interval_ms))

    def poll() -> None:
        try:
            widget = QApplication.activeModalWidget()
        except Exception:  # noqa: BLE001
            return
        if widget is None:
            return
        key = (type(widget).__name__, str(widget.windowTitle()))
        if key in seen:
            return
        seen.add(key)
        texts = []
        try:
            for child in widget.findChildren(QLabel):
                text = (child.text() or '').strip()
                if text:
                    texts.append(text[:80])
            for child in widget.findChildren(QPushButton):
                text = (child.text() or '').strip()
                if text:
                    texts.append('[' + text[:40] + ']')
        except Exception:  # noqa: BLE001
            pass
        try:
            log('MODAL widget %s title=%r texts=%r' % (key[0], key[1], texts[:12]))
        except Exception:  # noqa: BLE001
            pass

    timer.timeout.connect(poll)
    timer.start()
    return timer


def _win32():
    """user32/kernel32 with explicit 64-bit-safe signatures."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL('user32', use_last_error=True)
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetForegroundWindow.argtypes = []
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.GetCurrentThreadId.argtypes = []
    return ctypes, wintypes, user32, kernel32


def _hwnd_value(handle) -> int:
    if handle is None:
        return 0
    value = getattr(handle, 'value', handle)
    return 0 if value is None else int(value)


def window_hwnd(window) -> int:
    try:
        return int(window.winId())
    except Exception:  # noqa: BLE001
        return 0


def is_foreground(window) -> bool:
    """True when the measured window is the Windows foreground window."""
    try:
        ctypes, _wintypes, user32, _kernel32 = _win32()
    except Exception:  # noqa: BLE001
        return False
    hwnd = window_hwnd(window)
    return bool(hwnd) and _hwnd_value(user32.GetForegroundWindow()) == hwnd


def ensure_foreground(window, timeout_s: float = 5.0) -> bool:
    """Bring the measured window to the foreground; return whether it is foreground.

    Windows refuses SetForegroundWindow from background processes, so the current thread
    is attached to the foreground thread first. An occluded / background window stops
    repainting, which makes every timing invalid: callers must record an error when this
    returns False instead of reporting numbers.
    """
    try:
        ctypes, wintypes, user32, kernel32 = _win32()
    except Exception:  # noqa: BLE001
        return False
    hwnd = window_hwnd(window)
    if not hwnd:
        return False
    deadline = time.time() + float(timeout_s)
    while time.time() < deadline:
        if _hwnd_value(user32.GetForegroundWindow()) == hwnd:
            return True
        try:
            window.showMaximized()
            window.raise_()
            window.activateWindow()
        except Exception:  # noqa: BLE001
            pass
        try:
            foreground = _hwnd_value(user32.GetForegroundWindow())
            pid = wintypes.DWORD()
            target_thread = int(user32.GetWindowThreadProcessId(foreground, ctypes.byref(pid))) if foreground else 0
            current_thread = int(kernel32.GetCurrentThreadId())
            attached = False
            if target_thread and target_thread != current_thread:
                attached = bool(user32.AttachThreadInput(current_thread, target_thread, True))
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            if attached:
                user32.AttachThreadInput(current_thread, target_thread, False)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.2)
    return _hwnd_value(user32.GetForegroundWindow()) == hwnd
