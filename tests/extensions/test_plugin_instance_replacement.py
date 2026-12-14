# -*- coding: utf-8 -*-
"""方向 E 首轮：宿主安全替换单个插件实例。

用同一插件 ID 的两个实例验证：旧入口被封口、晚到信号只清理自己的记录、资源按所有者
释放、旧实例恰好释放一次、新实例只挂一份面板并拿到当前上下文；超时、候选失败、重试、
连续替换与窗口关闭都按实例核对，第二个插件始终可用。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.extensions.api import (
    AnalysisCancelled,
    AnalysisCurve1D,
    EnergyAxisSpec,
    PluginContext,
    PluginManifest,
    PluginRecord,
)
from bandscope.extensions.compat import ANALYSIS_CAPABILITIES, CAPABILITY_PLUGIN_SETTINGS
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.plugin_settings_dialog import STALE_TEXT, PluginSettingsDialog
from tests.support.plugins import manifest_payload

PLUGIN_ID = "replace_demo"
OTHER_ID = "other_demo"
ANALYSIS = ("opacity_multiplier", *ANALYSIS_CAPABILITIES)
SETTINGS = (*ANALYSIS, CAPABILITY_PLUGIN_SETTINGS)


def spec_stub(**overrides):
    payload = {
        "page_id": "page-1",
        "title": "kx-E 结果",
        "page_kind": "axis_integral",
        "data_scope_id": "full",
        "params": {"data_scope_label": "完整数据"},
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def context_stub(**overrides):
    payload = {
        "view": "2d",
        "data": np.arange(12.0).reshape(3, 4),
        "slice_info": {"axis": 0, "mode": "integral", "range": (0, 2)},
        "coords": {
            "X": np.array([0.0, 1.0, 2.0]),
            "Y": np.array([10.0, 20.0, 30.0, 40.0]),
        },
        "plot_axes": {"x_key": "X", "y_key": "Y", "x_label": "kx", "y_label": "ky"},
        "plot_logical_bounds": {"x_low": 0, "x_up": 2, "y_low": 0, "y_up": 3},
    }
    payload.update(overrides)
    return payload


class _WorkspaceStub:
    def __init__(self, spec):
        self.spec = spec
        self.pages = {spec.page_id: spec}

    def current_spec(self):
        return self.spec

    def home_spec(self):
        return self.spec

    def page_by_id(self, page_id):
        return self.pages.get(page_id)


class FakeSettings:
    """内存里的设置替身：不读写用户注册表。"""

    def __init__(self):
        self._values = {}

    def value(self, key, default="", type=None):
        return self._values.get(key, default)

    def setValue(self, key, value):
        self._values[key] = value


def make_window():
    created = []
    refresh_calls = []

    def add_plugin_result_page(**kwargs):
        created.append(kwargs)
        return SimpleNamespace(page_id=f"plugin-{len(created)}", **kwargs)

    def request_refresh(*args, **kwargs):
        refresh_calls.append((args, kwargs))

    window = SimpleNamespace(
        left_workspace=_WorkspaceStub(spec_stub()),
        current_render_context=context_stub(),
        _render_exact_ready=True,
        shared_denoise_version=7,
        core=SimpleNamespace(
            coord_sources={"X": "file", "Y": "file"},
            coord_units={"X": "1/Å", "Y": "eV"},
        ),
        timeline_bar=SimpleNamespace(slider_time=SimpleNamespace(value=lambda: 3)),
        _current_delay_text=lambda index: f"{index} ps",
        add_plugin_result_page=add_plugin_result_page,
        request_refresh=request_refresh,
        page_render=None,
        toast_manager=None,
        settings=FakeSettings(),
    )
    window.created_pages = created
    window.refresh_calls = refresh_calls
    return window


class PageStub:
    """外观页替身：记录挂载、摘除与显隐。"""

    def __init__(self):
        self.mounted = {}
        self.removed = []
        self.visibility = {}
        self.fail_mount = None

    def mount_extension_card(self, plugin_id, title, panel):
        self.mounted[plugin_id] = (title, panel)
        if self.fail_mount is not None:
            # 挂到一半失败：界面已经动过，宿主要自己收回去。
            raise self.fail_mount
        return QWidget()

    def remove_extension_card(self, plugin_id):
        self.removed.append(plugin_id)
        self.mounted.pop(plugin_id, None)

    def set_extension_card_visible(self, plugin_id, visible, *, animate=True):
        self.visibility[plugin_id] = bool(visible)


class FakePlugin:
    """同 ID 的可替换实例：记录宿主交给它的每一次调用。"""

    def __init__(self, name, *, panel_error=None, settings=None):
        self.name = name
        self.plugin_id = ""
        self.manifest = None
        self.panel_error = panel_error
        self.panels = []
        self.created_panels = []
        self.settings_panels = []
        self.contexts = []
        self.finished = []
        self.released = 0
        self.multiplier_calls = 0
        self.state_calls = 0
        self._settings = dict(settings or {"gain": 1.0})

    def create_panel(self, host):
        if self.panel_error is not None:
            raise self.panel_error
        panel = QWidget()
        self.panels.append(host)
        self.created_panels.append(panel)
        return panel

    def create_settings_panel(self, host):
        panel = QWidget()
        self.settings_panels.append(host)
        return panel

    def release(self):
        self.released += 1

    def on_context_changed(self, context):
        self.contexts.append(context)

    def on_analysis_finished(self, handle, status, detail=""):
        self.finished.append((status, detail))

    def export_settings(self):
        return dict(self._settings)

    def restore_settings(self, state):
        self._settings = dict(state or {})

    # 宿主在渲染与页面状态路径上会调用的钩子（替换等待期间仍然会调用旧实例）。
    def opacity_multiplier(self, context):
        self.multiplier_calls += 1
        return None

    def export_state(self):
        self.state_calls += 1
        return {}

    def restore_state(self, state):
        self.state_calls += 1

    def reset_for_new_data(self):
        self.state_calls += 1


def make_record(plugin_id, instance, capabilities):
    manifest = PluginManifest.from_mapping(
        manifest_payload(plugin_id, capabilities=list(capabilities))
    )
    instance.plugin_id = plugin_id
    instance.manifest = manifest
    return PluginRecord(
        plugin_id=plugin_id,
        manifest=manifest,
        instance=instance,
        running=True,
        running_version=manifest.version,
    )


def curve_of(snapshot, params=None, cancel=None):
    """合法的分析结果：x 与积分后的 y 等长。"""
    data = np.asarray(snapshot.data, dtype=float)
    return AnalysisCurve1D(
        x=np.asarray(snapshot.x, dtype=float),
        y=data.mean(axis=1),
        title="积分",
    )


class ReplacementTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.manager = PluginManager(root=Path(self._root.name) / "extensions")
        self.manager.startup()
        self.addCleanup(self.manager.shutdown)
        self.window = make_window()
        self.page = PageStub()
        self.window.page_render = self.page
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)

    def install(self, plugin_id, instance, capabilities=ANALYSIS):
        record = make_record(plugin_id, instance, capabilities)
        self.manager.records[plugin_id] = record
        return record

    def mount(self):
        self.session.mount_cards(self.page)
        self.session.mount_analysis_cards(self.page)

    def pump(self, predicate, timeout=5.0):
        """泵事件直到条件成立（主线程状态）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        QApplication.processEvents()
        return bool(predicate())

    def wait_quiet(self, predicate, timeout=5.0):
        """不泵事件地等一个条件成立（工作线程里的状态）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.005)
        return bool(predicate())


class IdleReplacementTests(ReplacementTestCase):
    def test_idle_replacement_swaps_instance_and_seals_the_old_handle(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()
        old_bridge = old.panels[0]
        old_panel = old.created_panels[0]
        self.assertIn(PLUGIN_ID, self.page.mounted)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertIs(self.manager.record(PLUGIN_ID).instance, new)
        self.assertEqual(old.released, 1)
        self.assertEqual(new.released, 0)
        self.assertEqual(self.page.removed, [PLUGIN_ID])
        self.assertEqual(len(new.panels), 1)
        self.assertIs(self.page.mounted[PLUGIN_ID][1], new.created_panels[0])
        self.assertIsNot(self.page.mounted[PLUGIN_ID][1], old_panel)
        self.assertEqual(self.session.analysis_card_ids(), [PLUGIN_ID])
        self.assertEqual(len(new.contexts), 1)
        self.assertEqual(self.session.plugin_lifecycle(PLUGIN_ID)[0], "running")
        self.assertEqual(self.session.errors(), {})

        # 旧句柄不能再借用新实例的权限：提交、刷新、写默认值都被拒绝。
        snapshot = old_bridge.capture_analysis_input()
        self.assertIsNone(old_bridge.submit_analysis(snapshot, curve_of))
        old_bridge.request_refresh()
        self.assertEqual(self.window.refresh_calls, [])
        old_bridge.set_defaults({"gain": 9})
        self.assertEqual(self.session.derived_defaults(PLUGIN_ID), {})
        self.assertEqual(self.session._analysis_runner.pending_count(), 0)

        # 新句柄照常工作。
        new_bridge = new.panels[0]
        self.assertIsNotNone(new_bridge.submit_analysis(snapshot, curve_of))
        new_bridge.request_refresh()
        self.assertEqual(len(self.window.refresh_calls), 1)
        new_bridge.set_defaults({"gain": 2})
        self.assertEqual(self.session.derived_defaults(PLUGIN_ID), {"gain": 2})
        self.assertTrue(self.pump(lambda: len(self.window.created_pages) == 1))
        self.assertEqual(new.finished, [("succeeded", "")])
        self.assertEqual(old.finished, [])


class RegistryTests(ReplacementTestCase):
    def test_replacement_does_not_write_the_registry(self):
        old = FakePlugin("old")
        broken = FakePlugin("broken", panel_error=RuntimeError("boom"))
        self.install(PLUGIN_ID, old)
        self.mount()
        path = self.manager.root / "registry.json"
        self.assertFalse(path.exists())

        self.assertEqual(
            self.session.replace_instance(PLUGIN_ID, FakePlugin("new")).state,
            "completed",
        )
        self.assertEqual(self.session.replace_instance(PLUGIN_ID, broken).state, "failed")

        # 替换与候选失败都不写登记表：文件始终没有被创建。
        self.assertFalse(path.exists())


class LateSignalTests(ReplacementTestCase):
    def _run_late(self, work):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()
        bridge = old.panels[0]
        # 旧实例先正常完成一次，留下一个结果页。
        first = bridge.submit_analysis(bridge.capture_analysis_input(), curve_of, title="第一次")
        self.assertIsNotNone(first)
        self.assertTrue(self.pump(lambda: len(self.window.created_pages) == 1))
        self.assertEqual(old.finished, [("succeeded", "")])

        # 第二次：工作线程已经结束，信号还排在主线程的队列里。
        finished = threading.Event()

        def wrapped(snapshot, params, cancel):
            try:
                return work(snapshot, params, cancel)
            finally:
                finished.set()

        handle = bridge.submit_analysis(
            bridge.capture_analysis_input(), wrapped, title="第二次", params={"axis": "x"}
        )
        self.assertIsNotNone(handle)
        self.assertTrue(finished.wait(5))
        self.assertTrue(self.wait_quiet(
            lambda: not self.session._analysis_runner.owner_active(bridge.instance_token)
        ))

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertEqual(len(self.window.created_pages), 1)
        # 信号投递后只清理它自己的快照与提交记录。
        self.assertTrue(self.pump(
            lambda: self.session._snapshots == {} and self.session._task_owners == {}
        ))
        self.assertEqual(len(self.window.created_pages), 1)
        self.assertEqual(old.finished, [("succeeded", "")])
        self.assertEqual(new.finished, [])
        self.assertEqual(self.session.errors(), {})
        self.assertEqual(self.session.__dict__.get("_recipe_submissions", {}), {})
        self.assertEqual(self.session._task_owners, {})
        self.assertEqual(old.released, 1)

        # 新实例的任务正常完成，结果登记到来源页；原有结果页还在。
        new_bridge = new.panels[0]
        self.assertIsNotNone(new_bridge.submit_analysis(
            new_bridge.capture_analysis_input(), curve_of, title="新任务"
        ))
        self.assertTrue(self.pump(lambda: len(self.window.created_pages) == 2))
        params = self.window.created_pages[1]["params"]["plugin_analysis"]
        self.assertEqual(params["plugin_id"], PLUGIN_ID)
        self.assertEqual(params["source_page_id"], "page-1")
        self.assertEqual(new.finished, [("succeeded", "")])

    def test_late_success_signal_only_cleans_its_own_records(self):
        self._run_late(curve_of)

    def test_late_failure_signal_only_cleans_its_own_records(self):
        def broken(snapshot, params, cancel):
            raise ValueError("算不动")

        self._run_late(broken)

    def test_late_cancel_signal_only_cleans_its_own_records(self):
        def cancelled(snapshot, params, cancel):
            raise AnalysisCancelled()

        self._run_late(cancelled)


class WaitingTests(ReplacementTestCase):
    def test_replacement_waits_only_for_the_target_and_ignores_duplicate_requests(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        spare = FakePlugin("spare")
        other = FakePlugin("other")
        self.install(PLUGIN_ID, old)
        self.install(OTHER_ID, other)
        self.mount()
        gate = threading.Event()
        started = threading.Event()
        self.addCleanup(gate.set)

        def blocking(snapshot, params, cancel):
            started.set()
            gate.wait(10)
            cancel.raise_if_cancelled()
            return curve_of(snapshot)

        old_bridge = old.panels[0]
        self.assertIsNotNone(old_bridge.submit_analysis(
            old_bridge.capture_analysis_input(), blocking
        ))
        self.assertTrue(started.wait(5))
        other_bridge = other.panels[0]
        self.assertIsNotNone(other_bridge.submit_analysis(
            other_bridge.capture_analysis_input(), blocking
        ))
        self.assertEqual(self.session._analysis_runner.pending_count(), 2)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "pending")
        self.assertEqual(self.session.plugin_lifecycle(PLUGIN_ID)[0], "replacing")
        duplicate = self.session.replace_instance(PLUGIN_ID, spare)
        self.assertEqual(duplicate.state, "rejected")
        self.assertEqual(old.released, 0)
        self.assertEqual(spare.released, 0)
        # 等待期间旧入口已封口，新操作入口也关着。
        self.assertIsNone(old_bridge.submit_analysis(old_bridge.capture_analysis_input(), curve_of))
        self.assertIsNone(self.session.create_settings_panel(PLUGIN_ID))
        self.assertEqual(self.session.settings_plugin_ids(), [])
        # 第二个插件不受影响。
        self.assertIn(OTHER_ID, self.session.analysis_card_ids())
        self.assertIn(OTHER_ID, self.page.mounted)

        gate.set()

        self.assertTrue(self.pump(lambda: replacement.state == "completed"))
        self.assertEqual(old.released, 1)
        self.assertEqual(spare.released, 0)
        self.assertEqual(len(new.panels), 1)
        self.assertIs(self.page.mounted[PLUGIN_ID][1], new.created_panels[0])
        self.assertEqual(self.session.errors(), {})
        # 另一个插件的任务照常完成。
        self.assertTrue(self.pump(lambda: bool(other.finished)))
        self.assertEqual(other.finished, [("succeeded", "")])
        self.assertEqual(other.released, 0)
        self.assertIn(OTHER_ID, self.page.mounted)

    def test_host_calls_during_the_wait_create_no_page_or_card(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()
        gate = threading.Event()
        started = threading.Event()
        self.addCleanup(gate.set)

        def blocking(snapshot, params, cancel):
            started.set()
            gate.wait(10)
            cancel.raise_if_cancelled()
            return curve_of(snapshot)

        old_bridge = old.panels[0]
        self.assertIsNotNone(old_bridge.submit_analysis(
            old_bridge.capture_analysis_input(), blocking
        ))
        self.assertTrue(started.wait(5))
        replacement = self.session.replace_instance(PLUGIN_ID, new)
        self.assertEqual(replacement.state, "pending")
        pages_before = len(self.window.created_pages)
        panel_before = self.page.mounted[PLUGIN_ID][1]
        spec = self.window.left_workspace.current_spec()

        # 等待期间宿主照常走渲染与页面状态路径：只调用旧实例，不建页、不挂第二份面板。
        context = PluginContext(
            view="3d", energy=EnergyAxisSpec(values=np.linspace(-1.0, 1.0, 5))
        )
        self.session.notify_context(context)
        self.assertIsNone(self.session.voxel_multiplier(context, {}))
        self.session.store_page_state(spec)
        self.session.restore_page_state(spec)
        self.session.export_panel_state()
        self.session.restore_panel_state({PLUGIN_ID: {"a": 1}})
        self.session.reset_panel_state()
        self.session.mount_cards(self.page)
        self.session.mount_analysis_cards(self.page)

        self.assertEqual(len(self.window.created_pages), pages_before)
        self.assertIs(self.page.mounted[PLUGIN_ID][1], panel_before)
        self.assertEqual(self.session.analysis_card_ids(), [PLUGIN_ID])
        self.assertEqual(len(new.panels), 0)
        self.assertEqual(old.multiplier_calls, 1)
        self.assertGreaterEqual(old.state_calls, 1)

        gate.set()

        self.assertTrue(self.pump(lambda: replacement.state == "completed"))
        self.assertEqual(old.released, 1)
        self.assertEqual(len(new.panels), 1)

    def test_queued_task_of_the_target_is_dequeued_without_waiting_for_other_plugins(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        others = [FakePlugin(f"other-{index}") for index in range(3)]
        for index, plugin in enumerate(others):
            self.install(f"other_{index}", plugin)
        self.mount()
        gate = threading.Event()
        started = threading.Event()
        ran = []
        self.addCleanup(gate.set)

        def blocking(snapshot, params, cancel):
            started.set()
            gate.wait(10)
            cancel.raise_if_cancelled()
            return curve_of(snapshot)

        def never(snapshot, params, cancel):
            ran.append(snapshot.snapshot_id)
            return curve_of(snapshot)

        # 别的插件占住工作线程和队列，目标实例的任务排在最后。
        for plugin in others:
            bridge = plugin.panels[0]
            self.assertIsNotNone(bridge.submit_analysis(bridge.capture_analysis_input(), blocking))
        self.assertTrue(started.wait(5))
        old_bridge = old.panels[0]
        old_handle = old_bridge.submit_analysis(old_bridge.capture_analysis_input(), never)
        self.assertIsNotNone(old_handle)
        self.assertEqual(self.session._analysis_runner.pending_count(), 4)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertEqual(old.released, 1)
        # 目标实例的排队任务直接出队并回报取消：只清掉它自己的快照，别的插件的留着。
        self.assertNotIn(old_handle.task_id, self.session._snapshots)
        self.assertEqual(len(self.session._snapshots), 3)
        self.assertEqual(old.finished, [])
        self.assertEqual(self.session._analysis_runner.pending_count(), 3)
        self.assertEqual(len(new.panels), 1)

        gate.set()

        self.assertTrue(self.pump(lambda: all(plugin.finished for plugin in others)))
        self.assertEqual(ran, [])
        self.assertEqual(len(self.window.created_pages), 3)
        self.assertEqual(self.session._snapshots, {})


class TimeoutTests(ReplacementTestCase):
    def _stubborn(self):
        gate = threading.Event()
        started = threading.Event()
        self.addCleanup(gate.set)

        def stubborn(snapshot, params, cancel):
            started.set()
            gate.wait(10)
            return curve_of(snapshot)

        return gate, started, stubborn

    def test_timeout_keeps_old_instance_and_retry_waits_again(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old, SETTINGS)
        self.mount()
        gate, started, stubborn = self._stubborn()
        old_bridge = old.panels[0]
        self.assertIsNotNone(old_bridge.submit_analysis(
            old_bridge.capture_analysis_input(), stubborn
        ))
        self.assertTrue(started.wait(5))

        replacement = self.session.replace_instance(PLUGIN_ID, new, timeout_ms=50)

        self.assertEqual(replacement.state, "pending")
        self.assertTrue(self.pump(lambda: replacement.state == "timeout"))
        self.assertIn("仍在退出", replacement.message)
        self.assertEqual(old.released, 0)
        self.assertIs(self.manager.record(PLUGIN_ID).instance, old)
        self.assertEqual(self.session.plugin_lifecycle(PLUGIN_ID)[0], "exiting")
        self.assertEqual(len(new.panels), 0)
        # 新操作入口关闭。
        self.assertIsNone(old_bridge.submit_analysis(old_bridge.capture_analysis_input(), curve_of))
        self.assertIsNone(self.session.create_settings_panel(PLUGIN_ID))

        # 重试：旧实例还在退出，再等它一次；不重复释放、不产生第二份面板。
        retry = self.session.replace_instance(PLUGIN_ID, new)
        self.assertEqual(retry.state, "pending")
        gate.set()
        self.assertTrue(self.pump(lambda: retry.state == "completed"))
        self.assertEqual(old.released, 1)
        self.assertEqual(len(new.panels), 1)
        self.assertIs(self.page.mounted[PLUGIN_ID][1], new.created_panels[0])

    def test_timeout_then_exit_cleans_up_without_retry(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()
        gate, started, stubborn = self._stubborn()
        old_bridge = old.panels[0]
        self.assertIsNotNone(old_bridge.submit_analysis(
            old_bridge.capture_analysis_input(), stubborn
        ))
        self.assertTrue(started.wait(5))

        replacement = self.session.replace_instance(PLUGIN_ID, new, timeout_ms=50)
        self.assertTrue(self.pump(lambda: replacement.state == "timeout"))

        gate.set()

        self.assertTrue(self.pump(
            lambda: self.session.plugin_lifecycle(PLUGIN_ID)[0] == "not_running"
        ))
        self.assertEqual(old.released, 1)
        self.assertEqual(len(new.panels), 0)
        self.assertNotIn(PLUGIN_ID, self.page.mounted)
        self.assertNotIn(PLUGIN_ID, self.session.errors())

        retry = self.session.replace_instance(PLUGIN_ID, new)
        self.assertEqual(retry.state, "completed")
        self.assertEqual(len(new.panels), 1)


class CandidateFailureTests(ReplacementTestCase):
    def test_broken_candidate_is_reclaimed_and_plugin_marked_not_running(self):
        old = FakePlugin("old")
        broken = FakePlugin("broken", panel_error=RuntimeError("boom"))
        good = FakePlugin("good")
        other = FakePlugin("other")
        self.install(PLUGIN_ID, old)
        self.install(OTHER_ID, other)
        self.mount()

        replacement = self.session.replace_instance(PLUGIN_ID, broken)

        self.assertEqual(replacement.state, "failed")
        self.assertIn("boom", replacement.message)
        self.assertEqual(broken.released, 1)
        self.assertEqual(old.released, 1)
        self.assertIsNone(self.manager.record(PLUGIN_ID).instance)
        kind, reason = self.session.plugin_lifecycle(PLUGIN_ID)
        self.assertEqual(kind, "not_running")
        self.assertIn("boom", reason)
        self.assertNotIn(PLUGIN_ID, self.page.mounted)
        self.assertEqual(self.session.analysis_card_ids(), [OTHER_ID])
        self.assertIn(PLUGIN_ID, self.session.errors())

        # 其他插件始终可用。
        other_bridge = other.panels[0]
        self.assertIsNotNone(other_bridge.submit_analysis(
            other_bridge.capture_analysis_input(), curve_of
        ))
        self.assertTrue(self.pump(lambda: bool(other.finished)))
        self.assertEqual(other.released, 0)

        # 以可用候选再次挂载。
        retry = self.session.replace_instance(PLUGIN_ID, good)
        self.assertEqual(retry.state, "completed")
        self.assertEqual(good.released, 0)
        self.assertIn(PLUGIN_ID, self.page.mounted)
        self.assertEqual(self.session.errors(), {})

    def test_half_mounted_candidate_is_reclaimed(self):
        old = FakePlugin("old")
        broken = FakePlugin("broken")
        self.install(PLUGIN_ID, old)
        self.mount()
        self.page.fail_mount = RuntimeError("挂载爆炸")

        replacement = self.session.replace_instance(PLUGIN_ID, broken)

        self.assertEqual(replacement.state, "failed")
        self.assertIn("挂载爆炸", replacement.message)
        self.assertEqual(broken.released, 1)
        self.assertEqual(self.page.mounted, {})
        # 旧卡片与挂了一半的新卡片都收回来了。
        self.assertEqual(self.page.removed, [PLUGIN_ID, PLUGIN_ID])
        self.assertIsNone(self.manager.record(PLUGIN_ID).instance)

    def test_factory_candidate_and_rejected_requests(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()

        replacement = self.session.replace_instance(PLUGIN_ID, lambda: new)
        self.assertEqual(replacement.state, "completed")
        self.assertEqual(len(new.panels), 1)

        def explode():
            raise RuntimeError("构造失败")

        failed = self.session.replace_instance(PLUGIN_ID, explode)
        self.assertEqual(failed.state, "failed")
        self.assertIn("构造失败", failed.message)
        self.assertEqual(new.released, 1)
        self.assertIsNone(self.manager.record(PLUGIN_ID).instance)

        self.assertEqual(self.session.replace_instance("missing", old).state, "rejected")
        self.assertEqual(self.session.replace_instance(PLUGIN_ID, None).state, "rejected")
        self.assertEqual(old.released, 1)


class ConsecutiveAndShutdownTests(ReplacementTestCase):
    def test_consecutive_replacements_release_each_instance_once(self):
        first = FakePlugin("first")
        second = FakePlugin("second")
        third = FakePlugin("third")
        self.install(PLUGIN_ID, first)
        self.mount()

        self.assertEqual(self.session.replace_instance(PLUGIN_ID, second).state, "completed")
        self.assertEqual(self.session.replace_instance(PLUGIN_ID, third).state, "completed")

        self.assertEqual((first.released, second.released, third.released), (1, 1, 0))
        self.assertIs(self.page.mounted[PLUGIN_ID][1], third.created_panels[0])
        self.assertEqual(self.page.removed, [PLUGIN_ID, PLUGIN_ID])
        self.session.shutdown()
        self.assertEqual((first.released, second.released, third.released), (1, 1, 1))

    def test_window_close_releases_a_retired_instance_exactly_once(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old)
        self.mount()
        started = threading.Event()

        def slow(snapshot, params, cancel):
            started.set()
            time.sleep(0.3)
            return curve_of(snapshot)

        old_bridge = old.panels[0]
        self.assertIsNotNone(old_bridge.submit_analysis(
            old_bridge.capture_analysis_input(), slow
        ))
        self.assertTrue(started.wait(5))
        replacement = self.session.replace_instance(PLUGIN_ID, new)
        self.assertEqual(replacement.state, "pending")

        self.session.shutdown()

        self.assertEqual(old.released, 1)
        self.assertEqual(new.released, 0)
        self.session.shutdown()  # 重复关停不重复释放
        self.assertEqual(old.released, 1)


class SettingsWindowTests(ReplacementTestCase):
    def make_owner(self):
        owner = SimpleNamespace(reports=[], dialogs={})

        def report(title, text, *, warning=True):
            owner.reports.append((title, text, warning))

        def forget(plugin_id, dialog=None):
            key = str(plugin_id)
            if dialog is not None and owner.dialogs.get(key) is not dialog:
                return
            owner.dialogs.pop(key, None)

        owner._report = report
        owner._forget_settings_dialog = forget
        return owner

    def test_replacement_closes_the_open_settings_window_of_the_old_instance(self):
        old = FakePlugin("old")
        new = FakePlugin("new")
        self.install(PLUGIN_ID, old, SETTINGS)
        self.mount()
        owner = self.make_owner()
        old_dialog = PluginSettingsDialog(
            owner, self.session, PLUGIN_ID,
            panel=self.session.create_settings_panel(PLUGIN_ID), title="旧",
        )
        owner.dialogs[PLUGIN_ID] = old_dialog
        old_dialog.show()

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertFalse(old_dialog.isVisible())
        self.assertIsNone(old_dialog.panel())
        self.assertEqual(owner.dialogs, {})
        self.assertEqual(self.session._settings_panels, {})

    def test_old_window_close_event_cannot_release_the_new_panel(self):
        old = FakePlugin("old")
        new = FakePlugin("new", settings={"gain": 2.0})
        self.install(PLUGIN_ID, old, SETTINGS)
        self.mount()
        owner = self.make_owner()
        old_dialog = PluginSettingsDialog(
            owner, self.session, PLUGIN_ID,
            panel=self.session.create_settings_panel(PLUGIN_ID), title="旧",
        )
        owner.dialogs[PLUGIN_ID] = old_dialog
        old_dialog.show()
        # 旧窗口的关闭事件被推迟：宿主替换时关不掉它。
        deferred = []
        original_close = old_dialog.close
        old_dialog.close = lambda: deferred.append(True)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertEqual(deferred, [True])
        self.assertIsNone(self.session._settings_panels.get(PLUGIN_ID))

        new_panel = self.session.create_settings_panel(PLUGIN_ID)
        new_dialog = PluginSettingsDialog(
            owner, self.session, PLUGIN_ID, panel=new_panel, title="新",
        )
        owner.dialogs[PLUGIN_ID] = new_dialog
        new_dialog.show()

        # 旧窗口的操作与延迟关闭事件都碰不到新实例。
        old_dialog.on_save()
        self.assertEqual(old_dialog.status.text(), STALE_TEXT)
        self.assertEqual(self.session.derived_defaults(PLUGIN_ID), {})
        old_dialog.close = original_close
        old_dialog.close()
        self.assertTrue(self.session.settings_panel_is_current(PLUGIN_ID, new_panel))
        self.assertIs(new_dialog.panel(), new_panel)
        self.assertIs(owner.dialogs[PLUGIN_ID], new_dialog)

        # 新面板继续可操作。
        new_dialog.on_save()
        self.assertEqual(self.session.derived_defaults(PLUGIN_ID), {"gain": 2.0})
        self.assertEqual(old.released, 1)


if __name__ == "__main__":
    unittest.main()
