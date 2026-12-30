"""Inspect a synthetic drift receipt in a real, non-activating Windows tool panel."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import tempfile
import time


def run(out):
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication, QTableWidget
    from bandscope.builtin.agent.dialog import AgentDialog
    from bandscope.kernel.lifecycle import KernelRuntime
    from .science_live import setup

    app = QApplication.instance() or QApplication([])
    assert app.platformName() == "windows"
    out.mkdir(exist_ok=False, parents=True)
    checks = []
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        kernel = KernelRuntime(data_root=root / "host", load_external_plugins=False)
        try:
            boot = kernel.boot()
            assert boot.ok and boot.healthy
            runtime = kernel.active_instance("builtin.agent").plugin.runtime
            runtime.set_authorization_level("auto")
            session = runtime.active_session()
            sample = setup(app, kernel, root, "03", False, seed=71)[5]
            runtime.toggle_source(session.id, sample["source"], True)
            args = dict(operation="scan_peaks", page_id=sample["page"], regions=[{"id": "区域 A", "ranges": {}}],
                        drift=dict(statistic="median", baseline_before=0, unit="meV", time_unit="fs"))
            result = runtime.execute_tool("measure", args, session_id=session.id)
            assert result["ok"] and result["drift_table"]["rows"][-1][3:] == [None, 0, 1]
            panel = AgentDialog._tool_details({"name": "measure", "args": args, "result": result})
            try:
                panel.setWindowFlags(Qt.Tool | Qt.WindowDoesNotAcceptFocus)
                panel.setAttribute(Qt.WA_ShowWithoutActivating)
                panel.resize(375, 520)
                panel.show()
                deadline = time.monotonic()+2
                while not panel.windowHandle().isExposed() and time.monotonic() < deadline:
                    app.processEvents()
                assert panel.windowHandle().isExposed()
                table = panel.findChild(QTableWidget, "agent_drift_table")
                for width in (375, 286):
                    panel.resize(width, 520)
                    app.processEvents()
                    path = out / f"drift-{width}.png"
                    assert panel.grab().save(str(path))
                    checks.append(dict(width=panel.width(), scale=panel.devicePixelRatioF(), rows=table.rowCount(),
                                       horizontal=table.horizontalScrollBar().maximum(),
                                       vertical=table.verticalScrollBar().maximum(), file=path.name))
            finally:
                panel.close()
                app.processEvents()
        finally:
            kernel.shutdown()
    (out / "check.json").write_text(json.dumps(checks, indent=2), encoding="utf8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    run(parser.parse_args().output)
