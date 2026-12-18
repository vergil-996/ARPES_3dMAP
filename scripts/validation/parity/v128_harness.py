# -*- coding: utf-8 -*-
"""v1.28.0 (1.x) side of the BandScope parity measurement harness.

Usage:
    python scripts/validation/parity/v128_harness.py --out-dir <dir> \\
        [--tree <1.x root>] [--data <npz>] [--only op1,op2] \\
        [--max-samples 100] [--budget-sec 180]

Contract: see SPEC.md in this directory. In ONE native-window run
(QT_QPA_PLATFORM=windows, isolated QSettings/APPDATA/LOCALAPPDATA/TEMP/plugin roots)
this script:
  1. chdirs into the 1.x tree and puts it on sys.path BEFORE importing bandscope
     (the extracted v1.28.0 tree is read-only; 2.0 is never imported);
  2. builds My3DAnalyzer exactly like bandscope/app/startup.py (QApplication,
     application/organization names, APP_FEEDBACK_STYLE, My3DAnalyzer());
  3. drives the 13 operations from SPEC.md through the real UI controls
     (v128_ops.py) and writes report.json + window captures.

It never modifies product sources and never writes real user settings.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
import traceback
from pathlib import Path

# Approximate process launch timestamp for startup_first_frame: taken as early as
# possible, before importing PyQt5 / bandscope. Interpreter startup before this
# module is imported is NOT included (reported in the operation notes).
PROCESS_START_MS = time.perf_counter() * 1000.0

SCRIPT_ROOT = Path(__file__).resolve().parent          # scripts/validation/parity
REPO_ROOT = SCRIPT_ROOT.parents[2]                     # repository root
DEFAULT_TREE = REPO_ROOT / '.local' / 'refs' / 'v1.28.0'
DEFAULT_DATA = REPO_ROOT / '.local' / 'data' / 'WSe2_step.npz'


def log(message: str) -> None:
    print('[v128-harness] ' + str(message), flush=True)


def read_npz_shape(path: Path):
    """Read the first array shape from an .npz header without decompressing it."""
    try:
        import zipfile
        import numpy as np

        with zipfile.ZipFile(str(path)) as archive:
            names = [name for name in archive.namelist() if name.endswith('.npy')]
            if not names:
                return None
            with archive.open(names[0]) as fh:
                version = np.lib.format.read_magic(fh)
                if version == (1, 0):
                    shape, _fortran, _dtype = np.lib.format.read_array_header_1_0(fh)
                elif version == (2, 0):
                    shape, _fortran, _dtype = np.lib.format.read_array_header_2_0(fh)
                else:
                    return None
                return [int(v) for v in shape]
    except Exception:
        return None


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='BandScope v1.28.0 parity harness (1.x side)')
    parser.add_argument('--out-dir', type=Path, required=True, help='output directory for report.json + captures')
    parser.add_argument('--tree', type=Path, default=DEFAULT_TREE, help='1.x extracted tree root')
    parser.add_argument('--data', type=Path, default=DEFAULT_DATA, help='npz data file')
    parser.add_argument('--only', type=str, default='', help='comma separated operation ids (default: all 13)')
    parser.add_argument('--max-samples', type=int, default=100, help='target samples per operation (caps still apply)')
    parser.add_argument('--budget-sec', type=float, default=180.0, help='per-operation time budget in seconds')
    args = parser.parse_args(argv)

    tree = Path(args.tree).resolve()
    data_path = Path(args.data).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    captures_dir = out_dir / 'captures'
    captures_dir.mkdir(parents=True, exist_ok=True)

    if not (tree / 'bandscope' / 'app' / 'refactored_app.py').is_file():
        print('ERROR: --tree does not look like a BandScope 1.x tree: %s' % tree)
        return 2
    if not data_path.is_file():
        print('ERROR: --data file not found: %s' % data_path)
        return 2

    # ------------------------------------------------------------------
    # 1. Import bandscope strictly from the 1.x tree
    # ------------------------------------------------------------------
    os.chdir(str(tree))
    if str(tree) not in sys.path:
        sys.path.insert(0, str(tree))
    # Make sure no earlier bandscope module (e.g. from the 2.0 working tree) leaks in.
    for name in list(sys.modules):
        if name == 'bandscope' or name.startswith('bandscope.'):
            del sys.modules[name]
    script_dir = str(SCRIPT_ROOT)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)

    import _parity_common as common

    # ------------------------------------------------------------------
    # 2. Isolation (QSettings INI, LOCALAPPDATA/APPDATA/TEMP, plugin root, proxies)
    # ------------------------------------------------------------------
    paths = common.prepare_isolation(out_dir, 'windows')
    log('isolation root: %s' % paths['root'])

    from PyQt5.QtCore import QEvent, QObject, QSettings, Qt
    from PyQt5.QtGui import QIcon
    from PyQt5.QtWidgets import QApplication

    common.setup_qt_isolation(paths, QSettings)
    import v128_ops as ops_mod

    # 1.x Qt bootstrap (same order as bandscope/app/startup.py)
    from bandscope.app.qt_bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

    configure_qt_high_dpi()
    configure_qt_plugin_path()

    from bandscope.app_metadata import APP_NAME, APP_PUBLISHER, APP_VERSION

    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)
    app.setApplicationVersion(APP_VERSION)
    app.setOrganizationName(APP_PUBLISHER)
    from bandscope.app.startup import APP_FEEDBACK_STYLE

    app.setStyleSheet(APP_FEEDBACK_STYLE)

    import bandscope
    bpath = Path(bandscope.__file__).resolve()
    if tree not in bpath.parents:
        print('ERROR: bandscope imported from wrong tree: %s (expected under %s)' % (bpath, tree))
        return 3
    log('bandscope imported from %s' % bpath)

    # SiliconUI creates font-backed widgets while refactored_app is imported, so
    # import it only after QApplication exists (exact startup.py order).
    import bandscope.app.refactored_app as refactored_app
    import bandscope.ui.theme as theme

    report = common.report_skeleton(
        'v1.28.0',
        'v1.28.0 extracted read-only tree at %s (not a git repository)' % tree,
    )
    report_path = out_dir / 'report.json'

    def flush_report(name: str = 'report.json') -> Path:
        return common.write_report(out_dir, report, name)

    # ------------------------------------------------------------------
    # 3. Build the 1.x main window exactly like startup.py
    # ------------------------------------------------------------------
    class _PaintWatcher(QObject):
        def __init__(self):
            super().__init__()
            self.count = 0
            self.first_ms = None

        def eventFilter(self, obj, event):
            try:
                if event.type() == QEvent.Paint:
                    self.count += 1
                    if self.first_ms is None:
                        self.first_ms = common.now_ms()
            except Exception:
                pass
            return False

    window = None
    ops = None
    try:
        log('construct My3DAnalyzer')
        window = refactored_app.My3DAnalyzer()
        common.start_modal_watchdog(app, log)
        # 隔离环境无网络：1.x 启动 5 秒后的自动更新检查必然失败并弹出模态框
        # （updates/update_controller.py 的 _on_check_failed），会卡住测量脚本自己的等待循环。
        # 控制器读的是主窗口自己的 QSettings("ARPES", "ARPES_3dMAP")，在这里把最近检查时间
        # 写成当前时刻，使自动检查不到期；手动检查路径不受影响。
        from datetime import datetime as _dt, timezone as _tz

        try:
            window.settings.setValue(
                'updates/last_check_utc',
                _dt.now(_tz.utc).isoformat().replace('+00:00', 'Z'),
            )
            window.settings.sync()
        except Exception as exc:  # noqa: BLE001
            log('seed updates/last_check_utc failed: %r' % (exc,))
        icon_path = tree / 'assets' / 'app.ico'
        if icon_path.is_file():
            try:
                app.setWindowIcon(QIcon(str(icon_path)))
                window.setWindowIcon(QIcon(str(icon_path)))
            except Exception:
                pass
        watcher = _PaintWatcher()
        window.installEventFilter(watcher)

        window.showMaximized()
        window.raise_()
        window.activateWindow()

        # --- startup timestamps: visible (exposed) and first painted frame ---
        visible_ms = None
        paint_ms = None
        deadline = time.perf_counter() + 15.0

        def is_exposed() -> bool:
            if not window.isVisible():
                return False
            try:
                handle = window.windowHandle()
                if handle is not None and hasattr(handle, 'isExposed') and handle.isExposed():
                    return True
            except Exception:
                pass
            try:
                return bool(window.testAttribute(Qt.WA_Mapped))
            except Exception:
                return False

        def window_non_uniform() -> bool:
            try:
                image = window.grab().toImage()
                arr = ops_mod.qimage_to_array(image)
                if arr is None or arr.size == 0:
                    return False
                # sample a coarse grid to keep this cheap
                sample = arr[::max(1, arr.shape[0] // 24), ::max(1, arr.shape[1] // 32), :3]
                return int(sample.reshape(-1, 3).std(axis=0).max()) > 1.0
            except Exception:
                return False

        while time.perf_counter() < deadline:
            app.processEvents()
            if visible_ms is None and is_exposed():
                visible_ms = common.now_ms()
            if visible_ms is not None and paint_ms is None:
                if watcher.count > 0 and window_non_uniform():
                    paint_ms = common.now_ms()
                    break
            time.sleep(0.002)
        log('startup: visible=%s paint=%s watcher_paints=%d' % (visible_ms, paint_ms, watcher.count))
        common.pump(app, 1.0, step=0.01)
        foreground_ok = common.ensure_foreground(window)
        log('foreground window: %s' % foreground_ok)
        if not foreground_ok:
            report['errors'].append(
                'measured window is not the Windows foreground window; timings are invalid'
            )

        theme_name = ''
        try:
            theme_name = str(theme.current_theme())
        except Exception:
            theme_name = ''

        # parse --only
        if args.only.strip():
            chosen = [item.strip() for item in args.only.split(',') if item.strip()]
            unknown = [item for item in chosen if item not in ops_mod.OP_ORDER]
            if unknown:
                print('ERROR: unknown operation id(s): %s' % ', '.join(unknown))
                return 2
            selected = [op for op in ops_mod.OP_ORDER if op in chosen]
        else:
            selected = list(ops_mod.OP_ORDER)
        log('selected operations: %s' % ', '.join(selected))

        ops = ops_mod.V128Ops(
            app, window, out_dir, data_path, paths, report,
            config={'max_samples': args.max_samples, 'budget_sec': args.budget_sec},
        )
        ops.startup_info = {
            'process_start_ms': PROCESS_START_MS,
            'window_visible_ms': visible_ms,
            'first_paint_ms': paint_ms,
            'paint_events': watcher.count,
        }

        # initial evidence captures (window grabs only, never whole-screen)
        try:
            init_path = captures_dir / 'initial_window.png'
            pix = window.grab()
            if pix is not None and not pix.isNull() and pix.save(str(init_path)):
                common.add_screenshot(report, 'initial_window', init_path, 'window')
        except Exception as exc:
            report['errors'].append('initial window grab failed: %r' % (exc,))
        try:
            pw_path = captures_dir / 'initial_printwindow.png'
            image = ops_mod.win32_capture_image(int(window.winId()))
            if image is not None and image.save(str(pw_path)):
                common.add_screenshot(report, 'initial_printwindow', pw_path, 'window')
        except Exception as exc:
            report['errors'].append('initial PrintWindow failed: %r' % (exc,))

        # isolation verification (QSettings file + plugin root)
        iso_extra = {}
        try:
            settings_ini = str(QSettings().fileName())
            iso_extra['settings_ini'] = settings_ini
            iso_root = os.path.normcase(str(paths['root']))
            if not os.path.normcase(os.path.abspath(settings_ini)).startswith(iso_root):
                report['errors'].append('QSettings file escaped isolation: %s' % settings_ini)
        except Exception as exc:
            report['errors'].append('QSettings verification failed: %r' % (exc,))
        try:
            from bandscope.extensions.plugin_store import extension_root
            ext_root = str(extension_root())
            iso_extra['extension_root'] = ext_root
            iso_root = os.path.normcase(str(paths['root']))
            if not os.path.normcase(os.path.abspath(ext_root)).startswith(iso_root):
                report['errors'].append('extension_root escaped isolation: %s' % ext_root)
        except Exception as exc:
            report['errors'].append('extension_root verification failed: %r' % (exc,))

        # ------------------------------------------------------------------
        # 4. Prelude data load (untimed setup unless the load op is itself timed)
        # ------------------------------------------------------------------
        if 'load_file_to_first_frame' not in selected:
            had_show = '_show_message' in window.__dict__
            orig_show = window._show_message

            def _silent_show(*_a, **_k):
                return None

            window._show_message = _silent_show
            try:
                log('prelude: load data via window.load_data')
                if not ops.ensure_data_loaded():
                    report['errors'].append('prelude data load failed: %s' % data_path)
            finally:
                if had_show:
                    window._show_message = orig_show
                else:
                    try:
                        del window._show_message
                    except AttributeError:
                        pass
            log('prelude load done; raw shape=%s' % (
                list(getattr(window.core, 'raw_data', None).shape)
                if getattr(window.core, 'raw_data', None) is not None else None
            ))

        def current_data_shape():
            try:
                raw = getattr(window.core, 'raw_data', None)
                if raw is not None:
                    return [int(v) for v in raw.shape]
            except Exception:
                pass
            return read_npz_shape(data_path)

        def build_environment() -> dict:
            extra = {
                'data_shape': current_data_shape(),
                'theme': theme_name,
                'tree': str(tree),
                'layout': 'v1.28.0 monolith (My3DAnalyzer)',
                'ui_framework': 'PyQt5',
                'isolation_root': str(paths['root']),
                'harness': 'v128_harness.py',
                'auto_update_check': 'disabled in isolated profile (updates/last_check_utc seeded)',
            }
            extra.update(iso_extra)
            block = common.environment_block(
                app, window, data_path, current_data_shape(), extra=extra
            )
            block['version_label'] = 'v' + str(APP_VERSION)
            return block

        report['environment'] = build_environment()
        flush_report()
        log('environment: qt=%s window=%s dpr=%s' % (
            report['environment'].get('qt_platform'),
            report['environment'].get('window'),
            report['environment'].get('device_pixel_ratio'),
        ))

        # ------------------------------------------------------------------
        # 5. Run operations (in canonical SPEC order), writing report after each
        # ------------------------------------------------------------------
        for op_id in selected:
            entry = ops.run_operation(op_id)
            report['operations'].append(entry)
            for _op, tb in ops.errors:
                if tb not in report['errors']:
                    report['errors'].append('%s: %s' % (_op, tb))
            ops.errors.clear()
            flush_report()

        # refresh environment at the end (window geometry may differ after ops)
        report['environment'] = build_environment()
        for _op, tb in ops.errors:
            if tb not in report['errors']:
                report['errors'].append('%s: %s' % (_op, tb))
        ops.errors.clear()
        flush_report()
        log('report written: %s' % report_path)
    except Exception:
        tb = traceback.format_exc()
        report['errors'].append(tb)
        try:
            if window is not None:
                report['environment'] = report.get('environment') or {}
            flush_report()
        except Exception:
            pass
        log('fatal exception: ' + tb[-800:])
        return 1
    finally:
        log('shutdown')
        try:
            if window is not None:
                window.close()
                common.pump(app, 0.4, step=0.02)
        except Exception:
            pass
        try:
            if 'report' in dir():
                flush_report()
        except Exception:
            pass
    log('done')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
