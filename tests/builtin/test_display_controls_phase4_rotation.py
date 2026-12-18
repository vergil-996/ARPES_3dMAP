# -*- coding: utf-8 -*-
"""G2-024 / display_controls：绘制比例提交/重置后旋转控件、tooltip 与 rotation_allowed 一致。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.contracts.services import (
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
)
from bandscope.core.drawing_ratio import DrawingRatio
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_canvas_helpers import ensure_app
from tests.integration._v2_slice_support import write_synthetic_4d


class DisplayControlsRotationGuardPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-rotguard-p4-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        self._tmp.cleanup()

    def _boot(self):
        data_root = self.tmp_root / "data"
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived)}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        fixture = write_synthetic_4d(self.tmp_root / "rot_source.npz", shape=(4, 3, 5, 4))
        load = data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(load.ok, load.message)
        page_receipt = workspace.create_page(
            "builtin:home",
            source_id=load.source_id,
            params={"frame_index": 0},
            title="主页",
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        views = [
            view
            for view in workspace.list_views()
            if str(getattr(view, "page_id", "")) == str(page_receipt.page_id)
        ]
        self.assertTrue(views)
        return load.source_id, str(views[0].view_id), runtime

    def _rotation_widget(self, runtime):
        queue = [runtime]
        while queue:
            item = queue.pop(0)
            for contribution in runtime.extensions.contributions(EXT_UI_SLOTS):
                if getattr(contribution, "item_id", "") == "anchor:tool.rotation":
                    instance = runtime.active_instance("builtin.display_controls")
                    widget = contribution.widget_factory(None, instance.context)
                    self.assertIsNotNone(widget)
                    self.addCleanup(widget.deleteLater)
                    return widget
        self.fail("未找到 anchor:tool.rotation 槽位贡献")

    def test_drawing_ratio_commit_disables_rotation_widget_and_guard_consistently(self):
        source_id, view_id, runtime = self._boot()
        state = runtime.services.lookup("builtin.display_controls.state")
        self.assertIsNotNone(state)
        widget = self._rotation_widget(runtime)
        widget.bind_view(view_id)
        self.assertTrue(widget.isEnabled())
        self.assertTrue(state.rotation_allowed(view_id))

        controller = runtime.active_instance("builtin.data").plugin.ui_controller
        self.assertIsNotNone(controller)
        receipt = controller.apply_drawing_ratio(
            source_id, DrawingRatio(x=2.0, y=1.0, e=1.0)
        )
        self.assertTrue(receipt.ok, receipt.message)
        self.assertFalse(widget.isEnabled())
        self.assertFalse(widget.toggle_button.isEnabled())
        self.assertIn("X 与 Y", widget.toggle_button.toolTip())
        # rotation_allowed 与 UI 禁用状态一致：拒绝预览/提交。
        self.assertFalse(state.rotation_allowed(view_id))
        self.assertEqual(state.preview_rotation(view_id, 30.0), 0.0)
        self.assertIsNone(state.commit_rotation(view_id, 45.0))
        self.assertEqual(state.rotation_preview_stats()["rejected"], 2)

        reset = controller.apply_drawing_ratio(source_id, DrawingRatio())
        self.assertTrue(reset.ok, reset.message)
        self.assertTrue(widget.isEnabled())
        self.assertTrue(widget.toggle_button.isEnabled())
        self.assertTrue(state.rotation_allowed(view_id))
        self.assertEqual(state.rotation_allowed(view_id), widget.isEnabled())
        self.assertNotIn("X 与 Y", widget.toggle_button.toolTip())


if __name__ == "__main__":
    unittest.main()
