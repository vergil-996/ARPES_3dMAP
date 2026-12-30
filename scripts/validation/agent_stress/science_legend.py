"""Re-render a completed synthetic comparison and inspect its own native Qt window."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import time

import numpy as np


def run(source, output):
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtCore import Qt
    from PyQt5.QtWidgets import QApplication
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
    from bandscope.exporting.plugin_result_figures import render_curve_group_figure
    from bandscope.exporting.publication_models import OutputOptions

    report = json.loads(source.read_text(encoding="utf8"))
    assert report["case"] == "02"
    page = next(p for p in report["pages"] if p["kind"] == "builtin:generic_curves")
    data = page["params"]["curves"]
    app = QApplication.instance() or QApplication([])
    assert app.platformName() == "windows"
    output.mkdir(exist_ok=False, parents=True)
    checks = []
    for suffix, label in (("", "actual"), (" · integrated energy window", "long")):
        curves = [dict(x=np.array(c["x_data"]), y=np.array(c["y_data"]), label=c["label"]+suffix)
                  for c in data["series"]]
        payload = dict(title=page["title"], xlabel=data["xlabel"], ylabel=data["ylabel"],
                       x=curves[0]["x"], curves=curves)
        for native in (False, True):
            options = OutputOptions(width_mm=180, height_mm=120, dpi=130) if native else OutputOptions()
            figure = render_curve_group_figure(payload, options)
            canvas = FigureCanvasQTAgg(figure) if native else FigureCanvasAgg(figure)
            try:
                target = output / (label + ("-qt.png" if native else "-export.png"))
                if native:
                    canvas.setWindowFlags(Qt.Tool | Qt.WindowDoesNotAcceptFocus)
                    canvas.setAttribute(Qt.WA_ShowWithoutActivating)
                    canvas.show()
                    deadline = time.monotonic()+2
                    while not canvas.windowHandle().isExposed() and time.monotonic() < deadline:
                        app.processEvents()
                    assert canvas.windowHandle().isExposed()
                    canvas.draw()
                    app.processEvents()
                    assert canvas.grab().save(str(target))
                else:
                    canvas.print_png(str(target))
                axes = figure.axes[0]
                legend = axes.get_legend()
                box = legend.get_window_extent(canvas.get_renderer())
                covered = []
                for line in axes.get_lines():
                    xy = line.get_xydata()
                    if box.contains(*line.get_transform().transform(xy[np.nanargmax(xy[:, 1])])):
                        covered.append(line.get_label())
                checks.append(dict(file=target.name, qt=native, legend=box.bounds, covered=covered,
                                   labels=len(legend.get_texts()), clipped=not (
                                       figure.bbox.contains(*box.min) and figure.bbox.contains(*box.max))))
            finally:
                if native:
                    canvas.close()
                    app.processEvents()
                figure.clear()
    (output / "check.json").write_text(json.dumps(checks, ensure_ascii=False, indent=2), encoding="utf8")
    assert all(i["labels"] == 6 and not i["covered"] and not i["clipped"] for i in checks), checks


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    run(args.source, args.output)
