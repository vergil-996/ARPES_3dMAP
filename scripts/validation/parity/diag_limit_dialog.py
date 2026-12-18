# -*- coding: utf-8 -*-
"""Check whether the view-limit modal dialog is safe in a real (native) window.

Runs with QT_QPA_PLATFORM=windows, shows the shell window WITHOUT activating it
(WA_ShowWithoutActivating, so the user's foreground window is not disturbed), then
triggers the view-limit notice path and reports whether it survives.
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

SCRIPT_ROOT = Path(__file__).resolve().parent
if str(SCRIPT_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPT_ROOT))

import diag_3d_view as base  # noqa: E402


def main() -> int:
    tree = base.DEFAULT_TREE
    os.chdir(str(tree))
    if str(tree) not in sys.path:
        sys.path.insert(0, str(tree))
    out_dir = SCRIPT_ROOT.parents[2] / '.local' / 'outputs' / 'parity' / 'limit-dialog-probe'
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = base.prepare_isolation(out_dir)

    from PyQt5.QtCore import QSettings, Qt
    from PyQt5.QtWidgets import QApplication, QMessageBox, QWidget

    base.setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    report = {'platform': str(app.platformName()), 'steps': []}

    from bandscope.contracts.services import CORE_SHELL, CORE_WORKSPACE
    from bandscope.kernel.lifecycle import KernelRuntime

    runtime = KernelRuntime(data_root=paths['data_root'])
    runtime.boot()
    shell = runtime.services.lookup(CORE_SHELL)
    workspace = runtime.services.lookup(CORE_WORKSPACE)
    window = shell._ensure_window_raw()
    window.setAttribute(Qt.WA_ShowWithoutActivating, True)
    window.show()
    base.pump(app, 1.0)
    report['steps'].append('window shown')

    grid = window.findChild(QWidget, 'view_grid')
    report['grid'] = None if grid is None else str(grid.objectName())
    try:
        box = QMessageBox(grid)
        box.setIcon(QMessageBox.Warning)
        box.setWindowTitle('无法新增视图')
        box.setText('探测：模态提示框在原生窗口里是否安全')
        box.setModal(True)
        box.setAttribute(Qt.WA_DeleteOnClose, True)
        box.show()
        base.pump(app, 1.0)
        report['steps'].append('message box shown')
        box.close()
        base.pump(app, 0.5)
        report['steps'].append('message box closed')
        report['ok'] = True
    except Exception as exc:  # noqa: BLE001
        report['ok'] = False
        report['error'] = repr(exc)
    finally:
        try:
            window.close()
            base.pump(app, 0.5)
        except Exception:  # noqa: BLE001
            pass
        try:
            runtime.shutdown()
        except Exception:  # noqa: BLE001
            pass

    path = out_dir / 'limit-dialog-probe.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + chr(10), encoding='utf-8')
    print('REPORT:', path)
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
