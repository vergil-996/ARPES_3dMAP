"""绘制比例的真实数据验收：默认分支、世界长度、spacing、二维 aspect 与旋转条件。

用法：.venv/Scripts/python.exe scripts/validation/verify_drawing_ratio.py [data.npz] [--dialog]
默认读取 .local/data/WSe2_step.npz，输出 .local/outputs/drawing-ratio/。
--dialog 打开交互窗口，--screenshots 保存两种主题下的真实数据预览。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "windows" if sys.platform == "win32" else "xcb")
_SANDBOX = tempfile.TemporaryDirectory(prefix="bandscope-drawing-ratio-")
os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(Path(_SANDBOX.name) / "extensions")

from bandscope.kernel.bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

configure_qt_high_dpi()
configure_qt_plugin_path()

from PyQt5.QtCore import QSettings, Qt
from PyQt5.QtWidgets import QApplication

QSettings.setDefaultFormat(QSettings.IniFormat)
for _scope in (QSettings.UserScope, QSettings.SystemScope):
    QSettings.setPath(QSettings.IniFormat, _scope, _SANDBOX.name)

import numpy as np

from bandscope.core import drawing_ratio as ratio_model
from bandscope.core.analyzer_core import AnalyzerCore

DEFAULT_DATA = REPO_ROOT / ".local" / "data" / "WSe2_step.npz"
OUTPUT_DIR = REPO_ROOT / ".local" / "outputs" / "drawing-ratio"


def check(condition, message):
    if not condition:
        raise AssertionError(message)
    print(f"  ✓ {message}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("data", nargs="?", default=str(DEFAULT_DATA))
    parser.add_argument("--dialog", action="store_true", help="打开绘制比例窗口供人工复核")
    parser.add_argument("--screenshots", action="store_true", help="保存四维和三维预览截图")
    args = parser.parse_args()

    core = AnalyzerCore()
    success, info = core.load_npz(args.data)
    if not success:
        raise SystemExit(f"数据加载失败：{info}")

    print(f"数据：{args.data}")
    print(f"原始形状：{core.raw_data.shape}")

    default = ratio_model.source_default(core)
    print(f"默认分支：{default.branch}")
    for item in default.axes:
        print(f"  {item.axis}：单位={item.unit or '无'} 跨度={item.span:.6g} "
              f"物理依据={item.physical} 绘制长度={item.length:.6g}")

    print("检查默认规则：")
    if default.branch == ratio_model.BRANCH_PAIR_AVERAGE:
        check(
            abs(default.lengths[2] - 0.5 * (default.lengths[0] + default.lengths[1])) < 1e-9,
            "第三轴长度等于另外两轴的平均",
        )
    check(abs(max(default.lengths) - ratio_model.WORLD_SPAN) < 1e-9, "最长轴等于 200 世界单位")

    full_shape = tuple(int(size) for size in np.asarray(core.raw_data).shape[:3])
    spacing = ratio_model.source_spacing(core, full_shape)
    print(f"世界间距：{spacing}")
    check(
        all(abs(spacing[axis] * (full_shape[axis] - 1) - default.lengths[axis]) < 1e-6
            for axis in range(3) if full_shape[axis] > 1),
        "spacing × (N-1) 还原出世界长度",
    )

    print("检查二维 aspect：")
    for name, axis in (("XY", 2), ("XZ", 1), ("YZ", 0)):
        aspect = ratio_model.slice_aspect(axis, core.coords, default.lengths)
        print(f"  {name} aspect = {aspect:.6g}")
        check(aspect > 0.0, f"{name} aspect 为正")

    print("检查手动拉伸：")
    stretched = ratio_model.world_lengths(
        ratio_model.DrawingRatio(x=2.0), default.lengths
    )
    check(abs(stretched[0] - 2.0 * default.lengths[0]) < 1e-9, "X 倍率 2.0 使 X 长度加倍")
    check(
        not ratio_model.rotation_allowed(core.coord_units, ratio_model.DrawingRatio(x=2.0)),
        "X 单独拉伸后 2D 旋转被禁用",
    )
    check(
        ratio_model.rotation_allowed(core.coord_units, ratio_model.DrawingRatio()),
        "默认比例下 2D 旋转可用",
    )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    report = {
        "data": str(args.data),
        "branch": default.branch,
        "lengths": list(default.lengths),
        "spacing": list(spacing),
        "axes": [
            {"axis": item.axis, "unit": item.unit, "span": item.span,
             "physical": item.physical, "length": item.length}
            for item in default.axes
        ],
    }
    (OUTPUT_DIR / "report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"报告：{OUTPUT_DIR / 'report.json'}")

    if args.dialog or args.screenshots:
        app = QApplication.instance() or QApplication([])
        from PyQt5.QtTest import QTest
        from bandscope.builtin.data.drawing_ratio_dialog import DrawingRatioDialog
        from bandscope.builtin.data.ui_controller import DrawingRatioSourceAdapter
        from bandscope.ui import theme

        if args.screenshots:
            for scan, mode, size in ((True, "light", (1024, 760)), (False, "dark", (740, 560))):
                theme.set_theme(mode)
                data = np.asarray(core.raw_data)
                if data.ndim == 4 and not (scan and core.has_scan_axis):
                    data = data[..., 0]
                source = DrawingRatioSourceAdapter(
                    raw_data=data, coords=core.coords, coord_units=core.coord_units,
                    coord_sources=core.coord_sources, default_ratio=default,
                    source_name=Path(args.data).name, display_params={"colormap": "magma"},
                )
                dialog = DrawingRatioDialog(source)
                dialog.setAttribute(Qt.WA_DontShowOnScreen)
                dialog.resize(*size)
                dialog.show()
                app.processEvents()
                if dialog.scan_slider is not None:
                    dialog.scan_slider.set_indices(3, 6)
                if mode == "dark":
                    dialog.set_display_style({"colormap": "viridis"})
                    QTest.mouseClick(dialog.slice_views["XZ"], Qt.LeftButton)
                middle = dialog.slice_slider.selected_indices()[0]
                dialog.slice_slider.set_indices(middle - 4, middle + 4)
                check((dialog.scan_slider is not None) == (data.ndim == 4), "扫描轴按数据维度显示")
                QTest.qWait(150)
                path = OUTPUT_DIR / f"preview-{mode}.png"
                check(dialog.grab().save(str(path)), f"保存 {path}")
                dialog.reject()
                dialog.deleteLater()
                app.processEvents()

    if args.dialog:
        dialog = DrawingRatioDialog(core, ratio_model.DrawingRatio())
        dialog.show()
        print("已打开绘制比例窗口，点击切片后拖动右上角拉伸，拖动三维体旋转。")
        app.exec_()


if __name__ == "__main__":
    main()
