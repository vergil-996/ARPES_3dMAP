# -*- coding: utf-8 -*-
"""Capture what is REALLY on screen inside the BandScope window rectangle.

Qt's window.grab() and PrintWindow can both omit native OpenGL child windows. This
script reads the desktop DC with GDI (BitBlt from GetDC(NULL)) and crops to the main
window rectangle, so the capture includes every window that is actually composited
there, including the VTK interactor.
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
gdi32 = ctypes.windll.gdi32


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


def capture_desktop_region(left: int, top: int, width: int, height: int, path: Path) -> bool:
    from PyQt5.QtGui import QImage

    if width <= 0 or height <= 0:
        return False
    screen_dc = user32.GetDC(None)
    if not screen_dc:
        return False
    mem_dc = gdi32.CreateCompatibleDC(screen_dc)
    bitmap = gdi32.CreateCompatibleBitmap(screen_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bitmap)
    SRCCOPY = 0x00CC0020
    ok = gdi32.BitBlt(mem_dc, 0, 0, width, height, screen_dc, left, top, SRCCOPY)
    result = False
    if ok:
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
    gdi32.SelectObject(mem_dc, old)
    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(None, screen_dc)
    return result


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

    report = {'tree': str(tree), 'captures': [], 'errors': []}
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

        rect = wintypes.RECT()
        user32.GetWindowRect(wintypes.HWND(int(window.winId())), ctypes.byref(rect))
        left, top = int(rect.left), int(rect.top)
        width, height = int(rect.right - rect.left), int(rect.bottom - rect.top)
        report['window_rect'] = [left, top, width, height]
        base.log('desktop capture of ' + str((left, top, width, height)))
        desktop_path = out_dir / 'desktop_region.png'
        ok = capture_desktop_region(left, top, width, height, desktop_path)
        report['captures'].append({'kind': 'desktop_region', 'path': str(desktop_path), 'ok': bool(ok)})
        base.log('desktop capture ok=' + str(ok))

        grid = window.findChild(QWidget, 'view_grid')
        host = window.findChild(QWidget, 'canvas_view_host')
        for label, widget in (('view_grid', grid), ('canvas_view_host', host)):
            if widget is None:
                continue
            grect = wintypes.RECT()
            user32.GetWindowRect(wintypes.HWND(int(widget.winId())), ctypes.byref(rect))
            user32.GetWindowRect(wintypes.HWND(int(widget.winId())), ctypes.byref(grect))
            gx, gy = int(grect.left), int(grect.top)
            gw, gh = int(grect.right - grect.left), int(grect.bottom - grect.top)
            sub_path = out_dir / ('desktop_' + label + '.png')
            sub_ok = capture_desktop_region(gx, gy, gw, gh, sub_path)
            report['captures'].append({'kind': 'desktop_' + label, 'path': str(sub_path), 'ok': bool(sub_ok), 'rect': [gx, gy, gw, gh]})
            base.log(label + ' capture ok=' + str(sub_ok))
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

    path = out_dir / 'diag_screen_capture.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')
    for item in report['captures']:
        print(' capture', item)
    if report.get('errors'):
        print('ERRORS:', str(report['errors'][0])[-600:])
    print('REPORT:', path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
