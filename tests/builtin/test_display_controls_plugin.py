# -*- coding: utf-8 -*-
"""``builtin.display_controls``：清单、激活、``builtin:home`` 页型与纯模型行为回归。"""
from __future__ import annotations

import ast
import copy
import json
import math
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from bandscope.builtin.display_controls.entry import (
    STATE_SERVICE_ID,
    DisplayControlsPlugin,
    build_slot_contributions,
)
from bandscope.builtin.display_controls.home_page import HomePageProvider
from bandscope.builtin.display_controls.state import (
    DEFAULT_CAMERA_AZIMUTH,
    DEFAULT_CAMERA_DISTANCE,
    DEFAULT_CAMERA_ELEVATION,
    DisplayControlsService,
    RotationController,
)
from bandscope.contracts.errors import ContractError, ErrorCode, StalePluginInstanceError
from bandscope.contracts.services import (
    CORE_WORKSPACE,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
    EVENT_WORKSPACE_FOCUS_CHANGED,
)
from bandscope.contracts.ui import VisibilityPredicate
from bandscope.core.axis_interval import AxisInterval, AxisSpace
from bandscope.core.opacity_curve import (
    evaluate_opacity_curve,
    insert_opacity_point,
    linear_opacity_segments,
    resolved_opacity_segments,
)
from bandscope.processing.local_enhancement import cumulative_counts
from tests.builtin.test_display_controls_support import (
    DISPLAY_DIR,
    REPO_ROOT,
    make_harness_kernel,
)

EXPECTED_SLOTS = {
    "anchor:card.camera": "sidebar.right.cards",
    "anchor:card.levels": "sidebar.right.cards",
    "anchor:card.opacity": "sidebar.right.cards",
    "anchor:bottom.axis_interval": "canvas.bottom_bar",
    "anchor:bottom.timeline": "canvas.bottom_bar",
    "anchor:tool.reset": "canvas.floating_toolbar",
    "anchor:tool.flip": "canvas.floating_toolbar",
    "builtin.display_controls:smoothing": "canvas.floating_toolbar",
    "anchor:tool.rotation": "canvas.floating_toolbar",
    "anchor:tool.focus": "canvas.floating_toolbar",
}


class DisplayControlsManifestTests(unittest.TestCase):
    def test_plugin_json_is_protocol_v2(self):
        data = json.loads((DISPLAY_DIR / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], 2)
        self.assertEqual(data["id"], "builtin.display_controls")
        self.assertEqual(data["api_version"], "2.0")
        self.assertEqual(data["requires_app"], ">=2.0.0,<3.0.0")
        self.assertEqual(data["entry_point"], "entry:DisplayControlsPlugin")
        self.assertEqual(
            data["provides_services"],
            [{"service_id": "builtin.display_controls.state", "version": "2.0", "role": "extension"}],
        )
        contributes = data["contributes"]
        self.assertEqual(set(contributes["ui_slots"]), set(EXPECTED_SLOTS))
        self.assertEqual(contributes["page_types"], ["builtin:home", "builtin:generic_scene3d"])

    def test_entry_symbol_defined_at_module_top_level(self):
        tree = ast.parse((DISPLAY_DIR / "entry.py").read_text(encoding="utf-8"))
        defined = {
            node.name
            for node in tree.body
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        }
        self.assertIn("DisplayControlsPlugin", defined)
        self.assertTrue(issubclass(DisplayControlsPlugin, object))

    def test_product_manifest_entry_matches_directory(self):
        product = json.loads(
            (REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json").read_text(
                encoding="utf-8"
            )
        )
        entry = next(
            item for item in product["bundled_plugins"] if item["id"] == "builtin.display_controls"
        )
        self.assertEqual(entry["directory"], "display_controls")
        self.assertEqual(
            entry["provides_services"],
            [{"service_id": "builtin.display_controls.state", "version": "2.0", "role": "extension"}],
        )
        self.assertIn(entry["status"], ("in_progress", "implemented"))


class DisplayControlsActivationTests(unittest.TestCase):
    def test_activation_contributes_page_type_slots_and_state_service(self):
        kernel = make_harness_kernel()
        instance = kernel.activate(
            DisplayControlsPlugin(),
            plugin_id="builtin.display_controls",
            version="2.0.0",
        )
        self.addCleanup(kernel.shutdown)

        providers = list(kernel.contributions(EXT_PAGE_TYPES))
        self.assertEqual([p.page_kind for p in providers], ["builtin:home", "builtin:generic_scene3d"])
        self.assertFalse(providers[1].requires_source)
        self.assertTrue(providers[1].can_duplicate)
        self.assertEqual(providers[1].surface_kind, "custom_widget")
        provider = providers[0]
        self.assertTrue(provider.requires_source)
        self.assertTrue(provider.can_duplicate)
        self.assertEqual(provider.surface_kind, "3d")
        for name in (
            "create_initial_params",
            "compute_render_model",
            "create_view_controller",
            "serialize_page",
            "deserialize_page",
            "export_payload",
        ):
            self.assertTrue(callable(getattr(provider, name, None)), name)

        slots = list(kernel.contributions(EXT_UI_SLOTS))
        mapping = {item.item_id: item.slot_id for item in slots}
        self.assertEqual(mapping, EXPECTED_SLOTS)
        for item in slots:
            if item.item_id == "builtin.display_controls:smoothing":
                self.assertIsNotNone(item.anchor)
                self.assertEqual(item.anchor.relative_to, "anchor:tool.flip")
                self.assertEqual(item.anchor.position, "after")
            else:
                self.assertIsNone(item.anchor)
            # 贡献工厂必须是模块级函数（不带 __self__，不泄漏服务实例）。
            self.assertTrue(callable(item.widget_factory))
            self.assertIsNone(getattr(item.widget_factory, "__self__", None), item.item_id)
            self.assertIsInstance(item.when, VisibilityPredicate)
        expected_kinds = {
            "anchor:card.camera": ("3d",),
            "anchor:card.levels": ("2d", "3d"),
            "anchor:card.opacity": ("3d",),
            "anchor:bottom.axis_interval": ("2d",),
            "anchor:bottom.timeline": ("2d", "3d", "1d", "custom"),
        }
        for item in slots:
            if item.item_id in expected_kinds:
                self.assertEqual(item.when.view_kinds, expected_kinds[item.item_id], item.item_id)
        by_id = {item.item_id: item for item in slots}
        from bandscope.contracts.ui import WorkspaceContext

        # 旋转按 1.x 条件在所有页面视图显示（含 1D），空视图隐藏。
        rotation = by_id["anchor:tool.rotation"]
        for kind in ("3d", "2d", "1d", "custom"):
            self.assertTrue(rotation.when.matches(WorkspaceContext(view_kind=kind)), kind)
        self.assertFalse(rotation.when.matches(WorkspaceContext(view_kind="empty")))
        # 翻转：非空页面视图显示。（显示坐标由 builtin.canvas 贡献）
        for kind in ("3d", "2d", "1d", "custom"):
            self.assertTrue(
                by_id["anchor:tool.flip"].when.matches(WorkspaceContext(view_kind=kind)), kind
            )
        self.assertFalse(by_id["anchor:tool.flip"].when.matches(WorkspaceContext(view_kind="empty")))
        # 重置：只在 3D 视图显示并启用；2D 切片页与曲线页不再提供
        # （曲线页的复位按钮由画布插件贡献）。
        reset = by_id["anchor:tool.reset"]
        self.assertTrue(reset.when.matches(WorkspaceContext(view_kind="3d")))
        for kind in ("2d", "1d", "custom", "empty"):
            self.assertFalse(reset.when.matches(WorkspaceContext(view_kind=kind)), kind)
        self.assertTrue(reset.enabled_when.matches(WorkspaceContext(view_kind="3d")))
        self.assertFalse(reset.enabled_when.matches(WorkspaceContext(view_kind="2d")))
        # 显示平滑：只在 2D / 3D 视图显示。
        smoothing = by_id["builtin.display_controls:smoothing"]
        for kind in ("2d", "3d"):
            self.assertTrue(smoothing.when.matches(WorkspaceContext(view_kind=kind)), kind)
        for kind in ("1d", "custom", "empty"):
            self.assertFalse(smoothing.when.matches(WorkspaceContext(view_kind=kind)), kind)
        # 专注画布仅多视图显示（>=2）。
        focus = by_id["anchor:tool.focus"]
        self.assertFalse(focus.when.matches(WorkspaceContext(view_kind="3d", view_count=1)))
        self.assertTrue(focus.when.matches(WorkspaceContext(view_kind="3d", view_count=2)))
        self.assertFalse(focus.when.matches(WorkspaceContext(view_kind="empty", view_count=2)))

        self.assertNotIn("builtin.display_controls:preset_3d", by_id)
        state = kernel.service(STATE_SERVICE_ID)
        self.assertIsNotNone(state)
        self.assertTrue(state.health_check())
        self.assertIs(instance.context.get_service(STATE_SERVICE_ID).health_check(), True)

        # 事件订阅：工作区焦点事件驱动共享状态。
        self.assertEqual(kernel.events(EVENT_WORKSPACE_FOCUS_CHANGED), [])
        state.set_active("view-1", "page-1")
        self.assertEqual(state.active_view_id, "view-1")
        self.assertEqual(state.active_page_id, "page-1")
        self.assertTrue(any(topic.startswith("builtin.display_controls.") for topic, _ in kernel.events()))

    def test_deactivation_releases_contributions_and_seals_state(self):
        kernel = make_harness_kernel()
        instance = kernel.activate(
            DisplayControlsPlugin(),
            plugin_id="builtin.display_controls",
            version="2.0.0",
        )
        proxy = instance.context.get_service(STATE_SERVICE_ID)
        state = kernel.service(STATE_SERVICE_ID)
        proxy.set_levels("p", 10, 40, 90)
        self.assertEqual(state.display_style("p")["levels"], (10.0, 40.0, 90.0))
        instance.deactivate()
        self.assertEqual(list(kernel.contributions(EXT_PAGE_TYPES)), [])
        self.assertEqual(list(kernel.contributions(EXT_UI_SLOTS)), [])
        self.assertIsNone(kernel.service(STATE_SERVICE_ID))
        self.assertFalse(state.health_check())
        with self.assertRaises(StalePluginInstanceError):
            instance.context.get_service(STATE_SERVICE_ID)
        with self.assertRaises(StalePluginInstanceError):
            state.display_style("p")
        with self.assertRaises(StalePluginInstanceError):
            proxy.health_check()
        kernel.shutdown()

    def test_export_restore_state_snapshot_shape(self):
        plugin = DisplayControlsPlugin()
        self.assertEqual(plugin.export_state(), {"schema_version": 1})
        self.assertIsNone(plugin.restore_state({"schema_version": 1}))


class _FakeCancel:
    def __init__(self, cancelled: bool = False) -> None:
        self.cancelled = cancelled

    def raise_if_cancelled(self) -> None:
        if self.cancelled:
            raise RuntimeError("cancelled")


class HomePageProviderTests(unittest.TestCase):
    def setUp(self):
        self.provider = HomePageProvider()

    def test_initial_params_preserve_display_keys_and_validate(self):
        params = self.provider.create_initial_params(
            {
                "params": {
                    "frame_index": "2",
                    "e_flipped": 1,
                    "rotation_deg": "30.5",
                    "extra": {"nested": [1, 2]},
                }
            },
            None,
        )
        self.assertEqual(params["frame_index"], 2)
        self.assertTrue(params["e_flipped"])
        self.assertEqual(params["rotation_deg"], 30.5)
        self.assertEqual(params["extra"], {"nested": [1, 2]})

        interval = self.provider.create_initial_params(
            {"params": {"time_range": (0, 2), "z_rotated": True}}, None
        )
        self.assertEqual(interval["time_range"], [0, 2])
        self.assertTrue(interval["z_rotated"])

        for bad in (
            {"frame_index": 1, "time_range": [0, 2]},
            {"frame_index": True},
            {"time_range": [0]},
            {"rotation_deg": float("nan")},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.provider.create_initial_params({"params": bad}, None)
        self.assertEqual(self.provider.create_initial_params({}, None), {})

    def test_serialize_deserialize_roundtrip_keeps_params_independent(self):
        page = SimpleNamespace(
            page_id="page-1",
            provenance={"params": {"frame_index": 2, "e_flipped": True}},
        )
        payload = self.provider.serialize_page(page)
        self.assertEqual(payload, {"frame_index": 2, "e_flipped": True})
        payload["frame_index"] = 99
        self.assertEqual(page.provenance["params"]["frame_index"], 2)
        cloned = self.provider.deserialize_page(
            {"time_range": [1, 2], "rotation_deg": 15}, 1
        )
        self.assertEqual(cloned, {"time_range": [1, 2], "rotation_deg": 15.0})

    def test_compute_render_model_uses_displayed_current_snapshot(self):
        sentinel = object()
        calls = []

        class FakeData:
            def capture_view_data(
                self,
                view_id=None,
                page_id=None,
                *,
                scope="displayed_current",
                include_source_transforms=True,
            ):
                calls.append((view_id, page_id, scope))
                return sentinel

        page = SimpleNamespace(page_id="page-home")
        self.assertIs(
            self.provider.compute_render_model(page, FakeData(), _FakeCancel()),
            sentinel,
        )
        self.assertEqual(calls, [(None, "page-home", "displayed_current")])
        with self.assertRaises(RuntimeError):
            self.provider.compute_render_model(page, FakeData(), _FakeCancel(True))
        with self.assertRaises(ContractError) as ctx:
            self.provider.compute_render_model(page, None, _FakeCancel())
        self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)

    def test_view_controller_is_widgetless_and_state_roundtrips(self):
        page = SimpleNamespace(page_id="page-home")
        controller = self.provider.create_view_controller("view-1", page, None, None)
        self.assertIsNone(controller.widget())
        exported = controller.export_view_state()
        self.assertEqual(exported["schema_version"], 1)
        controller.restore_view_state(
            {"schema_version": 1, "display_state": {"rotation": 12.5}}
        )
        self.assertEqual(
            controller.export_view_state()["display_state"], {"rotation": 12.5}
        )
        controller.restore_view_state({"schema_version": 99, "display_state": {"ignored": 1}})
        self.assertEqual(
            controller.export_view_state()["display_state"], {"rotation": 12.5}
        )
        controller.on_theme_changed("dark")
        controller.on_view_focus_changed(True)
        controller.on_page_updated(SimpleNamespace(page_id="page-home-2"))
        self.assertEqual(controller.page_id, "page-home-2")
        controller.dispose()
        controller.dispose()
        self.assertEqual(controller.disposed, 1)

    def test_compute_render_model_consumes_crop_chain_display_and_enhancement(self):
        from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
        from bandscope.core.display_style import new_display_style

        nx, ny, ne = 4, 3, 5
        array = (
            np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) + 1.0
        )
        snapshot = DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.VOLUME_3D,
            source_id="src",
            array=array,
            axes=(
                AxisSpec("X", "kx", "1/A", np.linspace(-2.0, 2.0, nx), True, True),
                AxisSpec("Y", "ky", "1/A", np.linspace(-1.0, 1.0, ny), True, True),
                AxisSpec("E", "E", "eV", np.arange(ne, dtype=np.float64), True, True),
            ),
            data_generation=1,
            metadata={"axes_roles": ["X", "Y", "E"], "source_shape": (nx, ny, ne)},
        )

        class FakeData:
            def capture_view_data(
                self,
                view_id=None,
                page_id=None,
                *,
                scope="displayed_current",
                include_source_transforms=True,
            ):
                self.last = (view_id, page_id, scope)
                return snapshot

        style = new_display_style(
            levels=(10.0, 40.0, 90.0), opacity_points=[[0.0, 0.0], [1.0, 1.0]]
        )
        style["opacity"]["interpolation"] = "linear"
        region = {
            "region_id": "r1",
            "name": "R1",
            "label": "R1",
            "view": "3d",
            "axes": ("X", "Y", "E"),
            "bounds": (0.0, 2.0, 0.0, 1.0, 0.0, 2.0),
            "enabled": True,
            "style": style,
            "projection_visible": True,
        }
        params = {
            "frame_index": 0,
            "crop_regions": [
                {
                    "view": "3d",
                    "axes": ("X", "Y", "E"),
                    "bounds": (-2.0, 0.667, -1.0, 0.0, 0.0, 2.0),
                    "e_flip": False,
                    "operation": "crop",
                    "rotation_angle": 0.0,
                    "logical_bounds": (0, 2, 0, 1, 0, 2),
                }
            ],
            "display_style": style,
            "colormap": "viridis",
            "local_enhancement": {
                "background": style,
                "regions": [region],
                "revision": 1,
                "common": False,
            },
        }
        page = SimpleNamespace(page_id="page-home", provenance={"params": params})
        model = self.provider.compute_render_model(page, FakeData(), _FakeCancel())
        self.assertEqual(tuple(model.array.shape), (3, 2, 3))
        np.testing.assert_allclose(model.array, array[:3, :2, :3])
        self.assertEqual(model.metadata["colormap"], "viridis")
        self.assertEqual(model.metadata["display_style"]["levels"], (10.0, 40.0, 90.0))
        self.assertIn("enhancement", model.metadata)
        fields = model.metadata["enhancement"]
        self.assertTrue(fields["active"])
        self.assertEqual(tuple(fields["color"].shape), (3, 2, 3))
        self.assertEqual(tuple(fields["alpha"].shape), (3, 2, 3))

    def test_home_export_payload_mat_npz_with_crop_and_all_frames(self):
        import io

        from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec

        nx, ny, ne, nt = 4, 3, 5, 2
        array = np.arange(nx * ny * ne * nt, dtype=np.float32).reshape(nx, ny, ne, nt) + 1.0
        axes = (
            AxisSpec("X", "kx", "1/A", np.linspace(-2.0, 2.0, nx), True, True),
            AxisSpec("Y", "ky", "1/A", np.linspace(-1.0, 1.0, ny), True, True),
            AxisSpec("E", "E", "eV", np.arange(ne, dtype=np.float64), True, True),
        )
        scan = ScanAxisSpec("time", "Delay", "fs", np.asarray([0.0, 10.0]), True, nt)
        snapshot = DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=DataKind.VOLUME_4D,
            source_id="src",
            array=array,
            axes=axes,
            data_generation=1,
            scan=scan,
            metadata={"has_scan_axis": True, "scan_type": "time"},
        )

        class FakeData:
            def capture_view_data(
                self, view_id=None, page_id=None, *, scope="displayed_current",
                include_source_transforms=True,
            ):
                return snapshot

        page = SimpleNamespace(
            page_id="page-home-export", title="主页", page_kind="builtin:home",
            provenance={"params": {"crop_bounds": [1, 2, 1, 2, 2, 3]}},
        )
        self.assertEqual(tuple(self.provider.export_formats), ("npz", "mat"))
        info = self.provider.export_dialog_info(page)
        self.assertEqual(info["title"], "Save current slice cube")
        self.assertEqual(info["default_name"], "slice_cube.mat")
        self.assertFalse(info["allow_tabular"])
        payload = self.provider.export_payload(page, "npz", FakeData())
        self.assertEqual(payload.suggested_filename, "slice_cube.npz")
        with np.load(io.BytesIO(payload.data), allow_pickle=False) as archive:
            self.assertEqual(
                set(archive.files),
                {"sample", "kx", "ky", "E", "time", "data_scope_id", "data_scope_label", "crop_bounds"},
            )
            np.testing.assert_array_equal(archive["sample"], array[1:3, 1:3, 2:4, :])
            self.assertEqual(tuple(archive["sample"].shape), (2, 2, 2, 2))
            np.testing.assert_allclose(archive["kx"], np.linspace(-2.0, 2.0, nx)[1:3])
            np.testing.assert_allclose(archive["ky"], np.linspace(-1.0, 1.0, ny)[1:3])
            np.testing.assert_allclose(archive["E"], np.arange(ne, dtype=np.float64)[2:4])
            np.testing.assert_allclose(archive["time"], [0.0, 10.0])
            self.assertEqual(archive["crop_bounds"].tolist(), [1, 2, 1, 2, 2, 3])
        mat = self.provider.export_payload(page, "mat", FakeData())
        self.assertEqual(mat.suggested_filename, "slice_cube.mat")
        from scipy.io import loadmat

        loaded = loadmat(io.BytesIO(mat.data))
        np.testing.assert_array_equal(loaded["sample"], array[1:3, 1:3, 2:4, :])
        self.assertIn("time", loaded)

    def test_export_payload_rejects_unsupported_format(self):
        with self.assertRaises(ContractError) as ctx:
            self.provider.export_payload(SimpleNamespace(page_id="p"), "png", None)
        self.assertIs(ctx.exception.code, ErrorCode.UNSUPPORTED_FORMAT)


class DisplayControlsStateTests(unittest.TestCase):
    def setUp(self):
        self.service = DisplayControlsService(None)
        self.addCleanup(self.service.close)

    def test_default_style_and_canonicalization(self):
        style = self.service.display_style()
        self.assertEqual(style["levels"], (0.0, 50.0, 100.0))
        self.assertEqual(style["colormap_range"], (0.0, 1.0))
        self.assertEqual(style["opacity"]["interpolation"], "smooth")

        style = self.service.set_levels("p", -10, 50, 150)
        self.assertEqual(style["levels"], (0.0, 50.0, 100.0))

        # 色带截断：顺序颠倒自动归一为升序，越界夹紧到 [0, 1]。
        style = self.service.set_colormap_range("p", 0.8, 0.2)
        self.assertEqual(style["colormap_range"], (0.2, 0.8))
        style = self.service.set_colormap_range("p", -1.0, 2.0)
        self.assertEqual(style["colormap_range"], (0.0, 1.0))
        self.assertEqual(self.service.colormap("p"), "magma")
        self.assertEqual(self.service.set_colormap("p", "viridis"), "viridis")
        self.assertEqual(self.service.colormap("p"), "viridis")
        # 改色阶不应丢失色带与色带截断。
        style = self.service.set_levels("p", 5, 55, 95)
        self.assertEqual(style["colormap_range"], (0.0, 1.0))
        self.assertEqual(self.service.colormap("p"), "viridis")

    def test_opacity_pchip_linear_and_step_semantics(self):
        points = [[0.0, 0.0], [0.25, 0.6], [0.75, 0.2], [1.0, 1.0]]
        smooth = self.service.set_opacity_points("p", points, interpolation="smooth")
        opacity = smooth["opacity"]
        self.assertEqual(opacity["interpolation"], "smooth")
        self.assertEqual(opacity["points"], points)
        # 未拆分时按 PCHIP 公式即时求值（不强制存 segments）。
        smooth_mid = evaluate_opacity_curve(
            0.375, opacity["points"], interpolation="smooth", segments=opacity.get("segments")
        )
        linear_mid = evaluate_opacity_curve(0.375, points, interpolation="linear")
        self.assertAlmostEqual(float(smooth_mid), 0.5375, places=6)
        self.assertAlmostEqual(float(linear_mid), 0.5, places=6)
        self.assertNotAlmostEqual(float(smooth_mid), float(linear_mid), places=4)

        linear = self.service.set_opacity_interpolation("p", "linear")
        opacity = linear["opacity"]
        self.assertEqual(opacity["interpolation"], "linear")
        self.assertNotIn("segments", opacity)
        self.assertEqual(self.service.display_style("p")["opacity"]["interpolation"], "linear")
        self.assertAlmostEqual(
            float(evaluate_opacity_curve(0.5, points, interpolation="linear")), 0.4, places=9
        )

        # 阶跃：重复强度保留顺序；重复点处取最后一点，零宽段为 None。
        step_points = [[0.0, 0.0], [0.5, 0.1], [0.5, 0.9], [1.0, 1.0]]
        step = self.service.set_opacity_points("p", step_points, interpolation="linear")
        saved_points = step["opacity"]["points"]
        self.assertEqual(saved_points, step_points)
        segments = linear_opacity_segments(step_points)
        self.assertEqual(len(segments), 3)
        self.assertIsNone(segments[1])
        self.assertAlmostEqual(
            float(
                evaluate_opacity_curve(
                    0.5, saved_points, interpolation="linear", segments=segments
                )
            ),
            0.9,
            places=9,
        )
        self.assertAlmostEqual(
            float(evaluate_opacity_curve(0.499999, saved_points, interpolation="linear")),
            0.1,
            places=4,
        )

    def test_split_smooth_segments_preserved_when_levels_change(self):
        points = [[0.0, 0.0], [0.25, 0.6], [0.75, 0.2], [1.0, 1.0]]
        self.service.set_opacity_points("p", points, interpolation="smooth")
        base_segments = resolved_opacity_segments(points, "smooth")
        new_points, new_segments, index = insert_opacity_point(
            points, 0.5, interpolation="smooth", segments=base_segments
        )
        self.assertEqual(index, 2)
        style = self.service.set_opacity_points(
            "p", new_points, interpolation="smooth", segments=new_segments
        )
        self.assertEqual(style["opacity"]["segments"], new_segments)
        after_levels = self.service.set_levels("p", 10, 55, 90)
        expected_points = [[float(x), float(y)] for x, y in new_points]
        self.assertEqual(after_levels["opacity"]["points"], expected_points)
        self.assertEqual(after_levels["opacity"]["segments"], new_segments)
        # 切换插值后旧分段不再沿用。
        toggled = self.service.set_opacity_interpolation("p", "linear")
        self.assertNotIn("segments", toggled["opacity"])

    def test_cumulative_histogram_uses_finite_samples(self):
        values = np.array([0.0, 1.0, 2.0, 3.0, np.nan, np.inf, 3.0], dtype=np.float64)
        histogram = self.service.histogram_for_array(values)
        self.assertEqual(histogram["total"], 5)
        thresholds = np.asarray(histogram["thresholds"], dtype=np.float64)
        counts = np.asarray(histogram["counts"], dtype=np.int64)
        expected = cumulative_counts(values, thresholds)
        np.testing.assert_array_equal(counts, expected)
        self.assertEqual(histogram["data_range"], (0.0, 3.0))
        self.assertTrue(np.all(np.diff(counts) <= 0))
        snapshot = SimpleNamespace(array=values)
        snapshot_histogram = self.service.histogram_for_snapshot(snapshot)
        np.testing.assert_array_equal(snapshot_histogram["counts"], counts)
        self.assertEqual(self.service.histogram_for_array(np.array([np.nan]))["total"], 0)

    def test_camera_pose_normalization_and_field_specific_commit(self):
        default = self.service.camera_pose("v")
        self.assertAlmostEqual(default["azimuth"], DEFAULT_CAMERA_AZIMUTH)
        self.assertAlmostEqual(default["elevation"], DEFAULT_CAMERA_ELEVATION)
        self.assertAlmostEqual(default["roll"], 0.0)
        self.assertAlmostEqual(default["distance"], DEFAULT_CAMERA_DISTANCE)
        self.assertAlmostEqual(DEFAULT_CAMERA_ELEVATION, 35.264389682754654, places=9)

        wrapped = self.service.set_camera_pose(
            "v", {"azimuth": 200, "elevation": 120, "roll": -200, "distance": -5}
        )
        self.assertAlmostEqual(wrapped["azimuth"], -160.0)
        self.assertAlmostEqual(wrapped["elevation"], 90.0)
        self.assertAlmostEqual(wrapped["roll"], 160.0)
        self.assertAlmostEqual(wrapped["distance"], 0.01)

        self.service.set_camera_pose(
            "v", {"azimuth": 30.0, "elevation": 20.0, "roll": 10.0, "distance": 123.456789}
        )
        merged = self.service.set_camera_pose(
            "v",
            {"azimuth": 77.7, "elevation": 0.0, "roll": 0.0, "distance": 1.0},
            field="azimuth",
        )
        self.assertAlmostEqual(merged["azimuth"], 77.7)
        self.assertEqual(merged["elevation"], 20.0)
        self.assertEqual(merged["roll"], 10.0)
        self.assertEqual(merged["distance"], 123.456789)

    def test_rotation_guard_rejects_stale_out_of_order_results(self):
        controller = RotationController("v")
        controller.preview(30.0)
        request_old = controller.issue_request()
        controller.preview(45.0)
        self.assertFalse(controller.accept_result(request_old, 30.0))
        self.assertEqual(controller.applied_revision, 0)

        controller.commit(45.0)
        request = controller.issue_request()
        self.assertTrue(controller.accept_result(request, 45.0))
        self.assertAlmostEqual(controller.applied_angle, 45.0)
        self.assertEqual(controller.applied_revision, 1)

        # 同代次最新请求胜出；更早请求的结果到达必须忽略。
        first = controller.issue_request()
        second = controller.issue_request()
        self.assertFalse(controller.accept_result(first, 45.0))
        self.assertTrue(controller.accept_result(second, 45.0))
        self.assertEqual(controller.applied_revision, 2)
        # 角度不吻合的结果也拒绝。
        third = controller.issue_request()
        self.assertFalse(controller.accept_result(third, 44.0))
        self.assertTrue(controller.accept_result(third, 45.0))

        # 预览立即生效：旧请求结果绝不覆盖新预览角度。
        controller.preview(80.0)
        self.assertAlmostEqual(controller.angle, 80.0)
        self.assertTrue(controller.previewing)
        self.assertFalse(controller.accept_result(third, 45.0))
        self.assertGreaterEqual(controller.stale_ignored, 4)

    def test_service_rotation_flow_and_events(self):
        events = []
        self.service.add_listener(lambda event, payload: events.append((event, payload)))
        request = self.service.commit_rotation("v", 25.0)
        self.assertTrue(self.service.accept_rotation_result("v", request, 25.0))
        self.assertEqual(self.service.rotation("v").applied_angle, 25.0)
        preview_token = self.service.preview_rotation("v", 40.0)
        self.assertAlmostEqual(preview_token, 40.0)
        self.assertFalse(self.service.accept_rotation_result("v", request, 25.0))
        topics = [name for name, _ in events]
        self.assertIn("rotation_changed", topics)
        self.assertIn("rotation_applied", topics)
        self.assertIn("rotation_stale_ignored", topics)

    def test_interval_remember_and_restore(self):
        space = AxisSpace(
            "delay",
            np.array([0.0, 10.0, 20.0, 30.0]),
            label="Delay",
            unit="fs",
            source="file",
        )
        interval = space.as_interval(low=5.0, up=25.0, locked=False)
        self.service.remember_interval("p", "time", space, interval)
        interval.set_low(0.0)  # 修改原对象不得改写已记住的快照
        restored = self.service.restore_interval("p", "time", space)
        self.assertIsNotNone(restored)
        self.assertAlmostEqual(restored.low, 5.0)
        self.assertAlmostEqual(restored.up, 25.0)
        self.assertAlmostEqual(restored.center, 15.0)
        self.assertFalse(restored.locked)
        self.assertIsNone(self.service.restore_interval("other", "time", space))

    def test_service_close_seals_every_entry_point(self):
        self.service.add_listener(lambda *_: None)
        self.service.close()
        self.assertFalse(self.service.health_check())
        with self.assertRaises(StalePluginInstanceError):
            self.service.display_style()
        with self.assertRaises(StalePluginInstanceError):
            self.service.add_listener(lambda *_: None)
        with self.assertRaises(StalePluginInstanceError):
            self.service.set_active("v", "p")
        self.assertEqual(list(self.service._listeners), [])


if __name__ == "__main__":
    unittest.main()
