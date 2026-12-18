# -*- coding: utf-8 -*-
"""Capture each window's OWN device context (no focus stealing, works while occluded).

Qt's window.grab() and PrintWindow can both omit native OpenGL child windows, and a
desktop capture is useless when another application covers BandScope. Reading the
window DC with BitBlt shows what that window actually holds, without bringing it to
the foreground.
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
SRCCOPY = 0x00CC0020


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


def capture_window_dc(hwnd: int, path: Path) -> dict:
    from PyQt5.QtGui import QImage

    rect = wintypes.RECT()
    if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return {'ok': False, 'reason': 'GetWindowRect failed'}
    width = int(rect.right - rect.left)
    height = int(rect.bottom - rect.top)
    if width <= 0 or height <= 0:
        return {'ok': False, 'reason': 'empty rect'}
    window_dc = user32.GetWindowDC(wintypes.HWND(hwnd))
    if not window_dc:
        return {'ok': False, 'reason': 'GetWindowDC failed'}
    mem_dc = gdi32.CreateCompatibleDC(window_dc)
    bitmap = gdi32.CreateCompatibleBitmap(window_dc, width, height)
    old = gdi32.SelectObject(mem_dc, bitmap)
    ok = gdi32.BitBlt(mem_dc, 0, 0, width, height, window_dc, 0, 0, SRCCOPY)
    result = {'ok': False, 'blt': bool(ok), 'size': [width, height]}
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
            result['ok'] = bool(image.save(str(path)))
            # crude content probe: count distinct colours in a coarse grid
            try:
                colours = set()
                step_x = max(1, width // 60)
                step_y = max(1, height // 40)
                for yy in range(0, height, step_y):
                    for xx in range(0, width, step_x):
                        index = (yy * width + xx) * 4
                        colours.add(bytes(buffer[index:index + 3]))
                result['distinct_colours_sampled'] = len(colours)
            except Exception as exc:  # noqa: BLE001
                result['probe_error'] = repr(exc)
    gdi32.SelectObject(mem_dc, old)
    gdi32.DeleteObject(bitmap)
    gdi32.DeleteDC(mem_dc)
    user32.ReleaseDC(wintypes.HWND(hwnd), window_dc)
    result['path'] = str(path)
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

        attached = getattr(canvas, '_views', {}).get(view_id) if view_id else None
        surface = getattr(attached, 'surface', None) if attached is not None else None
        if surface is None and attached is not None:
            surface = getattr(getattr(attached, 'controller', None), 'surface', None)
        plotter = getattr(surface, 'plotter', None) if surface is not None else None

        targets = [
            ('main_window', window),
            ('view_grid', window.findChild(QWidget, 'view_grid')),
            ('view_cell_body', window.findChild(QWidget, 'view_cell_body')),
            ('canvas_view_host', window.findChild(QWidget, 'canvas_view_host')),
            ('canvas_3d_view', window.findChild(QWidget, 'canvas_3d_view')),
            ('plotter', plotter),
        ]
        for label, widget in targets:
            if widget is None:
                report['captures'].append({'label': label, 'missing': True})
                continue
            entry = {'label': label, 'object': str(widget.objectName())}
            try:
                entry.update(capture_window_dc(int(widget.winId()), out_dir / ('windc_' + label + '.png')))
            except Exception as exc:  # noqa: BLE001
                entry['error'] = repr(exc)
            report['captures'].append(entry)
            base.log(label + ' ' + json.dumps({k: v for k, v in entry.items() if k != 'path'}, ensure_ascii=False))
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

    path = out_dir / 'diag_window_dc.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')
    for item in report['captures']:
        print(' capture', json.dumps({k: v for k, v in item.items() if k != 'path'}, ensure_ascii=False))
    if report.get('errors'):
        print('ERRORS:', str(report['errors'][0])[-600:])
    print('REPORT:', path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
