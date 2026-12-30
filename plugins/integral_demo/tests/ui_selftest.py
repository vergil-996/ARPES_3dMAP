# -*- coding: utf-8 -*-
"""integral_demo 离屏交互自测（QT_QPA_PLATFORM=offscreen）。"""
from __future__ import annotations

import os
import tempfile
import time

import numpy as np


PLUGIN_ID = "integral_demo"


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _process_events(app):
    from PyQt5.QtCore import QCoreApplication

    app.processEvents()
    QCoreApplication.sendPostedEvents(None)


def _make_synthetic_4d(path):
    nx, ny, ne, nt = 4, 3, 5, 4
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    np.savez(
        str(path),
        sample=data,
        kx=np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64),
        ky=np.array([-2.0, 0.0, 2.0], dtype=np.float64),
        E=np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64),
        time=np.array([0.0, 10.0, 25.0, 60.0], dtype=np.float64),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )


def _load_source(runtime):
    tmp = tempfile.mkdtemp(prefix="bandscope-integral-selftest-")
    path = os.path.join(tmp, "synthetic_4d.npz")
    _make_synthetic_4d(path)
    shell = runtime.services.lookup("core.shell")
    receipt = shell.execute_command("builtin.data.load_source", path=path, display_name="selftest-4d")
    result = getattr(receipt, "result", None)
    source_id = getattr(result, "source_id", None)
    assert source_id, ("数据加载失败", getattr(receipt, "message", ""), getattr(result, "message", ""))
    return str(source_id)


def _contribution(runtime, point, item_id):
    for item in runtime.extensions.contributions(point):
        if getattr(item, "item_id", None) == item_id:
            return item
    raise AssertionError(f"缺少贡献 {point}:{item_id}")


def run(driver):
    app = _ensure_app()
    runtime = driver.runtime
    instance = runtime.active_instance(PLUGIN_ID)
    assert instance is not None, "被测插件未激活"
    ctx = instance.context
    workspace = runtime.services.lookup("core.workspace")
    canvas = runtime.services.lookup("core.canvas")

    # 1) 加载合成 4D 并建立 3D 主页 + 2D 轴积分切片页
    source_id = _load_source(runtime)
    home = workspace.create_page("builtin:home", source_id=source_id, open_view=True, activate=True)
    assert home.ok and home.page_id and home.view_id, home
    slice_receipt = workspace.create_page(
        "builtin:axis_integral",
        source_id=source_id,
        parent_page_id=str(home.page_id),
        params={"source_page_id": str(home.page_id), "axis_index": 0},
        open_view=True,
        activate=True,
    )
    assert slice_receipt.ok and slice_receipt.page_id and slice_receipt.view_id, slice_receipt
    page_id = str(slice_receipt.page_id)
    view_id = str(slice_receipt.view_id)
    assert workspace.active_page().page_id == page_id
    assert view_id in canvas.attached_views()

    # 2) 卡片工厂真实创建并点击运行按钮，确认异步建结果页且不抢焦点
    slot_item = _contribution(runtime, "ui.slot", "integral_demo:card")
    card = slot_item.widget_factory(None, ctx)
    assert card is not None and card.objectName() == "integral_demo_card"
    pages_before = len(workspace.list_pages())
    views_before = len(workspace.list_views())
    active_before = workspace.active_page().page_id
    assert driver.click_widget("integral_demo_run_button"), "运行按钮未找到"
    deadline = time.monotonic() + 15.0
    pages = list(workspace.list_pages())
    while time.monotonic() < deadline:
        _process_events(app)
        pages = list(workspace.list_pages())
        if len(pages) > pages_before:
            break
        time.sleep(0.02)
    assert len(pages) == pages_before + 1, ("异步结果页未登记", [p.page_kind for p in pages])
    result_pages = [p for p in pages if p.page_kind == "builtin:generic_curve"]
    assert result_pages, "缺少 builtin:generic_curve 结果页"
    result_page = result_pages[-1]
    params = result_page.provenance.get("params") or {}
    base = params.get("base_curve") or {}
    assert base.get("x_data") and base.get("y_data") and len(base["x_data"]) == len(base["y_data"]), base
    assert (params.get("plugin_analysis") or {}).get("plugin_id") == PLUGIN_ID
    assert "integrated along" in base["label"], base["label"]
    assert workspace.active_page().page_id == active_before, "登记结果页抢走了焦点"
    assert len(workspace.list_views()) == views_before, "登记结果页不应打开新视图"

    # 3) 取消按钮与 2D/3D 指针交互
    assert card.btn_run.isEnabled() and not card.btn_cancel.isEnabled()
    assert driver.load_synthetic_data("2d") and driver.load_synthetic_data("3d")
    action2d = driver.dispatch_2d_pointer("selftest-floor-2d", "press", data_xy=(0.0, 0.0))
    action3d = driver.dispatch_3d_pointer("selftest-floor-3d", "press", viewport_xy=(0.5, 0.5))
    assert action2d == "pass_through" and action3d == "pass_through", (action2d, action3d)
    ws = driver.workspace()
    assert ws["plugin_active"] is True and ws["view_count"] >= 2, ws

    # 4) 记住的积分方向经热重载恢复
    combo = card.combo_axis
    index = combo.findData("y")
    assert index >= 0
    combo.setCurrentIndex(index)
    result = driver.trigger_hot_reload()
    assert result.get("ok"), result
    new_instance = runtime.active_instance(PLUGIN_ID)
    assert new_instance is not None and new_instance is not instance
    assert new_instance.plugin.last_axis == "y", new_instance.plugin.last_axis
    assert driver.overlays(view_id) == []

    # 5) 停用/卸载零残留
    report = driver.unload_plugin()
    assert report.get("ok") is True, report
    assert not report.get("residual_services") and not report.get("residual_contributions"), report
    assert not report.get("residual_subscribers"), report
    assert runtime.active_instance(PLUGIN_ID) is None
