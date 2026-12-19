# -*- coding: utf-8 -*-
"""局部增强 ↔ 显示控制卡片：外部显示目标的回显、写入路由与背景恢复。"""
from __future__ import annotations

import copy
import os
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.builtin.display_controls.state import (
    EXTERNAL_STYLE_SYNC_TOPIC,
    DisplayControlsService,
    ExternalDisplayTarget,
)
from bandscope.core.display_style import new_display_style
from bandscope.core.display_target import DisplayTarget
from bandscope.contracts.services import CORE_WORKSPACE


def _ensure_app():
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _FakeWorkspace:
    def __init__(self):
        self.pages = {}
        self.calls = []
        self.views = []

    def add_page(self, page):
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


class _Disposable:
    def __init__(self):
        self.disposed = 0

    def dispose(self):
        self.disposed += 1


class _FakeCtx:
    def __init__(self, workspace):
        self._workspace = workspace
        self.published = []
        self.subscriptions = []

    def get_service(self, service_id, *, required=False):
        if service_id == CORE_WORKSPACE:
            return self._workspace
        if required:
            raise KeyError(service_id)
        return None

    def contributions(self, extension_point):
        return ()

    def publish(self, topic, payload):
        self.published.append((str(topic), dict(payload)))

    def subscribe(self, topic, handler):
        disposable = _Disposable()
        self.subscriptions.append((str(topic), handler, disposable))
        return disposable


def _page(page_id="p1"):
    return SimpleNamespace(
        page_id=page_id,
        page_kind="fake:plain",
        source_id="s",
        provenance={"params": {}},
    )


class ExternalTargetServiceTests(unittest.TestCase):
    def setUp(self):
        self.workspace = _FakeWorkspace()
        self.page = _page()
        self.workspace.add_page(self.page)
        self.ctx = _FakeCtx(self.workspace)
        self.service = DisplayControlsService(self.ctx, plugin_id="builtin.display_controls")
        self.addCleanup(self.service.close)
        self.service.set_active("v1", "p1")
        self.events = []
        self.service.add_listener(
            lambda event, payload: self.events.append((event, dict(payload)))
        )
        self.topic, self.handler, self.disposable = self.ctx.subscriptions[-1]

    def _sync(self, target, style, *, colormap="magma", editable=None):
        payload = {
            "page_id": "p1",
            "target": list(target),
            "style": copy.deepcopy(dict(style)),
            "colormap": colormap,
        }
        if editable is not None:
            payload["editable"] = editable
        self.assertTrue(self.handler(payload))

    def test_service_subscribes_to_local_enhancement_topic(self):
        self.assertEqual(self.topic, EXTERNAL_STYLE_SYNC_TOPIC)
        self.service.close()
        self.assertEqual(self.disposable.disposed, 1)

    def test_sync_updates_memory_and_card_echo_without_page_params(self):
        style = new_display_style(levels=(10.0, 50.0, 90.0), colormap_range=(0.1, 0.9))
        self._sync(("region", "r1"), style, colormap="viridis")
        self.assertEqual(self.workspace.calls, [])
        external = self.service.external_display_target("p1")
        self.assertIsInstance(external, ExternalDisplayTarget)
        self.assertEqual(external.descriptor(), ("region", "r1"))
        self.assertEqual(external.colormap, "viridis")
        self.assertTrue(external.editable)
        style_read = self.service.display_style("p1")
        self.assertEqual(tuple(style_read["levels"]), (10.0, 50.0, 90.0))
        self.assertEqual(tuple(style_read["colormap_range"]), (0.1, 0.9))
        self.assertEqual(self.service.colormap("p1"), "viridis")
        target = self.service.display_target("p1")
        self.assertIsInstance(target, DisplayTarget)
        self.assertTrue(target.editable)
        self.assertTrue(target.supports("levels"))
        self.assertFalse(target.supports("colormap"))
        self.assertTrue(self.events)
        event, payload = self.events[-1]
        self.assertEqual(event, "style_changed")
        self.assertIs(payload.get("echo"), True)
        self.assertNotIn("target", payload)
        self.assertEqual(tuple(payload["style"]["levels"]), (10.0, 50.0, 90.0))
        self.assertEqual(payload["colormap"], "viridis")
        self.assertEqual(self.workspace.calls, [])
        # _notify 同时把回显广播到事件总线（带 echo 标记避免局部增强误提交）。
        topic, published = self.ctx.published[-1]
        self.assertEqual(topic, "builtin.display_controls.style_changed")
        self.assertIs(published.get("echo"), True)
        self.assertNotIn("target", published)

    def test_region_writes_only_emit_target_marked_style_changed(self):
        style = new_display_style(levels=(10.0, 50.0, 90.0))
        self._sync(("region", "r1"), style, colormap="viridis")
        result = self.service.set_levels("p1", 20.0, 60.0, 80.0)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(tuple(result["levels"]), (20.0, 60.0, 80.0))
        event, payload = self.events[-1]
        self.assertEqual(event, "style_changed")
        self.assertIs(payload.get("target"), True)
        self.assertEqual(payload.get("external_target"), ["region", "r1"])
        self.assertEqual(tuple(payload["style"]["levels"]), (20.0, 60.0, 80.0))
        self.assertEqual(
            tuple(self.service.external_display_target("p1").style["levels"]),
            (20.0, 60.0, 80.0),
        )
        # 色带范围与强度映射同样不写页面级 display_style。
        self.service.set_colormap_range("p1", 0.2, 0.8)
        self.assertEqual(self.workspace.calls, [])
        self.assertIs(self.events[-1][1].get("target"), True)
        self.assertEqual(
            tuple(self.events[-1][1]["style"]["colormap_range"]), (0.2, 0.8)
        )
        self.service.update_display_style("p1", opacity_mode="对数")
        self.assertEqual(self.workspace.calls, [])
        self.assertIs(self.events[-1][1].get("target"), True)
        self.assertEqual(self.events[-1][1]["style"]["opacity_mode"], "对数")
        self.service.set_opacity_points(
            "p1", [[0.0, 0.0], [0.5, 0.2], [1.0, 1.0]]
        )
        self.assertEqual(self.workspace.calls, [])
        self.assertIs(self.events[-1][1].get("target"), True)
        self.assertFalse(
            any("display_style" in params for _, params, _ in self.workspace.calls)
        )

    def test_colormap_stays_page_level_while_external_target_active(self):
        style = new_display_style(levels=(10.0, 50.0, 90.0))
        self._sync(("region", "r1"), style, colormap="viridis")
        self.assertEqual(self.service.set_colormap("p1", "plasma"), "plasma")
        self.assertEqual(self.workspace.calls[-1][1], {"colormap": "plasma"})
        self.assertEqual(self.service.colormap("p1"), "plasma")
        self.assertEqual(self.service.external_display_target("p1").colormap, "plasma")
        self.assertFalse(
            any("display_style" in params for _, params, _ in self.workspace.calls)
        )

    def test_background_target_clears_external_and_restores_page_level_writes(self):
        style = new_display_style(levels=(10.0, 50.0, 90.0))
        self._sync(("region", "r1"), style)
        self.service.set_levels("p1", 20.0, 60.0, 80.0)
        self.assertEqual(self.workspace.calls, [])
        self._sync(("background", None), new_display_style(levels=(0.0, 50.0, 100.0)))
        self.assertIsNone(self.service.external_display_target("p1"))
        self.assertEqual(self.workspace.calls, [])
        # 卡片回显回到页面样式（内存默认样式），不写页面参数。
        self.assertEqual(tuple(self.service.display_style("p1")["levels"]), (0.0, 50.0, 100.0))
        self.assertIs(self.events[-1][1].get("echo"), True)
        result = self.service.set_levels("p1", 30.0, 60.0, 90.0)
        self.assertEqual(tuple(result["levels"]), (30.0, 60.0, 90.0))
        self.assertIn("display_style", self.workspace.calls[-1][1])
        self.assertEqual(
            tuple(self.workspace.calls[-1][1]["display_style"]["levels"]),
            (30.0, 60.0, 90.0),
        )
        self.assertNotIn("target", self.events[-1][1])

    def test_show_all_and_common_targets_route_with_target_descriptor(self):
        self._sync(("show_all", None), new_display_style(levels=(40.0, 50.0, 60.0)))
        self.assertEqual(
            self.service.external_display_target("p1").descriptor(), ("show_all", None)
        )
        self.service.set_levels("p1", 41.0, 51.0, 61.0)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.events[-1][1]["external_target"], ["show_all", None])
        self._sync(
            ("common", "r1"),
            new_display_style(levels=(15.0, 25.0, 35.0)),
        )
        self.assertEqual(
            self.service.external_display_target("p1").descriptor(), ("common", "r1")
        )
        self.service.set_levels("p1", 16.0, 26.0, 36.0)
        self.assertEqual(self.workspace.calls, [])
        self.assertEqual(self.events[-1][1]["external_target"], ["common", "r1"])

    def test_non_editable_external_target_blocks_writes_and_card_shows_state(self):
        self._sync(
            ("region", "r1"),
            new_display_style(levels=(11.0, 22.0, 33.0)),
            editable=False,
        )
        target = self.service.display_target("p1")
        self.assertFalse(target.editable)
        events_before = len(self.events)
        calls_before = len(self.workspace.calls)
        result = self.service.set_levels("p1", 1.0, 2.0, 3.0)
        self.assertEqual(tuple(result["levels"]), (11.0, 22.0, 33.0))
        self.assertEqual(len(self.events), events_before)
        self.assertEqual(len(self.workspace.calls), calls_before)

    def test_malformed_sync_payload_is_ignored(self):
        self.assertFalse(self.handler(None))
        self.assertFalse(self.handler({"page_id": "", "target": ["region", "r1"]}))
        self.assertFalse(
            self.handler(
                {"page_id": "p1", "target": ["region", "r1"], "style": None}
            )
        )
        self.assertIsNone(self.service.external_display_target("p1"))


class TimelineLegacyAxesSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_timeline_bar_has_no_legacy_view_controls(self):
        from bandscope.builtin.display_controls.timeline_bar import TimelineBar
        from bandscope.ui.ui_controls import RotationSpinBox, SyncedSwitch

        bar = TimelineBar()
        self.addCleanup(bar.deleteLater)
        self.assertFalse(hasattr(bar, "switch_axes"))
        self.assertFalse(hasattr(bar, "switch_flip"))
        self.assertFalse(hasattr(bar, "edit_rotation"))
        self.assertEqual(bar.findChildren(RotationSpinBox), [])
        self.assertEqual(bar.findChildren(SyncedSwitch), [])


class ExternalTargetCardEchoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _ensure_app()

    def test_levels_card_echoes_external_target_without_page_write(self):
        from bandscope.builtin.display_controls.widgets import LevelsCard

        workspace = _FakeWorkspace()
        workspace.add_page(_page("p1"))
        ctx = _FakeCtx(workspace)
        service = DisplayControlsService(ctx, plugin_id="builtin.display_controls")
        self.addCleanup(service.close)
        service.set_active("v1", "p1")
        _, handler, _ = ctx.subscriptions[-1]
        card = LevelsCard(None, service=service)
        self.addCleanup(card.deleteLater)
        card.bind_page("p1")
        handler(
            {
                "page_id": "p1",
                "target": ["region", "r1"],
                "style": new_display_style(
                    levels=(12.0, 52.0, 92.0), colormap_range=(0.25, 0.75)
                ),
                "colormap": "plasma",
            }
        )
        self.assertEqual(card.levels_editor.black.value(), 12)
        self.assertEqual(card.levels_editor.gray.value(), 52)
        self.assertEqual(card.levels_editor.white.value(), 92)
        self.assertEqual(card.colormap_range_editor.cmap_low.value(), 250)
        self.assertEqual(card.colormap_range_editor.cmap_high.value(), 750)
        self.assertEqual(card.get_selected_cmap(), "plasma")
        self.assertTrue(card.levels_editor.isEnabled())
        self.assertEqual(workspace.calls, [])


if __name__ == "__main__":
    unittest.main()
