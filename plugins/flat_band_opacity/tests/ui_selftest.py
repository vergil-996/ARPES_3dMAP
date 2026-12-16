# -*- coding: utf-8 -*-
"""flat_band_opacity 离屏交互自测（QT_QPA_PLATFORM=offscreen）。"""
from __future__ import annotations

import os
import tempfile

import numpy as np


PLUGIN_ID = "flat_band_opacity"


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def _make_synthetic_4d(path):
    nx, ny, ne, nt = 4, 3, 5, 4
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    kx = np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)
    ky = np.array([-2.0, 0.0, 2.0], dtype=np.float64)
    energy = np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64)
    scan = np.array([0.0, 10.0, 25.0, 60.0], dtype=np.float64)
    np.savez(
        str(path),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        time=scan,
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )


def _load_source(runtime):
    tmp = tempfile.mkdtemp(prefix="bandscope-flat-selftest-")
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
        if getattr(item, "item_id", None) == item_id or getattr(item, "hook_id", None) == item_id:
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

    # 1) 3D 视图 + 卡片工厂真实创建、按钮点击与滑块驱动
    source_id = _load_source(runtime)
    page_receipt = workspace.create_page(
        "builtin:home", source_id=source_id, open_view=True, activate=True
    )
    assert page_receipt.ok and page_receipt.page_id and page_receipt.view_id, page_receipt
    page_id = str(page_receipt.page_id)
    view_id = str(page_receipt.view_id)
    assert view_id in canvas.attached_views()

    slot_item = _contribution(runtime, "ui.slot", "flat_band_opacity:card")
    card = slot_item.widget_factory(None, ctx)
    assert card is not None and card.objectName() == "flat_band_card"
    assert driver.click_widget("flat_band_add_button"), "添加平带按钮未找到"
    plugin = instance.plugin
    rt = plugin.runtime
    assert rt is not None and len(rt.state.bands) == 1
    assert driver.set_control_value("flat_band_background_slider", 55), "背景滑块未找到"
    assert abs(rt.state.background - 0.55) < 1e-6, rt.state.background
    page = workspace.get_page(page_id)
    params = page.provenance.get("params") or {}
    stored = params.get("flat_band_opacity") or {}
    assert len(stored.get("bands") or []) == 1, stored
    assert abs(float(stored.get("background", -1)) - 0.55) < 1e-6, stored

    # 2) 钩子只读性：返回与能量轴等长的倍率且不改原始数据
    hook = _contribution(runtime, "ext.volume_display_hooks", "flat_band_opacity.energy_opacity")
    before = np.asarray(workspace and runtime.services.lookup("core.data").capture_view_data(page_id=page_id, scope="page_raw").array).copy()
    energy = np.linspace(-1.0, 1.0, 9)
    multiplier = hook.energy_opacity_multiplier(energy.copy(), (float(energy.min()), float(energy.max())))
    assert multiplier is None or np.asarray(multiplier).shape == energy.shape
    after = np.asarray(runtime.services.lookup("core.data").capture_view_data(page_id=page_id, scope="page_raw").array)
    assert np.array_equal(before, after), "原始强度数组被修改"

    # 3) 2D/3D 指针交互与视图断言
    assert driver.load_synthetic_data("2d") and driver.load_synthetic_data("3d")
    action2d = driver.dispatch_2d_pointer("selftest-floor-2d", "press", data_xy=(0.0, 0.0))
    action3d = driver.dispatch_3d_pointer("selftest-floor-3d", "press", viewport_xy=(0.5, 0.5))
    assert action2d == "pass_through" and action3d == "pass_through", (action2d, action3d)
    ws = driver.workspace()
    assert ws["view_count"] >= 1 and ws["plugin_active"] is True, ws

    # 4) 热重载恢复状态与页面参数
    result = driver.trigger_hot_reload()
    assert result.get("ok"), result
    new_instance = runtime.active_instance(PLUGIN_ID)
    assert new_instance is not None and new_instance is not instance
    new_rt = new_instance.plugin.runtime
    assert new_rt is not None and len(new_rt.state.bands) == 1, new_rt.state.to_state() if new_rt else None
    assert abs(new_rt.state.background - 0.55) < 1e-6, new_rt.state.background
    assert driver.overlays(view_id) == [], driver.overlays(view_id)

    # 5) 停用/卸载零残留
    report = driver.unload_plugin()
    assert report.get("ok") is True, report
    assert not report.get("residual_services") and not report.get("residual_contributions"), report
    assert not report.get("residual_subscribers"), report
    assert runtime.active_instance(PLUGIN_ID) is None
