# -*- coding: utf-8 -*-
"""Merge Gate 2 探针测试：去噪卡片下方的两个纯外部插件调用工作区契约。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
    ViewState,
)
from bandscope.kernel.lifecycle import KernelRuntime
from tests.integration._v2_probe_support import (
    DUPLICATE_BUTTON_NAME,
    DUPLICATE_SOURCE,
    EMPTY_VIEW_BUTTON_NAME,
    EMPTY_VIEW_SOURCE,
    PROBE_DUPLICATE_ID,
    PROBE_EMPTY_VIEW_ID,
    write_probe_plugin,
)
from tests.integration._v2_slice_support import write_synthetic_4d


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


class DenoiseProbeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-gate2-probe-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None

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

    def _boot(self):
        probes_root = self.tmp_root / "external_plugins"
        probes_root.mkdir(parents=True, exist_ok=True)
        write_probe_plugin(
            probes_root, PROBE_EMPTY_VIEW_ID, EMPTY_VIEW_SOURCE, "空白视图探针"
        )
        write_probe_plugin(
            probes_root, PROBE_DUPLICATE_ID, DUPLICATE_SOURCE, "复制视图探针"
        )
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}, ensure_ascii=False),
            encoding="utf-8",
        )
        runtime = KernelRuntime(
            data_root=data_root, external_plugin_roots=[probes_root]
        )
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn(PROBE_EMPTY_VIEW_ID, receipt.activated)
        self.assertIn(PROBE_DUPLICATE_ID, receipt.activated)
        self.assertEqual(receipt.quarantined, ())
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        self.window = window
        window.resize(1280, 800)
        window.show()
        process_events(self.app, rounds=2)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        loaded = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        return runtime, data, workspace, canvas, fixture, loaded.source_id

    def _receipts(self, runtime, plugin_id):
        instance = runtime.active_instance(plugin_id)
        self.assertIsNotNone(instance)
        store = instance.context.settings_store()
        return [dict(item) for item in (store.get("receipts", []) or [])]

    def _make_home(self, workspace, source_id, *, frame_index=1):
        receipt = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": int(frame_index)},
            open_view=True,
            activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        return receipt

    # ------------------------------------------------------------------ 空白视图探针
    def test_empty_view_probe_opens_empty_slot_then_view_limit(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=1)
        pages_before = [page.page_id for page in workspace.list_pages()]
        views_before = [view.view_id for view in workspace.list_views()]

        button = self.window.findChild(QPushButton, EMPTY_VIEW_BUTTON_NAME)
        self.assertIsNotNone(button)
        button.click()
        process_events(self.app)
        receipts = self._receipts(runtime, PROBE_EMPTY_VIEW_ID)
        self.assertTrue(receipts)
        receipt = receipts[-1]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["code"], "ok")
        self.assertFalse(receipt["page_registered"])
        self.assertTrue(receipt["view_opened"])
        new_view_id = receipt["view_id"]
        self.assertIsNotNone(new_view_id)
        view = next(v for v in workspace.list_views() if v.view_id == new_view_id)
        self.assertEqual(view.view_state, ViewState.EMPTY)
        self.assertEqual(view.view_state.value, "empty")
        self.assertIsNone(view.page_id)
        self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)
        self.assertEqual(len(workspace.list_views()), len(views_before) + 1)

        # 由同一外部按钮扩至第七格，不得复用或覆盖早先的槽位。
        at_limit = views_before + [new_view_id]
        for count in range(len(at_limit) + 1, 8):
            button.click()
            process_events(self.app)
            receipts = self._receipts(runtime, PROBE_EMPTY_VIEW_ID)
            self.assertEqual(len(receipts), count - len(views_before))
            receipt = receipts[-1]
            self.assertTrue(receipt["ok"], receipt)
            self.assertTrue(receipt["view_opened"])
            self.assertNotIn(receipt["view_id"], at_limit)
            at_limit.append(receipt["view_id"])
            self.assertEqual([v.view_id for v in workspace.list_views()], at_limit)
            self.assertEqual(workspace.active_view().view_id, at_limit[-1])
            self.assertEqual(workspace.active_view().view_state, ViewState.EMPTY)
        self.assertEqual(len(at_limit), 7)
        self.assertEqual(workspace._view_grid.visible_view_ids(), at_limit)

        # 仅资源拒绝时返回 view_limit，保留焦点、页面与全部绑定。
        before_denial = workspace.list_views()
        with mock.patch.object(workspace, "_view_admission", return_value=False) as deny:
            button.click()
            process_events(self.app)
        deny.assert_called_once()
        self.assertEqual(deny.call_args.args[0]["view_count"], len(at_limit))
        denied = self._receipts(runtime, PROBE_EMPTY_VIEW_ID)
        self.assertEqual(len(denied), len(receipts) + 1)
        receipt = denied[-1]
        self.assertFalse(receipt["ok"], receipt)
        self.assertEqual(receipt["code"], "view_limit")
        self.assertFalse(receipt["page_registered"])
        self.assertFalse(receipt["view_opened"])
        self.assertFalse(receipt["focused"])
        self.assertEqual(workspace.list_views(), before_denial)
        self.assertEqual([v.view_id for v in workspace.list_views()], at_limit)
        self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)
        bound = next(v for v in workspace.list_views() if v.view_id == home.view_id)
        self.assertEqual(bound.page_id, home.page_id)

    # ------------------------------------------------------------------ 复制视图探针
    def test_duplicate_view_probe_registers_independent_copy_and_handles_limit(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        home = self._make_home(workspace, source_id, frame_index=1)
        button = self.window.findChild(QPushButton, DUPLICATE_BUTTON_NAME)
        self.assertIsNotNone(button)
        button.click()
        process_events(self.app)
        receipts = self._receipts(runtime, PROBE_DUPLICATE_ID)
        self.assertTrue(receipts)
        receipt = receipts[-1]
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["code"], "ok")
        self.assertTrue(receipt["page_registered"])
        self.assertTrue(receipt["view_opened"])
        dup_page_id = receipt["page_id"]
        dup_view_id = receipt["view_id"]
        self.assertNotEqual(dup_page_id, home.page_id)
        self.assertIsNotNone(dup_view_id)
        original = workspace.get_page(home.page_id)
        duplicate = workspace.get_page(dup_page_id)
        self.assertIsNotNone(duplicate)
        self.assertEqual(duplicate.page_kind, original.page_kind)
        self.assertEqual(duplicate.provenance["params"], original.provenance["params"])
        self.assertIsNot(
            duplicate.provenance["params"], original.provenance["params"]
        )

        # 副本显示状态独立：改副本参数不影响原页与渲染模型。
        updated = workspace.update_page_params(
            dup_page_id,
            {
                "frame_index": 2,
                "colormap": "viridis",
                "display_style": {
                    "display_mode": "independent",
                    "levels": (10.0, 40.0, 90.0),
                    "opacity_mode": "线性",
                    "colormap_range": (0.0, 1.0),
                    "normalization": {"mode": "full"},
                    "opacity": {"points": [[0.0, 0.0], [1.0, 1.0]], "interpolation": "linear"},
                },
            },
        )
        self.assertTrue(updated.ok, updated.message)
        original_after = workspace.get_page(home.page_id)
        duplicate_after = workspace.get_page(dup_page_id)
        self.assertEqual(original_after.provenance["params"].get("frame_index"), 1)
        self.assertNotIn("colormap", original_after.provenance["params"])
        self.assertEqual(duplicate_after.provenance["params"]["frame_index"], 2)
        self.assertEqual(duplicate_after.provenance["params"]["colormap"], "viridis")
        original_snapshot = canvas._views[home.view_id].controller.surface._snapshot
        duplicate_snapshot = canvas._views[dup_view_id].controller.surface._snapshot
        np.testing.assert_array_equal(
            original_snapshot.array, fixture["data"][..., 1]
        )
        np.testing.assert_array_equal(
            duplicate_snapshot.array, fixture["data"][..., 2]
        )

        # 只读输入共享同一底层内存。
        original_raw = data.capture_view_data(
            page_id=home.page_id, scope="source_raw"
        )
        duplicate_raw = data.capture_view_data(
            page_id=dup_page_id, scope="source_raw"
        )
        self.assertFalse(original_raw.array.flags.writeable)
        self.assertFalse(duplicate_raw.array.flags.writeable)
        self.assertTrue(np.shares_memory(original_raw.array, duplicate_raw.array))

        # 插入空格时不改变焦点，让外部按钮在第十三格复制刚刚修改的副本。
        for _ in range(len(workspace.list_views()), 12):
            added = workspace.open_empty_view(activate=False)
            self.assertTrue(added.ok, added.message)
        self.assertEqual(workspace.active_view().view_id, dup_view_id)
        views_at_limit = [v.view_id for v in workspace.list_views()]
        button.click()
        process_events(self.app)
        receipts = self._receipts(runtime, PROBE_DUPLICATE_ID)
        self.assertEqual(len(receipts), 2)
        opened = receipts[-1]
        self.assertTrue(opened["ok"], opened)
        self.assertTrue(opened["page_registered"])
        self.assertTrue(opened["view_opened"])
        self.assertNotIn(opened["view_id"], views_at_limit)
        self.assertNotIn(opened["page_id"], (home.page_id, dup_page_id))
        views_at_limit.append(opened["view_id"])
        self.assertEqual(len(views_at_limit), 13)
        self.assertEqual(workspace._view_grid.visible_view_ids(), views_at_limit)
        self.assertEqual(workspace.active_view().page_id, opened["page_id"])
        self.assertCountEqual(canvas.attached_views(), [home.view_id, dup_view_id, opened["view_id"]])
        np.testing.assert_array_equal(
            canvas._views[opened["view_id"]].controller.surface._snapshot.array,
            fixture["data"][..., 2],
        )

        # 资源不足时仍登记一个副本，但不新开视图、不改变原有绑定。
        before_denial = workspace.list_views()
        pages_at_limit = [page.page_id for page in workspace.list_pages()]
        with mock.patch.object(workspace, "_view_admission", return_value=False) as deny:
            button.click()
            process_events(self.app)
        deny.assert_called_once()
        self.assertEqual(deny.call_args.args[0]["view_count"], len(views_at_limit))
        denied = self._receipts(runtime, PROBE_DUPLICATE_ID)
        self.assertEqual(len(denied), len(receipts) + 1)
        receipt = denied[-1]
        self.assertFalse(receipt["ok"], receipt)
        self.assertEqual(receipt["code"], "view_limit")
        self.assertTrue(receipt["page_registered"])
        self.assertFalse(receipt["view_opened"])
        self.assertIsNotNone(receipt["page_id"])
        self.assertIsNotNone(workspace.get_page(receipt["page_id"]))
        self.assertEqual(len(workspace.list_views()), 13)
        self.assertEqual(workspace.list_views(), before_denial)
        self.assertEqual([v.view_id for v in workspace.list_views()], views_at_limit)
        self.assertEqual(
            [page.page_id for page in workspace.list_pages()],
            pages_at_limit + [receipt["page_id"]],
        )

    # ------------------------------------------------------------------ 停用零残留
    def test_deactivating_probes_removes_buttons_and_contributions(self):
        runtime, data, workspace, canvas, fixture, source_id = self._boot()
        slot_host = self.window.slot_host("sidebar.right.cards")
        self.assertIsNotNone(slot_host)
        item_ids = [
            f"{PROBE_EMPTY_VIEW_ID}:denoise_button",
            f"{PROBE_DUPLICATE_ID}:denoise_button",
        ]
        for item_id in item_ids:
            self.assertTrue(slot_host.widgets_for_item(item_id), item_id)
            self.assertIn(item_id, [entry[0] for entry in slot_host.ordered_items()])
        self.assertTrue(
            self.window.findChildren(QPushButton, EMPTY_VIEW_BUTTON_NAME)
        )
        self.assertTrue(
            self.window.findChildren(QPushButton, DUPLICATE_BUTTON_NAME)
        )
        contributions = [
            getattr(item, "item_id", "")
            for item in runtime.extensions.contributions(EXT_UI_SLOTS)
        ]
        for item_id in item_ids:
            self.assertIn(item_id, contributions)

        self.assertTrue(runtime.deactivate_plugin(PROBE_EMPTY_VIEW_ID))
        self.assertTrue(runtime.deactivate_plugin(PROBE_DUPLICATE_ID))
        process_events(self.app, rounds=4)
        shell = runtime.services.lookup(CORE_SHELL)
        shell.refresh_slots()
        process_events(self.app)
        for item_id in item_ids:
            self.assertEqual(slot_host.widgets_for_item(item_id), [], item_id)
            self.assertNotIn(item_id, [entry[0] for entry in slot_host.ordered_items()])
        self.assertEqual(
            self.window.findChildren(QPushButton, EMPTY_VIEW_BUTTON_NAME), []
        )
        self.assertEqual(
            self.window.findChildren(QPushButton, DUPLICATE_BUTTON_NAME), []
        )
        contributions = [
            getattr(item, "item_id", "")
            for item in runtime.extensions.contributions(EXT_UI_SLOTS)
        ]
        for item_id in item_ids:
            self.assertNotIn(item_id, contributions)
        self.assertIsNone(runtime.active_instance(PROBE_EMPTY_VIEW_ID))
        self.assertIsNone(runtime.active_instance(PROBE_DUPLICATE_ID))
        self.assertNotIn(PROBE_EMPTY_VIEW_ID, [inst.plugin_id for inst in runtime.instances()])
        self.assertNotIn(PROBE_DUPLICATE_ID, [inst.plugin_id for inst in runtime.instances()])


if __name__ == "__main__":
    unittest.main()
