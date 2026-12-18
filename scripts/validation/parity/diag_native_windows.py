# -*- coding: utf-8 -*-
"""Report the real Win32 geometry/visibility of the 3D view windows.

Same boot sequence as diag_3d_view.py, but instead of Qt geometry it queries the OS:
GetWindowRect / IsWindowVisible / GetParent / window style / class name for the main
window, the view grid, the view cell body, the canvas host, the 3D surface widget and
the VTK interactor. This distinguishes 'Qt thinks it is placed' from 'the OS shows it'.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import sys
import time
from ctypes import wintypes
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

import diag_3d_view as base  # noqa: E402

user32 = ctypes.windll.user32

WS_CHILD = 0x40000000
WS_VISIBLE = 0x10000000
WS_CLIPCHILDREN = 0x02000000
WS_CLIPSIBLINGS = 0x04000000


def win_info(hwnd: int) -> dict:
    info = {'hwnd': int(hwnd)}
    rect = wintypes.RECT()
    if user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        info['screen_rect'] = [int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)]
    client = wintypes.RECT()
    if user32.GetClientRect(wintypes.HWND(hwnd), ctypes.byref(client)):
        info['client_rect'] = [int(client.left), int(client.top), int(client.right), int(client.bottom)]
    info['visible'] = bool(user32.IsWindowVisible(wintypes.HWND(hwnd)))
    info['iconic'] = bool(user32.IsIconic(wintypes.HWND(hwnd)))
    parent = user32.GetParent(wintypes.HWND(hwnd))
    info['parent_hwnd'] = int(parent) if parent else 0
    style = user32.GetWindowLongW(wintypes.HWND(hwnd), -16)
    info['style'] = int(style)
    info['is_child'] = bool(style & WS_CHILD)
    info['has_ws_visible'] = bool(style & WS_VISIBLE)
    info['clip_children'] = bool(style & WS_CLIPCHILDREN)
    info['clip_siblings'] = bool(style & WS_CLIPSIBLINGS)
    buf = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(wintypes.HWND(hwnd), buf, 256)
    info['class'] = buf.value
    text = ctypes.create_unicode_buffer(256)
    user32.GetWindowTextW(wintypes.HWND(hwnd), text, 256)
    info['text'] = text.value
    return info


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', type=Path, default=base.DEFAULT_TREE)
    parser.add_argument('--data', type=Path, default=base.DEFAULT_DATA)
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args(argv)

    tree = Path(args.tree).resolve()
    os.chdir(str(tree))
    if str(tree) not in sys.path:
        sys.path.insert(0, str(tree))
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = base.prepare_isolation(out_dir)

    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication, QWidget

    base.setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])

    from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
    from bandscope.kernel.lifecycle import KernelRuntime

    report = {'tree': str(tree), 'windows': [], 'errors': []}
    runtime = None
    window = None
    try:
        runtime = KernelRuntime(data_root=paths['data_root'])
        runtime.boot()
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        window.showMaximized()
        window.raise_()
        window.activateWindow()
        base.pump(app, 2.0)
        loaded = data.load_source(str(Path(args.data).resolve()), display_name='diag')
        created = workspace.create_page(
            'builtin:home',
            source_id=loaded.source_id,
            params={'frame_index': 12},
            title='diag frame 12',
            open_view=True,
            activate=True,
        )
        view_id = getattr(created, 'view_id', None)
        deadline = time.time() + 120.0
        while time.time() < deadline:
            app.processEvents()
            if view_id and canvas.capture_view_snapshot(view_id) is not None:
                break
            time.sleep(0.1)
        base.pump(app, 3.0)

        grid = window.findChild(QWidget, 'view_grid')
        host = window.findChild(QWidget, 'canvas_view_host')
        surface_widget = window.findChild(QWidget, 'canvas_3d_view')
        body = window.findChild(QWidget, 'view_cell_body')
        attached = getattr(canvas, '_views', {}).get(view_id) if view_id else None
        surface = getattr(attached, 'surface', None) if attached is not None else None
        if surface is None and attached is not None:
            surface = getattr(getattr(attached, 'controller', None), 'surface', None)
        plotter = getattr(surface, 'plotter', None) if surface is not None else None

        targets = [
            ('main_window', window),
            ('view_grid', grid),
            ('view_cell_body', body),
            ('canvas_view_host', host),
            ('canvas_3d_view', surface_widget),
            ('plotter', plotter),
        ]
        for label, widget in targets:
            if widget is None:
                report['windows'].append({'label': label, 'missing': True})
                continue
            entry = {'label': label, 'object': str(widget.objectName())}
            try:
                entry['qt_global_pos'] = [int(widget.mapToGlobal(widget.rect().topLeft()).x()), int(widget.mapToGlobal(widget.rect().topLeft()).y())]
                entry['qt_size'] = [int(widget.width()), int(widget.height())]
                entry['qt_visible'] = bool(widget.isVisible())
            except Exception as exc:  # noqa: BLE001
                entry['qt_error'] = repr(exc)
            try:
                entry['win'] = win_info(int(widget.winId()))
            except Exception as exc:  # noqa: BLE001
                entry['win_error'] = repr(exc)
            report['windows'].append(entry)

        # grid bookkeeping
        try:
            report['grid_state'] = {
                'order': [str(item) for item in getattr(grid, '_order', [])],
                'surfaces': {str(key): type(value).__name__ for key, value in getattr(grid, '_surfaces', {}).items()},
                'active_id': str(getattr(grid, '_active_id', '')),
                'has_surfaces': bool(grid.has_surfaces()),
                'stage': None if getattr(grid, '_stage', None) is None else type(grid._stage).__name__,
            }
        except Exception as exc:  # noqa: BLE001
            report['grid_state_error'] = repr(exc)
    except Exception:  # noqa: BLE001
        import traceback

        report['errors'].append(traceback.format_exc())
    finally:
        try:
            if window is not None:
                window.close()
                base.pump(app, 0.5)
        except Exception:  # noqa: BLE001
            pass
        if runtime is not None:
            try:
                runtime.shutdown()
            except Exception:  # noqa: BLE001
                pass
            base.pump(app, 0.3)

    path = out_dir / 'diag_native_windows.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')
    for entry in report['windows']:
        win = entry.get('win') or {}
        print(' -', entry.get('label'), entry.get('object'),
              'qt_pos=', entry.get('qt_global_pos'), 'qt_size=', entry.get('qt_size'),
              'qt_visible=', entry.get('qt_visible'),
              '| win rect=', win.get('screen_rect'), 'visible=', win.get('visible'),
              'child=', win.get('is_child'), 'parent=', win.get('parent_hwnd'),
              'class=', win.get('class'))
    print(' grid_state:', json.dumps(report.get('grid_state', {}), ensure_ascii=False))
    if report.get('errors'):
        print('ERRORS:', str(report['errors'][0])[-600:])
    print('REPORT:', path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
