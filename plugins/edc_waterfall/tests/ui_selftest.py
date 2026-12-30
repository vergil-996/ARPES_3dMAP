# -*- coding: utf-8 -*-
"""edc_waterfall 离屏交互自测（QT_QPA_PLATFORM=offscreen）。"""
from __future__ import annotations

import os
import tempfile

import numpy as np


PLUGIN_ID = "edc_waterfall"
PAGE_KIND = "edc_waterfall:waterfall"


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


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
    tmp = tempfile.mkdtemp(prefix="bandscope-edc-selftest-")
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
        if getattr(item, "item_id", None) == item_id or getattr(item, "page_id", None) == item_id:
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
    export_service = runtime.services.lookup("core.export")

    # 1) 合成数据 -> 3D 主页 -> X 积分二维页（含 k/E 轴）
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
    slice_page_id = str(slice_receipt.page_id)
    slice_view_id = str(slice_receipt.view_id)
    snapshot = canvas.capture_view_snapshot(slice_view_id)
    assert snapshot is not None and snapshot.kind.value == "2d" and len(snapshot.axes) >= 2, snapshot

    # 2) 右键分析动作触发：创建自定义 EDC 瀑布图页
    action_contrib = _contribution(runtime, "ui.slot", "edc_waterfall:create_action")
    action = action_contrib.action_factory(ctx)
    assert action is not None and action.objectName() == "edc_waterfall:create_action"
    language = ctx.get_service("kernel.i18n", required=False)
    expected = language.tr("EDC瀑布图", scope=PLUGIN_ID) if language is not None else "EDC瀑布图"
    assert action.text() == expected, (action.text(), expected)
    action.trigger()
    pages = list(workspace.list_pages())
    waterfall_pages = [p for p in pages if p.page_kind == PAGE_KIND]
    assert waterfall_pages, [p.page_kind for p in pages]
    waterfall_page = waterfall_pages[-1]
    waterfall_page_id = str(waterfall_page.page_id)
    params = waterfall_page.provenance.get("params") or {}
    assert params.get("curves") and params.get("k") and params.get("energy"), list(params)
    waterfall_view_id = ""
    for view in workspace.list_views():
        if str(view.page_id or "") == waterfall_page_id:
            waterfall_view_id = str(view.view_id)
            break
    assert waterfall_view_id, "EDC 瀑布图页未挂载到视图"
    assert waterfall_view_id in canvas.attached_views()

    # 3) 页面按钮点击触发参数更新（offset_step 1.2 -> 1.8 -> 1.2）
    assert driver.click_widget("edc_waterfall_offset_button"), "切换偏移按钮未找到"
    updated = workspace.get_page(waterfall_page_id)
    assert abs(float((updated.provenance.get("params") or {}).get("offset_step", 0)) - 1.8) < 1e-9
    assert driver.click_widget("edc_waterfall_offset_button")
    updated = workspace.get_page(waterfall_page_id)
    assert abs(float((updated.provenance.get("params") or {}).get("offset_step", 0)) - 1.2) < 1e-9

    # 4) 导出走页型声明
    out_dir = tempfile.mkdtemp(prefix="bandscope-edc-export-")
    npz_path = os.path.join(out_dir, "waterfall.npz")
    good = export_service.export_page(waterfall_page_id, "npz", npz_path)
    assert good.ok and os.path.isfile(npz_path) and os.path.getsize(npz_path) > 0, good
    bad = export_service.export_page(waterfall_page_id, "png", os.path.join(out_dir, "waterfall.png"))
    assert not bad.ok and bad.code == "unsupported_format", bad

    # 5) 设置页贡献与热重载恢复
    settings_spec = _contribution(runtime, "ext.settings_pages", "edc_waterfall:settings")
    settings_page = settings_spec.factory(None, ctx)
    assert settings_page is not None and settings_page.objectName() == "edc_waterfall_settings_page"
    settings_page.panel.combo_mode.setCurrentIndex(settings_page.panel.combo_mode.findData("manual"))
    settings_page.panel.box_step.setValue(0.25)
    plugin = instance.plugin
    assert plugin.runtime.settings["k_step_mode"] == "manual" and abs(plugin.runtime.settings["k_step"] - 0.25) < 1e-9
    reload_result = driver.trigger_hot_reload()
    assert reload_result.get("ok"), reload_result
    new_instance = runtime.active_instance(PLUGIN_ID)
    assert new_instance is not None and new_instance is not instance
    assert abs(new_instance.plugin.runtime.settings["k_step"] - 0.25) < 1e-9
    real_kinds = [
        getattr(item, "page_kind", None)
        for item in runtime.extensions.contributions("ext.page_types")
        if not getattr(item, "is_missing_plugin_placeholder", False)
    ]
    assert PAGE_KIND in real_kinds, real_kinds

    # 6) 指针交互与叠加层清洁
    assert driver.load_synthetic_data("2d") and driver.load_synthetic_data("3d")
    action2d = driver.dispatch_2d_pointer("selftest-floor-2d", "press", data_xy=(0.0, 0.0))
    action3d = driver.dispatch_3d_pointer("selftest-floor-3d", "press", viewport_xy=(0.5, 0.5))
    assert action2d == "pass_through" and action3d == "pass_through", (action2d, action3d)
    assert driver.overlays(slice_view_id) == [] and driver.overlays(waterfall_view_id) == []

    # 7) 停用/卸载零残留 + 缺失插件页面占位（导出返回 plugin_provider_missing）
    report = driver.unload_plugin()
    assert report.get("ok") is True, report
    assert not report.get("residual_services") and not report.get("residual_contributions"), report
    assert not report.get("residual_subscribers"), report
    assert runtime.active_instance(PLUGIN_ID) is None
    still_there = workspace.get_page(waterfall_page_id)
    assert still_there is not None and still_there.page_kind == PAGE_KIND
    missing = export_service.export_page(waterfall_page_id, "npz", os.path.join(out_dir, "after-unload.npz"))
    assert not missing.ok and missing.code == "plugin_provider_missing", missing
