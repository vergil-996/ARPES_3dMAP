"""用 WSe₂ 的 0 fs 帧离屏验收 1D 视图导出，保存主画布、导出窗口与实际文件供复核。

在仓库根目录隔离临时目录后运行 python -m scripts.validation.verify_curve_view_export。
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np

from tests.integration._parity_flow_support import (
    REPO_ROOT, boot_flow_runtime, ensure_app, find_widget, load_source_via_command, make_home,
    process_events, show_window, view_snapshot_page, wait_until,
)
from PyQt5.QtCore import QPoint, QPointF, Qt
from PyQt5.QtGui import QFontDatabase, QImage, QWheelEvent
from PyQt5.QtWidgets import QFileDialog

from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE
from bandscope.exporting import publication_export
from bandscope.ui.theme import apply_app_font

LONG_LABEL = (
    "WSe₂ 0 fs 样本的全动量范围积分曲线，横轴为未定标能量索引，"
    "纵轴为各动量点的光电子强度之和。当前视图保留了滚轮放大及非等比缩放后显示的局部峰和谷。"
)


def _open_dos(app, runtime, source, root):
    # WSe₂ 的 E 是索引轴，原样保留。只载入一帧，避免把完整四维原件复制到临时目录。
    path = root / "WSe2_0fs.npz"
    with np.load(source) as data:
        index = int(np.flatnonzero(data["time"] == 0)[0])
        frame = data["sample"][..., index].copy()
        np.savez(path, sample=frame, kx=data["kx"], ky=data["ky"],
                 axis_order=data["axis_order"][:3], axis_mapping_version=data["axis_mapping_version"])
    source_id = load_source_via_command(runtime, path, display_name="WSe₂ 0 fs", auto_open=False)
    workspace = runtime.services.lookup(CORE_WORKSPACE)
    home = make_home(workspace, source_id, title="WSe₂ 0 fs", open_view=False, activate=False)
    spectral = runtime.active_instance("builtin.spectral_analysis").plugin.runtime
    receipt = spectral.create_energy_dos(home.page_id, open_view=False, activate=False)
    if not receipt.ok:
        raise RuntimeError(receipt.message)
    # Energy-DOS 缺省标签为 eV，样本并未定标，因此在打开曲线前标明是索引。
    curve = workspace.get_page(receipt.page_id).provenance["params"]["base_curve"]
    edit = workspace.update_page_params(
        receipt.page_id, {"base_curve": dict(curve, xlabel="Energy index")}, recompute=False
    )
    if not edit.ok:
        raise RuntimeError(edit.message)
    opened = workspace.open_page_in_new_view(receipt.page_id)
    if not opened.ok:
        raise RuntimeError(opened.message)
    canvas = runtime.services.lookup(CORE_CANVAS)

    def ready():
        _, surface, _ = view_snapshot_page(canvas, receipt.page_id)
        return surface is not None and bool(surface.ax.lines)

    if not wait_until(ready, app=app):
        raise RuntimeError("未渲染 Energy-DOS 曲线")
    _, surface, view_id = view_snapshot_page(canvas, receipt.page_id)
    np.testing.assert_allclose(surface.ax.lines[0].get_ydata(), np.nansum(frame, axis=(0, 1), dtype=float))
    return canvas, surface, view_id


def _zoom(app, canvas, surface, view_id):
    widget, ax = surface.canvas, surface.ax
    if not canvas.set_curve_zoom_ratio(view_id, 1.35, 1.0):
        raise RuntimeError("无法设置非等比缩放")
    process_events(app)
    # 在偏离中心的位置滚动三格，保留第一个峰，排除第二个峰。
    x, y = ax.transAxes.transform((0.89, 0.98))
    scale = widget.devicePixelRatioF()
    pos = QPointF(x / scale, widget.height() - y / scale)
    for _ in range(3):
        event = QWheelEvent(pos, widget.mapToGlobal(pos.toPoint()), QPoint(), QPoint(0, 120),
                            120, Qt.Vertical, Qt.NoButton, Qt.NoModifier, Qt.NoScrollPhase)
        app.sendEvent(widget, event)
        process_events(app)
    state = canvas.curve_zoom_snapshot(view_id)
    np.testing.assert_allclose(state["effective"], np.array([1.35, 1.0]) * 1.25 ** 3)
    return state


def _measure(ax):
    return {"xlim": ax.get_xlim(), "ylim": ax.get_ylim(),
            "width_over_height": ax.bbox.width / ax.bbox.height}


def _preview(app, dialog, folder, mode):
    if not wait_until(lambda: not dialog._debounce.isActive() and dialog._pool.activeThreadCount() == 0,
                      app=app, timeout=45):
        raise RuntimeError("等待图像预览超时")
    process_events(app)
    if not dialog.grab().save(str(folder / f"{mode}-dialog.png")):
        raise OSError("保存窗口截图失败")
    status = dialog.status_label.text()
    if not dialog.btn_export.isEnabled() or "预览失败" in status:
        raise RuntimeError(status)
    return status


def _export(dialog, path):
    result = {}
    save = publication_export.save_figure

    def inspect(fig, filename, options):
        ax = fig.axes[0]
        result.update(_measure(ax), canvas_mm=(fig.get_size_inches() * 25.4).tolist())
        legend = ax.get_legend()
        if legend is not None:
            box = legend.get_window_extent(fig.canvas.get_renderer())
            if fig.bbox.contains(*box.min) and fig.bbox.contains(*box.max):
                result["legend"] = legend.get_texts()[0].get_text()
        save(fig, filename, options)

    with patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "PNG (*.png)")), \
            patch.object(dialog, "show_message") as error, patch.object(dialog, "toast_success"), \
            patch.object(publication_export, "save_figure", inspect):
        dialog.btn_export.click()
    if error.called or not result:
        raise RuntimeError(f"图片未保存：{error.call_args}")
    if not result.get("legend"):
        raise AssertionError("图例丢失或越界")
    np.testing.assert_allclose(result["canvas_mm"][0], 89.0)
    image = QImage(str(path))
    result["pixels"] = [image.width(), image.height()]
    np.testing.assert_allclose(result["pixels"], np.array(result["canvas_mm"]) / 25.4 * 300, atol=1)
    return result


def _edit(dialog, target, name, value):
    field, _ = dialog.curve_editor.fields[target, name]
    field.setText(value)
    field.editingFinished.emit()


def _validate(app, runtime, source, root, output):
    show_window(runtime, width=1400, height=900)
    canvas, surface, view_id = _open_dos(app, runtime, source, root)
    report = {"source": source.name, "zoom": _zoom(app, canvas, surface, view_id)}
    screen = report["screen"] = _measure(surface.ax)
    if not surface.canvas.grab().save(str(output / "canvas.png")):
        raise OSError("保存画布截图失败")
    button = find_widget("export_toolbar_button")
    button.click()
    dialog = button._publication_dialog
    try:
        if dialog.settings_tabs.currentIndex() != 0 or dialog.combo_curve_range.currentData() != "current":
            raise AssertionError("首次打开导出应显示导出设置和当前视图")
        _preview(app, dialog, output, "default")
        dialog.settings_tabs.setCurrentIndex(1)
        process_events(app)
        if not dialog.grab().save(str(output / "editor-dialog.png")):
            raise OSError("保存编辑窗口截图失败")
        dialog.settings_tabs.setCurrentIndex(0)
        dialog.chk_view_recipe.setChecked(False)
        dialog.combo_dpi.setCurrentText("300")
        dialog.combo_format.setCurrentIndex(dialog.combo_format.findData("png"))
        modes = dialog.combo_curve_range
        for mode in ("current", "full", "custom", "long"):
            modes.setCurrentIndex(modes.findData("current" if mode == "long" else mode))
            if mode == "custom":
                _edit(dialog, "figure", "xlim", "115, 165")
                _edit(dialog, "figure", "ylim", "50000, 130000")
            if mode == "long":
                dialog.settings_tabs.setCurrentIndex(1)
                _edit(dialog, "curve", "label", LONG_LABEL)
                dialog.settings_tabs.setCurrentIndex(0)
            status = _preview(app, dialog, output, mode)
            result = report[mode] = _export(dialog, output / f"{mode}.png")
            result["status"] = status
            np.testing.assert_allclose(result["width_over_height"], screen["width_over_height"], rtol=0.001)
            if mode in ("current", "long"):
                for key in ("xlim", "ylim"):
                    np.testing.assert_allclose(result[key], screen[key])
                if mode == "long" and "".join(LONG_LABEL.split()) != "".join(result["legend"].split()):
                    raise AssertionError("长图例文字不完整")
            elif mode == "custom":
                np.testing.assert_allclose(result["xlim"], [115, 165])
                np.testing.assert_allclose(result["ylim"], [50000, 130000])
            else:
                for key, values in zip(("xlim", "ylim"), surface.ax.lines[0].get_data()):
                    low, high = result[key]
                    if low > np.nanmin(values) or high < np.nanmax(values):
                        raise AssertionError("完整曲线仍有数据落在坐标框之外")
        for key in ("xlim", "ylim"):
            np.testing.assert_allclose(_measure(surface.ax)[key], screen[key])
    finally:
        dialog.close()
        dialog._pool.waitForDone()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=REPO_ROOT / ".local/data/WSe2_step.npz")
    parser.add_argument("--output", type=Path, default=REPO_ROOT / ".local/outputs/curve-export-check/visual")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    app = ensure_app()
    # Windows 的 offscreen 后端可能没有任何字体，导致窗口截图中只剩空白控件。
    if os.name == "nt" and not QFontDatabase().families():
        fonts = Path(os.environ["WINDIR"]) / "Fonts"
        for name in ("segoeui.ttf", "segoeuib.ttf", "msyh.ttc", "msyhbd.ttc"):
            QFontDatabase.addApplicationFont(str(fonts / name))
    apply_app_font()
    # 离屏窗口不启动联网更新检查。
    with patch.dict(os.environ, BANDSCOPE_SMOKE="1"), TemporaryDirectory(prefix="curve-visual-") as tmp:
        runtime, boot = boot_flow_runtime(Path(tmp))
        try:
            if not boot.ok:
                raise RuntimeError(boot.to_dict())
            report = _validate(app, runtime, args.source, Path(tmp), args.output)
        finally:
            runtime.shutdown()
            process_events(app)
    (args.output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已保存导出窗口、图片和尺寸记录至 {args.output}")


if __name__ == "__main__":
    main()
