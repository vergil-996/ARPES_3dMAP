# -*- coding: utf-8 -*-
"""integral_demo 第 5 阶段：任务句柄竞态与卡片页型可见性（G6-066/071）。"""
from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from bandscope.contracts.compute import TaskState
from bandscope.contracts.services import EXT_UI_SLOTS
from bandscope.contracts.ui import WorkspaceContext
from plugins.integral_demo.entry import (
    IntegralDemoPlugin,
    IntegralDemoRuntime,
    integral_demo_card_visible,
)
from plugins.integral_demo.panel import IntegralDemoCard
from tests.plugins.integral_demo.test_integral_demo import (
    FakeCanvas,
    FakeCompute,
    FakeContext,
    FakeData,
    FakeHandle,
    FakeWorkspace,
    make_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


class _RuntimeFactoryMixin:
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def make_runtime(self, *, auto_succeed=False, state=TaskState.RUNNING):
        workspace = FakeWorkspace()
        snapshot = make_snapshot()
        canvas = FakeCanvas(snapshot)
        data = FakeData(snapshot)
        compute = FakeCompute(auto_succeed=auto_succeed, state=state)
        runtime = IntegralDemoRuntime(
            FakeContext(),
            shell=None,
            workspace=workspace,
            data=data,
            compute=compute,
            canvas=canvas,
        )
        return runtime, workspace, canvas, data, compute


class HandleRaceTests(_RuntimeFactoryMixin, unittest.TestCase):
    def test_cancelled_task_callback_does_not_clobber_new_task(self):
        runtime, workspace, _canvas, _data, compute = self.make_runtime()
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)

        self.assertTrue(runtime.run_analysis("x")["ok"])
        first = compute.handles[0]
        self.assertEqual(runtime.active_task_id, "task-1")
        self.assertTrue(runtime.cancel()["ok"])
        self.assertEqual(first.cancel_requested, 1)
        self.assertTrue(first.done())

        # 任务 1 回调到达前立即启动任务 2
        self.assertTrue(runtime.run_analysis("x")["ok"])
        second = compute.handles[1]
        self.assertEqual(runtime.active_task_id, "task-2")
        self.assertIs(runtime._handle, second)
        status_after_second = card.status.text()
        self.assertFalse(card.btn_run.isEnabled())
        self.assertTrue(card.btn_cancel.isEnabled())

        # 迟到的任务 1 回调不得清掉任务 2 的句柄 / 卡片状态
        runtime._on_task_finished_main(first)
        self.assertIs(runtime._handle, second)
        self.assertEqual(runtime.active_task_id, "task-2")
        self.assertEqual(card.status.text(), status_after_second)
        self.assertFalse(card.btn_run.isEnabled())
        self.assertTrue(card.btn_cancel.isEnabled())
        self.assertEqual(workspace.created, [])

        # 取消仍作用于任务 2
        self.assertTrue(runtime.cancel()["ok"])
        self.assertEqual(second.cancel_requested, 1)
        runtime._on_task_finished_main(second)
        self.assertIsNone(runtime._handle)
        self.assertIsNone(runtime.active_task_id)
        self.assertTrue(card.btn_run.isEnabled())
        self.assertFalse(card.btn_cancel.isEnabled())
        self.assertEqual(card.status.text(), "已取消。")

    def test_late_success_from_retired_task_is_discarded(self):
        runtime, workspace, _canvas, _data, compute = self.make_runtime()
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)
        self.assertTrue(runtime.run_analysis("x")["ok"])
        first = compute.handles[0]
        self.assertTrue(runtime.cancel()["ok"])
        self.assertTrue(runtime.run_analysis("y")["ok"])
        second = compute.handles[1]
        status_after_second = card.status.text()

        late = FakeHandle("task-1", TaskState.SUCCEEDED, result={"x_data": [1.0], "y_data": [2.0]})
        runtime._on_task_finished_main(late)
        self.assertIs(runtime._handle, second)
        self.assertEqual(workspace.created, [])
        self.assertEqual(card.status.text(), status_after_second)
        self.assertTrue(card.btn_cancel.isEnabled())

    def test_current_task_result_still_registers_page_without_stealing_focus(self):
        runtime, workspace, _canvas, _data, compute = self.make_runtime(
            auto_succeed=True, state=TaskState.SUCCEEDED
        )
        result = runtime.run_analysis("x")
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(workspace.created), 1)
        self.assertIsNone(runtime._handle)
        self.assertEqual(workspace.focused, "page-1")


class CardVisibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def test_predicate_limits_card_to_map_2d_source_pages(self):
        visible = lambda **kwargs: integral_demo_card_visible(SimpleNamespace(**kwargs))
        self.assertTrue(
            visible(view_kind="2d", page_kind="builtin:axis_integral", has_source=True)
        )
        self.assertTrue(
            visible(view_kind="2d", page_kind="builtin:second_derivative", has_source=True)
        )
        self.assertTrue(
            visible(view_kind="2d", page_kind="builtin:generic_map2d", has_source=True)
        )
        # 曲线 / 自定义页 / 空白页不显示
        self.assertFalse(
            visible(view_kind="2d", page_kind="builtin:generic_curve", has_source=True)
        )
        self.assertFalse(
            visible(view_kind="2d", page_kind="builtin:curve_comparison", has_source=True)
        )
        self.assertFalse(
            visible(view_kind="2d", page_kind="edc_waterfall:waterfall", has_source=True)
        )
        self.assertFalse(
            visible(view_kind="2d", page_kind="", has_source=False)
        )
        self.assertFalse(
            visible(view_kind="2d", page_kind="builtin:axis_integral", has_source=False)
        )

    def test_slot_visibility_predicate_hides_card_on_non_map_pages(self):
        kernel = HarnessKernel()
        plugin = IntegralDemoPlugin()
        instance = kernel.activate(plugin, plugin_id="integral_demo", version="2.0.0")
        try:
            slot = next(
                item
                for item in kernel.contributions(EXT_UI_SLOTS)
                if getattr(item, "item_id", "") == "integral_demo:card"
            )
            self.assertTrue(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="2d", page_kind="builtin:axis_integral", has_source=True
                    )
                )
            )
            self.assertFalse(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="3d", page_kind="builtin:home", has_source=True
                    )
                )
            )
            self.assertFalse(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="2d", page_kind="builtin:generic_curve", has_source=True
                    )
                )
            )
            self.assertFalse(
                slot.when.matches(
                    WorkspaceContext(
                        view_kind="2d", page_kind="builtin:axis_integral", has_source=False
                    )
                )
            )
        finally:
            instance.deactivate()
            kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
