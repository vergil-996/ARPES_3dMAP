# -*- coding: utf-8 -*-
"""G2-039：切换计算后端清缓存、同步 GPU 显示、刷新全部视图并更新状态反馈。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QLabel

from bandscope.builtin.data.compute_service import EVENT_COMPUTE_BACKEND_CHANGED
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
)
from bandscope.processing import gpu_display
from bandscope.processing import local_enhancement as le_mod
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)


class BackendSwitchRefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-backend-refresh-")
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
        fixture = write_synthetic_4d(self.tmp_root / "backend_4d.npz")
        loaded = self.data.load_source(
            str(fixture["path"]), display_name="合成 4D", auto_open=True
        )
        self.assertTrue(loaded.ok, loaded)
        process_events(self.app, rounds=4)
        self.assertTrue(list(self.canvas.attached_views()))
        return runtime

    def test_backend_switch_clears_caches_syncs_gpu_refreshes_views_and_status(self):
        self.boot()
        plugin = self.runtime.active_instance("builtin.data").plugin
        compute = plugin.compute_service
        manager = compute._manager
        store = self.runtime.active_instance("builtin.data").context.settings_store()
        self.assertEqual(compute.backend_mode(), "Auto")


        dialog = self.shell._open_settings_dialog("builtin.data:settings")
        process_events(self.app)
        self.assertIsNotNone(dialog)
        try:
            page = dialog.page_widget("builtin.data:settings")
            self.assertIsNotNone(page)
            views = list(self.canvas.attached_views())
            self.assertTrue(views)
            events = []
            subscription = self.runtime.events.subscribe(
                EVENT_COMPUTE_BACKEND_CHANGED, lambda payload: events.append(dict(payload))
            )
            probe = np.linspace(0.0, 10.0, 4096, dtype=np.float32)
            le_mod.clear_range_cache()
            le_mod.finite_range(probe)
            hit_before, _value = le_mod.cached_finite_range(probe)
            self.assertTrue(hit_before)
            try:
                with mock.patch.object(
                    manager, "clear_caches", wraps=manager.clear_caches
                ) as manager_clear, mock.patch.object(
                    le_mod, "clear_range_cache", wraps=le_mod.clear_range_cache
                ) as range_clear, mock.patch.object(
                    gpu_display, "reset", wraps=gpu_display.reset
                ) as gpu_reset, mock.patch.object(
                    gpu_display, "set_enabled", wraps=gpu_display.set_enabled
                ) as gpu_enable, mock.patch.object(
                    self.canvas, "refresh_view", wraps=self.canvas.refresh_view
                ) as refresh_spy:
                    page.backend.setCurrentText("CPU")
                    process_events(self.app, rounds=4)

                    self.assertEqual(compute.backend_mode(), "CPU")
                    self.assertEqual(compute.active_backend(), "CPU")
                    self.assertEqual(store.get("backend_mode"), "CPU")
                    self.assertEqual(page.status_label.text(), "当前实际后端：CPU")
                    manager_clear.assert_called_once()
                    range_clear.assert_called_once()
                    gpu_reset.assert_called_once()
                    gpu_enable.assert_called_once_with(False)
                    hit_after, _value = le_mod.cached_finite_range(probe)
                    self.assertFalse(hit_after)
                    refreshed = [call.args[0] for call in refresh_spy.call_args_list]
                    self.assertEqual(set(refreshed), set(views))
                    self.assertEqual(len(refreshed), len(views))
                    self.assertEqual(len(events), 1)
                    payload = events[0]
                    self.assertEqual(payload["mode"], "CPU")
                    self.assertEqual(payload["active_backend"], "CPU")
                    self.assertEqual(payload["previous_mode"], "Auto")
                    self.assertFalse(payload["gpu_display"])
                    self.assertEqual(payload["status_text"], "后端计算：CPU")
                    labels = [label.text() for label in self.window.findChildren(QLabel)]
                    self.assertTrue(
                        any("计算后端已切换" in text and "CPU" in text for text in labels),
                        labels,
                    )

                    # 再次切换回 Auto：同样清理、刷新并更新；相同模式为空操作。
                    manager_clear.reset_mock()
                    range_clear.reset_mock()
                    refresh_spy.reset_mock()
                    page.backend.setCurrentText("Auto")
                    process_events(self.app, rounds=4)
                    self.assertEqual(compute.backend_mode(), "Auto")
                    self.assertEqual(
                        page.status_label.text(),
                        f"当前实际后端：{compute.active_backend()}",
                    )
                    manager_clear.assert_called_once()
                    range_clear.assert_called_once()
                    self.assertEqual(
                        [call.args[0] for call in refresh_spy.call_args_list], views
                    )
                    self.assertEqual(len(events), 2)
                    self.assertEqual(events[-1]["mode"], "Auto")

                    manager_clear.reset_mock()
                    refresh_spy.reset_mock()
                    unchanged = compute.set_backend_mode("Auto")
                    self.assertEqual(unchanged, "Auto")
                    manager_clear.assert_not_called()
                    refresh_spy.assert_not_called()
                    self.assertEqual(len(events), 2)
            finally:
                subscription.release()
        finally:
            dialog.close()
            process_events(self.app)


class BackendStartupSyncTests(unittest.TestCase):
    """启动即同步 CUDA 显示映射：构造与激活后必须与实际后端一致。"""

    class _StubManager:
        def __init__(self, active):
            self._active = str(active)
            self.mode = "Auto"
            self.gpu_available = self._active == "NVIDIA GPU"
            self.last_fallback_error = None

        def selected_backend_name(self):
            return self._active

        def clear_caches(self):
            pass

    def _service(self, active):
        from bandscope.builtin.data.compute_service import LocalComputeService

        service = LocalComputeService(backend_manager=self._StubManager(active))
        self.addCleanup(service.close)
        return service

    def test_construction_enables_gpu_display_for_nvidia_backend(self):
        self.addCleanup(gpu_display.set_enabled, False)
        self.addCleanup(gpu_display.reset)
        with mock.patch.object(gpu_display, "set_enabled", wraps=gpu_display.set_enabled) as enable, \
                mock.patch.object(gpu_display, "reset", wraps=gpu_display.reset):
            service = self._service("NVIDIA GPU")
        enable.assert_called_once_with(True)
        self.assertEqual(service.active_backend(), "NVIDIA GPU")

    def test_construction_disables_gpu_display_for_cpu_backend(self):
        self.addCleanup(gpu_display.set_enabled, False)
        self.addCleanup(gpu_display.reset)
        with mock.patch.object(gpu_display, "set_enabled", wraps=gpu_display.set_enabled) as enable:
            service = self._service("CPU")
        enable.assert_called_once_with(False)
        self.assertFalse(gpu_display.enabled())
        self.assertEqual(service.active_backend(), "CPU")

    def test_runtime_startup_matches_active_backend(self):
        app = ensure_app()
        with tempfile.TemporaryDirectory(prefix="bandscope-backend-startup-") as tmp:
            runtime, receipt = boot_wave2_runtime(Path(tmp))
            self.assertTrue(receipt.ok, receipt.to_dict())
            try:
                compute = runtime.active_instance("builtin.data").plugin.compute_service
                if compute.active_backend() == "NVIDIA GPU":
                    self.assertTrue(gpu_display.enabled(), gpu_display.failure_reason())
                else:
                    self.assertFalse(gpu_display.enabled())
            finally:
                try:
                    runtime.shutdown()
                finally:
                    process_events(app, rounds=5)



if __name__ == "__main__":  # pragma: no cover
    unittest.main()
