# -*- coding: utf-8 -*-
"""Diagnose where the 3D canvas widget actually sits inside the main window.

Usage:
    python scripts/validation/parity/diag_3d_view.py --out-dir <dir> [--tree <repo root>]

Native window (QT_QPA_PLATFORM=windows) with full isolation. Loads the real WSe2
dataset, opens a 3D home page, then reports geometry/visibility of the window, view
grid, view cell and 3D surface widget, and saves captures. Every step prints a marker
so a native crash can be attributed to a specific call.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parent
DEFAULT_TREE = SCRIPT_ROOT.parents[2]
DEFAULT_DATA = DEFAULT_TREE / '.local' / 'data' / 'WSe2_step.npz'


def log(message: str) -> None:
    print('[diag]', message, flush=True)


def prepare_isolation(out_dir: Path) -> dict:
    stamp = time.strftime('%Y%m%d-%H%M%S')
    root = out_dir / 'isolated' / stamp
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
    os.environ['QT_QPA_PLATFORM'] = 'windows'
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


def setup_qt_isolation(paths: dict, QSettings) -> None:
    QSettings.setDefaultFormat(QSettings.IniFormat)
    settings_dir = paths['appdata'] / 'settings'
    settings_dir.mkdir(parents=True, exist_ok=True)
    for scope in (QSettings.UserScope, QSettings.SystemScope):
        QSettings.setPath(QSettings.IniFormat, scope, str(settings_dir))
    original_init = QSettings.__init__

    def patched(self, *args, **kwargs):
        if len(args) == 2 and all(isinstance(arg, str) for arg in args):
            args = (QSettings.IniFormat, QSettings.UserScope) + args
        original_init(self, *args, **kwargs)

    QSettings.__init__ = patched


def pump(app, seconds: float, step: float = 0.05) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(step)


def describe(widget, label: str) -> dict:
    from PyQt5.QtCore import QPoint, Qt

    info = {'label': label, 'type': type(widget).__name__ if widget is not None else None}
    if widget is None:
        return info
    for key, getter in (
        ('objectName', lambda: str(widget.objectName())),
        ('visible', lambda: bool(widget.isVisible())),
        ('hidden', lambda: bool(widget.isHidden())),
        ('size', lambda: [int(widget.width()), int(widget.height())]),
        ('global_pos', lambda: [int(widget.mapToGlobal(QPoint(0, 0)).x()), int(widget.mapToGlobal(QPoint(0, 0)).y())]),
        ('parent', lambda: type(widget.parentWidget()).__name__ if widget.parentWidget() is not None else None),
        ('parent_object', lambda: str(widget.parentWidget().objectName()) if widget.parentWidget() is not None else None),
        ('native', lambda: bool(widget.testAttribute(Qt.WA_NativeWindow))),
    ):
        try:
            info[key] = getter()
        except Exception as exc:  # noqa: BLE001
            info[key + '_error'] = repr(exc)
    try:
        handle = widget.windowHandle()
        if handle is not None:
            geometry = handle.geometry()
            info['handle_geometry'] = [int(geometry.x()), int(geometry.y()), int(geometry.width()), int(geometry.height())]
            info['handle_visible'] = bool(handle.isVisible())
    except Exception as exc:  # noqa: BLE001
        info['handle_error'] = repr(exc)
    return info


def print_window_capture(hwnd: int, path: Path) -> bool:
    """Win32 PrintWindow with PW_RENDERFULLCONTENT so native child windows are included."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    gdi32 = ctypes.windll.gdi32
    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return False
    width = rect.right - rect.left
    height = rect.bottom - rect.top
    if width <= 0 or height <= 0:
        return False
    hwnd_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not hwnd_dc:
        return False
    mem_dc = gdi32.CreateCompatibleDC(hwnd_dc)
    bitmap = gdi32.CreateCompatibleBitmap(hwnd_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bitmap)
    ok = user32.PrintWindow(wintypes.HWND(hwnd), mem_dc, 2)
    result = False
    if ok:
        try:
            from PyQt5.QtGui import QImage

            class BITMAPINFOHEADER(ctypes.Structure):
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
                image = QImage(buffer, width, height, width * 4, QImage.Format_ARGB32)
                result = bool(image.save(str(path)))
        except Exception:  # noqa: BLE001
            result = False
    gdi32.SelectObject(mem_dc, old)
    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(wintypes.HWND(hwnd), hwnd_dc)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tree', type=Path, default=DEFAULT_TREE)
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA)
    parser.add_argument('--out-dir', type=Path, required=True)
    args = parser.parse_args(argv)

    tree = Path(args.tree).resolve()
    os.chdir(str(tree))
    if str(tree) not in sys.path:
        sys.path.insert(0, str(tree))

    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = prepare_isolation(out_dir)

    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication, QWidget

    setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    log('qt platform ' + str(app.platformName()))

    from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
    from bandscope.kernel.lifecycle import KernelRuntime

    report = {'tree': str(tree), 'qt_platform': app.platformName(), 'widgets': [], 'screenshots': {}, 'errors': []}
    report_path = out_dir / 'diag_3d_view.json'

    def flush_report() -> None:
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')

    runtime = None
    window = None
    try:
        log('boot kernel')
        runtime = KernelRuntime(data_root=paths['data_root'])
        receipt = runtime.boot()
        report['boot'] = {'ok': bool(receipt.ok), 'activated': list(receipt.activated)}
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)

        log('create window')
        window = shell._ensure_window_raw()
        window.showMaximized()
        window.raise_()
        window.activateWindow()
        pump(app, 2.0)

        log('load source')
        loaded = data.load_source(str(Path(args.data).resolve()), display_name='diag')
        report['load'] = loaded.to_dict() if hasattr(loaded, 'to_dict') else str(loaded)
        source_id = loaded.source_id

        log('create page')
        created = workspace.create_page(
            'builtin:home',
            source_id=source_id,
            params={'frame_index': 12},
            title='diag frame 12',
            open_view=True,
            activate=True,
        )
        report['page'] = {'ok': bool(created.ok), 'view_id': str(getattr(created, 'view_id', ''))}
        view_id = getattr(created, 'view_id', None)

        log('wait snapshot')
        deadline = time.time() + 120.0
        snap = None
        while time.time() < deadline:
            app.processEvents()
            snap = canvas.capture_view_snapshot(view_id) if view_id else None
            if snap is not None:
                break
            time.sleep(0.1)
        report['snapshot_present'] = snap is not None
        pump(app, 3.0)

        log('collect geometry')
        report['widgets'].append(describe(window, 'main_window'))
        grid = window.findChild(QWidget, 'view_grid')
        report['widgets'].append(describe(grid, 'view_grid'))
        surface_widget = window.findChild(QWidget, 'canvas_3d_view')
        report['widgets'].append(describe(surface_widget, 'canvas_3d_view'))
        attached = getattr(canvas, '_views', {}).get(view_id) if view_id else None
        surface = getattr(attached, 'surface', None) if attached is not None else None
        if surface is None and attached is not None:
            surface = getattr(getattr(attached, 'controller', None), 'surface', None)
        report['surface'] = None if surface is None else {
            'type': type(surface).__name__,
            'native_backend': bool(getattr(surface, 'native_backend', False)),
            'has_plotter': getattr(surface, 'plotter', None) is not None,
        }
        if surface is not None and getattr(surface, 'plotter', None) is not None:
            report['widgets'].append(describe(surface.plotter, 'plotter'))
            try:
                ren_win = getattr(surface.plotter, 'ren_win', None)
                if ren_win is not None:
                    report['ren_win_size'] = [int(ren_win.GetSize()[0]), int(ren_win.GetSize()[1])]
            except Exception as exc:  # noqa: BLE001
                report['errors'].append('ren_win: ' + repr(exc))
        if grid is not None:
            for child in grid.findChildren(QWidget):
                name = str(child.objectName())
                if 'empty' in name or 'stage' in name or 'cell' in name:
                    report['widgets'].append(describe(child, 'grid_child:' + name))
        chain = []
        node = surface_widget
        while node is not None and len(chain) < 12:
            chain.append(describe(node, 'ancestor'))
            node = node.parentWidget()
        report['surface_ancestors'] = chain
        screen = app.primaryScreen()
        report['screen'] = {
            'geometry': [int(screen.geometry().x()), int(screen.geometry().y()), int(screen.geometry().width()), int(screen.geometry().height())],
            'dpr': float(screen.devicePixelRatio()),
        }
        flush_report()
        log('geometry saved')

        log('printwindow capture')
        try:
            pw_path = out_dir / 'printwindow.png'
            ok = print_window_capture(int(window.winId()), pw_path)
            report['screenshots']['printwindow'] = {'path': str(pw_path), 'ok': bool(ok)}
            log('printwindow ok=' + str(ok))
        except Exception as exc:  # noqa: BLE001
            report['errors'].append('printwindow: ' + repr(exc))
            log('printwindow failed ' + repr(exc))
        flush_report()

        log('plotter screenshot')
        try:
            if surface is not None and getattr(surface, 'plotter', None) is not None:
                plotter_path = out_dir / 'plotter.png'
                surface.plotter.screenshot(str(plotter_path))
                report['screenshots']['plotter'] = str(plotter_path)
                log('plotter ok')
        except Exception as exc:  # noqa: BLE001
            report['errors'].append('plotter: ' + repr(exc))
            log('plotter failed ' + repr(exc))
        flush_report()

        log('window.grab capture')
        try:
            pix = window.grab()
            widget_path = out_dir / 'window_widget.png'
            pix.save(str(widget_path))
            report['screenshots']['window_widget'] = str(widget_path)
            log('window.grab ok')
        except Exception as exc:  # noqa: BLE001
            report['errors'].append('window.grab: ' + repr(exc))
            log('window.grab failed ' + repr(exc))
        flush_report()
    except Exception:  # noqa: BLE001
        import traceback

        report['errors'].append(traceback.format_exc())
        flush_report()
        log('exception ' + report['errors'][-1][-400:])
    finally:
        log('shutdown')
        try:
            if window is not None:
                window.close()
                pump(app, 0.5)
        except Exception:  # noqa: BLE001
            pass
        if runtime is not None:
            try:
                runtime.shutdown()
            except Exception:  # noqa: BLE001
                pass
            pump(app, 0.3)
        flush_report()
        log('done')

    for item in report.get('widgets', []):
        print(' -', item.get('label'), item.get('objectName'), 'visible=', item.get('visible'),
              'size=', item.get('size'), 'global=', item.get('global_pos'),
              'native=', item.get('native'), 'parent=', item.get('parent_object'),
              'handle=', item.get('handle_geometry'))
    for key, value in report.get('screenshots', {}).items():
        print(' screenshot', key, value)
    if report.get('errors'):
        print('ERRORS:', str(report['errors'][0])[-600:])
    print('REPORT:', report_path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
