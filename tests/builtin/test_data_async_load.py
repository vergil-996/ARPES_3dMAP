# -*- coding: utf-8 -*-
"""G2-038：数据加载的读盘/解析在工作线程，登记/建页/首帧回到界面线程。

全部使用合成 NPZ 与临时目录；离屏运行。
"""
from __future__ import annotations

import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtCore import QTimer

from bandscope.builtin.data import service as data_service
from bandscope.builtin.data.widgets import OpenDataButton
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_DATA_SOURCE_LOADED,
)
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)


class AsyncSourceLoadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-async-load-")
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
        self._tmp.cleanup()

    def boot(self):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        self.window = self.shell._ensure_window_raw()
        self.window.resize(1280, 800)
        self.window.show()
        process_events(self.app)
        self.controller = runtime.active_instance("builtin.data").plugin.ui_controller
        host = self.window.slot_host("top_toolbar.left")
        cell = host.anchor_cell("anchor:tb.open_data")
        self.assertIsNotNone(cell)
        buttons = cell.findChildren(OpenDataButton)
        self.assertTrue(buttons)
        self.button = buttons[0]
        return runtime

    def wait_button(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            process_events(self.app)
            if not self.button.is_loading and self.button.last_outcome is not None:
                return True
            time.sleep(0.005)
        process_events(self.app)
        return not self.button.is_loading and self.button.last_outcome is not None

    def test_worker_thread_parses_ui_thread_registers_and_event_payload_kept(self):
        self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "async_4d.npz")

        started = threading.Event()
        release = threading.Event()
        observed = {}
        original_prepare = data_service.prepare_source_file

        def slow_prepare(path):
            observed["worker_ident"] = threading.get_ident()
            observed["worker_name"] = threading.current_thread().name
            started.set()
            release.wait(5.0)
            return original_prepare(path)

        commit_idents = []
        original_commit = self.data.commit_prepared_source

        def spy_commit(*args, **kwargs):
            commit_idents.append(threading.get_ident())
            return original_commit(*args, **kwargs)

        events = []
        subscription = self.runtime.events.subscribe(
            EVENT_DATA_SOURCE_LOADED, lambda payload: events.append(dict(payload))
        )
        self.data.commit_prepared_source = spy_commit
        try:
            with mock.patch.object(
                data_service, "prepare_source_file", side_effect=slow_prepare
            ):
                self.button.file_picker = lambda _parent: str(fixture["path"])
                t0 = time.perf_counter()
                self.button.click()
                click_elapsed = time.perf_counter() - t0
                self.assertTrue(started.wait(2.0), "后台加载线程未启动")
                # 点击立即返回；工作线程仍被阻塞时界面事件循环继续响应。
                self.assertLess(click_elapsed, 0.5)
                self.assertTrue(self.button.is_loading)
                self.assertEqual(len(list(self.data.list_sources())), 0)
                ticked = []
                QTimer.singleShot(0, lambda: ticked.append(True))
                process_events(self.app, rounds=4)
                self.assertEqual(ticked, [True])
                self.assertEqual(len(list(self.workspace.list_sources())), 0)
                release.set()
                self.assertTrue(self.wait_button())
        finally:
            release.set()
            subscription.release()
            self.data.commit_prepared_source = original_commit

        main_ident = threading.main_thread().ident
        self.assertNotEqual(observed.get("worker_ident"), main_ident)
        self.assertEqual(observed.get("worker_name"), "bandscope-data-load")
        self.assertEqual(commit_idents, [main_ident])
        outcome = self.button.last_outcome
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.receipt.ok, outcome.receipt)
        # 自动建主页行为保留
        pages = list(self.workspace.list_pages())
        self.assertEqual(len(pages), 1)
        self.assertEqual(pages[0].page_kind, "builtin:home")
        self.assertEqual(len(list(self.workspace.list_views())), 1)
        # 事件负载键完整
        self.assertEqual(len(events), 1)
        payload = events[0]
        for key in (
            "source_id",
            "display_name",
            "dims",
            "is_active",
            "data_generation",
            "has_scan_axis",
            "auto_open",
        ):
            self.assertIn(key, payload)
        self.assertTrue(payload["auto_open"])
        self.assertTrue(payload["has_scan_axis"])

    def test_cancel_and_stale_superseded_loads_are_discarded(self):
        self.boot()
        baseline = write_synthetic_4d(self.tmp_root / "baseline.npz")
        baseline_receipt = self.data.load_source(str(baseline["path"]), display_name="基线")
        self.assertTrue(baseline_receipt.ok, baseline_receipt)
        self.assertEqual(len(list(self.data.list_sources())), 1)
        before_pages = len(list(self.workspace.list_pages()))

        slow_a = write_synthetic_4d(self.tmp_root / "A.npz")
        fast_b = write_synthetic_4d(self.tmp_root / "B.npz")
        original_prepare = data_service.prepare_source_file
        started = threading.Event()
        release = threading.Event()

        def gated_prepare(path):
            if Path(str(path)).name == "A.npz":
                started.set()
                release.wait(5.0)
            return original_prepare(path)

        try:
            with mock.patch.object(
                data_service, "prepare_source_file", side_effect=gated_prepare
            ):
                # 1) 显式取消：迟到结果不登记，已有工作区保持不变。
                self.button.file_picker = lambda _parent: str(slow_a["path"])
                self.button.click()
                self.assertTrue(started.wait(2.0))
                handle_a = self.button.last_load_handle
                self.assertIsNotNone(handle_a)
                self.assertTrue(self.button.cancel_load())
                self.assertTrue(handle_a.stale)
                release.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not handle_a.done():
                    process_events(self.app)
                    time.sleep(0.005)
                self.assertTrue(handle_a.done())
                self.assertTrue(handle_a.cancelled)
                self.assertEqual(len(list(self.data.list_sources())), 1)
                self.assertEqual(str(self.data.list_sources()[0].display_name), "基线")
                self.assertEqual(len(list(self.workspace.list_pages())), before_pages)
                self.assertTrue(self.button.last_outcome.cancelled)

                # 2) 新请求取代旧请求：慢的 A 迟到，只有快的 B 被登记。
                release.clear()
                started.clear()
                self.button.file_picker = lambda _parent: str(slow_a["path"])
                self.button.click()
                self.assertTrue(started.wait(2.0))
                handle_a2 = self.button.last_load_handle
                self.assertIsNotNone(handle_a2)
                self.button.file_picker = lambda _parent: str(fast_b["path"])
                self.button.click()
                self.assertTrue(self.wait_button())
                self.assertTrue(self.button.last_outcome.receipt.ok)
                self.assertTrue(handle_a2.stale)
                release.set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline and not handle_a2.done():
                    process_events(self.app)
                    time.sleep(0.005)
                process_events(self.app, rounds=4)
                self.assertTrue(handle_a2.done())
                names = [str(record.display_name) for record in self.data.list_sources()]
                self.assertEqual(names, ["基线", "B"])
        finally:
            release.set()

    def test_auto_open_false_async_registers_without_page(self):
        self.boot()
        fixture = write_synthetic_4d(self.tmp_root / "recipe.npz")
        events = []
        subscription = self.runtime.events.subscribe(
            EVENT_DATA_SOURCE_LOADED, lambda payload: events.append(dict(payload))
        )
        callbacks = []

        def queue_dispatch(callback):
            callbacks.append(callback)

        try:
            handle = self.controller.begin_open_source_file(
                str(fixture["path"]),
                auto_open=False,
                dispatch=queue_dispatch,
            )
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not callbacks:
                time.sleep(0.005)
            self.assertTrue(callbacks, "工作线程未投递完成回调")
            callbacks[0]()
            self.assertTrue(handle.wait(2.0))
            self.assertTrue(handle.outcome.receipt.ok, handle.outcome.receipt)
            self.assertEqual(len(list(self.data.list_sources())), 1)
            self.assertEqual(len(list(self.workspace.list_pages())), 0)
            self.assertEqual(len(events), 1)
            self.assertFalse(events[0]["auto_open"])
        finally:
            subscription.release()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
