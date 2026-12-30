# -*- coding: utf-8 -*-
"""builtin.canvas 的 3D 坐标轴显示：开关默认、悬浮工具栏入口、右键菜单与渲染入参。"""
from __future__ import annotations

import os
import unittest
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.canvas.axis_title_controller import AxisTitleState, axis_title_key
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.quality_settings import (
    DEFAULT_SHOW_3D_AXES,
    SHOW_3D_AXES_SETTING_KEY,
    initial_show_axes_from_store,
    normalise_show_3d_axes,
)
from bandscope.builtin.canvas.service import CanvasService
from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.builtin.canvas.topics import (
    CANVAS_FOCUSED_VIEW_CHANGED_TOPIC,
    CANVAS_SHOW_AXES_CHANGED_TOPIC,
)
from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas3DTestSurface
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.drawing_ratio import DrawingRatio, legacy_full_spacing, world_lengths, world_spacing
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
)
from tests.support.plugin2_harness import HarnessKernel

FULL_SHAPE = (8, 7, 6)
CROP_BOUNDS = (1, 6, 1, 5, 1, 4)
CROPPED_SHAPE = (6, 5, 4)


def _axis(role, values):
    values = np.asarray(values, dtype=np.float64)
    return AxisSpec(role, role, "", values, True, True)


def _cropped_volume_snapshot(*, source_id="s1", metadata=None):
    x_values = np.linspace(-1.0, 1.0, CROPPED_SHAPE[0])
    y_values = np.linspace(-2.0, 2.0, CROPPED_SHAPE[1])
    e_values = np.linspace(0.0, 4.0, CROPPED_SHAPE[2])
    array = np.arange(np.prod(CROPPED_SHAPE), dtype=np.float32).reshape(CROPPED_SHAPE)
    meta = {
        "source_shape": FULL_SHAPE + (3,),
        "crop_bounds": list(CROP_BOUNDS),
    }
    if metadata:
        meta.update(metadata)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id=source_id,
        array=array,
        axes=(
            _axis("X", x_values),
            _axis("Y", y_values),
            _axis("E", e_values),
        ),
        data_generation=1,
        page_id="p3d",
        metadata=meta,
    )


class _Store:
    def __init__(self, data=None):
        self.data = dict(data or {})

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


class _ServiceCtx:
    plugin_id = "test.canvas.axes"
    version = "2.0.0"

    def __init__(self, store=None):
        self._store = store if store is not None else _Store()
        self.logger = None
        self.published = []

    def settings_store(self):
        return self._store

    def get_service(self, service_id, *, required=False):
        return None

    def contributions(self, extension_point):
        return ()

    def publish(self, topic, payload):
        self.published.append((topic, dict(payload)))


class _FakeSession:
    def __init__(self):
        self.calls = []

    def render(self, data, levels, opac_mode, **kwargs):
        self.calls.append((np.asarray(data).shape, tuple(levels), opac_mode, dict(kwargs)))


class _FakePlotter:
    camera = None

    def render(self):
        return None


def _enable_fake_native(surface):
    session = _FakeSession()
    surface.native_backend = True
    surface.volume_session = session
    surface.plotter = _FakePlotter()
    return session


class CanvasShowAxesSettingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_store_default_is_on_and_malformed_values_fall_back_on(self):
        self.assertTrue(DEFAULT_SHOW_3D_AXES)
        self.assertTrue(initial_show_axes_from_store(_Store()))
        self.assertTrue(initial_show_axes_from_store(None))
        self.assertTrue(initial_show_axes_from_store(_Store({SHOW_3D_AXES_SETTING_KEY: {"bad": 1}})))
        self.assertFalse(initial_show_axes_from_store(_Store({SHOW_3D_AXES_SETTING_KEY: False})))
        self.assertTrue(normalise_show_3d_axes("true"))
        self.assertFalse(normalise_show_3d_axes("off"))

    def test_service_reads_store_and_writes_back_on_toggle(self):
        service = CanvasService(_ServiceCtx(_Store()))
        self.assertTrue(service.show_3d_axes())
        self.assertIsNone(service.render_quality_config())
        stored = _Store({SHOW_3D_AXES_SETTING_KEY: False})
        ctx = _ServiceCtx(stored)
        service2 = CanvasService(ctx)
        self.assertFalse(service2.show_3d_axes())
        self.assertTrue(service2.set_show_3d_axes(True))
        self.assertIs(stored.get(SHOW_3D_AXES_SETTING_KEY), True)
        # set_show_3d_axes 返回新值并持久化。
        stored2 = _Store()
        ctx2 = _ServiceCtx(stored2)
        service3 = CanvasService(ctx2)
        self.assertFalse(service3.set_show_3d_axes(False))
        self.assertIs(stored2.get(SHOW_3D_AXES_SETTING_KEY), False)
        self.assertTrue(service3.set_show_3d_axes(True))
        self.assertIs(stored2.get(SHOW_3D_AXES_SETTING_KEY), True)
        del service, service2, service3, ctx, ctx2

    def test_global_toggle_only_sets_default_for_new_views(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        instance = kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:axes3d", surface_kind="3d", model=_cropped_volume_snapshot()
        )
        kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.axes3d")
        canvas.attach_view(
            "v3", make_page("p3", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        surface = canvas._views["v3"].surface
        session = _enable_fake_native(surface)
        self.assertTrue(canvas.show_3d_axes())
        self.assertTrue(surface.show_axes)
        self.assertIs(surface.axis_title_state, canvas.axis_title_state)
        # 全局开关只改默认值：已打开的视图不被连带改写。
        self.assertFalse(canvas.set_show_3d_axes(False))
        self.assertTrue(surface.show_axes)
        self.assertFalse(any(call[3]["show_axes"] is False for call in session.calls))
        store = instance.context.settings_store()
        self.assertIs(store.get(SHOW_3D_AXES_SETTING_KEY), False)
        # 之后新挂载的 3D 视图按默认值初始化。
        canvas.attach_view(
            "v4", make_page("p4", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        self.assertFalse(canvas._views["v4"].surface.show_axes)
        self.assertTrue(canvas.set_show_3d_axes(True))
        self.assertIs(store.get(SHOW_3D_AXES_SETTING_KEY), True)

    def test_view_toggle_only_affects_target_view_and_follows_focus(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        instance = kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:axes3d", surface_kind="3d", model=_cropped_volume_snapshot()
        )
        provider2d = FakePageProvider(
            "probe:axes2d", surface_kind="2d", model=make_map_snapshot()
        )
        kernel.activate(
            ContribPlugin(page_types=[provider, provider2d]), plugin_id="probe.axes3d"
        )
        canvas.attach_view(
            "v3", make_page("p3", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        canvas.attach_view(
            "v4", make_page("p4", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        canvas.attach_view(
            "v2", make_page("p2", "probe:axes2d", "probe.axes3d", source_id="s1"), QWidget()
        )
        surface3 = canvas._views["v3"].surface
        surface4 = canvas._views["v4"].surface
        session3 = _enable_fake_native(surface3)
        session4 = _enable_fake_native(surface4)
        events = []
        focus_events = []
        instance.context.subscribe(
            CANVAS_SHOW_AXES_CHANGED_TOPIC, lambda payload: events.append(dict(payload))
        )
        instance.context.subscribe(
            CANVAS_FOCUSED_VIEW_CHANGED_TOPIC, lambda payload: focus_events.append(dict(payload))
        )
        self.assertIsNone(canvas.focused_view_id())
        canvas.set_view_focused("v3", True)
        self.assertEqual(canvas.focused_view_id(), "v3")
        self.assertEqual(focus_events[-1], {"view_id": "v3"})
        # 只改聚焦视图：另一个 3D 视图与全局默认值都不动。
        self.assertTrue(canvas.set_view_axes("v3", False))
        self.assertFalse(canvas.show_view_axes("v3"))
        self.assertFalse(surface3.show_axes)
        self.assertTrue(canvas.show_view_axes("v4"))
        self.assertTrue(surface4.show_axes)
        self.assertTrue(canvas.show_3d_axes())
        self.assertIs(session3.calls[-1][3]["show_axes"], False)
        self.assertFalse(any(call[3]["show_axes"] is False for call in session4.calls))
        self.assertEqual(events[-1], {"show": False, "view_id": "v3"})
        # 未知视图与非 3D 视图没有坐标轴开关；读取时回落全局默认值。
        self.assertFalse(canvas.set_view_axes("missing", False))
        self.assertFalse(canvas.set_view_axes("v2", False))
        self.assertTrue(canvas.show_view_axes("v2"))
        # 切焦后工具作用于新的聚焦视图；旧视图保持自己的状态。
        # 即使调用方未先对旧视图发 False，新视图聚焦也必须成为唯一聚焦视图。
        canvas.set_view_focused("v4", True)
        self.assertEqual(canvas.focused_view_id(), "v4")
        self.assertFalse(canvas._views["v3"].focused)
        self.assertTrue(canvas._views["v4"].focused)
        self.assertEqual(focus_events[-1], {"view_id": "v4"})
        self.assertTrue(canvas.set_view_axes("v4", False))
        self.assertFalse(canvas.show_view_axes("v4"))
        self.assertFalse(canvas.show_view_axes("v3"))
        canvas.set_view_focused("v4", False)
        self.assertIsNone(canvas.focused_view_id())
        self.assertEqual(focus_events[-1], {"view_id": ""})

    def test_view_state_survives_page_switch_and_drops_on_close(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:axes3d", surface_kind="3d", model=_cropped_volume_snapshot()
        )
        kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.axes3d")
        canvas.attach_view(
            "v3", make_page("p3", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        self.assertTrue(canvas.set_view_axes("v3", False))
        # 同一视图内换页：状态保留。
        canvas.attach_view(
            "v3", make_page("p3b", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        self.assertFalse(canvas._views["v3"].surface.show_axes)
        # 视图真正关闭：丢弃，回到全局默认值。
        canvas.detach_view("v3", reason="view_closed")
        canvas.attach_view(
            "v3", make_page("p3c", "probe:axes3d", "probe.axes3d", source_id="s1"), QWidget()
        )
        self.assertTrue(canvas._views["v3"].surface.show_axes)


class Canvas3DAxesRenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_surface_render_passes_coords_titles_domain_and_spacing(self):
        state = AxisTitleState()
        surface = BuiltinSurface3D(
            view_id="v3", axis_title_state=state, show_axes=True
        )
        self.addCleanup(surface.dispose)
        snapshot = _cropped_volume_snapshot()
        surface.set_page_context("p3d")
        surface.set_render_model(snapshot)
        session = _enable_fake_native(surface)
        surface.refresh_axis_titles()
        self.assertTrue(session.calls)
        kwargs = session.calls[-1][3]
        self.assertIs(kwargs["show_axes"], True)
        coords = kwargs["core_coords"]
        self.assertEqual(set(coords), {"X", "Y", "E"})
        for role, axis in zip(("X", "Y", "E"), snapshot.axes):
            np.testing.assert_allclose(coords[role], axis.values)
        self.assertEqual(kwargs["axis_titles"], ("Kx", "Ky", "E"))
        self.assertEqual(tuple(kwargs["data_bounds"]), CROP_BOUNDS)
        self.assertEqual(tuple(kwargs["full_shape"]), FULL_SHAPE)
        self.assertEqual(tuple(kwargs["spacing"]), legacy_full_spacing(FULL_SHAPE))

        key = axis_title_key("p3d", "3d", ("X", "Y", "E"))
        state.set_text(key, "X", "Kx 自定义")
        state.set_text(key, "E", "")
        surface.refresh_axis_titles()
        self.assertEqual(session.calls[-1][3]["axis_titles"], ("Kx 自定义", "Ky", ""))
        surface.set_show_axes(False)
        self.assertIs(session.calls[-1][3]["show_axes"], False)
        surface.set_show_axes(True)
        self.assertIs(session.calls[-1][3]["show_axes"], True)

    def test_declared_units_and_index_provenance_survive_overrides_and_reset(self):
        state = AxisTitleState()
        surface = BuiltinSurface3D(view_id="v3", axis_title_state=state, show_axes=True)
        self.addCleanup(surface.dispose)
        surface.set_page_context("p3d")
        snapshot = _cropped_volume_snapshot()
        surface.set_render_model(snapshot)
        session = _enable_fake_native(surface)
        key = axis_title_key("p3d", "3d", ("X", "Y", "E"))
        for unit, source, label in (("meV", "file", "E (meV)"), ("eV", "file", "E (eV)"),
                                     ("", "file", "E"), ("", "index", "E (index)"),
                                     ("meV", "index", "E (index)")):
            axes = (*snapshot.axes[:2], replace(snapshot.axes[2], unit=unit))
            metadata = {**snapshot.metadata, "coord_sources": {"E": source}}
            surface.set_render_model(replace(snapshot, axes=axes, metadata=metadata))
            surface.refresh_axis_titles()
            self.assertEqual(session.calls[-1][3]["axis_titles"], ("Kx", "Ky", label))
            state.set_text(key, "E", "刻度")
            self.assertEqual(surface._three_d_axis_titles_for_render()[2], "刻度")
            state.set_text(key, "E", "")
            self.assertEqual(surface._three_d_axis_titles_for_render()[2], "")
            state.reset_text(key, "E")
            self.assertEqual(surface._three_d_axis_titles_for_render()[2], label)
        axes = (replace(snapshot.axes[0], unit="Å⁻¹"), replace(snapshot.axes[1], unit="1/Å"), snapshot.axes[2])
        surface.set_render_model(replace(snapshot, axes=axes))
        surface.refresh_axis_titles()
        self.assertEqual(session.calls[-1][3]["axis_titles"], ("Kx (1/Angstrom)", "Ky (1/Angstrom)", "E"))
        state.set_text(key, "X", "Custom (Å⁻¹)")
        self.assertEqual(surface._three_d_axis_titles_for_render()[0], "Custom (Å⁻¹)")
        self.assertEqual(axes[0].unit, "Å⁻¹")

    def test_service_supplies_full_coords_crop_bounds_and_drawing_spacing(self):
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        full_x = np.linspace(-2.0, 2.0, FULL_SHAPE[0])
        full_y = np.linspace(-3.0, 3.0, FULL_SHAPE[1])
        full_e = np.linspace(0.0, 5.0, FULL_SHAPE[2])
        default_lengths = (60.0, 80.0, 100.0)
        ratio = DrawingRatio(x=1.0, y=0.5, e=2.0)

        class _FakeData:
            def list_axes(self, source_id):
                self.last_list = str(source_id)
                return (
                    _axis("X", full_x),
                    _axis("Y", full_y),
                    replace(_axis("E", full_e), unit="meV"),
                )

            def default_drawing_ratio(self, source_id):
                return SimpleNamespace(lengths=default_lengths)

            def drawing_ratio(self, source_id):
                return ratio

        kernel.activate(
            ContribPlugin(service_id="core.data", service_impl=_FakeData()),
            plugin_id="probe.data.axes",
        )
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:axes3ddata", surface_kind="3d", model=_cropped_volume_snapshot()
        )
        kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.axes3ddata")
        canvas.attach_view(
            "v3d", make_page("p3d", "probe:axes3ddata", "probe.axes3ddata", source_id="s1"), QWidget()
        )
        surface = canvas._views["v3d"].surface
        session = _enable_fake_native(surface)
        canvas.apply_three_d_axis_title_texts(
            {"X": "Kx 名称", "Y": "Ky 名称", "E": "能量"}, view_id="v3d"
        )
        self.assertTrue(session.calls)
        kwargs = session.calls[-1][3]
        np.testing.assert_allclose(kwargs["core_coords"]["X"], full_x)
        np.testing.assert_allclose(kwargs["core_coords"]["Y"], full_y)
        np.testing.assert_allclose(kwargs["core_coords"]["E"], full_e)
        self.assertEqual(tuple(kwargs["data_bounds"]), CROP_BOUNDS)
        self.assertEqual(tuple(kwargs["full_shape"]), FULL_SHAPE)
        expected_spacing = world_spacing(
            FULL_SHAPE, world_lengths(ratio, default_lengths)
        )
        self.assertEqual(tuple(kwargs["spacing"]), expected_spacing)
        self.assertEqual(
            kwargs["axis_titles"], ("Kx 名称", "Ky 名称", "能量")
        )
        # 重置轴标题回到默认文字并再次触发渲染。
        calls_before = len(session.calls)
        canvas.reset_three_d_axis_title_texts(view_id="v3d")
        self.assertGreaterEqual(len(session.calls), calls_before)
        self.assertEqual(
            session.calls[-1][3]["axis_titles"], ("Kx", "Ky", "E (meV)")
        )
        self.assertEqual(canvas.three_d_axis_titles(view_id="v3d")["E"], "E (meV)")
        self.assertEqual(canvas.three_d_axis_titles(page_id="p3d")["E"], "E (meV)")

    def test_offscreen_test_surface_stays_math_backend(self):
        surface = OffscreenCanvas3DTestSurface(view_id="offscreen-3d")
        self.addCleanup(surface.close)
        self.assertFalse(surface.native_backend)
        surface.set_volume(_cropped_volume_snapshot())
        self.assertEqual(tuple(np.asarray(surface.geometry.volume).shape), CROPPED_SHAPE)
        self.assertIsNone(surface.widget)


class Canvas3DAxesMenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_context_menu_has_no_3d_axes_toggle_and_service_toggle_still_applies(self):
        # 1.x 对等：坐标轴开关只存在于悬浮工具栏的「显示坐标」按钮
        # （v1.28.0 bandscope/ui/canvas_overlay.py 的 switch_axes），视图右键菜单不出现该项；
        # 开关本身仍由画布服务提供并写回设置。
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        instance = kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.addCleanup(kernel.shutdown)
        canvas = kernel.service(CORE_CANVAS)
        provider = FakePageProvider(
            "probe:axesmenu3d", surface_kind="3d", model=_cropped_volume_snapshot()
        )
        provider2d = FakePageProvider(
            "probe:axesmenu2d", surface_kind="2d", model=make_map_snapshot()
        )
        kernel.activate(
            ContribPlugin(page_types=[provider, provider2d]), plugin_id="probe.axesmenu"
        )
        canvas.attach_view(
            "v3", make_page("p3", "probe:axesmenu3d", "probe.axesmenu"), QWidget()
        )
        canvas.attach_view(
            "v2", make_page("p2", "probe:axesmenu2d", "probe.axesmenu"), QWidget()
        )
        surface = canvas._views["v3"].surface
        session = _enable_fake_native(surface)

        # 3D 菜单不出现坐标轴开关。
        menu = canvas.open_context_menu("v3", None, (5.0, 5.0), execute=False)
        try:
            labels = [item.text() for item in menu.actions()]
            self.assertNotIn("显示 3D 坐标轴", labels)
        finally:
            canvas.close_context_menu()

        # 服务侧开关仍然生效：按视图切换只改目标 3D 渲染面；全局开关只写回设置、
        # 作为之后新视图的默认值，不再连带改写已打开的视图。
        self.assertTrue(canvas.show_3d_axes())
        self.assertTrue(surface.show_axes)
        self.assertTrue(canvas.set_view_axes("v3", False))
        self.assertFalse(canvas.show_view_axes("v3"))
        self.assertFalse(surface.show_axes)
        self.assertIs(session.calls[-1][3]["show_axes"], False)
        self.assertFalse(canvas.set_show_3d_axes(False))
        self.assertFalse(canvas.show_3d_axes())
        self.assertFalse(surface.show_axes)
        store = instance.context.settings_store()
        self.assertIs(store.get(SHOW_3D_AXES_SETTING_KEY), False)
        self.assertTrue(canvas.set_view_axes("v3", True))
        self.assertTrue(canvas.show_view_axes("v3"))
        self.assertIs(session.calls[-1][3]["show_axes"], True)
        # 2D 视图没有坐标轴开关。
        self.assertFalse(canvas.set_view_axes("v2", False))

        # 2D 菜单同样不出现坐标轴开关。
        menu_2d = canvas.open_context_menu("v2", None, (5.0, 5.0), execute=False)
        try:
            labels_2d = [item.text() for item in menu_2d.actions()]
            self.assertNotIn("显示 3D 坐标轴", labels_2d)
        finally:
            canvas.close_context_menu()


if __name__ == "__main__":
    unittest.main()

