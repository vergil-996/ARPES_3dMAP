# -*- coding: utf-8 -*-
"""显示目标（可选协议）与显示控制服务/色阶卡片的路由同步测试。"""
from __future__ import annotations

import copy
import os
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.display_controls.home_page import HomePageProvider
from bandscope.builtin.display_controls.state import DisplayControlsService
from bandscope.builtin.display_controls.widgets import LevelsCard
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.core.display_target import DISPLAY_TARGET_KEYS, DisplayTarget
from bandscope.core.slice_locator_scene import SliceLocatorScene


def _ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _FakeWorkspace:
    def __init__(self) -> None:
        self.pages = {}
        self.calls = []
        self.views = []

    def add_page(self, page) -> None:
        self.pages[str(page.page_id)] = page

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def update_page_params(self, page_id, params, *, recompute=True):
        self.calls.append((str(page_id), copy.deepcopy(dict(params)), bool(recompute)))
        page = self.pages.get(str(page_id))
        if page is not None:
            page.provenance.setdefault("params", {}).update(copy.deepcopy(dict(params)))
        return SimpleNamespace(ok=True, code="ok", message="updated")

    def list_views(self):
        return tuple(self.views)


class _FakeCtx:
    def __init__(self, workspace, contributions=()) -> None:
        self._workspace = workspace
        self._contributions = list(contributions)
        self.published = []

    def get_service(self, service_id, *, required=False):
        if service_id == CORE_WORKSPACE:
            return self._workspace
        if required:
            raise KeyError(service_id)
        return None

    def contributions(self, extension_point):
        if extension_point == EXT_PAGE_TYPES:
            return tuple(self._contributions)
        return ()

    def publish(self, topic, payload):
        self.published.append((str(topic), dict(payload)))


class _TargetProvider:
    def __init__(self, page_kind, resolver):
        self.page_kind = str(page_kind)
        self._resolver = resolver
        self.calls = []

    def display_target(self, page):
        self.calls.append(str(getattr(page, "page_id", "")))
        return self._resolver(page)


class _PlainProvider:
    page_kind = "fake:plain"


class DisplayTargetProtocolTests(unittest.TestCase):
    def test_protocol_defaults_and_supports(self):
        self.assertIn("levels", DISPLAY_TARGET_KEYS)
        self.assertIn("colormap_range", DISPLAY_TARGET_KEYS)
        self.assertIn("intensity_map", DISPLAY_TARGET_KEYS)
        target = DisplayTarget()
        self.assertEqual(target.style, {})
        self.assertEqual(target.write({"levels": (0, 50, 100)}), {})
        self.assertTrue(target.editable)
        self.assertTrue(target.supports("levels"))
        self.assertFalse(target.supports("unknown"))
        narrow = DisplayTarget(writable=("levels",))
        self.assertTrue(narrow.supports("levels"))
        self.assertFalse(narrow.supports("colormap_range"))


class DisplayTargetServiceRoutingTests(unittest.TestCase):
    def make_service(self):
        workspace = _FakeWorkspace()
        state = {
            "levels": (10.0, 50.0, 90.0),
            "colormap_range": (0.1, 0.9),
            "updates": [],
        }

        def resolver(page):
            if getattr(page, "no_target", False):
                return None
            if getattr(page, "bad_target", False):
                return object()

            def write(updates):
                state["updates"].append(copy.deepcopy(dict(updates)))
                if "levels" in updates:
                    state["levels"] = tuple(float(v) for v in updates["levels"])
                if "colormap_range" in updates:
                    state["colormap_range"] = tuple(float(v) for v in updates["colormap_range"])
                return {"segments": [list(state["levels"]), list(state["colormap_range"])]}

            return DisplayTarget(
                style={
                    "levels": state["levels"],
                    "colormap_range": state["colormap_range"],
                    "intensity_map": "线性",
                },
                write=write,
                editable=bool(getattr(page, "target_editable", True)),
                writable=("levels", "colormap_range", "intensity_map"),
                mixed=("gray",),
                target_id=f"{page.page_id}:test",
            )

        provider = _TargetProvider("fake:target", resolver)
        ctx = _FakeCtx(workspace, (provider, _PlainProvider()))
        service = DisplayControlsService(ctx, plugin_id="builtin.display_controls")
        self.addCleanup(service.close)
        return service, workspace, state, provider

    def test_service_routes_style_updates_to_display_target_without_page_style_write(self):
        service, workspace, state, provider = self.make_service()
        page = SimpleNamespace(
            page_id="p-target",
            page_kind="fake:target",
            source_id="s",
            provenance={"params": {"segments": []}},
        )
        workspace.add_page(page)
        service.set_active("v-target", "p-target")
        target = service.display_target("p-target")
        self.assertIsInstance(target, DisplayTarget)
        self.assertEqual(target.target_id, "p-target:test")
        style = service.display_style("p-target")
        self.assertEqual(style["levels"], (10.0, 50.0, 90.0))
        self.assertEqual(style["colormap_range"], (0.1, 0.9))
        self.assertEqual(style["intensity_map"], "线性")
        self.assertEqual(service.display_target("missing"), None)
        style = service.set_levels("p-target", 20, 60, 80)
        self.assertEqual(state["updates"][-1], {"levels": (20.0, 60.0, 80.0)})
        self.assertEqual(style["levels"], (20.0, 60.0, 80.0))
        self.assertEqual(workspace.calls[-1][1], {"segments": [[20.0, 60.0, 80.0], [0.1, 0.9]]})
        self.assertEqual(workspace.calls[-1][2], False)
        style = service.set_colormap_range("p-target", 0.2, 0.8)
        self.assertEqual(state["updates"][-1], {"colormap_range": (0.2, 0.8)})
        self.assertEqual(style["colormap_range"], (0.2, 0.8))
        # 目标不声明 colormap：色带名仍走页面级参数，页面 display_style 不变。
        self.assertEqual(service.set_colormap("p-target", "viridis"), "viridis")
        self.assertEqual(workspace.calls[-1][1], {"colormap": "viridis"})
        self.assertEqual(service.colormap("p-target"), "viridis")
        self.assertFalse(any("display_style" in call[1] for call in workspace.calls))
        # 目标不支持的透明度编辑不写页面级 display_style。
        before_calls = len(workspace.calls)
        style = service.update_display_style("p-target", opacity_points=[[0.0, 0.0], [1.0, 1.0]])
        self.assertEqual(len(workspace.calls), before_calls)
        self.assertEqual(style["levels"], (20.0, 60.0, 80.0))
        self.assertGreaterEqual(len(provider.calls), 1)

    def test_service_keeps_page_level_style_when_no_target_or_editable_false(self):
        service, workspace, state, _provider = self.make_service()
        plain = SimpleNamespace(
            page_id="p-plain",
            page_kind="fake:plain",
            source_id="s",
            provenance={"params": {}},
        )
        workspace.add_page(plain)
        style = service.set_levels("p-plain", 5, 45, 95)
        self.assertEqual(style["levels"], (5.0, 45.0, 95.0))
        self.assertEqual(workspace.calls[-1][1]["display_style"]["levels"], (5.0, 45.0, 95.0))
        self.assertEqual(service.set_colormap("p-plain", "plasma"), "plasma")
        self.assertEqual(service.colormap("p-plain"), "plasma")
        self.assertEqual(workspace.calls[-1][1], {"colormap": "plasma"})
        # 缺页 / 返回 None / 非法目标对象均降级为页面级行为。
        service.set_levels("p-missing", 1, 2, 3)
        self.assertIn("display_style", workspace.calls[-1][1], "p-missing")
        for page_id, kwargs in (
            ("p-none", {"no_target": True}),
            ("p-bad", {"bad_target": True}),
        ):
            page = SimpleNamespace(
                page_id=page_id,
                page_kind="fake:target",
                source_id="s",
                provenance={"params": {}},
                **kwargs,
            )
            workspace.add_page(page)
            service.set_levels(page_id, 1, 2, 3)
            self.assertIn("display_style", workspace.calls[-1][1], page_id)
        # 目标不可编辑时不写入参数。
        frozen = SimpleNamespace(
            page_id="p-frozen",
            page_kind="fake:target",
            source_id="s",
            provenance={"params": {}},
            target_editable=False,
        )
        workspace.add_page(frozen)
        before = len(workspace.calls)
        updates_before = len(state["updates"])
        service.set_levels("p-frozen", 11, 22, 33)
        self.assertEqual(len(workspace.calls), before)
        self.assertEqual(len(state["updates"]), updates_before)
        # 空 page_id 不解析目标。
        self.assertIsNone(service.display_target(""))


class LevelsCardTargetStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def make_service(self, target):
        class _CardService:
            def __init__(self):
                self.target_value = target
                self.listeners = []

            def add_listener(self, callback):
                self.listeners.append(callback)

            def remove_listener(self, callback):
                if callback in self.listeners:
                    self.listeners.remove(callback)

            def display_style(self, page_id):
                levels = (30.0, 50.0, 70.0)
                color_range = (0.1, 0.9)
                target = self.target_value
                if target is not None and isinstance(target.style, dict):
                    raw_levels = target.style.get("levels")
                    if isinstance(raw_levels, (list, tuple)) and len(raw_levels) == 3:
                        levels = tuple(
                            float(levels[index]) if value is None else float(value)
                            for index, value in enumerate(raw_levels)
                        )
                    raw_range = target.style.get("colormap_range")
                    if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
                        color_range = tuple(
                            float(color_range[index]) if value is None else float(value)
                            for index, value in enumerate(raw_range)
                        )
                return {
                    "levels": levels,
                    "colormap_range": color_range,
                    "opacity": {"interpolation": "linear", "points": [[0.0, 0.0], [1.0, 1.0]]},
                }

            def colormap(self, page_id):
                return "magma"

            def display_target(self, page_id):
                return self.target_value

            def set_levels(self, *args):
                return {}

            def set_colormap(self, *args):
                return "magma"

            def set_colormap_range(self, *args):
                return {}

        return _CardService()

    def test_levels_card_syncs_target_editability_mixed_tooltip_and_restores(self):
        target = DisplayTarget(
            style={"levels": (10.0, 50.0, 90.0), "colormap_range": (0.2, 0.8)},
            write=lambda _updates: {},
            editable=False,
            writable=("levels", "colormap_range"),
            mixed=("black", "gray", "colormap_start"),
        )
        service = self.make_service(target)
        card = LevelsCard(None, service=service)
        self.addCleanup(card.deleteLater)
        card.bind_page("p-1")
        self.assertFalse(card.levels_editor.isEnabled())
        self.assertFalse(card.colormap_range_editor.isEnabled())
        self.assertIn("多值", card.levels_editor.toolTip())
        self.assertIn("多值", card.colormap_range_editor.toolTip())
        self.assertEqual(card.levels_editor.black.value(), 10)
        self.assertEqual(card.levels_editor.gray.value(), 50)
        self.assertEqual(card.levels_editor.white.value(), 90)
        self.assertEqual(card.colormap_range_editor.cmap_low.value(), 200)
        self.assertEqual(card.colormap_range_editor.cmap_high.value(), 800)
        # 目标可编辑且无多值：恢复启用与共同值提示。
        service.target_value = DisplayTarget(
            style={"levels": (20.0, 55.0, 85.0), "colormap_range": (0.15, 0.75)},
            write=lambda _updates: {},
            editable=True,
            writable=("levels", "colormap_range"),
            mixed=(),
        )
        card.sync_from_state()
        self.assertTrue(card.levels_editor.isEnabled())
        self.assertTrue(card.colormap_range_editor.isEnabled())
        self.assertEqual(card.levels_editor.toolTip(), "当前选中段的共同值")
        self.assertEqual(card.colormap_range_editor.toolTip(), "当前选中段的共同值")
        # 无目标（普通页面）：保持既有页面级样式与默认可用态。
        service.target_value = None
        card.sync_from_state()
        self.assertTrue(card.levels_editor.isEnabled())
        self.assertTrue(card.colormap_range_editor.isEnabled())
        self.assertEqual(card.levels_editor.black.value(), 30)
        self.assertNotIn("当前选中段", card.levels_editor.toolTip())
        self.assertNotIn("多值", card.levels_editor.toolTip())


class HomePageSliceLocatorSceneTests(unittest.TestCase):
    def test_home_provider_returns_scene_only_for_single_layer_slice(self):
        def axis(role, values, label="", unit=""):
            arr = np.asarray(values, dtype=np.float64)
            diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
            return AxisSpec(
                role=role,
                label=label or role,
                unit=unit,
                values=arr,
                is_monotonic=bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0)),
                is_uniform=bool(diffs.size == 0 or np.allclose(diffs, diffs[0])),
            )

        snapshot = DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.VOLUME_3D,
            source_id="s",
            array=np.arange(4 * 3 * 5, dtype=np.float32).reshape(4, 3, 5),
            axes=(
                axis("X", np.linspace(-1.0, 1.0, 4), "kx", "Å⁻¹"),
                axis("Y", np.linspace(-2.0, 2.0, 3), "ky", "Å⁻¹"),
                axis("E", np.linspace(1.6, -1.6, 5), "E", "eV"),
            ),
            data_generation=3,
        )

        class _FakeData:
            def __init__(self):
                self.calls = []

            def capture_view_data(self, *, page_id, scope):
                self.calls.append((page_id, scope))
                return snapshot

        provider = HomePageProvider()
        page = SimpleNamespace(
            page_id="home-1",
            source_id="s",
            provenance={
                "params": {
                    "slice_info": {"axis": 2, "index": 1, "mode": "slice"},
                    "axis_interval": {
                        "axis_key": "E",
                        "minimum": -1.6,
                        "maximum": 1.6,
                        "low": 0.4,
                        "up": 1.2,
                        "locked": False,
                    },
                    "display_style": {
                        "display_mode": "independent",
                        "levels": (10, 50, 90),
                        "opacity_mode": "log",
                        "colormap_range": (0.1, 0.9),
                    },
                    "colormap": "plasma",
                    "e_flipped": True,
                }
            },
        )
        data = _FakeData()
        scene = provider.slice_locator_scene(page, data)
        self.assertIsInstance(scene, SliceLocatorScene)
        self.assertEqual(scene.page_id, "home-1")
        self.assertEqual(scene.axis, 2)
        self.assertEqual(scene.space.key, "E")
        np.testing.assert_allclose(scene.space.coords, snapshot.axes[2].values)
        self.assertAlmostEqual(scene.interval.low, 0.4)
        self.assertAlmostEqual(scene.interval.up, 1.2)
        self.assertEqual(tuple(np.asarray(scene.volume).shape), (4, 3, 5))
        self.assertEqual(scene.display, ((10.0, 50.0, 90.0), "plasma", "log"))
        self.assertTrue(scene.flip_desired)
        self.assertFalse(scene.include_zero)
        self.assertTrue(scene.exact)
        hash(scene.data_key)
        self.assertEqual(data.calls, [("home-1", "displayed_current")])
        # 无单层切片参数 / 无数据服务：不显示定位器。
        plain_page = SimpleNamespace(
            page_id="home-2", source_id="s", provenance={"params": {}}
        )
        self.assertIsNone(provider.slice_locator_scene(plain_page, data))
        self.assertIsNone(provider.slice_locator_scene(page, None))


if __name__ == "__main__":
    unittest.main()
