# -*- coding: utf-8 -*-
"""Merge Gate 2 探针等价回归：纯外部插件挂在 ``anchor:card.denoise`` 下方调用工作区方法。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    ViewState,
)
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_external_plugin,
    write_synthetic_4d,
)

PROBE_ID = "probe.denoise_anchor"
PROBE_SOURCE = '''from PyQt5.QtWidgets import QPushButton
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_WORKSPACE
from bandscope.contracts.ui import AnchorSpec, SlotContribution


class Plugin(BandScopePlugin):
    def __init__(self):
        self.ctx = None
        self.receipts = []

    def activate(self, ctx):
        self.ctx = ctx
        for position, action, object_name in (
            ("before", "duplicate", "probe_anchor_before"),
            ("after", "empty", "probe_anchor_after"),
            ("inside_footer", "duplicate", "probe_anchor_footer"),
        ):
            ctx.contribute(
                "ui.slot",
                SlotContribution(
                    item_id="probe.denoise_anchor:" + position,
                    slot_id="sidebar.right.cards",
                    anchor=AnchorSpec(
                        relative_to="anchor:card.denoise", position=position
                    ),
                    order=10.0,
                    widget_factory=self._factory(position, action, object_name),
                ),
            )

    def _factory(self, position, action, object_name):
        def factory(parent, _ctx):
            button = QPushButton(position, parent)
            button.setObjectName(object_name)
            button.clicked.connect(
                lambda _checked=False, act=action: self._run(act)
            )
            return button

        return factory

    def _run(self, action):
        workspace = self.ctx.get_service(CORE_WORKSPACE)
        if action == "empty":
            receipt = workspace.open_empty_view()
        else:
            receipt = workspace.duplicate_page()
        self.receipts.append((action, receipt))
'''


class DenoiseAnchorProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r6a-probe-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        try:
            import bandscope.ui.theme as theme

            theme.set_theme("light")
        except Exception:
            pass
        self._tmp.cleanup()

    def test_external_probe_under_denoise_card_opens_empty_view_and_duplicates_page(self):
        plugins_root = self.tmp_root / "probes"
        write_external_plugin(
            plugins_root,
            PROBE_ID,
            PROBE_SOURCE,
            name="去噪锚点探针",
            contributes={
                "ui_slots": [
                    "probe.denoise_anchor:before",
                    "probe.denoise_anchor:after",
                    "probe.denoise_anchor:inside_footer",
                ]
            },
        )
        runtime, receipt = boot_wave2_runtime(self.tmp_root, plugin_dirs=[plugins_root])
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn("builtin.display_controls", receipt.activated)
        self.assertIn("builtin.denoise", receipt.activated)
        self.assertIn(PROBE_ID, receipt.activated)
        self.assertEqual(receipt.quarantined, ())

        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1280, 800)
        window.show()
        process_events(self.app)

        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        loaded = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        source_id = loaded.source_id

        home = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(home.ok, home.message)
        self.assertTrue(home.page_registered)
        self.assertTrue(home.view_opened)
        page = workspace.get_page(home.page_id)
        self.assertIsNotNone(page)
        self.assertEqual(page.page_kind, "builtin:home")
        self.assertEqual(page.owner_plugin_id, "builtin.display_controls")
        self.assertIn(home.view_id, canvas.attached_views())
        attached = canvas._views[home.view_id]
        self.assertEqual(attached.controller.surface_kind, "3d")
        self.assertIsNone(attached.render_error)
        self.assertIsNone(attached.controller.render_error)
        self.assertIsNotNone(attached.controller.surface._snapshot)
        np.testing.assert_array_equal(
            attached.controller.surface._snapshot.array,
            fixture["data"][..., 1],
        )

        # 1) 三个相对位置精确落在去噪卡片之前 / 内部页脚 / 之后。
        host = window.slot_host("sidebar.right.cards")
        ordered = [entry[0] for entry in host.ordered_items()]
        self.assertIn("anchor:card.denoise", ordered)
        self.assertLess(
            ordered.index("probe.denoise_anchor:before"),
            ordered.index("anchor:card.denoise"),
        )
        self.assertLess(
            ordered.index("anchor:card.denoise"),
            ordered.index("probe.denoise_anchor:inside_footer"),
        )
        self.assertLess(
            ordered.index("probe.denoise_anchor:inside_footer"),
            ordered.index("probe.denoise_anchor:after"),
        )
        cell = host.anchor_cell("anchor:card.denoise")
        self.assertIsNotNone(cell)
        denoise_widgets = host.widgets_for_item("anchor:card.denoise")
        self.assertEqual(len(denoise_widgets), 1)
        self.assertEqual(denoise_widgets[0].objectName(), "denoise_card")
        self.assertIs(denoise_widgets[0].parentWidget(), cell.body)
        before_button = host.widgets_for_item("probe.denoise_anchor:before")[0]
        after_button = host.widgets_for_item("probe.denoise_anchor:after")[0]
        footer_button = host.widgets_for_item("probe.denoise_anchor:inside_footer")[0]
        for button in (before_button, after_button, footer_button):
            self.assertIsInstance(button, QPushButton)
        self.assertIs(before_button.parentWidget(), host)
        self.assertIs(after_button.parentWidget(), host)
        self.assertIs(footer_button.parentWidget(), cell.footer)
        self.assertFalse(cell.footer.isHidden())

        # 2) 点击 before（duplicate_page）：复制当前聚焦的主页到新视图。
        probe = runtime.active_instance(PROBE_ID).plugin
        self.assertEqual(workspace.active_page().page_id, home.page_id)
        before_button.click()
        process_events(self.app)
        action, dup_receipt = probe.receipts[-1]
        self.assertEqual(action, "duplicate")
        self.assertTrue(dup_receipt.ok, dup_receipt.message)
        self.assertTrue(dup_receipt.page_registered)
        self.assertTrue(dup_receipt.view_opened)
        self.assertTrue(dup_receipt.focused)
        self.assertNotEqual(dup_receipt.page_id, home.page_id)
        duplicated_page = workspace.get_page(dup_receipt.page_id)
        self.assertEqual(duplicated_page.page_kind, "builtin:home")
        self.assertEqual(duplicated_page.owner_plugin_id, "builtin.display_controls")
        self.assertEqual(
            duplicated_page.provenance["params"].get("frame_index"), 1
        )
        self.assertIn(dup_receipt.view_id, canvas.attached_views())
        dup_attached = canvas._views[dup_receipt.view_id]
        self.assertIsNone(dup_attached.render_error)
        np.testing.assert_array_equal(
            dup_attached.controller.surface._snapshot.array,
            fixture["data"][..., 1],
        )
        self.assertEqual(len(workspace.list_views()), 2)

        # 3) 点击 inside_footer（duplicate_page）：再次复制当前聚焦页面。
        footer_button.click()
        process_events(self.app)
        action, dup2 = probe.receipts[-1]
        self.assertEqual(action, "duplicate")
        self.assertTrue(dup2.ok, dup2.message)
        self.assertTrue(dup2.page_registered and dup2.view_opened)
        self.assertEqual(len(workspace.list_views()), 3)

        # 4) 点击 after（open_empty_view）：新增未绑定页面的空视图槽、不进页面树。
        pages_before = len(workspace.list_pages())
        after_button.click()
        process_events(self.app)
        action, empty_receipt = probe.receipts[-1]
        self.assertEqual(action, "empty")
        self.assertTrue(empty_receipt.ok, empty_receipt.message)
        self.assertFalse(empty_receipt.page_registered)
        self.assertTrue(empty_receipt.view_opened)
        self.assertEqual(empty_receipt.code, "ok")
        empty_view = next(
            view for view in workspace.list_views() if view.view_id == empty_receipt.view_id
        )
        self.assertEqual(empty_view.view_state, ViewState.EMPTY)
        self.assertIsNone(empty_view.page_id)
        self.assertEqual(len(workspace.list_pages()), pages_before)
        self.assertEqual(len(workspace.list_views()), 4)

        # 聚焦空槽时 duplicate_page() 返回 no_source_page。
        before_button.click()
        process_events(self.app)
        action, refused = probe.receipts[-1]
        self.assertEqual(action, "duplicate")
        self.assertFalse(refused.ok)
        self.assertEqual(refused.code, "no_source_page")

        # 5) 卸载外部探针插件：按钮从锚点前后/页脚全部消失，去噪卡片保留。
        self.assertTrue(runtime.deactivate_plugin(PROBE_ID))
        process_events(self.app, rounds=4)
        shell.refresh_slots()
        process_events(self.app)
        for item_id in (
            "probe.denoise_anchor:before",
            "probe.denoise_anchor:after",
            "probe.denoise_anchor:inside_footer",
        ):
            self.assertEqual(host.widgets_for_item(item_id), [], item_id)
        self.assertEqual(len(host.widgets_for_item("anchor:card.denoise")), 1)
        self.assertTrue(probe.ctx is not None)

        runtime.shutdown()
        self.runtime = None
        process_events(self.app, rounds=4)
        self.assertEqual(tuple(runtime.instances()), ())
        self.assertEqual(tuple(runtime.active_instances()), ())


if __name__ == "__main__":
    unittest.main()
