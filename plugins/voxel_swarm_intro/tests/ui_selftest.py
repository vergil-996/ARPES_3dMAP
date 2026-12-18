# -*- coding: utf-8 -*-
"""voxel_swarm_intro 离屏交互自测（QT_QPA_PLATFORM=offscreen）。

事件全部由真实内置画布自动发出（创建 3D 视图 -> canvas.volume_loaded，
裁剪 / 取消裁剪 -> canvas.volume_transition，页面迁移到另一视图 ->
canvas.volume_migration），自测不再手动 publish 任何 canvas.* 事件。
断言只读取插件自身运行时公开状态（active_runs / run_summaries）与
OverlayLayerHandle.items() 契约方法，不访问宿主私有字段。
"""
from __future__ import annotations

import os
import tempfile

import numpy as np

from bandscope.contracts.canvas import ParticleCloud3D
from bandscope.contracts.errors import ContractError


PLUGIN_ID = "voxel_swarm_intro"
# 合成 4D 轴为 kx=[-1.6,-0.4,0.4,1.6]、ky=[-2,0,2]、E=[1.6..-1.6]；
# 裁剪范围保留 3x3x3 子体，既有离场体素也有重新吸入体素。
CROP_REGION = {
    "view": "3d",
    "axes": ("X", "Y", "E"),
    "bounds": (-0.4, 1.6, -2.0, 2.0, -0.8, 0.8),
    "operation": "crop",
}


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
    tmp = tempfile.mkdtemp(prefix="bandscope-swarm-selftest-")
    path = os.path.join(tmp, "synthetic_4d.npz")
    _make_synthetic_4d(path)
    shell = runtime.services.lookup("core.shell")
    # 本自测自己建两个主页视图并逐条断言入场运行数，因此关闭「加载后自动建主页」
    # （1.x 行为恢复后 shell 命令默认 auto_open=True，会多出一个主页视图与一次 intro）。
    receipt = shell.execute_command(
        "builtin.data.load_source", path=path, display_name="selftest-4d", auto_open=False
    )
    result = getattr(receipt, "result", None)
    source_id = getattr(result, "source_id", None)
    assert getattr(receipt, "ok", False) and getattr(result, "ok", False) and source_id, (
        "数据加载失败",
        getattr(receipt, "message", ""),
        getattr(result, "message", ""),
    )
    return str(source_id)


def _layer_items(layer):
    """经 OverlayLayerHandle 契约读取当前图元；已释放句柄视为已清理。"""
    assert layer is not None, "活动运行缺少叠加层句柄"
    try:
        return list(layer.items())
    except ContractError:
        return []


def _assert_cloud(run, *, require_landing=False):
    """校验活动运行持有的粒子云形状与样式，返回句柄供后续清理断言。"""
    items = _layer_items(run.layer)
    assert len(items) == 1 and isinstance(items[0], ParticleCloud3D), items
    cloud = items[0]
    positions = np.asarray(cloud.positions)
    assert positions.ndim == 2 and positions.shape[1] == 3 and positions.shape[0] > 0, positions.shape
    count = int(positions.shape[0])
    assert count == int(run.state.targets.shape[0]), (count, run.state.targets.shape)
    assert cloud.alpha is not None and np.asarray(cloud.alpha).shape == (count,)
    assert cloud.scalars is not None and np.asarray(cloud.scalars).shape == (count,)
    if require_landing:
        assert cloud.landing is not None and np.asarray(cloud.landing).shape == positions.shape
    return run.layer


def run(driver):
    app = _ensure_app()
    runtime = driver.runtime
    instance = runtime.active_instance(PLUGIN_ID)
    assert instance is not None, "被测插件未激活"
    ctx = instance.context
    workspace = runtime.services.lookup("core.workspace")
    canvas = runtime.services.lookup("core.canvas")
    data = runtime.services.lookup("core.data")
    plugin = instance.plugin
    rt = plugin.runtime
    assert rt is not None

    # 1) 两个 3D 主页视图：真实画布首次渲染每个视图都会自动发 canvas.volume_loaded
    source_id = _load_source(runtime)
    view_ids = []
    page_ids = []
    for index in range(2):
        receipt = workspace.create_page("builtin:home", source_id=source_id, open_view=True, activate=True)
        assert receipt.ok and receipt.page_id and receipt.view_id, receipt
        view_ids.append(str(receipt.view_id))
        page_ids.append(str(receipt.page_id))
        runs = list(rt.active_runs)
        assert len(runs) == index + 1, rt.run_summaries()
        assert all(item.kind == "intro" for item in runs), rt.run_summaries()
    attached_views = set(canvas.attached_views())
    assert set(view_ids) <= attached_views, attached_views
    source_id = workspace.active_source_id()
    source_before = np.asarray(data.capture_view_data(page_id=page_ids[0], scope="source_raw").array).copy()
    view1, view2 = view_ids

    # 2) 单视图入场播放与清理：两个视图的 intro 同时推进、成对收尾
    summaries = rt.run_summaries()
    assert len(rt.active_runs) == 2, summaries
    assert sorted(item["kind"] for item in summaries) == ["intro", "intro"], summaries
    assert {item["view_id"] for item in summaries} == {view1, view2}, summaries
    intro_layers = {}
    initial_frames = {}
    for run in rt.active_runs:
        point_count = int(run.state.targets.shape[0])
        assert point_count > 0, rt.run_summaries()
        intro_layers[run.view_id] = _assert_cloud(run, require_landing=True)
        initial_frames[run.view_id] = int(run.frame_count)
    duration = float(rt.params.duration)
    rt.step_animations(duration * 0.5)
    assert len(rt.active_runs) == 2, rt.run_summaries()
    for run in rt.active_runs:
        assert run.kind == "intro" and run.progress > 0.0
        assert run.frame_count >= initial_frames[run.view_id] + 1
        _assert_cloud(run, require_landing=True)
    rt.step_animations(duration)
    assert rt.active_runs == () and rt.run_summaries() == []
    for layer in intro_layers.values():
        assert _layer_items(layer) == []

    # 3) 裁剪退场与取消裁剪吸回：经 workspace.update_page_params 驱动真实画布事件
    cropped = workspace.update_page_params(page_ids[0], {"crop_regions": [dict(CROP_REGION)]}, recompute=True)
    assert getattr(cropped, "ok", False), cropped
    exit_runs = list(rt.active_runs)
    assert len(exit_runs) == 1 and exit_runs[0].kind == "exit", rt.run_summaries()
    assert exit_runs[0].view_id == view1, rt.run_summaries()
    exit_layer = _assert_cloud(exit_runs[0])
    rt.step_animations(float(rt.params.exit_duration) + 0.1)
    assert rt.active_runs == () and _layer_items(exit_layer) == []

    uncropped = workspace.update_page_params(page_ids[0], {"crop_regions": []}, recompute=True)
    assert getattr(uncropped, "ok", False), uncropped
    enter_runs = list(rt.active_runs)
    assert len(enter_runs) == 1 and enter_runs[0].kind == "enter", rt.run_summaries()
    assert enter_runs[0].view_id == view1, rt.run_summaries()
    enter_layer = _assert_cloud(enter_runs[0], require_landing=True)
    rt.step_animations(duration + 0.1)
    assert rt.active_runs == () and _layer_items(enter_layer) == []

    # 4) 多视图定向迁移：派生裁剪子页在新视图首帧，真实画布自动发成对 migrate_out / migrate_in。
    #    同一页面已不能同时绑定两个视图（G1-029 恢复的 1.x 不变量），迁移改由派生页触发。
    child = workspace.create_page(
        "builtin:home",
        source_id=source_id,
        parent_page_id=page_ids[0],
        params={"crop_regions": [dict(CROP_REGION)]},
        title="迁移子页",
        open_view=True,
        activate=True,
    )
    assert child.ok and child.view_id, child
    target_view = str(child.view_id)
    assert target_view != view1, (target_view, view1)
    migration_runs = list(rt.active_runs)
    assert len(migration_runs) == 2, rt.run_summaries()
    migration_by_kind = {run.kind: run for run in migration_runs}
    assert set(migration_by_kind) == {"migrate_out", "migrate_in"}, rt.run_summaries()
    assert migration_by_kind["migrate_out"].view_id == view1, rt.run_summaries()
    assert migration_by_kind["migrate_in"].view_id == target_view, rt.run_summaries()
    migration_layers = [
        _assert_cloud(migration_by_kind["migrate_out"]),
        _assert_cloud(migration_by_kind["migrate_in"], require_landing=True),
    ]
    rt.step_animations(0.3)
    assert len(rt.active_runs) == 2
    rt.step_animations(float(rt.params.exit_duration) + 0.1)
    assert rt.active_runs == () and rt.run_summaries() == []
    for layer in migration_layers:
        assert _layer_items(layer) == []
    source_after = np.asarray(data.capture_view_data(page_id=page_ids[0], scope="source_raw").array)
    assert np.array_equal(source_before, source_after), "原始强度数组被修改"

    # 5) 设置页控件真实点击/滑动
    settings_spec = None
    for item in runtime.extensions.contributions("ext.settings_pages"):
        if getattr(item, "page_id", None) == "voxel_swarm_intro:settings":
            settings_spec = item
            break
    assert settings_spec is not None
    settings_page = settings_spec.factory(None, ctx)
    assert settings_page is not None and settings_page.objectName() == "voxel_swarm_settings_page"
    assert driver.set_control_value("swarm_slider_magnet", 30), "磁力滑块未找到"
    assert abs(float(rt.params.magnet) - 3.0) < 1e-6, rt.params.magnet
    assert driver.click_widget("swarm_reset_button"), "恢复默认按钮未找到"
    assert abs(float(rt.params.magnet) - 2.4) < 1e-6, rt.params.magnet

    # 6) 2D/3D 指针交互、热重载恢复参数并重建事件订阅
    assert driver.load_synthetic_data("2d") and driver.load_synthetic_data("3d")
    action2d = driver.dispatch_2d_pointer("selftest-floor-2d", "press", data_xy=(0.0, 0.0))
    action3d = driver.dispatch_3d_pointer("selftest-floor-3d", "press", viewport_xy=(0.5, 0.5))
    assert action2d == "pass_through" and action3d == "pass_through", (action2d, action3d)
    assert driver.set_control_value("swarm_slider_magnet", 30)
    reload_result = driver.trigger_hot_reload()
    assert reload_result.get("ok"), reload_result
    new_instance = runtime.active_instance(PLUGIN_ID)
    assert new_instance is not None and new_instance is not instance
    new_rt = new_instance.plugin.runtime
    assert new_rt is not None
    assert abs(float(new_rt.params.magnet) - 3.0) < 1e-6, new_rt.params.magnet
    # 热重载后的新实例必须已重新订阅画布事件：新建 3D 主页会由真实画布自动触发 intro
    reloaded = workspace.create_page("builtin:home", source_id=source_id, open_view=True, activate=True)
    assert reloaded.ok and reloaded.page_id and reloaded.view_id, reloaded
    reloaded_view = str(reloaded.view_id)
    assert reloaded_view in canvas.attached_views()
    reload_runs = list(new_rt.active_runs)
    assert len(reload_runs) == 1, new_rt.run_summaries()
    assert reload_runs[0].kind == "intro" and reload_runs[0].view_id == reloaded_view, new_rt.run_summaries()
    reload_layer = _assert_cloud(reload_runs[0], require_landing=True)
    new_rt.step_animations(float(new_rt.params.duration) + 0.1)
    assert new_rt.active_runs == () and _layer_items(reload_layer) == []
    ws = driver.workspace()
    assert ws["plugin_active"] is True and ws["view_count"] >= 3, ws

    # 7) 播放中卸载零残留且无幽灵叠加层：先触发真实裁剪让图层处于活动状态，再卸载
    cropped_again = workspace.update_page_params(
        reloaded.page_id, {"crop_regions": [dict(CROP_REGION)]}, recompute=True
    )
    assert getattr(cropped_again, "ok", False), cropped_again
    unloading_runs = list(new_rt.active_runs)
    assert len(unloading_runs) == 1 and unloading_runs[0].kind == "exit", new_rt.run_summaries()
    unload_layer = _assert_cloud(unloading_runs[0])
    report = driver.unload_plugin()
    assert report.get("ok") is True, report
    assert not report.get("residual_services") and not report.get("residual_contributions"), report
    assert not report.get("residual_subscribers"), report
    assert runtime.active_instance(PLUGIN_ID) is None
    assert new_rt.active_runs == () and new_rt.run_summaries() == []
    assert _layer_items(unload_layer) == []
