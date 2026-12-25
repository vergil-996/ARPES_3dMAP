# -*- coding: utf-8 -*-
"""Windows 原生窗口验收。运行 python -m scripts.validation.verify_analysis_toolbar。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[2]
LOG = "builtin.spectral_analysis:log_curve"
DERIVATIVE = "builtin.spectral_analysis:second_derivative"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("data", nargs="?", type=Path, default=ROOT / ".local/data/WSe2_step.npz")
    parser.add_argument("--scale", type=float, default=1.5)
    parser.add_argument("--output", type=Path, default=ROOT / ".local/outputs/analysis-toolbar")
    args = parser.parse_args()
    if not args.data.is_file():
        parser.error(f"找不到数据文件 {args.data}")
    output = args.output / f"scale-{args.scale:g}"
    output.mkdir(parents=True, exist_ok=True)
    os.environ.update(QT_QPA_PLATFORM="windows", QT_SCALE_FACTOR=str(args.scale), MPLBACKEND="Agg")
    from bandscope.kernel.bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

    configure_qt_high_dpi()
    configure_qt_plugin_path()
    from tests.support.environment import isolate_runtime

    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    from bandscope.kernel.lifecycle import KernelRuntime

    app = QApplication.instance() or QApplication(sys.argv[:1])
    with tempfile.TemporaryDirectory(dir=output) as folder:
        root = Path(folder)
        (root / "settings").mkdir()
        (root / "settings/builtin.data.json").write_text(
            json.dumps({"derived_root": str(root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=root)
        try:
            receipt = runtime.boot()
            if not receipt.ok:
                raise RuntimeError(receipt.to_dict())
            verify(app, runtime, output, args.data.resolve())
        finally:
            runtime.shutdown()
            app.processEvents()


def verify(app, runtime, output, path):
    from PyQt5.QtCore import QTimer, Qt
    from PyQt5.QtTest import QTest
    from PyQt5.QtWidgets import QInputDialog
    from bandscope.builtin.updates.service import LAST_CHECK_SETTING
    from bandscope.contracts.services import CORE_DATA, CORE_SHELL, CORE_WORKSPACE
    from bandscope.core.axis_interval import AxisInterval
    from bandscope.core.interval_binding import INTERVAL_KIND_TIME
    from bandscope.ui import theme

    updates = runtime.active_instance("builtin.updates").plugin.service
    updates._settings.setValue(LAST_CHECK_SETTING, datetime.now(timezone.utc).isoformat())
    shell = runtime.services.lookup(CORE_SHELL)
    ws = runtime.services.lookup(CORE_WORKSPACE)
    data = runtime.services.lookup(CORE_DATA)
    spectral = runtime.active_instance("builtin.spectral_analysis").plugin
    slicing = runtime.active_instance("builtin.slicing").plugin.runtime
    window = shell._ensure_window_raw()
    screen = app.primaryScreen().availableGeometry()
    window.resize(min(1440, screen.width() - 24), min(900, screen.height() - 64))
    window.show()
    QTest.qWait(800)
    host = window.slot_host("canvas.floating_toolbar")

    def check(name, expected):
        QTest.qWait(400)
        actual = [k for k in (DERIVATIVE, LOG) if host.entry_visible(k)]
        assert actual == ([expected] if expected else []), (name, actual)
        print(name, ws.active_page().page_kind, actual, flush=True)
        assert window.grab().save(str(output / f"{name}.png"))
        if expected:
            tool = host.widgets_for_item(expected)[0]
            assert tool.isVisible() and tool.isEnabled() and tool.accessibleName()
            assert window.floating_toolbar_overlay.grab().save(str(output / f"{name}-toolbar.png"))
            return tool

    def click(button):
        QTest.mouseClick(button, Qt.LeftButton)
        QTest.qWait(300)

    theme.set_theme("light")
    receipt = shell.execute_command("builtin.data.load_source", path=str(path))
    assert receipt.ok, receipt.message
    deadline = time.monotonic() + 45
    while ws.active_page() is None and time.monotonic() < deadline:
        QTest.qWait(100)
    home = ws.active_page()
    assert home and home.page_kind == "builtin:home"
    tool = check("home-light", DERIVATIVE)
    selected = []

    def cancel():
        dialog = app.activeModalWidget()
        if isinstance(dialog, QInputDialog):
            selected.append(dialog.textValue())
            dialog.reject()

    QTimer.singleShot(200, cancel)
    click(tool)
    assert selected and selected[0].startswith("E") and len(ws.list_pages()) == 1
    dos = spectral.runtime.create_energy_dos(home.page_id)
    assert dos.ok, dos.message
    click(check("dos-light", LOG))
    check("log-light", None)
    assert ws.active_page().parent_page_id == dos.page_id
    assert spectral.runtime.copy_curve(dos.page_id)["ok"]
    comparison = spectral.runtime.paste_curve(dos.page_id)
    assert comparison.ok, comparison.message
    theme.set_theme("dark")
    click(check("comparison-dark", LOG))
    check("log-dark", None)
    assert len(ws.active_page().provenance["params"]["overlay_curves"]) == 1
    for view in list(ws.list_views()):
        if view.page_id != home.page_id:
            assert ws.close_view(view.view_id).ok
    section = slicing.create_axis_slice((1,), source_page=home)[0]
    click(check("xz-dark", DERIVATIVE))
    check("xz-result", None)
    assert ws.active_page().parent_page_id == section.page_id
    bottom = window.slot_host("canvas.bottom_bar")
    assert bottom.entry_visible("anchor:bottom.axis_interval")
    xy = slicing.create_axis_slice((2,), source_page=home)[0]
    check("xy-dark", None)
    nx, ny = (len(axis.values) for axis in data.list_axes(home.source_id)[:2])
    created = slicing.generate_path_slice(
        source_page=ws.get_page(xy.page_id),
        nodes=[(nx // 4, ny // 2, "Γ"), (nx // 2, ny // 2, "K"), (nx // 2, 3 * ny // 4, "M")],
    )
    assert created.ok, created.message
    click(check("path-dark", DERIVATIVE))
    check("path-result", None)
    assert not bottom.entry_visible("anchor:bottom.axis_interval")
    assert bottom.entry_visible("anchor:bottom.timeline")
    result = ws.active_page()
    assert result.parent_page_id == created.page_id
    provider = spectral.provider(result.page_kind)
    binding = provider.interval_binding(result, data.list_axes(home.source_id), kind=INTERVAL_KIND_TIME)
    assert binding.editable
    space = binding.space
    timeline = bottom.widgets_for_item("anchor:bottom.timeline")[0]
    assert timeline.isVisible() and timeline.slider_time.isEnabled()
    previous = None
    for start, end in ((2, 2), (7, 7), (2, 7)):
        lo, hi = sorted((space.coords[start], space.coords[end]))
        interval = AxisInterval(space.minimum, space.maximum, low=lo, up=hi, locked=lo == hi, axis_key="delay")
        if start == end:
            timeline.slider_time.setValue(start)
        else:
            timeline.sync(space, interval)
        timeline.interval_committed.emit()
        QTest.qWait(250)
        current = ws.get_page(result.page_id)
        restored = provider.interval_binding(current, data.list_axes(home.source_id), kind=INTERVAL_KIND_TIME)
        assert restored.interval.to_indices(space.coords) == (start, end)
        snapshot = provider.compute_render_model(current, data, None)
        assert [a.role for a in snapshot.axes] == ["K", "E"]
        assert np.isfinite(snapshot.array).any()
        if previous is not None:
            assert not np.array_equal(previous, snapshot.array, equal_nan=True)
        previous = snapshot.array
    check("path-integrated", None)
    assert ws.set_view_zoomed(ws.active_view().view_id, True).ok
    check("path-focused", None)
    print("PASS", window.devicePixelRatioF(), output, flush=True)


if __name__ == "__main__":
    main()
