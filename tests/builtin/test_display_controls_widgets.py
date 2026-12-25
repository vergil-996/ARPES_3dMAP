# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 槽位控件与旧行为等价回归（离屏、合成数据）。"""
from __future__ import annotations

import math
import unittest

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.display_controls import entry as display_entry
from bandscope.builtin.display_controls.entry import STATE_SERVICE_ID, DisplayControlsPlugin
from bandscope.contracts.services import CORE_SHELL
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.axis_interval import AxisSpace
from bandscope.core.opacity_curve import evaluate_opacity_curve
from bandscope.processing.local_enhancement import cumulative_counts, cumulative_histogram
from tests.builtin.test_display_controls_support import (
    ensure_app,
    make_harness_kernel,
    process_events,
)


class _WidgetCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = make_harness_kernel()
        self.instance = self.kernel.activate(
            DisplayControlsPlugin(),
            plugin_id="builtin.display_controls",
            version="2.0.0",
        )
        self.ctx = self.instance.context
        self.state = self.ctx.get_service(STATE_SERVICE_ID)
        self.parent = QWidget()

    def tearDown(self):
        try:
            self.parent.close()
            self.parent.deleteLater()
            process_events(self.app)
            self.kernel.shutdown()
        finally:
            process_events(self.app)


class DisplayControlsFactoryTests(_WidgetCase):
    def test_factories_resolve_state_service_and_set_stable_object_names(self):
        cases = (
            (display_entry.create_camera_card, "display_card_camera"),
            (display_entry.create_levels_card, "display_card_levels"),
            (display_entry.create_opacity_card, "display_card_opacity"),
            (display_entry.create_axis_interval_bar, "display_bottom_axis_interval"),
            (display_entry.create_timeline_bar, "display_bottom_timeline"),
            (display_entry.create_rotation_dial, "display_tool_rotation"),
        )
        created = []
        for factory, expected_name in cases:
            with self.subTest(factory=factory.__name__):
                widget = factory(self.parent, self.ctx)
                self.assertIsInstance(widget, QWidget)
                self.assertEqual(widget.objectName(), expected_name)
                created.append(widget)
        # 工厂把控件真正接入了共享状态服务（而不是各建一份孤立状态）。
        camera = created[0]
        levels = created[1]
        self.state.set_active("view-x", "page-x")
        camera_pose = self.state.set_camera_pose("view-x", {"azimuth": 12.0})
        self.assertAlmostEqual(camera.current_pose().azimuth, 12.0)
        self.assertAlmostEqual(camera_pose["azimuth"], 12.0)
        levels.levels_editor.black.setValue(15)
        self.assertEqual(self.state.display_style("page-x")["levels"][0], 15.0)


class CameraCardTests(_WidgetCase):
    def test_field_commit_preserves_other_exact_values_and_state_syncs_panel(self):
        self.state.set_active("view-1", "page-1")
        self.state.set_camera_pose(
            "view-1",
            {"azimuth": 30.0, "elevation": 20.0, "roll": 10.0, "distance": 123.456789},
        )
        card = display_entry.create_camera_card(self.parent, self.ctx)
        pose = card.current_pose()
        self.assertAlmostEqual(pose.azimuth, 30.0)
        self.assertAlmostEqual(pose.elevation, 20.0)
        self.assertAlmostEqual(pose.roll, 10.0)
        self.assertAlmostEqual(pose.distance, 123.46, places=2)

        commits = []
        card.pose_changed.connect(lambda pose, field: commits.append((pose, field)))
        card.edit_field("azimuth", 75.0)
        self.assertEqual(commits[-1][1], "azimuth")
        stored = self.state.camera_pose("view-1")
        self.assertAlmostEqual(stored["azimuth"], 75.0)
        # 未改动的字段沿用状态里的精确值，不受输入框两位小数显示舍入反写。
        self.assertEqual(stored["elevation"], 20.0)
        self.assertEqual(stored["roll"], 10.0)
        self.assertEqual(stored["distance"], 123.456789)

        self.state.set_camera_pose("view-1", {"distance": 321.5})
        self.assertAlmostEqual(card.current_pose().distance, 321.5)
        self.assertAlmostEqual(card.current_pose().azimuth, 75.0)

        # 焦点切换后卡片跟随新的活动视图。
        self.state.set_active("view-2", "page-2")
        self.assertAlmostEqual(card.current_pose().azimuth, 45.0)


class LevelsCardTests(_WidgetCase):
    def test_cumulative_histogram_and_levels_updates(self):
        self.state.set_active("view-1", "page-1")
        card = display_entry.create_levels_card(self.parent, self.ctx)
        values = np.concatenate([np.linspace(-1.0, 1.0, 101, dtype=np.float64), [np.nan]])
        histogram = card.refresh_statistics(array=values)
        expected = cumulative_histogram(values)
        self.assertEqual(histogram["total"], 101)
        self.assertEqual(int(histogram["total"]), 101)
        np.testing.assert_array_equal(histogram["counts"], expected["counts"])
        np.testing.assert_array_equal(histogram["thresholds"], expected["thresholds"])
        np.testing.assert_array_equal(
            histogram["counts"], cumulative_counts(values, histogram["thresholds"])
        )
        self.assertIs(card.levels_editor._histogram, histogram)
        self.assertEqual(histogram["data_range"], (-1.0, 1.0))

        changes = []
        card.style_changed.connect(lambda: changes.append("style"))
        card.levels_editor.black.setValue(20)
        card.levels_editor.gray.setValue(65)
        self.assertEqual(self.state.display_style("page-1")["levels"], (20.0, 65.0, 100.0))
        self.assertEqual(len(changes), 2)

        # 状态更新时控件静默回读（不产生回环写入）。
        before = len(changes)
        self.state.set_levels("page-1", 5, 45, 95)
        self.assertEqual(card.levels_editor.black.value(), 5)
        self.assertEqual(card.levels_editor.gray.value(), 45)
        self.assertEqual(card.levels_editor.white.value(), 95)
        self.assertEqual(len(changes), before)

    def test_color_band_clipping_and_colormap_selection(self):
        self.state.set_active("view-1", "page-1")
        card = display_entry.create_levels_card(self.parent, self.ctx)
        self.assertEqual(card.get_selected_cmap(), "magma")
        self.assertEqual(card.get_colormap_range(), (0.0, 1.0))

        card.colormap_range_editor.cmap_low.setValue(150)
        card.colormap_range_editor.cmap_high.setValue(850)
        self.assertEqual(self.state.display_style("page-1")["colormap_range"], (0.15, 0.85))

        self.assertTrue(card.colormap_selector.set_colormap("plasma", notify=True))
        self.assertEqual(self.state.colormap("page-1"), "plasma")
        self.assertEqual(card.get_selected_cmap(), "plasma")
        # 改色带不重置色带截断。
        self.assertEqual(self.state.display_style("page-1")["colormap_range"], (0.15, 0.85))
        self.assertEqual(card.colormap_range_editor._cmap, "plasma")

        # 反向/越界范围在状态层归一为升序并夹紧，再静默同步回控件。
        self.state.set_colormap_range("page-1", 0.9, 0.1)
        self.assertEqual(self.state.display_style("page-1")["colormap_range"], (0.1, 0.9))
        self.assertEqual(card.colormap_range_editor.cmap_low.value(), 100)
        self.assertEqual(card.colormap_range_editor.cmap_high.value(), 900)
        self.state.set_colormap("page-1", "viridis")
        self.assertEqual(card.get_selected_cmap(), "viridis")


class ColormapAllViewsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def _build_env(self):
        import copy
        from types import SimpleNamespace

        from bandscope.builtin.display_controls.state import DisplayControlsService
        from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE, EXT_PAGE_TYPES

        pages = {
            "p-3d": SimpleNamespace(
                page_id="p-3d",
                page_kind="fake:3d",
                source_id="src-1",
                provenance={"params": {"colormap": "magma", "display_style": {"levels": (10.0, 40.0, 90.0), "colormap_range": (0.1, 0.9)}}},
            ),
            "p-2d": SimpleNamespace(
                page_id="p-2d",
                page_kind="fake:2d",
                source_id="src-1",
                provenance={"params": {"colormap": "viridis", "display_style": {"levels": (20.0, 50.0, 80.0), "colormap_range": (0.2, 0.8)}}},
            ),
            "p-dyn-2d": SimpleNamespace(
                page_id="p-dyn-2d",
                page_kind="fake:dynamic",
                source_id="src-1",
                provenance={"params": {"colormap": "plasma"}},
            ),
            "p-same": SimpleNamespace(
                page_id="p-same",
                page_kind="fake:2d",
                source_id="src-1",
                provenance={"params": {"colormap": "coolwarm"}},
            ),
            "p-1d": SimpleNamespace(
                page_id="p-1d",
                page_kind="fake:1d",
                source_id="src-1",
                provenance={"params": {"colormap": "magma"}},
            ),
            "p-custom": SimpleNamespace(
                page_id="p-custom",
                page_kind="fake:custom",
                source_id="src-1",
                provenance={"params": {"colormap": "magma"}},
            ),
            "p-closed": SimpleNamespace(
                page_id="p-closed",
                page_kind="fake:2d",
                source_id="src-1",
                provenance={"params": {"colormap": "magma"}},
            ),
        }
        views = [
            SimpleNamespace(view_id="v-3d-a", page_id="p-3d"),
            SimpleNamespace(view_id="v-3d-b", page_id="p-3d"),
            SimpleNamespace(view_id="v-2d", page_id="p-2d"),
            SimpleNamespace(view_id="v-dyn", page_id="p-dyn-2d"),
            SimpleNamespace(view_id="v-same", page_id="p-same"),
            SimpleNamespace(view_id="v-1d", page_id="p-1d"),
            SimpleNamespace(view_id="v-custom", page_id="p-custom"),
            SimpleNamespace(view_id="v-empty", page_id=None),
        ]

        class _Workspace:
            def __init__(self):
                self.param_writes = []

            def list_views(self):
                return tuple(views)

            def get_page(self, page_id):
                return pages.get(str(page_id))

            def update_page_params(self, page_id, params, *, recompute=True):
                self.param_writes.append((str(page_id), copy.deepcopy(dict(params)), bool(recompute)))
                page = pages.get(str(page_id))
                if page is not None:
                    page.provenance.setdefault("params", {}).update(copy.deepcopy(dict(params)))
                return SimpleNamespace(ok=True, code="ok", message="updated")

        class _Canvas:
            def __init__(self):
                self.refreshes = []

            def request_refresh(self, view_id, **kwargs):
                self.refreshes.append((str(view_id), dict(kwargs)))
                return {"ok": True}

        class _DynamicProvider:
            page_kind = "fake:dynamic"
            surface_kind = "custom_widget"

            def surface_kind_for(self, _page):
                return "2d"

        providers = (
            SimpleNamespace(page_kind="fake:3d", surface_kind="3d"),
            SimpleNamespace(page_kind="fake:2d", surface_kind="2d"),
            _DynamicProvider(),
            SimpleNamespace(page_kind="fake:1d", surface_kind="1d"),
            SimpleNamespace(page_kind="fake:custom", surface_kind="custom_widget"),
        )
        workspace = _Workspace()
        canvas = _Canvas()

        class _Ctx:
            def get_service(self, service_id, *, required=False):
                if service_id == CORE_WORKSPACE:
                    return workspace
                if service_id == CORE_CANVAS:
                    return canvas
                if required:
                    raise KeyError(service_id)
                return None

            def contributions(self, ext_point):
                if ext_point == EXT_PAGE_TYPES:
                    return providers
                return ()

            def publish(self, _topic, _payload):
                return None

        service = DisplayControlsService(_Ctx(), plugin_id="builtin.display_controls")
        self.addCleanup(service.close)
        service.set_active("v-3d-a", "p-3d")
        service.load_page_state("p-3d", pages["p-3d"].provenance["params"], view_id="v-3d-a")
        service.load_page_state("p-2d", pages["p-2d"].provenance["params"], view_id="v-2d")
        service.load_page_state("p-dyn-2d", pages["p-dyn-2d"].provenance["params"], view_id="v-dyn")
        service.load_page_state("p-same", pages["p-same"].provenance["params"], view_id="v-same")
        service.load_page_state("p-1d", pages["p-1d"].provenance["params"], view_id="v-1d")
        service.load_page_state("p-custom", pages["p-custom"].provenance["params"], view_id="v-custom")
        return service, workspace, canvas, pages

    def test_levels_card_colormap_switch_applies_to_all_colormap_views_only(self):
        service, workspace, canvas, pages = self._build_env()
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        from bandscope.builtin.display_controls.widgets import LevelsCard

        card = LevelsCard(parent, service=service)
        card.bind_page("p-3d")
        self.assertIn("所有使用色带的视图", card.colormap_selector.toolTip())

        self.assertTrue(card.colormap_selector.set_colormap("coolwarm", notify=True))

        written_pages = [pid for pid, _params, _recompute in workspace.param_writes]
        self.assertEqual(written_pages, ["p-3d", "p-2d", "p-dyn-2d"])
        for _pid, params, recompute in workspace.param_writes:
            self.assertEqual(params, {"colormap": "coolwarm"})
            self.assertFalse(recompute)

        refreshed_views = [vid for vid, _kwargs in canvas.refreshes]
        self.assertEqual(refreshed_views, ["v-3d-a", "v-3d-b", "v-2d", "v-dyn"])
        for _vid, kwargs in canvas.refreshes:
            self.assertEqual(kwargs.get("cause"), "colormap")
            self.assertEqual(kwargs.get("quality"), "exact")
            self.assertTrue(kwargs.get("display_only"))

        # 非色带视图与未打开页面保持原样。
        self.assertEqual(pages["p-1d"].provenance["params"]["colormap"], "magma")
        self.assertEqual(pages["p-custom"].provenance["params"]["colormap"], "magma")
        self.assertEqual(pages["p-closed"].provenance["params"]["colormap"], "magma")
        self.assertEqual(service.colormap("p-3d"), "coolwarm")
        self.assertEqual(service.colormap("p-2d"), "coolwarm")
        self.assertEqual(service.colormap("p-dyn-2d"), "coolwarm")
        self.assertEqual(service.colormap("p-same"), "coolwarm")

        # 各视图自身色阶与输出区间不受影响。
        self.assertEqual(service.display_style("p-3d")["levels"], (10.0, 40.0, 90.0))
        self.assertEqual(service.display_style("p-3d")["colormap_range"], (0.1, 0.9))
        self.assertEqual(service.display_style("p-2d")["levels"], (20.0, 50.0, 80.0))
        self.assertEqual(service.display_style("p-2d")["colormap_range"], (0.2, 0.8))

        # 显式单页 API set_colormap 仍保持按页隔离（供 Agent / 配方使用）。
        workspace.param_writes.clear()
        service.set_colormap("p-2d", "inferno")
        self.assertEqual([pid for pid, _, _ in workspace.param_writes], ["p-2d"])
        self.assertEqual(service.colormap("p-3d"), "coolwarm")
        self.assertEqual(service.colormap("p-2d"), "inferno")


class OpacityCardTests(_WidgetCase):
    def test_pchip_linear_step_and_interpolation_switch(self):
        self.state.set_active("view-1", "page-1")
        card = display_entry.create_opacity_card(self.parent, self.ctx)
        editor = card.opacity_editor
        points = [[0.0, 0.0], [0.25, 0.6], [0.75, 0.2], [1.0, 1.0]]
        editor.set_points(points)
        editor.valueChanged.emit()
        style = self.state.display_style("page-1")
        self.assertEqual(style["opacity"]["interpolation"], "smooth")
        self.assertEqual(style["opacity"]["points"], points)
        self.assertAlmostEqual(
            float(
                evaluate_opacity_curve(
                    0.375,
                    style["opacity"]["points"],
                    interpolation="smooth",
                    segments=style["opacity"].get("segments"),
                )
            ),
            0.5375,
            places=6,
        )

        # 用户点击插值开关：平滑 -> 直线 -> 平滑。
        switch = editor.interpolation_selector.switch
        committed = []
        editor.valueCommitted.connect(lambda: committed.append("committed"))
        switch.click()
        animation = switch._animation
        self.assertEqual(animation.state(), animation.Running)
        animation.setCurrentTime(210)
        card.sync_from_state()
        self.assertAlmostEqual(switch.progress, 0.5)
        animation.setCurrentTime(420)
        self.assertEqual(switch.progress, 1.0)
        self.assertEqual(self.state.display_style("page-1")["opacity"]["interpolation"], "linear")
        self.assertAlmostEqual(card.opacity_editor.curve_alpha(0.375), 0.5, places=6)
        self.assertTrue(committed)
        switch.click()
        animation = switch._animation
        self.assertEqual(animation.state(), animation.Running)
        animation.setCurrentTime(210)
        self.assertAlmostEqual(switch.progress, 0.5)
        animation.setCurrentTime(420)
        self.assertEqual(switch.progress, 0.0)
        self.assertEqual(self.state.display_style("page-1")["opacity"]["interpolation"], "smooth")
        self.assertAlmostEqual(card.opacity_editor.curve_alpha(0.375), 0.5375, places=6)

        # 阶跃：重复强度保留顺序，重复点处取最后一点。
        step_points = [[0.0, 0.0], [0.5, 0.1], [0.5, 0.9], [1.0, 1.0]]
        self.state.set_opacity_points("page-1", step_points, interpolation="linear")
        self.assertEqual(editor.points(), step_points)
        self.assertEqual(editor.interpolation(), "linear")
        self.assertAlmostEqual(editor.curve_alpha(0.5), 0.9, places=9)
        self.assertAlmostEqual(editor.curve_alpha(0.499999), 0.1, places=4)

        # 状态更新同步到编辑器。
        other = [[0.0, 1.0], [1.0, 0.0]]
        self.state.set_opacity_points("page-1", other, interpolation="linear")
        self.assertEqual(editor.points(), other)
        self.assertAlmostEqual(editor.curve_alpha(0.25), 0.75, places=9)


class AxisIntervalBarTests(_WidgetCase):
    def test_endpoint_length_center_popup_and_lock(self):
        self.state.set_active("view-1", "page-1")
        bar = display_entry.create_axis_interval_bar(self.parent, self.ctx)
        bar.bind_page("page-1")
        space = AxisSpace(
            "delay",
            np.array([0.0, 10.0, 20.0, 30.0], dtype=np.float64),
            label="Delay",
            unit="fs",
            source="file",
        )
        interval = space.as_interval(low=0.0, up=30.0, locked=False)
        bar.sync(space, interval, True)
        previews, commits, locks = [], [], []
        bar.interval_changed.connect(lambda: previews.append("preview"))
        bar.interval_committed.connect(lambda: commits.append("commit"))
        bar.lock_changed.connect(locks.append)

        control = bar.interval_control
        slider = control.range_slider
        self.assertEqual(control.input_length.value(), 30.0)
        self.assertTrue(slider._has_center_handle())

        control.input_length.setValue(20.0)
        control.input_length.editingFinished.emit()
        self.assertAlmostEqual(bar.interval.low, 5.0)
        self.assertAlmostEqual(bar.interval.up, 25.0)
        self.assertAlmostEqual(bar.interval.length, 20.0)
        self.assertTrue(commits)

        # 中点浮框：显示物理中心，提交后保持长度整体平移。
        slider._show_popup("center")
        popup = slider.coordinate_popup
        self.assertTrue(popup.isVisible())
        self.assertAlmostEqual(popup.value_edit.value(), bar.interval.center, delta=1e-3)
        popup.value_edit.setValue(20.0)
        popup.value_edit.editingFinished.emit()
        self.assertAlmostEqual(bar.interval.center, 20.0)
        self.assertAlmostEqual(bar.interval.length, 20.0)
        self.assertAlmostEqual(bar.interval.low, 10.0)
        self.assertAlmostEqual(bar.interval.up, 30.0)
        self.assertEqual(bar.interval.to_indices(space.coords), (1, 3))

        # 端点浮框：提交上限，保留下限。
        slider._show_popup("up")
        self.assertAlmostEqual(popup.value_edit.value(), bar.interval.up, delta=1e-3)
        popup.value_edit.setValue(26.0)
        popup.value_edit.editingFinished.emit()
        self.assertAlmostEqual(bar.interval.low, 10.0)
        self.assertAlmostEqual(bar.interval.up, 26.0)

        # 锁定/解锁与状态记住。
        self.assertTrue(bar.controller.set_locked(True))
        self.assertTrue(bar.interval.locked)
        self.assertTrue(slider._badge_locked)
        slider.lock_badge.click()
        self.assertFalse(bar.interval.locked)
        self.assertFalse(slider._badge_locked)
        self.assertTrue(locks)
        restored = self.state.restore_interval("page-1", "axis", space)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.low, 10.0)
        self.assertAlmostEqual(restored.up, 26.0)

        slider.endpointPreview.emit("up", 30.0)
        self.assertAlmostEqual(bar.interval.up, 30.0)
        self.assertGreater(len(previews), 0)
        popup.close()
        bar.sync(space, interval, False)
        self.assertIsNone(bar.interval)
        self.assertFalse(control.isEnabled())

    def test_long_interval_center_drag_updates_bounds_and_recomputes_indices(self):
        self.state.set_active("view-1", "page-1")
        bar = display_entry.create_axis_interval_bar(self.parent, self.ctx)
        space = AxisSpace(
            "delay",
            np.array([-300.0, -80.0, 150.0, 380.0], dtype=np.float64),
            label="时间",
            unit="fs",
            source="file",
        )
        interval = space.as_interval(low=-300.0, up=-70.0, locked=False)
        bar.sync(space, interval, True)
        self.assertEqual(bar.interval_control.title_label.text(), "时间延迟")
        slider = bar.interval_control.range_slider
        slider._show_popup("center")
        popup = slider.coordinate_popup
        popup.value_edit.setValue(-100.0)
        popup.value_edit.editingFinished.emit()
        self.assertAlmostEqual(bar.interval.center, -100.0)
        self.assertAlmostEqual(bar.interval.length, 230.0)
        self.assertEqual(bar.interval.to_indices(space.coords), (0, 1))
        popup.close()


class TimelineBarTests(_WidgetCase):
    def test_frame_slider_and_time_interval_controls(self):
        self.state.set_active("view-1", "page-1")
        timeline = display_entry.create_timeline_bar(self.parent, self.ctx)
        timeline.bind_page("page-1")
        space = AxisSpace(
            "delay",
            np.array([0.0, 10.0, 20.0, 30.0], dtype=np.float64),
            label="时间",
            unit="fs",
            source="file",
        )
        interval = space.as_interval(low=10.0, up=10.0, locked=True)
        timeline.sync(space, interval, True)
        slider = timeline.slider_time
        self.assertEqual(slider.maximum(), 3)
        self.assertEqual(slider.value(), 1)
        self.assertFalse(timeline.bar.timeline_group.isHidden())

        frames, previews, commits = [], [], []
        timeline.frame_changed.connect(frames.append)
        timeline.interval_changed.connect(lambda: previews.append("p"))
        timeline.interval_committed.connect(lambda: commits.append("c"))
        slider.setValue(2)
        self.assertEqual(frames, [2])
        self.assertEqual(slider.value(), 2)
        self.assertAlmostEqual(timeline.interval.center, 20.0)
        self.assertAlmostEqual(timeline.interval.length, 0.0)
        self.assertTrue(timeline.interval.locked)
        self.assertTrue(previews)
        restored = self.state.restore_interval("page-1", "time", space)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.center, 20.0)
        self.assertTrue(restored.locked)

        # 解锁并输入长度，形成物理区间。
        self.assertTrue(timeline.time_controller.set_locked(False))
        control = timeline.bar.time_interval_control
        control.input_length.setValue(20.0)
        control.input_length.editingFinished.emit()
        self.assertAlmostEqual(timeline.interval.length, 20.0)
        self.assertAlmostEqual(timeline.interval.center, 20.0)
        self.assertAlmostEqual(timeline.interval.low, 10.0)
        self.assertAlmostEqual(timeline.interval.up, 30.0)
        self.assertTrue(commits)

        # 不同页面各自恢复自己的单帧。
        timeline.bind_page("page-2")
        other_space = AxisSpace(
            "delay",
            np.array([0.0, 10.0, 20.0, 30.0], dtype=np.float64),
            label="时间",
            unit="fs",
            source="file",
        )
        timeline.sync(
            other_space,
            other_space.as_interval(low=30.0, up=30.0, locked=True),
            True,
        )
        self.assertEqual(slider.value(), 3)
        timeline.sync(space, space.as_interval(low=10.0, up=10.0, locked=True), True)
        self.assertEqual(slider.value(), 1)

        timeline.sync(space, interval, False)
        self.assertTrue(timeline.bar.timeline_group.isHidden())
        self.assertFalse(slider.isEnabled())


class RotationToolTests(_WidgetCase):
    def test_preview_commit_zero_and_stale_result_protection(self):
        self.state.set_active("view-1", "page-1")
        widget = display_entry.create_rotation_dial(self.parent, self.ctx)
        previews, commits = [], []
        widget.rotation_preview.connect(previews.append)
        widget.rotation_committed.connect(commits.append)

        widget.dial.angle_changed.emit(15.0)
        widget.dial.angle_changed.emit(30.0)
        self.assertEqual(previews, [15.0, 30.0])
        controller = self.state.rotation("view-1")
        self.assertTrue(controller.previewing)
        self.assertAlmostEqual(controller.angle, 30.0)
        old_request = controller.issue_request()

        widget.dial.drag_finished.emit(30.0)
        self.assertEqual(commits, [30.0])
        self.assertFalse(controller.previewing)
        self.assertIsNotNone(widget.last_request)
        self.assertAlmostEqual(widget.last_request.angle, 30.0)
        self.assertAlmostEqual(controller.angle, 30.0)

        # 预览后旧精确请求的结果必须被丢弃，不覆盖新角度。
        widget.dial.angle_changed.emit(50.0)
        self.assertFalse(self.state.accept_rotation_result("view-1", old_request, 30.0))
        self.assertAlmostEqual(controller.applied_angle, 0.0)
        self.assertAlmostEqual(widget.dial.angle(), 50.0)
        self.assertAlmostEqual(controller.angle, 50.0)

        widget.dial.drag_finished.emit(50.0)
        latest = controller.issue_request()
        self.assertTrue(self.state.accept_rotation_result("view-1", latest, 50.0))
        self.assertAlmostEqual(controller.applied_angle, 50.0)
        self.assertEqual(controller.applied_revision, 1)

        widget.zero_button.click()
        self.assertEqual(commits[-1], 0.0)
        self.assertAlmostEqual(controller.angle, 0.0)
        self.assertAlmostEqual(widget.current_angle(), 0.0)


class DisplayControlsSlotPlacementTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        from bandscope.builtin.shell.entry import ShellPlugin

        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            ShellPlugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.controls_instance = self.kernel.activate(
            DisplayControlsPlugin(),
            plugin_id="builtin.display_controls",
            version="2.0.0",
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.window = self.shell._ensure_window_raw()
        self.window.resize(1280, 800)
        self.window.show()
        process_events(self.app)

    def tearDown(self):
        try:
            self.controls_instance.deactivate()
            self.shell.refresh_slots()
            process_events(self.app)
            self.window.close()
            self.window.setParent(None)
            self.window.deleteLater()
            process_events(self.app)
            self.kernel.shutdown()
        finally:
            process_events(self.app)

    def test_six_anchor_contributions_render_in_expected_slots_and_zones(self):
        side = self.window.slot_host("sidebar.right.cards")
        bottom = self.window.slot_host("canvas.bottom_bar")
        toolbar = self.window.slot_host("canvas.floating_toolbar")
        side_order = [item[0] for item in side.ordered_items()]
        for item_id in ("anchor:card.camera", "anchor:card.levels", "anchor:card.opacity"):
            self.assertIn(item_id, side_order)
            self.assertTrue(side.widgets_for_item(item_id), item_id)
        self.assertLess(
            side_order.index("anchor:card.camera"), side_order.index("anchor:card.levels")
        )
        self.assertLess(
            side_order.index("anchor:card.levels"), side_order.index("anchor:card.opacity")
        )
        bottom_order = [item[0] for item in bottom.ordered_items()]
        self.assertLess(
            bottom_order.index("anchor:bottom.axis_interval"),
            bottom_order.index("anchor:bottom.timeline"),
        )
        self.assertTrue(bottom.widgets_for_item("anchor:bottom.axis_interval"))
        self.assertTrue(bottom.widgets_for_item("anchor:bottom.timeline"))
        rotation_widgets = toolbar.widgets_for_item("anchor:tool.rotation")
        self.assertTrue(rotation_widgets)
        self.assertEqual(rotation_widgets[0].objectName(), "display_tool_rotation")
        # 锚点主体填入标准锚点单元 body 区。
        cell = side.anchor_cell("anchor:card.camera")
        self.assertIsNotNone(cell)
        self.assertEqual(side.widgets_for_item("anchor:card.camera")[0].parentWidget(), cell.body)

    def test_visibility_predicates_follow_workspace_context(self):
        side = self.window.slot_host("sidebar.right.cards")
        bottom = self.window.slot_host("canvas.bottom_bar")
        toolbar = self.window.slot_host("canvas.floating_toolbar")
        expected = {
            "3d": {
                "anchor:card.camera": True,
                "anchor:card.levels": True,
                "anchor:card.opacity": True,
                "anchor:bottom.axis_interval": False,
                "anchor:bottom.timeline": True,
                "anchor:tool.rotation": True,
            },
            "2d": {
                "anchor:card.camera": False,
                "anchor:card.levels": True,
                "anchor:card.opacity": False,
                "anchor:bottom.axis_interval": True,
                "anchor:bottom.timeline": True,
                "anchor:tool.rotation": True,
            },
            "1d": {
                "anchor:card.camera": False,
                "anchor:card.levels": False,
                "anchor:card.opacity": False,
                "anchor:bottom.axis_interval": False,
                "anchor:bottom.timeline": True,
                "anchor:tool.rotation": True,
            },
            "custom": {
                "anchor:card.camera": False,
                "anchor:card.levels": False,
                "anchor:card.opacity": False,
                "anchor:bottom.axis_interval": False,
                "anchor:bottom.timeline": True,
                "anchor:tool.rotation": True,
            },
            "empty": {
                "anchor:card.camera": False,
                "anchor:card.levels": False,
                "anchor:card.opacity": False,
                "anchor:bottom.axis_interval": False,
                "anchor:bottom.timeline": False,
                "anchor:tool.rotation": False,
            },
        }
        hosts = {
            "sidebar.right.cards": side,
            "canvas.bottom_bar": bottom,
            "canvas.floating_toolbar": toolbar,
        }
        for view_kind, mapping in expected.items():
            with self.subTest(view_kind=view_kind):
                self.shell.set_workspace_context(
                    WorkspaceContext(view_kind=view_kind, has_source=view_kind != "empty")
                )
                process_events(self.app)
                for item_id, visible in mapping.items():
                    actual_host = (
                        side
                        if any(entry[0] == item_id for entry in side.ordered_items())
                        else bottom
                        if any(entry[0] == item_id for entry in bottom.ordered_items())
                        else toolbar
                    )
                    self.assertEqual(
                        actual_host.entry_visible(item_id),
                        visible,
                        f"{view_kind}:{item_id}",
                    )

    def test_phase3_toolbar_contributions_render_with_1x_visibility(self):
        toolbar = self.window.slot_host("canvas.floating_toolbar")
        self.assertFalse(toolbar.widgets_for_item("builtin.display_controls:preset_3d"))
        new_ids = (
            "anchor:tool.reset",
            "anchor:tool.flip",
            "anchor:tool.focus",
        )
        for item_id in new_ids:
            self.assertTrue(toolbar.widgets_for_item(item_id), item_id)

        def assert_visible(kind, *, expected, view_count=1, return_3d=None):
            self.shell.set_workspace_context(
                WorkspaceContext(
                    view_kind=kind,
                    has_source=kind != "empty",
                    view_count=view_count,
                    return_3d_page_id=return_3d,
                )
            )
            process_events(self.app)
            for item_id in new_ids:
                self.assertEqual(
                    toolbar.entry_visible(item_id),
                    bool(expected.get(item_id, False)),
                    f"{kind}:{item_id}",
                )

        all_but_focus = {
            "anchor:tool.reset": True,
            "anchor:tool.flip": True,
        }
        assert_visible("3d", expected=all_but_focus)
        assert_visible(
            "3d", expected=dict(all_but_focus, **{"anchor:tool.focus": True}), view_count=2
        )
        assert_visible(
            "2d",
            expected={
                "anchor:tool.reset": False,
                "anchor:tool.flip": True,
            },
        )
        assert_visible(
            "2d",
            expected={
                "anchor:tool.reset": False,
                "anchor:tool.flip": True,
            },
            return_3d="page-3d",
        )
        assert_visible(
            "1d",
            expected={
                "anchor:tool.reset": False,
                "anchor:tool.flip": True,
            },
        )
        assert_visible(
            "empty",
            expected={
                "anchor:tool.reset": False,
                "anchor:tool.flip": False,
                "anchor:tool.focus": False,
            },
            view_count=2,
        )

    def test_deactivation_destroys_slot_widgets(self):
        side = self.window.slot_host("sidebar.right.cards")
        self.assertTrue(side.widgets_for_item("anchor:card.camera"))
        self.controls_instance.deactivate()
        self.shell.refresh_slots()
        process_events(self.app)
        for item_id in (
            "anchor:card.camera",
            "anchor:card.levels",
            "anchor:card.opacity",
            "anchor:bottom.axis_interval",
            "anchor:bottom.timeline",
            "anchor:tool.rotation",
        ):
            host = side if item_id.startswith("anchor:card") else (
                self.window.slot_host("canvas.bottom_bar")
                if item_id.startswith("anchor:bottom")
                else self.window.slot_host("canvas.floating_toolbar")
            )
            self.assertEqual(host.widgets_for_item(item_id), [], item_id)

    def test_right_sidebar_slider_widths_match_1x_proportions(self):
        from bandscope.builtin.display_controls.widgets import SLIDER_BLOCK_HORIZONTAL_INSET
        from bandscope.builtin.shell.window import RIGHT_PANEL_INITIAL_WIDTH, RIGHT_PANEL_MIN_WIDTH
        from bandscope.ui.opacity_curve_editor import OpacityCurveCanvas

        self.assertEqual(RIGHT_PANEL_INITIAL_WIDTH, RIGHT_PANEL_MIN_WIDTH)
        self.shell.set_workspace_context(WorkspaceContext(view_kind="3d", has_source=True))
        self.window.show()
        process_events(self.app)
        side = self.window.slot_host("sidebar.right.cards")
        levels_card = side.widgets_for_item("anchor:card.levels")[0]
        opacity_card = side.widgets_for_item("anchor:card.opacity")[0]
        canvas = opacity_card.opacity_editor.findChild(OpacityCurveCanvas)

        self.assertEqual(self.window.right_panel.width(), RIGHT_PANEL_INITIAL_WIDTH)
        expected_block_width = levels_card.card_group.width() - 2 * SLIDER_BLOCK_HORIZONTAL_INSET
        self.assertEqual(levels_card.levels_editor.width(), expected_block_width)
        self.assertEqual(levels_card.colormap_selector.width(), expected_block_width)
        self.assertEqual(levels_card.colormap_range_editor.width(), expected_block_width)
        self.assertEqual(opacity_card.opacity_editor.width(), expected_block_width)
        # 初始状态接近 1.x 的 ~229 px（轨道 ~199 px，曲线导轨 ~183 px）。
        self.assertLessEqual(levels_card.levels_editor.width(), 245)
        self.assertLessEqual(levels_card.colormap_range_editor._track_rect().width(), 215)
        self.assertLessEqual(canvas._rail_rect().width(), 200)

        # 拉宽右栏时滑条与曲线仍随容器平滑拉伸。
        initial_width = levels_card.levels_editor.width()
        self.window.main_splitter.setSizes([226, 626, 420])
        process_events(self.app)
        self.assertGreater(levels_card.levels_editor.width(), initial_width + 70)
        self.assertGreater(opacity_card.opacity_editor.width(), initial_width + 70)


if __name__ == "__main__":
    unittest.main()
