# -*- coding: utf-8 -*-
"""Merge Gate 1 垂直切片端到端冒烟测试（离屏、临时目录、合成数据）。

覆盖 Wave 1 五个角色的跨插件接线与核心提供者崩溃回退演练：
1. 微内核启动与五个 Wave 1 核心服务健康；
2. 合成 4D 数据三口径只读抓取与数值差异；
3. 3D/2D 页面挂载、叠加层与 E 翻转 + Z 旋转物理坐标；
4. Level 1 空视图槽、资源不足保护与多视图扩容；
5. 复制页面显示状态独立与只读输入共享；
6. 临时外部插件自定义页与去噪卡片后槽位、停用零残留；
7. 核心提供者启动异常 / 遗留哨兵 / 运行期致命错误回退与切换门禁；
8. 干净退出零线程、零定时器、零订阅、零临时文件。
"""
from __future__ import annotations

import gc
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QCoreApplication, QEvent, QTimer
from PyQt5.QtWidgets import QApplication, QMessageBox, QWidget

from bandscope.contracts.canvas import Rect2D, RaySegment3D
from bandscope.contracts.data import DataKind, NumericVolumeResult
from bandscope.contracts.errors import (
    ContractError,
    ErrorCode,
    NotAuthorizedError,
    StalePluginInstanceError,
)
from bandscope.contracts.plugin import BandScopePlugin, PluginOrigin
from bandscope.contracts.services import (
    ALL_EXTENSION_POINTS,
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_UPDATES,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_CANVAS_TEST_SURFACES,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_SHELL_REGIONS,
    EXT_UI_SLOTS,
    ViewState,
)
from bandscope.kernel import discovery
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.recovery import RecoveryManager
from bandscope.builtin.shell.provider_settings import LifecycleProviderAdapter
from tests.builtin import test_data_compute_support as data_support
from tests.integration._v2_slice_support import (
    ALT_CANVAS_DELEGATE_SOURCE,
    AUTHORITY_ATTACK_SOURCE,
    ALT_CANVAS_FATAL_SOURCE,
    ALT_CANVAS_STARTUP_RAISE_SOURCE,
    CONTRIBUTION_ATTACK_SOURCE,
    CORE_CANVAS_PROVIDER,
    EXTERNAL_INTERACTIVE_SOURCE,
    HOST_UI_ATTACK_SOURCE,
    PURE_CONTRACT_INTERACTIVE_SOURCE,
    BrokenRenderPlugin,
    ConsumerPlugin,
    SlicePagesPlugin,
    write_plugin,
    write_synthetic_4d,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
WAVE1_PLUGINS = {
    "builtin.shell",
    "builtin.workspace",
    "builtin.data",
    "builtin.canvas",
    "builtin.updates",
}
WAVE1_CORE_SERVICES = (
    CORE_SHELL,
    CORE_WORKSPACE,
    CORE_DATA,
    CORE_COMPUTE,
    CORE_CANVAS,
    CORE_UPDATES,
)
ALT_CANVAS_ID = "probe.canvas_alt"
EXTERNAL_PLUGIN_ID = "probe.external_interactive"
EXTERNAL_PAGE_KIND = "probe:interactive"
EXTERNAL_SLOT_ITEM = "probe.external_interactive:denoise_action"
PURE_CONTRACT_PLUGIN_ID = "probe.pure_contract"
PURE_CONTRACT_PAGE_KIND = "probe:pure_contract"
PURE_CONTRACT_TOOL_ID = "probe.pure.tool"
PURE_CONTRACT_LAYER_ID = "probe.pure.layer"
def scan_timer_states():
    """当前进程里的 QTimer 状态列表：(对象, 是否无父, 是否活动)。"""
    states = []
    for obj in gc.get_objects():
        # gc 里可能残留已被销毁的 Qt 包装对象：isinstance 与取属性都会抛
        # ReferenceError/RuntimeError，这类对象不计入当前进程的定时器状态。
        try:
            if not isinstance(obj, QTimer):
                continue
            states.append((obj, obj.parent() is None, obj.isActive()))
        except (RuntimeError, ReferenceError):
            continue
    return states


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


def process_events(app: QApplication, rounds: int = 3) -> None:
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()


def last_json_line(stdout: str):
    for line in reversed(stdout.strip().splitlines()):
        text = line.strip()
        if text.startswith("{"):
            return json.loads(text)
    raise AssertionError(f"未在 stdout 找到 JSON 摘要：{stdout!r}")


class _SliceCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()
        # 基线在本类第一个用例之前采集：既把同进程里其他测试模块遗留的线程、
        # 定时器与顶层控件排除在外（它们不是 Wave 1 运行时的泄漏），
        # 也不让本类前面用例的泄漏污染基线。
        cls.thread_baseline = threading.active_count()
        cls.timer_baseline = tuple(scan_timer_states())
        cls.timer_baseline_ids = frozenset(item[0] for item in cls.timer_baseline)
        cls.widget_baseline = tuple(QApplication.topLevelWidgets())
        cls.widget_baseline_ids = frozenset(cls.widget_baseline)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-v2-slice-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.thread_baseline = type(self).thread_baseline

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=4)
        try:
            import bandscope.ui.theme as theme

            theme.set_theme("light")
        except Exception:
            pass
        self._tmp.cleanup()

    # -- 公共引导辅助 -----------------------------------------------------
    def _prepare_data_root(self, name: str = "data") -> Path:
        data_root = self.tmp_root / name
        settings_dir = data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        derived_dir = self.tmp_root / "derived"
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(derived_dir)}, ensure_ascii=False),
            encoding="utf-8",
        )
        return data_root

    def boot_real_runtime(self, *, plugin_dirs=(), data_name: str = "data"):
        data_root = self._prepare_data_root(data_name)
        runtime = KernelRuntime(
            data_root=data_root,
            external_plugin_roots=[Path(item) for item in plugin_dirs],
        )
        receipt = runtime.boot()
        self.runtime = runtime
        return runtime, receipt

    def as_shell(self, runtime: KernelRuntime):
        """以 builtin.shell 身份执行宿主管理调用（模拟外壳自身内部路径）。"""
        from bandscope.kernel.caller import caller_scope

        instance = runtime.active_instance("builtin.shell")
        context = instance.context if instance is not None else None
        return caller_scope("builtin.shell", context=context)

    def as_workspace(self, runtime: KernelRuntime):
        from bandscope.kernel.caller import caller_scope

        instance = runtime.active_instance("builtin.workspace")
        context = instance.context if instance is not None else None
        return caller_scope("builtin.workspace", context=context)

    def activate_slice_pages(self, runtime: KernelRuntime):
        plugin = SlicePagesPlugin()
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id="test.slice_pages",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        return instance, plugin


class Wave1VerticalSliceTests(_SliceCase):
    def test_01_microkernel_bootstrap_and_core_services(self):
        smoke_root = self.tmp_root / "bootstrap"
        smoke_data = smoke_root / "data"
        smoke_plugins = smoke_root / "plugins"
        smoke_tmp = smoke_root / "tmp"
        smoke_local = smoke_root / "localappdata"
        for directory in (smoke_data, smoke_plugins, smoke_tmp, smoke_local):
            directory.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        env.update(
            {
                "QT_QPA_PLATFORM": "offscreen",
                "PYTHONIOENCODING": "utf-8",
                "LOCALAPPDATA": str(smoke_local),
                "TEMP": str(smoke_tmp),
                "TMP": str(smoke_tmp),
            }
        )
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "bandscope.kernel.bootstrap",
                "--smoke",
                "--data-root",
                str(smoke_data),
                "--plugin-dir",
                str(smoke_plugins),
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
        )
        self.assertEqual(result.returncode, 0, msg=result.stderr[-2000:] + result.stdout[-2000:])
        payload = last_json_line(result.stdout)
        self.assertTrue(payload["ok"], payload)
        self.assertFalse(payload["safe_mode"], payload)
        # Wave 4 起 agent 也已落地并激活：全部核心服务就绪，无挂起项。
        self.assertTrue(payload["healthy"], payload)
        self.assertTrue(WAVE1_PLUGINS.issubset(set(payload["activated"])), payload)
        self.assertTrue(
            {
                "builtin.spectral_analysis",
                "builtin.calibration",
                "builtin.persistence",
                "builtin.export",
                "builtin.agent",
            }.issubset(set(payload["activated"])),
            payload,
        )
        self.assertEqual(set(payload["pending_core"]), set(), payload)
        self.assertEqual(payload["quarantined"], [])
        self.assertFalse((smoke_data / "kernel" / "boot_sentinel.json").exists())
        self.assertEqual(list(smoke_root.rglob("*.tmp")), [])

        runtime, receipt = self.boot_real_runtime()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertFalse(receipt.safe_mode, receipt.to_dict())
        self.assertTrue(receipt.healthy, receipt.to_dict())
        self.assertTrue(WAVE1_PLUGINS.issubset(set(receipt.activated)), receipt.to_dict())
        self.assertTrue(
            {
                "builtin.spectral_analysis",
                "builtin.calibration",
                "builtin.persistence",
                "builtin.export",
                "builtin.agent",
            }.issubset(set(receipt.activated)),
            receipt.to_dict(),
        )
        pending = set(receipt.pending_core)
        self.assertEqual(pending, set())

        statuses = {item["service_id"]: item for item in runtime.core_service_status()}
        for service_id in WAVE1_CORE_SERVICES:
            with self.subTest(service=service_id):
                status = statuses[service_id]
                self.assertTrue(status["active"], status)
                self.assertTrue(status["healthy"], status)
                impl = runtime.services.lookup(service_id)
                self.assertIsNotNone(impl, service_id)
                self.assertTrue(impl.health_check(), service_id)
        for service_id in ("core.persistence", "core.export", "core.agent"):
            self.assertTrue(statuses[service_id]["active"], statuses[service_id])
            self.assertTrue(statuses[service_id]["healthy"], statuses[service_id])

        self.assertIsNone(runtime.services.lookup("kernel.provider_policy"))
        status_service = runtime.services.lookup("kernel.provider_status")
        admin_service = runtime.services.lookup("kernel.provider_admin")
        owners_service = runtime.services.lookup("kernel.extension_owners")
        self.assertIsNotNone(status_service)
        self.assertIsNotNone(admin_service)
        self.assertIsNotNone(owners_service)
        self.assertFalse(hasattr(status_service, "switch_provider"))
        self.assertFalse(hasattr(status_service, "reset_to_default"))
        self.assertFalse(hasattr(status_service, "clear_quarantine"))
        self.assertFalse(hasattr(status_service, "policy"))
        self.assertEqual(len(status_service.snapshot()), 9)
        self.assertEqual(runtime.services.owner_of("kernel.provider_admin"), "kernel")
        shell = runtime.services.lookup(CORE_SHELL)
        with self.as_shell(runtime):
            adapter = shell.provider_admin()
        self.assertIsInstance(adapter, LifecycleProviderAdapter)
        snapshot = list(adapter.snapshot())
        self.assertEqual(len(snapshot), 9)
        states = {state.service_id: state for state in snapshot}
        self.assertEqual(states["core.canvas"].active_provider, "builtin.canvas")
        self.assertEqual(states["core.canvas"].default_provider, "builtin.canvas")
        self.assertIn(
            "builtin.canvas",
            [candidate.plugin_id for candidate in states["core.canvas"].candidates],
        )
        with self.as_shell(runtime):
            install_receipt = shell.plugin_admin().install_package(str(self.tmp_root / "x.bsplugin"))
        self.assertFalse(install_receipt.ok)
        # R16 起内核插件管理接口已真实提供：外壳不再回落到「接口未提供」的占位后端，
        # 请求交给内核后先校验插件包路径，因此不存在的包返回 input_unavailable
        # （占位后端的 plugin_not_loaded 仍由 tests/builtin/test_shell_settings.py 固定）。
        self.assertEqual(install_receipt.code, "input_unavailable")

        provider_page = shell.create_provider_settings_page()
        try:
            self.assertIn("core.canvas", provider_page.rows)
            self.assertEqual(
                provider_page.combos["core.canvas"].currentData(), "builtin.canvas"
            )
        finally:
            provider_page.shutdown()
            provider_page.setParent(None)
            provider_page.deleteLater()
            process_events(self.app)

    def test_02_synthetic_4d_scopes_and_source_events(self):
        runtime, _receipt = self.boot_real_runtime()
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        source_id = load_receipt.source_id

        sources = workspace.list_sources()
        self.assertEqual(len(sources), 1)
        record = sources[0]
        self.assertEqual(record.source_id, source_id)
        self.assertEqual(record.shape, fixture["shape"])
        self.assertEqual(record.dims, ("X", "Y", "E", "T"))
        self.assertTrue(record.is_active)
        self.assertEqual(workspace.active_source_id(), source_id)

        self.activate_slice_pages(runtime)
        single_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(single_receipt.ok, single_receipt.message)
        self.assertTrue(single_receipt.page_registered)
        self.assertTrue(single_receipt.view_opened)
        interval_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"time_range": [0, 2], "e_flipped": True},
            open_view=True,
            activate=True,
        )
        self.assertTrue(interval_receipt.ok, interval_receipt.message)
        self.assertTrue(interval_receipt.view_opened)

        # 工作区事件已把页面与视图绑定进数据服务（接线证据）。
        self.assertIn(single_receipt.view_id, data._view_bindings)
        self.assertIn(interval_receipt.view_id, data._view_bindings)
        self.assertIn(single_receipt.page_id, data._page_bindings)
        self.assertIn(interval_receipt.page_id, data._page_bindings)
        self.assertEqual(
            data._page_bindings[single_receipt.page_id].source_id, source_id
        )

        single = data.capture_view_data(
            view_id=single_receipt.view_id,
            page_id=single_receipt.page_id,
            scope="displayed_current",
        )
        single_raw = data.capture_view_data(
            view_id=single_receipt.view_id,
            page_id=single_receipt.page_id,
            scope="page_raw",
        )
        interval = data.capture_view_data(
            view_id=interval_receipt.view_id,
            page_id=interval_receipt.page_id,
            scope="displayed_current",
        )
        interval_raw = data.capture_view_data(
            view_id=interval_receipt.view_id,
            page_id=interval_receipt.page_id,
            scope="page_raw",
        )
        full = data.capture_view_data(page_id=single_receipt.page_id, scope="source_raw")

        for name, snapshot in (
            ("displayed_single", single),
            ("page_raw_single", single_raw),
            ("displayed_interval", interval),
            ("page_raw_interval", interval_raw),
            ("source_raw", full),
        ):
            with self.subTest(scope=name):
                self.assertFalse(snapshot.array.flags.writeable, name)
                with self.assertRaises(ValueError):
                    snapshot.array[(0,) * snapshot.array.ndim] = -1.0

        expected_frame = fixture["data"][..., 1]
        expected_sum = np.sum(fixture["data"][..., 0:3], axis=3, dtype=np.float32)
        np.testing.assert_array_equal(single.array, expected_frame)
        np.testing.assert_array_equal(single_raw.array, expected_frame)
        np.testing.assert_array_equal(interval.array, expected_sum)
        np.testing.assert_array_equal(interval_raw.array, expected_sum)
        self.assertEqual(single.kind, DataKind.VOLUME_3D)
        self.assertEqual(interval.kind, DataKind.VOLUME_3D)
        self.assertEqual(interval.metadata["aggregation"], "time_interval_sum")
        self.assertEqual(interval.metadata["time_range"], [0, 2])
        self.assertEqual(single.metadata["aggregation"], "single_frame")
        self.assertTrue(interval.e_flipped)
        self.assertFalse(interval_raw.e_flipped)
        self.assertTrue(interval_raw.metadata.get("display_mapping_stripped"))
        self.assertFalse(np.array_equal(single.array, interval.array))
        self.assertEqual(full.kind, DataKind.VOLUME_4D)
        self.assertEqual(full.array.shape, fixture["shape"])
        np.testing.assert_array_equal(full.array, fixture["data"])
        self.assertNotEqual(full.array.shape, single.array.shape)
        self.assertNotEqual(full.array.shape, interval.array.shape)

        unload_receipt = data.unload_source(source_id)
        self.assertTrue(unload_receipt.ok, unload_receipt.message)
        self.assertEqual(tuple(workspace.list_sources()), ())
        self.assertIsNone(workspace.active_source_id())
        self.assertEqual(tuple(workspace.list_pages()), ())
        with self.assertRaises(ContractError) as ctx:
            data.capture_view_data(scope="source_raw")
        self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)

    def test_03_display_3d_2d_overlays_and_2d_coordinates(self):
        runtime, _receipt = self.boot_real_runtime()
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
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        source_id = load_receipt.source_id
        _slice_instance, slice_plugin = self.activate_slice_pages(runtime)

        page3d = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page3d.ok, page3d.message)
        self.assertTrue(page3d.page_registered)
        self.assertTrue(page3d.view_opened)
        self.assertIsNotNone(page3d.view_id)
        self.assertIn(page3d.view_id, canvas.attached_views())
        attached3d = canvas._views[page3d.view_id]
        self.assertEqual(attached3d.controller.surface_kind, "3d")
        self.assertIsNone(attached3d.render_error)
        self.assertIsNone(attached3d.controller.render_error)
        surface3d = attached3d.controller.surface
        self.assertIsNotNone(surface3d)
        self.assertFalse(surface3d.native_backend)  # offscreen 不嵌入原生 Win32 QVTK
        self.assertIsNotNone(surface3d._snapshot)
        np.testing.assert_array_equal(surface3d._snapshot.array, fixture["data"][..., 1])
        self.assertIn(page3d.page_id, slice_plugin.providers[0].compute_calls)
        layer3d = canvas.acquire_overlay_layer(
            page3d.view_id, "smoke.layer.3d", owner_plugin_id="test.slice_pages"
        )
        self.assertIsNotNone(layer3d)
        self.assertEqual(layer3d.owner_plugin_id, "test.slice_pages")
        self.assertFalse(layer3d.released)

        test_surfaces = [
            item
            for item in runtime.extensions.contributions(EXT_CANVAS_TEST_SURFACES)
            if getattr(item, "surface_kind", "") == "3d"
        ]
        self.assertTrue(test_surfaces)
        offscreen3d = test_surfaces[0].create(view_id="smoke-offscreen-3d")
        self.assertFalse(offscreen3d.native_backend)
        self.assertIsNone(offscreen3d.widget)
        snapshot3d = data.capture_view_data(page_id=page3d.page_id, scope="displayed_current")
        offscreen3d.set_volume(
            snapshot3d,
            display_scope="static_3d",
            frame_index=snapshot3d.frame_index,
            time_interval=snapshot3d.time_interval,
        )
        ray = offscreen3d.pick_ray((400.0, 300.0))
        self.assertIsInstance(ray, RaySegment3D)
        profile = offscreen3d.sample_along_ray(ray, samples=11)
        self.assertEqual(profile.sample_count, 11)
        self.assertEqual(profile.intensity.shape, (11,))
        offscreen_layer = offscreen3d.overlay_layer(
            "smoke.3d.offscreen.layer", owner_plugin_id="test.slice_pages"
        )
        self.assertEqual(offscreen_layer.owner_plugin_id, "test.slice_pages")
        offscreen_layer.release()
        offscreen3d.close()

        page2d = workspace.create_page(
            "probe:map2d",
            source_id=source_id,
            params={
                "frame_index": 0,
                "slice_axis": "E",
                "slice_index": 2,
                "e_flipped": True,
                "z_rotated": True,
                "rotation_deg": 90.0,
            },
            open_view=True,
            activate=True,
        )
        self.assertTrue(page2d.ok, page2d.message)
        self.assertTrue(page2d.view_opened)
        self.assertIn(page2d.view_id, canvas.attached_views())
        attached2d = canvas._views[page2d.view_id]
        self.assertEqual(attached2d.controller.surface_kind, "2d")
        self.assertIsNotNone(attached2d.controller.surface)
        snapshot2d = data.capture_view_data(page_id=page2d.page_id, scope="displayed_current")
        self.assertEqual(snapshot2d.kind, DataKind.MAP_2D)
        self.assertTrue(snapshot2d.e_flipped)
        self.assertTrue(snapshot2d.z_rotated)
        self.assertEqual(snapshot2d.rotation_deg, 90.0)
        x_vals = np.asarray(snapshot2d.axes[0].values, dtype=np.float64)
        y_vals = np.asarray(snapshot2d.axes[1].values, dtype=np.float64)

        p_center = canvas.map_2d_data_to_viewport(page2d.view_id, 0.0, 0.0)
        p_x = canvas.map_2d_data_to_viewport(page2d.view_id, float(x_vals[-1]), 0.0)
        p_y = canvas.map_2d_data_to_viewport(page2d.view_id, 0.0, float(y_vals[-1]))
        self.assertIsNotNone(p_center)
        self.assertIsNotNone(p_x)
        self.assertIsNotNone(p_y)
        # E 翻转 + Z 逆时针 90°：+X 映射到视口上方（y 减小），+Y 映射到视口右方（x 增大）。
        self.assertLess(p_x[1], p_center[1] - 1.0)
        self.assertAlmostEqual(p_x[0], p_center[0], places=6)
        self.assertGreater(p_y[0], p_center[0] + 1.0)
        self.assertAlmostEqual(p_y[1], p_center[1], places=6)
        for viewport, expected in (
            (p_center, (0.0, 0.0)),
            (p_x, (float(x_vals[-1]), 0.0)),
            (p_y, (0.0, float(y_vals[-1]))),
        ):
            data_xy = canvas.map_2d_viewport_to_data(page2d.view_id, viewport[0], viewport[1])
            self.assertIsNotNone(data_xy)
            self.assertAlmostEqual(data_xy[0], expected[0], places=6)
            self.assertAlmostEqual(data_xy[1], expected[1], places=6)
        layer2d = canvas.acquire_overlay_layer(
            page2d.view_id, "smoke.layer.2d", owner_plugin_id="test.slice_pages"
        )
        layer2d.add(Rect2D("smoke-rect", -0.5, -0.5, 0.5, 0.5))
        self.assertFalse(layer2d.released)

    def test_04_empty_view_slot_and_view_limit(self):
        runtime, _receipt = self.boot_real_runtime()
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        source_id = load_receipt.source_id
        self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"frame_index": 0},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        pages_before = [page.page_id for page in workspace.list_pages()]

        empty_receipt = workspace.open_empty_view(activate=True)
        self.assertTrue(empty_receipt.ok, empty_receipt.message)
        self.assertEqual(empty_receipt.code, "ok")
        self.assertIsNotNone(empty_receipt.view_id)
        views = tuple(workspace.list_views())
        empty_record = next(v for v in views if v.view_id == empty_receipt.view_id)
        self.assertEqual(empty_record.view_state, ViewState.EMPTY)
        self.assertIsNone(empty_record.page_id)
        self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)

        # 在仅有两个视图时拒绝新增，证明资源保护与视图数量无关。
        self.assertEqual(len(workspace.list_views()), 2)
        view_ids_at_limit = [view.view_id for view in workspace.list_views()]
        with mock.patch.object(workspace, "_view_admission", return_value=False) as deny:
            limit_receipt = workspace.open_empty_view(activate=True)
        deny.assert_called_once()
        self.assertEqual(deny.call_args.args[0]["operation"], "open_empty")
        self.assertEqual(deny.call_args.args[0]["view_count"], 2)
        self.assertFalse(limit_receipt.ok)
        self.assertEqual(limit_receipt.code, ErrorCode.VIEW_LIMIT.value)
        self.assertFalse(limit_receipt.view_opened)
        self.assertFalse(limit_receipt.focused)
        self.assertEqual(workspace.list_views(), views)
        self.assertEqual([view.view_id for view in workspace.list_views()], view_ids_at_limit)
        bound_view = next(v for v in workspace.list_views() if v.view_id == page_receipt.view_id)
        self.assertEqual(bound_view.page_id, page_receipt.page_id)
        self.assertEqual([page.page_id for page in workspace.list_pages()], pages_before)
        recovered = workspace.open_empty_view(activate=False)
        self.assertTrue(recovered.ok, recovered.message)
        self.assertEqual(workspace.active_view().view_id, empty_receipt.view_id)
        self.assertEqual(
            [view.view_id for view in workspace.list_views()], view_ids_at_limit + [recovered.view_id]
        )

    def test_04_expansion_preserves_thirteen_rendered_slices_and_bindings(self):
        runtime, receipt = self.boot_real_runtime()
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = runtime.services.lookup(CORE_SHELL)._ensure_window_raw()
        window.resize(1280, 800)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        loaded = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        self.activate_slice_pages(runtime)

        # 每格对应唯一的帧和能量切片，按原始 NPZ 数组核对画布，避免只扩充视图记录。
        expected = {}
        for index in range(13):
            frame, energy = divmod(index, fixture["data"].shape[2])
            opened = workspace.create_page(
                "probe:map2d",
                source_id=loaded.source_id,
                params={"frame_index": frame, "slice_axis": "E", "slice_index": energy},
                open_view=True,
                activate=True,
            )
            self.assertTrue(opened.ok, opened.message)
            self.assertTrue(opened.page_registered)
            self.assertTrue(opened.view_opened)
            self.assertNotIn(opened.view_id, expected)
            expected[opened.view_id] = (opened.page_id, fixture["data"][:, :, energy, frame].T)
            if index + 1 in (7, 13):
                process_events(self.app)
                self.assertEqual(workspace.active_view().view_id, opened.view_id)
                self.assertEqual(workspace._view_grid.visible_view_ids(), list(expected))
                self.assertCountEqual(canvas.attached_views(), expected.keys())
                views = workspace.list_views()
                self.assertEqual([v.slot_index for v in views], list(range(index + 1)))
                self.assertEqual([v.view_id for v in views], list(expected))
                for view in views:
                    page_id, pixels = expected[view.view_id]
                    self.assertEqual(view.page_id, page_id)
                    self.assertEqual(view.view_state, ViewState.BOUND)
                    self.assertIsNotNone(workspace._view_grid.view_body_rect(view.view_id))
                    snapshot = canvas.capture_view_snapshot(view.view_id)
                    self.assertIsNotNone(snapshot)
                    np.testing.assert_array_equal(snapshot.array, pixels)

        order = list(expected)
        first, last = order[0], order[-1]
        self.assertTrue(workspace.swap_views(first, last).ok)
        order[0], order[-1] = last, first
        self.assertEqual(workspace._view_grid.view_ids(), order)
        self.assertTrue(workspace.close_view(last).ok)
        self.assertNotIn(last, canvas.attached_views())
        page_id, pixels = expected[last]
        self.assertIsNotNone(workspace.get_page(page_id))
        reopened = workspace.open_page_in_new_view(page_id)
        self.assertTrue(reopened.ok, reopened.message)
        self.assertTrue(reopened.view_opened)
        self.assertEqual(workspace._view_grid.visible_view_ids(), order[1:] + [reopened.view_id])
        self.assertEqual(workspace.active_view().page_id, page_id)
        np.testing.assert_array_equal(canvas.capture_view_snapshot(reopened.view_id).array, pixels)

    def test_05_duplicate_page_independent_display_shared_readonly(self):
        runtime, _receipt = self.boot_real_runtime()
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        source_id = load_receipt.source_id
        self.activate_slice_pages(runtime)
        original_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(original_receipt.ok, original_receipt.message)
        duplicate_receipt = workspace.duplicate_page(
            original_receipt.page_id, open_view=True, activate=True
        )
        self.assertTrue(duplicate_receipt.ok, duplicate_receipt.message)
        self.assertTrue(duplicate_receipt.page_registered)
        self.assertTrue(duplicate_receipt.view_opened)
        self.assertNotEqual(duplicate_receipt.page_id, original_receipt.page_id)
        self.assertIsNotNone(duplicate_receipt.view_id)

        original_page = workspace.get_page(original_receipt.page_id)
        duplicate_page = workspace.get_page(duplicate_receipt.page_id)
        self.assertIsNotNone(original_page)
        self.assertIsNotNone(duplicate_page)
        self.assertEqual(duplicate_page.page_kind, original_page.page_kind)
        self.assertEqual(duplicate_page.owner_plugin_id, original_page.owner_plugin_id)
        self.assertEqual(
            duplicate_page.provenance["params"], original_page.provenance["params"]
        )
        self.assertIsNot(
            duplicate_page.provenance["params"], original_page.provenance["params"]
        )

        # 通过真实显示状态更新路径修改副本视图，不影响原页面：按视图抓取得到的帧不同。
        update_receipt = data.update_display_state(
            duplicate_receipt.view_id, {"frame_index": 2}
        )
        self.assertTrue(update_receipt.ok, update_receipt.message)
        original_snapshot = data.capture_view_data(
            view_id=original_receipt.view_id, scope="displayed_current"
        )
        duplicate_snapshot = data.capture_view_data(
            view_id=duplicate_receipt.view_id, scope="displayed_current"
        )
        self.assertEqual(original_snapshot.frame_index, 1)
        self.assertEqual(duplicate_snapshot.frame_index, 2)
        np.testing.assert_array_equal(original_snapshot.array, fixture["data"][..., 1])
        np.testing.assert_array_equal(duplicate_snapshot.array, fixture["data"][..., 2])

        # 只读原始输入共享同一底层内存。
        original_raw = data.capture_view_data(
            page_id=original_receipt.page_id, scope="source_raw"
        )
        duplicate_raw = data.capture_view_data(
            page_id=duplicate_receipt.page_id, scope="source_raw"
        )
        self.assertFalse(original_raw.array.flags.writeable)
        self.assertFalse(duplicate_raw.array.flags.writeable)
        self.assertEqual(original_raw.source_id, duplicate_raw.source_id)
        self.assertTrue(np.shares_memory(original_raw.array, duplicate_raw.array))

    def test_06_external_plugin_custom_page_slot_and_zero_residue(self):
        plugins_root = self.tmp_root / "external_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            EXTERNAL_PLUGIN_ID,
            EXTERNAL_INTERACTIVE_SOURCE,
            name="外部交互探针",
            contributes={
                "page_types": [EXTERNAL_PAGE_KIND],
                "ui_slots": [EXTERNAL_SLOT_ITEM],
            },
        )
        runtime, receipt = self.boot_real_runtime(plugin_dirs=[plugins_root], data_name="external-data")
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn(EXTERNAL_PLUGIN_ID, receipt.activated)
        instance = runtime.active_instance(EXTERNAL_PLUGIN_ID)
        self.assertIsNotNone(instance)
        plugin = instance.plugin

        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1280, 800)
        window.show()
        process_events(self.app)

        self.assertIn(
            EXTERNAL_PAGE_KIND,
            [getattr(p, "page_kind", "") for p in runtime.extensions.contributions(EXT_PAGE_TYPES)],
        )
        slot_contributions = runtime.extensions.contributions(EXT_UI_SLOTS)
        self.assertIn(
            EXTERNAL_SLOT_ITEM,
            [getattr(item, "item_id", "") for item in slot_contributions],
        )
        slot_host = window.slot_host("sidebar.right.cards")
        self.assertIsNotNone(slot_host)
        ordered = slot_host.ordered_items()
        self.assertIn(
            (EXTERNAL_SLOT_ITEM, "anchor:card.denoise", "after"),
            ordered,
        )
        slot_widget = next(
            widget for widget in plugin.slot_widgets if widget is not None
        )
        self.assertIn(
            EXTERNAL_SLOT_ITEM,
            [item[0] for item in ordered],
        )
        self.assertTrue(slot_host.isAncestorOf(slot_widget))
        cell = slot_host.anchor_cell("anchor:card.denoise")
        layout = slot_host.layout()
        self.assertGreater(layout.indexOf(slot_widget), layout.indexOf(cell))

        page_receipt = workspace.create_page(
            EXTERNAL_PAGE_KIND,
            source_id=None,
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        self.assertTrue(page_receipt.page_registered)
        self.assertTrue(page_receipt.view_opened)
        view_id = page_receipt.view_id
        self.assertIn(view_id, canvas.attached_views())
        self.assertTrue(plugin.provider.controllers)
        controller = plugin.provider.controllers[-1]
        self.assertIsNotNone(controller.widget())
        self.assertIsNotNone(controller.layer)
        self.assertFalse(controller.layer.released)
        self.assertIsNotNone(window.findChild(QWidget, "probe_custom_interactive_widget"))

        events = []

        def on_deactivated(payload):
            events.append(dict(payload))

        listener = runtime.events.subscribe(
            EVENT_KERNEL_PLUGIN_DEACTIVATED,
            on_deactivated,
            owner_plugin_id="test.listener",
        )
        old_token = instance.instance_token
        self.assertTrue(runtime.deactivate_plugin(EXTERNAL_PLUGIN_ID))
        process_events(self.app, rounds=4)
        listener.release()

        self.assertEqual(plugin.deactivated, 1)
        matching = [
            payload
            for payload in events
            if payload.get("plugin_id") == EXTERNAL_PLUGIN_ID
        ]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["instance_token"], old_token)
        self.assertEqual(matching[0]["reason"], "unloaded")
        self.assertEqual(controller.disposed, 1)
        self.assertTrue(controller.layer.released)
        self.assertNotIn(view_id, canvas.attached_views())
        # Wave 3 §8 第 34 条：插件停用后由 builtin.persistence 补同名只读占位页型；
        # 真实提供者必须已移除，占位页型不得声明导出格式、不得复制、不得要求数据源。
        placeholders = [
            provider
            for provider in runtime.extensions.contributions(EXT_PAGE_TYPES)
            if getattr(provider, "page_kind", "") == EXTERNAL_PAGE_KIND
        ]
        self.assertEqual(len(placeholders), 1, [getattr(p, "page_kind", "") for p in placeholders])
        placeholder = placeholders[0]
        self.assertEqual(tuple(getattr(placeholder, "export_formats", ())), ())
        self.assertEqual(str(getattr(placeholder, "surface_kind", "")), "custom_widget")
        self.assertFalse(bool(getattr(placeholder, "requires_source", True)))
        self.assertFalse(bool(getattr(placeholder, "can_duplicate", True)))
        self.assertNotIn(
            EXTERNAL_SLOT_ITEM,
            [getattr(item, "item_id", "") for item in runtime.extensions.contributions(EXT_UI_SLOTS)],
        )
        self.assertEqual(slot_host.widgets_for_item(EXTERNAL_SLOT_ITEM), [])
        self.assertNotIn(EXTERNAL_SLOT_ITEM, [item[0] for item in slot_host.ordered_items()])
        self.assertEqual(window.findChildren(QWidget, "probe_denoise_button"), [])
        self.assertEqual(window.findChildren(QWidget, "probe_custom_interactive_widget"), [])

    def test_07_kernel_lifecycle_events_reach_canvas_and_reload(self):
        runtime, _receipt = self.boot_real_runtime()
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        instance, _plugin = self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        self.assertIn(view_id, canvas.attached_views())
        overlay = canvas.acquire_overlay_layer(
            view_id, "hot.layer", owner_plugin_id="test.slice_pages"
        )
        self.assertFalse(overlay.released)

        events = []
        listeners = [
            runtime.events.subscribe(
                EVENT_KERNEL_PLUGIN_DEACTIVATED,
                lambda payload: events.append(("deactivated", dict(payload))),
                owner_plugin_id="test.listener",
            ),
            runtime.events.subscribe(
                EVENT_KERNEL_PLUGIN_RELOADED,
                lambda payload: events.append(("reloaded", dict(payload))),
                owner_plugin_id="test.listener",
            ),
        ]
        old_token = instance.instance_token
        new_plugin = SlicePagesPlugin()
        reload_receipt = runtime.reload_plugin("test.slice_pages", plugin=new_plugin)
        try:
            self.assertTrue(reload_receipt.ok, reload_receipt.message)
            self.assertFalse(instance.active)
            self.assertTrue(new_plugin.ctx is not None)
            deactivated = [
                payload
                for kind, payload in events
                if kind == "deactivated" and payload.get("plugin_id") == "test.slice_pages"
            ]
            reloaded = [
                payload
                for kind, payload in events
                if kind == "reloaded" and payload.get("plugin_id") == "test.slice_pages"
            ]
            self.assertEqual(len(deactivated), 1)
            self.assertEqual(deactivated[0]["instance_token"], old_token)
            self.assertEqual(deactivated[0]["reason"], "replaced")
            self.assertEqual(len(reloaded), 1)
            self.assertNotEqual(reloaded[0]["instance_token"], old_token)
            self.assertEqual(reloaded[0]["instance_token"], reload_receipt.new_instance_token)
            # 停用事件清掉 owner 叠加层；重载事件把视图重新挂到新页型提供者。
            self.assertTrue(overlay.released)
            self.assertIn(view_id, canvas.attached_views())
            attached = canvas._views[view_id]
            self.assertIs(attached.provider, new_plugin.providers[0])
            self.assertTrue(canvas.health_check())
        finally:
            for disposable in listeners:
                disposable.release()

    def test_08_clean_shutdown_zero_residue(self):
        runtime, _receipt = self.boot_real_runtime()
        baseline = self.thread_baseline
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            params={"frame_index": 0},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        layer = canvas.acquire_overlay_layer(
            page_receipt.view_id, "residue.layer", owner_plugin_id="test.slice_pages"
        )

        runtime.shutdown()
        self.runtime = None
        process_events(self.app, rounds=5)
        time.sleep(0.05)

        self.assertEqual(tuple(runtime.instances()), ())
        self.assertEqual(tuple(runtime.active_instances()), ())
        self.assertEqual(runtime.services.service_ids(), ())
        self.assertEqual(runtime.events.subscriber_count(), 0)
        for extension_point in ALL_EXTENSION_POINTS:
            self.assertEqual(
                tuple(runtime.extensions.contributions(extension_point)),
                (),
                extension_point,
            )
        self.assertFalse(runtime.recovery.boot_sentinel_path.exists())
        self.assertTrue(layer.released)
        gc.collect()
        # 只断言本类启动之后新增的对象：同进程里其他测试模块遗留的定时器与顶层控件
        # 已在 setUpClass 计入基线，不属于 Wave 1 运行时的泄漏。
        new_timers = [
            item for item in scan_timer_states() if item[0] not in self.timer_baseline_ids
        ]
        self.assertEqual(
            [item for item in new_timers if item[2]], [], "停用后不得留下新的活动定时器"
        )
        self.assertEqual(
            [item for item in new_timers if item[1]], [], "停用后不得留下新的无父定时器"
        )
        new_widgets = [
            widget
            for widget in QApplication.topLevelWidgets()
            if isinstance(widget, QWidget) and widget not in self.widget_baseline_ids
        ]
        self.assertEqual(new_widgets, [], "停用后不得留下新的顶层控件")
        self.assertEqual(threading.active_count(), baseline)
        self.assertEqual(list(self.tmp_root.rglob("*.tmp")), [])
        derived_dir = self.tmp_root / "derived"
        if derived_dir.exists():
            self.assertEqual([p for p in derived_dir.rglob("*") if p.is_file()], [])
        self.assertEqual(list(self.tmp_root.rglob("bandscope-mat-*")), [])

    def test_09_pure_contract_external_plugin_zero_residue(self):
        plugins_root = self.tmp_root / "pure_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            PURE_CONTRACT_PLUGIN_ID,
            PURE_CONTRACT_INTERACTIVE_SOURCE,
            name="纯契约外部插件",
            contributes={
                "page_types": [PURE_CONTRACT_PAGE_KIND],
                "canvas_tools": [PURE_CONTRACT_TOOL_ID],
            },
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="pure-contract-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIn(PURE_CONTRACT_PLUGIN_ID, receipt.activated)
        instance = runtime.active_instance(PURE_CONTRACT_PLUGIN_ID)
        self.assertIsNotNone(instance)
        plugin = instance.plugin
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)

        provider = plugin.provider
        self.assertFalse(hasattr(provider, "owner_plugin_id"))
        owners_proxy = runtime.active_instance("builtin.workspace").context.get_service(
            "kernel.extension_owners"
        )
        self.assertEqual(
            owners_proxy.contribution_owner(EXT_PAGE_TYPES, provider),
            PURE_CONTRACT_PLUGIN_ID,
        )
        page_receipt = workspace.create_page(
            PURE_CONTRACT_PAGE_KIND,
            source_id=None,
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        self.assertTrue(page_receipt.view_opened)
        page = workspace.get_page(page_receipt.page_id)
        self.assertIsNotNone(page)
        self.assertEqual(page.owner_plugin_id, PURE_CONTRACT_PLUGIN_ID)
        view_id = page_receipt.view_id
        self.assertIn(view_id, canvas.attached_views())
        self.assertEqual(len(plugin.provider.controllers), 1)
        controller = plugin.provider.controllers[0]
        self.assertTrue(plugin.provider.tool_activated)
        self.assertIsNotNone(controller.layer)
        self.assertFalse(controller.layer.released)
        self.assertEqual(controller.layer.owner_plugin_id, PURE_CONTRACT_PLUGIN_ID)
        self.assertIs(canvas.active_tool(view_id), plugin.tool)
        self.assertEqual(plugin.tool.activated, [view_id])
        # 页型回调拿到的是贡献方自己的 PluginContext（不是工作区/画布宿主上下文）。
        self.assertEqual(len(plugin.provider.context_reports), 2)
        for report in plugin.provider.context_reports:
            self.assertEqual(report["plugin_id"], PURE_CONTRACT_PLUGIN_ID)
            self.assertEqual(report["store_plugin_id"], PURE_CONTRACT_PLUGIN_ID)
            self.assertEqual(report["data_dir"], str(instance.data_dir))
        self.assertEqual(controller.context_plugin_id, PURE_CONTRACT_PLUGIN_ID)
        self.assertEqual(controller.context_store_plugin_id, PURE_CONTRACT_PLUGIN_ID)
        self.assertEqual(controller.context_data_dir, str(instance.data_dir))
        self.assertEqual(
            runtime._settings_for(PURE_CONTRACT_PLUGIN_ID).get("initial_context_marker"),
            PURE_CONTRACT_PLUGIN_ID,
        )
        self.assertIsNone(
            runtime._settings_for("builtin.workspace").get("initial_context_marker")
        )

        self.assertTrue(runtime.deactivate_plugin(PURE_CONTRACT_PLUGIN_ID))
        process_events(self.app, rounds=4)

        self.assertEqual(plugin.deactivated, 1)
        self.assertEqual(controller.disposed, 1)
        self.assertTrue(controller.layer.released)
        self.assertNotIn(view_id, canvas.attached_views())
        self.assertIsNone(canvas.active_tool(view_id))
        self.assertEqual(plugin.tool.deactivated, [(view_id, "plugin_unloaded")])
        self.assertEqual(canvas._overlays.overlays(view_id), ())
        self.assertEqual(window.findChildren(QWidget, "probe_pure_contract_widget"), [])
        # 工作区卸载该插件归属页面的视图、销毁控制器与控件，但保留页面记录。
        self.assertEqual(tuple(workspace.list_views()), ())
        self.assertEqual(dict(workspace._controllers), {})
        self.assertEqual(dict(workspace._view_widgets), {})
        kept_page = workspace.get_page(page_receipt.page_id)
        self.assertIsNotNone(kept_page)
        self.assertEqual(kept_page.page_kind, PURE_CONTRACT_PAGE_KIND)
        self.assertEqual(kept_page.owner_plugin_id, PURE_CONTRACT_PLUGIN_ID)

    def test_16_pure_contract_plugin_hot_reload_restores_workspace_views(self):
        plugins_root = self.tmp_root / "pure_reload_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            PURE_CONTRACT_PLUGIN_ID,
            PURE_CONTRACT_INTERACTIVE_SOURCE,
            name="纯契约外部插件",
            contributes={
                "page_types": [PURE_CONTRACT_PAGE_KIND],
                "canvas_tools": [PURE_CONTRACT_TOOL_ID],
            },
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="pure-reload-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)

        old_instance = runtime.active_instance(PURE_CONTRACT_PLUGIN_ID)
        self.assertIsNotNone(old_instance)
        old_plugin = old_instance.plugin
        page_receipt = workspace.create_page(
            PURE_CONTRACT_PAGE_KIND,
            source_id=None,
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        old_controller = old_plugin.provider.controllers[0]
        old_view_controller = workspace._controllers[view_id]
        old_internal_view = canvas._views[view_id].controller
        # 返回给工作区的是 PageViewController 协议投影，不暴露内部控制器属性。
        self.assertIsNot(old_view_controller, old_internal_view)
        for name in ("widget", "export_view_state", "restore_view_state", "dispose"):
            self.assertTrue(callable(getattr(old_view_controller, name, None)), name)
        for name in ("host", "surface", "controller", "provider"):
            self.assertFalse(hasattr(old_view_controller, name), name)
        old_companion = old_internal_view.controller
        self.assertIs(old_companion, old_controller)
        old_companion.value = 37
        old_layer = old_controller.layer
        self.assertFalse(old_layer.released)
        self.assertTrue(old_plugin.provider.tool_activated)

        reload_receipt = runtime.reload_plugin(PURE_CONTRACT_PLUGIN_ID)
        self.assertTrue(reload_receipt.ok, reload_receipt.message)
        process_events(self.app, rounds=4)

        new_instance = runtime.active_instance(PURE_CONTRACT_PLUGIN_ID)
        self.assertIsNotNone(new_instance)
        self.assertIsNot(new_instance, old_instance)
        self.assertFalse(old_instance.active)
        new_plugin = new_instance.plugin
        self.assertEqual(old_controller.disposed, 1)
        self.assertTrue(old_layer.released)
        self.assertTrue(workspace._controllers)
        self.assertIn(view_id, workspace._controllers)
        self.assertIn(view_id, workspace._view_widgets)
        views = tuple(workspace.list_views())
        self.assertEqual([view.view_id for view in views], [view_id])
        self.assertEqual(views[0].page_id, page_receipt.page_id)
        new_view_controller = workspace._controllers[view_id]
        new_internal_view = canvas._views[view_id].controller
        self.assertIsNot(new_view_controller, old_view_controller)
        self.assertIsNot(new_view_controller, new_internal_view)
        self.assertIs(workspace._view_widgets[view_id], new_view_controller.widget())
        self.assertIs(workspace._view_widgets[view_id], canvas._views[view_id].host)
        new_controller = new_plugin.provider.controllers[0]
        self.assertIs(new_internal_view.controller, new_controller)
        self.assertEqual(new_controller.value, 37)
        self.assertFalse(new_controller.disposed)
        self.assertIsNotNone(new_controller.layer)
        self.assertEqual(new_controller.layer.owner_plugin_id, PURE_CONTRACT_PLUGIN_ID)
        self.assertTrue(new_controller.widget().isVisible())
        self.assertTrue(new_view_controller.widget().isVisible())
        self.assertEqual(len(new_plugin.provider.context_reports), 1)
        self.assertEqual(
            new_plugin.provider.context_reports[0]["plugin_id"],
            PURE_CONTRACT_PLUGIN_ID,
        )
        self.assertEqual(len(canvas._overlays.overlays(view_id)), 1)

    def test_17_unloaded_plugin_reactivation_restores_workspace_view(self):
        plugins_root = self.tmp_root / "pure_reactivate_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            PURE_CONTRACT_PLUGIN_ID,
            PURE_CONTRACT_INTERACTIVE_SOURCE,
            name="纯契约外部插件",
            contributes={"page_types": [PURE_CONTRACT_PAGE_KIND]},
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="pure-reactivate-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        window.resize(1024, 720)
        window.show()
        process_events(self.app)
        old_instance = runtime.active_instance(PURE_CONTRACT_PLUGIN_ID)
        old_plugin = old_instance.plugin
        page_receipt = workspace.create_page(
            PURE_CONTRACT_PAGE_KIND, source_id=None, open_view=True, activate=True
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        old_controller = old_plugin.provider.controllers[0]
        old_controller.value = 54
        self.assertTrue(runtime.deactivate_plugin(PURE_CONTRACT_PLUGIN_ID))
        process_events(self.app, rounds=4)
        self.assertEqual(tuple(workspace.list_views()), ())
        self.assertIsNotNone(workspace.get_page(page_receipt.page_id))
        replacement = type(old_plugin)()
        new_instance = runtime.activate_plugin_object(
            replacement,
            plugin_id=PURE_CONTRACT_PLUGIN_ID,
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(new_instance.active)
        process_events(self.app, rounds=4)
        views = tuple(workspace.list_views())
        self.assertEqual([view.view_id for view in views], [view_id])
        self.assertIsNot(old_instance, new_instance)
        new_view_controller = workspace._controllers[view_id]
        self.assertIsNot(new_view_controller, canvas._views[view_id].controller)
        self.assertIs(workspace._view_widgets[view_id], new_view_controller.widget())
        new_controller = replacement.provider.controllers[0]
        self.assertEqual(new_controller.value, 54)
        self.assertTrue(new_controller.widget().isVisible())

    def test_18_runtime_activated_plugin_slot_appears_in_shell(self):
        from PyQt5.QtWidgets import QPushButton
        from bandscope.contracts.ui import AnchorSpec, SlotContribution

        runtime, receipt = self.boot_real_runtime(data_name="late-slot-data")
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)

        class _LateSlotPlugin(BandScopePlugin):
            def __init__(self):
                self.widget = None

            def activate(self, ctx):
                def factory(parent, _ctx, plugin=self):
                    widget = QPushButton(
                        "迟到插件按钮",
                        parent if isinstance(parent, QWidget) else None,
                    )
                    widget.setObjectName("probe_late_slot_button")
                    plugin.widget = widget
                    return widget

                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id="probe.late:item",
                        slot_id="sidebar.right.cards",
                        anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
                        order=20.0,
                        widget_factory=factory,
                    ),
                )

        late = _LateSlotPlugin()
        late_instance = runtime.activate_plugin_object(
            late,
            plugin_id="probe.late_slot",
            version="1.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(late_instance.active)
        process_events(self.app, rounds=3)
        slot_host = window.slot_host("sidebar.right.cards")
        self.assertIsNotNone(slot_host)
        self.assertIn("probe.late:item", [item[0] for item in slot_host.ordered_items()])
        late_buttons = window.findChildren(QPushButton, "probe_late_slot_button")
        self.assertTrue(late_buttons)
        self.assertIs(late.widget, late_buttons[0])
        self.assertTrue(slot_host.isAncestorOf(late.widget))
        self.assertTrue(runtime.deactivate_plugin("probe.late_slot"))
        process_events(self.app, rounds=3)
        self.assertEqual(window.findChildren(QPushButton, "probe_late_slot_button"), [])
        self.assertNotIn("probe.late:item", [item[0] for item in slot_host.ordered_items()])

    def test_19_contribution_callbacks_get_own_context_and_admin_is_denied(self):
        plugins_root = self.tmp_root / "attack_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        attack_id = "probe.contribution_attack"
        write_plugin(
            plugins_root,
            attack_id,
            CONTRIBUTION_ATTACK_SOURCE,
            name="贡献上下文攻击探针",
            contributes={
                "ui_slots": [f"{attack_id}:slot", f"{attack_id}:menu"],
                "shell_regions": ["region.left.pages"],
                "settings_pages": [f"{attack_id}:settings"],
            },
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="attack-context-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance(attack_id)
        self.assertIsNotNone(instance)
        plugin = instance.plugin
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app, rounds=3)

        expected_admin = {
            "provider_admin": True,
            "plugin_admin": True,
            "bind_provider_admin": True,
            "bind_plugin_admin": True,
        }
        for kind in ("slot", "menu", "region"):
            report = plugin.factory_reports.get(kind)
            self.assertIsNotNone(report, f"贡献工厂未被调用：{kind}")
            self.assertFalse(report["ctx_none"], kind)
            self.assertEqual(report["plugin_id"], attack_id, kind)
            self.assertEqual(report["store_plugin_id"], attack_id, kind)
            self.assertTrue(report["provider_admin_denied"], kind)
            self.assertEqual(report["shell_admin_denied"], expected_admin, kind)

        dialog = shell._open_settings_dialog(f"{attack_id}:settings")
        process_events(self.app, rounds=3)
        settings_report = plugin.factory_reports.get("settings")
        self.assertIsNotNone(settings_report, "设置页工厂未被调用")
        self.assertFalse(settings_report["ctx_none"])
        self.assertEqual(settings_report["plugin_id"], attack_id)
        self.assertEqual(settings_report["store_plugin_id"], attack_id)
        self.assertTrue(settings_report["provider_admin_denied"])
        self.assertEqual(settings_report["shell_admin_denied"], expected_admin)
        self.assertIsNotNone(dialog.page_widget(f"{attack_id}:settings"))
        # 外壳自带设置页与槽位工厂同样拿到了贡献方上下文（否则会因失败关闭缺席）。
        self.assertIn("builtin.shell:plugins", dialog.available_page_ids())
        self.assertIn("builtin.shell:providers", dialog.available_page_ids())
        self.assertIsNotNone(
            window.findChild(QWidget, "ShellSettingsButton")
        )
        dialog.close()
        process_events(self.app, rounds=2)

        window_report = plugin.probe_window()
        self.assertEqual(
            window_report["denied"],
            {"window": True, "ensure_window": True, "show_recovery_notice": True},
        )

        audit = plugin.inspect_contributions()
        self.assertGreater(audit["inspected"], 0)
        self.assertEqual(audit["leaks"], [])
        for point in (EXT_UI_SLOTS, EXT_SHELL_REGIONS, EXT_SETTINGS_PAGES):
            for record in runtime.extensions.records(point):
                if record.owner_plugin_id not in WAVE1_PLUGINS:
                    continue
                for attr in ("widget_factory", "action_factory", "factory"):
                    fn = getattr(record.item, attr, None)
                    if callable(fn):
                        self.assertIsNone(
                            getattr(fn, "__self__", None), (point, attr, record.owner_plugin_id)
                        )
                        self.assertIsNone(
                            getattr(fn, "__closure__", None), (point, attr, record.owner_plugin_id)
                        )

    def test_20_raw_service_calls_without_caller_are_rejected(self):
        from bandscope.kernel.caller import current_caller_plugin_id

        runtime, receipt = self.boot_real_runtime(data_name="raw-denial-data")
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertIsNone(current_caller_plugin_id())

        raw_shell = runtime.services.lookup(CORE_SHELL)
        for action in (
            lambda: raw_shell.provider_admin(),
            lambda: raw_shell.plugin_admin(),
            lambda: raw_shell.bind_provider_admin(object()),
            lambda: raw_shell.bind_plugin_admin(object()),
        ):
            with self.assertRaises(NotAuthorizedError):
                action()

        raw_owners = runtime.services.lookup("kernel.extension_owners")
        with self.assertRaises(NotAuthorizedError):
            raw_owners.contribution_context(EXT_PAGE_TYPES, object())
        with self.assertRaises(NotAuthorizedError):
            raw_owners.contribution_owner(EXT_PAGE_TYPES, object())

        raw_admin = runtime.services.lookup("kernel.provider_admin")
        with self.assertRaises(NotAuthorizedError):
            raw_admin.switch_provider("core.canvas", "builtin.canvas", ui_confirmed=True)
        with self.assertRaises(NotAuthorizedError):
            raw_admin.reset_to_default("core.canvas", ui_confirmed=True)
        with self.assertRaises(NotAuthorizedError):
            raw_admin.clear_quarantine("core.canvas", "builtin.canvas_alt")

        facade = raw_shell.window()
        self.assertEqual(type(facade).__name__, "ShellWindowFacade")
        with self.assertRaises(AttributeError):
            getattr(facade, "_service")
        # 窗口门面仅暴露只读显示白名单，绝不转发破坏性或宿主内部方法。
        for allowed in ("show", "resize", "isVisible", "windowTitle"):
            self.assertTrue(callable(getattr(facade, allowed)), allowed)
        for forbidden in (
            "close",
            "deleteLater",
            "setParent",
            "window",
            "findChild",
            "findChildren",
            "slot_host",
            "menu_host",
            "recovery_banner",
            "centralWidget",
        ):
            with self.assertRaises(AttributeError):
                getattr(facade, forbidden)

        shell_instance = runtime.active_instance("builtin.shell")
        adapter = shell_instance.context.get_service(CORE_SHELL).provider_admin()
        self.assertIsInstance(adapter, LifecycleProviderAdapter)

    def test_21_context_fail_closed_and_canvas_leave_cleanup(self):
        from types import SimpleNamespace
        from PyQt5.QtWidgets import QLabel, QPushButton
        from bandscope.contracts.ui import AnchorSpec, SettingsPageSpec, SlotContribution

        runtime, receipt = self.boot_real_runtime(data_name="failclosed-data")
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app, rounds=3)

        # 1) 无主槽位贡献：不得回退宿主上下文，工厂必须被跳过。
        slot_calls = []
        orphan_slot = SlotContribution(
            item_id="test.orphan:slot",
            slot_id="sidebar.right.cards",
            anchor=AnchorSpec(relative_to="anchor:card.denoise", position="after"),
            order=99.0,
            widget_factory=lambda parent, ctx: slot_calls.append(ctx)
            or QPushButton("orphan", parent),
        )
        slot_disposable = runtime.extensions.add(
            EXT_UI_SLOTS,
            orphan_slot,
            owner_plugin_id="missing.owner",
            owner_token="missing-owner-token",
        )
        shell.refresh_slots()
        process_events(self.app)
        self.assertEqual(slot_calls, [])
        self.assertEqual(
            window.slot_host("sidebar.right.cards").widgets_for_item("test.orphan:slot"),
            [],
        )
        slot_disposable.release()

        # 2) 无主设置页贡献：工厂不得被调用，显示加载失败占位。
        settings_calls = []
        orphan_page_spec = SettingsPageSpec(
            page_id="test.orphan:settings",
            title="孤立设置页",
            category="anchor:settings.general",
            factory=lambda parent, ctx: settings_calls.append(ctx)
            or QLabel("orphan", parent),
            order=99.0,
        )
        settings_disposable = runtime.extensions.add(
            EXT_SETTINGS_PAGES,
            orphan_page_spec,
            owner_plugin_id="missing.owner",
            owner_token="missing-owner-token",
        )
        dialog = shell._open_settings_dialog("test.orphan:settings")
        process_events(self.app)
        self.assertEqual(settings_calls, [])
        orphan_page = dialog.page_widget("test.orphan:settings")
        self.assertIsNotNone(orphan_page)
        self.assertTrue(bool(orphan_page.property("settingsPageError")))
        dialog.close()
        process_events(self.app)
        settings_disposable.release()

        # 3) 无主页型提供者：工作区建页与画布挂载均跳过工厂并失败关闭。
        init_calls = []
        controller_calls = []

        class _OrphanProvider:
            page_kind = "test:orphan_page"
            display_name = "孤立页型"
            requires_source = False
            can_duplicate = True
            surface_kind = "custom_widget"
            export_formats = ()

            def create_initial_params(self, init_args, ctx):
                init_calls.append(ctx)
                return {}

            def compute_render_model(self, page, data, cancel):
                return None

            def create_view_controller(self, view_id, page, parent_widget, ctx):
                controller_calls.append(ctx)
                return None

            def serialize_page(self, page):
                return {}

            def deserialize_page(self, payload, schema_version):
                return {}

            def export_payload(self, page, format_id, data):
                raise NotImplementedError

        orphan_provider = _OrphanProvider()
        provider_disposable = runtime.extensions.add(
            EXT_PAGE_TYPES,
            orphan_provider,
            owner_plugin_id="missing.owner",
            owner_token="missing-owner-token",
        )
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        page_receipt = workspace.create_page(
            "test:orphan_page", source_id=None, open_view=True, activate=True
        )
        self.assertFalse(page_receipt.ok)
        self.assertEqual(page_receipt.code, ErrorCode.NOT_AUTHORIZED.value)
        self.assertEqual(init_calls, [])
        orphan_page_record = SimpleNamespace(
            page_id="p-orphan",
            page_kind="test:orphan_page",
            owner_plugin_id="",
            source_id=None,
        )
        with self.assertRaises(ContractError) as attach_error:
            canvas.attach_view("v-orphan", orphan_page_record, None)
        self.assertIs(attach_error.exception.code, ErrorCode.NOT_AUTHORIZED)
        self.assertEqual(controller_calls, [])
        provider_disposable.release()

        # 4) core.canvas 离开时工作区清理悬挂控制器/控件并保留绑定记录。
        data = runtime.services.lookup(CORE_DATA)
        fixture = write_synthetic_4d(self.tmp_root / "cleanup_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="清理测试 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        self.activate_slice_pages(runtime)
        real_page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            open_view=True,
            activate=True,
        )
        self.assertTrue(real_page_receipt.ok, real_page_receipt.message)
        view_id = real_page_receipt.view_id
        self.assertIn(view_id, workspace._controllers)
        self.assertIn(view_id, workspace._view_widgets)
        self.assertTrue(runtime.deactivate_plugin("builtin.canvas"))
        process_events(self.app, rounds=3)
        self.assertEqual(dict(workspace._controllers), {})
        self.assertEqual(dict(workspace._view_widgets), {})
        self.assertIn(
            view_id, [getattr(view, "view_id", view) for view in workspace.list_views()]
        )
        self.assertIn(
            real_page_receipt.page_id,
            [getattr(page, "page_id", page) for page in workspace.list_pages()],
        )

    def test_10_render_failure_is_recorded_not_silent(self):
        runtime, _receipt = self.boot_real_runtime(data_name="broken-render-data")
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        plugin = BrokenRenderPlugin()
        instance = runtime.activate_plugin_object(
            plugin,
            plugin_id="probe.broken_render",
            version="2.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        self.assertTrue(instance.active)
        # 首帧失败要回收挂载。在真正卸载前保留错误证据，不要求坏视图继续占位。
        observations = []
        detach = canvas.detach_view

        def observe_detach(view_id, **kwargs):
            observations.append((canvas.attached_views(), canvas._views[view_id]))
            return detach(view_id, **kwargs)

        with mock.patch.object(canvas, "detach_view", side_effect=observe_detach):
            page_receipt = workspace.create_page(
                "probe:broken3d",
                source_id=load_receipt.source_id,
                params={"frame_index": 0},
                open_view=True,
                activate=True,
            )
        self.assertFalse(page_receipt.ok)
        self.assertEqual(page_receipt.code, ErrorCode.SURFACE_UNAVAILABLE.value)
        self.assertIn("probe 3d render model failed", page_receipt.message)
        self.assertTrue(page_receipt.page_registered)
        self.assertIsNotNone(workspace.get_page(page_receipt.page_id))
        self.assertFalse(page_receipt.view_opened)
        self.assertIsNone(page_receipt.view_id)
        self.assertEqual(len(observations), 1)
        attached_ids, attached = observations[0]
        self.assertIn(attached.view_id, attached_ids)
        self.assertEqual(attached.page.page_id, page_receipt.page_id)
        self.assertEqual(attached.controller.surface_kind, "3d")
        self.assertIsNotNone(attached.render_error)
        self.assertIsNotNone(attached.controller.render_error)
        self.assertIn("probe 3d render model failed", str(attached.controller.render_error))
        self.assertIsNone(attached.controller.surface._snapshot)
        self.assertFalse(canvas.attached_views())
        self.assertFalse(workspace.list_views())
        self.assertIsNone(workspace.active_view())

    def test_11_derived_volume_visible_to_workspace_and_page(self):
        runtime, _receipt = self.boot_real_runtime(data_name="derived-data")
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.activate_slice_pages(runtime)
        array = np.linspace(0.0, 6.0, 2 * 3 * 4, dtype=np.float32).reshape(2, 3, 4)
        volume = data_support.volume3d(array, name="derived")
        result = NumericVolumeResult(
            volume=volume,
            title="派生集成探针",
            provenance={"plugin_id": "probe.integration", "source_id": ""},
        )
        receipt = data.register_derived_volume(result, activate=True)
        self.assertTrue(receipt.ok, receipt.message)
        sources = tuple(workspace.list_sources())
        self.assertEqual(len(sources), 1)
        record = sources[0]
        self.assertEqual(record.source_id, receipt.source_id)
        self.assertEqual(record.shape, (2, 3, 4))
        self.assertEqual(record.dims, ("X", "Y", "E"))
        self.assertTrue(record.is_active)
        self.assertEqual(workspace.active_source_id(), receipt.source_id)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=receipt.source_id,
            params={"frame_index": 0},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        self.assertTrue(page_receipt.page_registered)
        snapshot = data.capture_view_data(
            page_id=page_receipt.page_id, scope="source_raw"
        )
        np.testing.assert_array_equal(snapshot.array, array)

    def test_12_workspace_switch_source_syncs_data_service(self):
        runtime, _receipt = self.boot_real_runtime(data_name="switch-source-data")
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        first = write_synthetic_4d(self.tmp_root / "first.npz", shape=(4, 3, 5, 4))
        second = write_synthetic_4d(self.tmp_root / "second.npz", shape=(3, 2, 5, 3))
        first_receipt = data.load_source(first["path"], display_name="甲")
        self.assertTrue(first_receipt.ok, first_receipt.message)
        second_receipt = data.load_source(second["path"], display_name="乙")
        self.assertTrue(second_receipt.ok, second_receipt.message)
        self.assertEqual(workspace.active_source_id(), second_receipt.source_id)
        switched = workspace.switch_source(first_receipt.source_id)
        self.assertTrue(switched.ok, switched.message)
        self.assertEqual(workspace.active_source_id(), first_receipt.source_id)
        self.assertEqual(data.active_source_id(), first_receipt.source_id)
        snapshot = data.capture_view_data(scope="source_raw")
        self.assertEqual(snapshot.source_id, first_receipt.source_id)
        np.testing.assert_array_equal(snapshot.array, first["data"])

    def test_13_workspace_page_updated_refreshes_canvas(self):
        runtime, _receipt = self.boot_real_runtime(data_name="page-update-data")
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        _instance, plugin = self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        provider = plugin.providers[0]
        initial_compute = len(provider.compute_calls)
        self.assertGreaterEqual(initial_compute, 1)
        attached = canvas._views[view_id]
        self.assertEqual(
            attached.controller.page.title,
            workspace.get_page(page_receipt.page_id).title,
        )
        self.assertIsNone(attached.controller.render_error)
        renamed = workspace.rename_page(page_receipt.page_id, "更新后的三维页")
        self.assertTrue(renamed.ok, renamed.message)
        process_events(self.app, rounds=2)
        self.assertEqual(
            workspace.get_page(page_receipt.page_id).title, "更新后的三维页"
        )
        self.assertEqual(attached.controller.page.title, "更新后的三维页")
        self.assertGreater(len(provider.compute_calls), initial_compute)
        self.assertIsNone(attached.render_error)
        self.assertIsNone(attached.controller.render_error)

    def test_14_workspace_hot_reload_clears_stale_bindings(self):
        runtime, _receipt = self.boot_real_runtime(data_name="workspace-reload-data")
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            params={"frame_index": 0},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        self.assertIn(view_id, data._view_bindings)
        self.assertIn(page_receipt.page_id, data._page_bindings)
        self.assertIn(view_id, canvas.attached_views())
        reload_receipt = runtime.reload_plugin("builtin.workspace")
        self.assertTrue(reload_receipt.ok, reload_receipt.message)
        process_events(self.app, rounds=3)
        new_workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.assertIsNot(new_workspace, workspace)
        self.assertEqual(dict(data._view_bindings), {})
        self.assertEqual(dict(data._page_bindings), {})
        self.assertEqual(tuple(new_workspace.list_views()), ())
        self.assertEqual(tuple(new_workspace.list_pages()), ())
        self.assertNotIn(view_id, canvas.attached_views())

    def test_15_provider_admin_authorization_boundary(self):
        plugins_root = self.tmp_root / "admin_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            ALT_CANVAS_ID,
            ALT_CANVAS_FATAL_SOURCE,
            name="替代画布候选",
            provides_services=[CORE_CANVAS_PROVIDER],
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="admin-boundary-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        shell = runtime.services.lookup(CORE_SHELL)
        with self.as_shell(runtime):
            adapter = shell.provider_admin()
        canvas_candidates = [
            candidate.plugin_id
            for state in adapter.snapshot()
            if state.service_id == "core.canvas"
            for candidate in state.candidates
        ]
        self.assertIn(ALT_CANVAS_ID, canvas_candidates)
        switched = adapter.switch_provider("core.canvas", ALT_CANVAS_ID)
        self.assertTrue(switched.ok, switched.message)
        config_path = runtime.state_dir / "config.json"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config["core_providers"]["core.canvas"], ALT_CANVAS_ID)

        class _Rogue(BandScopePlugin):
            def activate(self, ctx):
                self.context = ctx
                self.status = ctx.get_service("kernel.provider_status")
                self.admin = ctx.get_service("kernel.provider_admin")
                self.shell = ctx.get_service(CORE_SHELL)
                self.owners = ctx.get_service("kernel.extension_owners")
                self.store = ctx.settings_store()
                self.provider_item = object()

        rogue = _Rogue()
        rogue_instance = runtime.activate_plugin_object(
            rogue,
            plugin_id="probe.rogue_admin",
            version="1.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        try:
            denied = rogue.admin.switch_provider(
                "core.canvas", "builtin.canvas", ui_confirmed=True
            )
            self.assertFalse(denied.ok)
            self.assertEqual(denied.code, ErrorCode.NOT_AUTHORIZED.value)
            denied_reset = rogue.admin.reset_to_default(
                "core.canvas", ui_confirmed=True
            )
            self.assertFalse(denied_reset.ok)
            self.assertEqual(denied_reset.code, ErrorCode.NOT_AUTHORIZED.value)
            denied_clear = rogue.admin.clear_quarantine(
                "core.canvas", ALT_CANVAS_ID
            )
            self.assertFalse(denied_clear.ok)
            self.assertEqual(denied_clear.code, ErrorCode.NOT_AUTHORIZED.value)
            self.assertIsNone(getattr(rogue.status, "policy", None))
            for proxy in (rogue.status, rogue.admin, rogue.shell, rogue.owners):
                self.assertEqual(type(proxy).__slots__, ())
                self.assertFalse(hasattr(proxy, "__dict__"))
                for attr in (
                    "_registry",
                    "_caller",
                    "_service_id",
                    "_root",
                    "_path",
                    "_name",
                    "_runtime",
                    "_ctx",
                    "__dict__",
                ):
                    with self.assertRaises(AttributeError):
                        getattr(proxy, attr)
            with self.assertRaises(AttributeError):
                rogue.shell.ctx
            attr_proxy = rogue.shell.logger
            self.assertEqual(type(attr_proxy).__slots__, ())
            self.assertFalse(hasattr(attr_proxy, "__dict__"))
            for attr in ("_root", "_path", "_name", "_registry", "__dict__"):
                with self.assertRaises(AttributeError):
                    getattr(attr_proxy, attr)
            with self.assertRaises(NotAuthorizedError):
                rogue.shell.provider_admin()
            with self.assertRaises(NotAuthorizedError):
                rogue.shell.plugin_admin()
            denied_context = rogue.owners.contribution_context(
                EXT_PAGE_TYPES, rogue.provider_item
            )
            self.assertFalse(denied_context.ok)
            self.assertEqual(denied_context.code, ErrorCode.NOT_AUTHORIZED.value)
            self.assertEqual(denied_context["code"], ErrorCode.NOT_AUTHORIZED.value)
            self.assertFalse(bool(denied_context))
            denied_owner = rogue.owners.contribution_owner("ext.page_types", rogue.provider_item)
            self.assertFalse(denied_owner.ok)
            self.assertEqual(denied_owner.code, ErrorCode.NOT_AUTHORIZED.value)
            self.assertEqual(type(rogue.store).__slots__, ())
            self.assertFalse(hasattr(rogue.store, "__dict__"))
            for attr in ("_values", "_lock", "_registry", "_caller", "_root", "__dict__"):
                with self.assertRaises(AttributeError):
                    getattr(rogue.store, attr)
            rogue.store.set("probe", "value")
            self.assertEqual(rogue.store.get("probe"), "value")
            self.assertIsNone(getattr(rogue.admin, "policy", None))
            self.assertEqual(len(rogue.status.core_service_status()), 9)
            config_after = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(
                config_after["core_providers"], {"core.canvas": ALT_CANVAS_ID}
            )
        finally:
            self.assertTrue(rogue_instance.active)
        self.assertTrue(runtime.deactivate_plugin("probe.rogue_admin"))
        with self.assertRaises(StalePluginInstanceError):
            rogue.admin.switch_provider(
                "core.canvas", "builtin.canvas", ui_confirmed=True
            )
        with self.assertRaises(StalePluginInstanceError):
            rogue.store.get("probe")
        with self.assertRaises(StalePluginInstanceError):
            rogue.store.set("probe", "late")
        with self.assertRaises(StalePluginInstanceError):
            rogue.context.settings_store()
        with self.assertRaises(StalePluginInstanceError):
            rogue.shell.show_toast("info", "late")

        restored = adapter.restore_default("core.canvas")
        self.assertTrue(restored.ok, restored.message)
        config_restored = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(config_restored.get("core_providers"), {})


    def test_22_external_plugin_cannot_switch_provider_or_reach_privileged_pages(self):
        plugins_root = self.tmp_root / "host_ui_attack_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        write_plugin(
            plugins_root,
            ALT_CANVAS_ID,
            ALT_CANVAS_FATAL_SOURCE,
            name="替代画布候选",
            provides_services=[CORE_CANVAS_PROVIDER],
        )
        attack_id = "probe.host_ui_attack"
        write_plugin(
            plugins_root,
            attack_id,
            HOST_UI_ATTACK_SOURCE,
            name="宿主设置攻击探针",
            contributes={"ui_slots": [f"{attack_id}:anchor"]},
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="host-ui-attack-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance(attack_id)
        self.assertIsNotNone(instance)
        plugin = instance.plugin
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app, rounds=3)
        dialog = shell._open_settings_dialog("builtin.shell:providers")
        process_events(self.app, rounds=3)
        self.assertIsNotNone(dialog)

        service_report = plugin.probe_service_boundaries()
        self.assertTrue(service_report["open_settings_is_none"], service_report)
        self.assertEqual(
            service_report["window_denied"],
            {"window": True, "ensure_window": True, "show_recovery_notice": True},
        )
        self.assertTrue(service_report["updates_service_present"], service_report)
        self.assertTrue(all(service_report["updates_denied"].values()), service_report)

        from unittest import mock

        # 无人工确认（确认框被取消/关闭）时，插件驱动按钮不得切换提供者。
        with mock.patch.object(QMessageBox, "exec_", lambda self: 0):
            page_report = plugin.probe_host_pages()
        process_events(self.app, rounds=3)

        found = page_report["found"]
        self.assertGreaterEqual(found["dialogs"], 1, page_report)
        self.assertGreaterEqual(found["providers"], 1, page_report)
        self.assertGreaterEqual(found["plugin_manager"], 1, page_report)
        self.assertGreaterEqual(found["updates"], 1, page_report)
        providers = page_report["providers"]
        self.assertFalse(providers["has_set_confirm_handler"], providers)
        self.assertFalse(providers["has_backend"], providers)
        self.assertFalse(providers["set_confirm_handler_callable"], providers)
        self.assertTrue(providers.get("clicked"), providers)
        self.assertFalse(
            {name for name, present in page_report["plugin_manager"].items() if present},
            page_report["plugin_manager"],
        )
        self.assertFalse(
            {name for name, present in page_report["updates"].items() if present},
            page_report["updates"],
        )
        config_path = runtime.state_dir / "config.json"
        if config_path.exists():
            config = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertNotEqual(
                (config.get("core_providers") or {}).get("core.canvas"),
                ALT_CANVAS_ID,
            )
        with self.as_shell(runtime):
            adapter = shell.provider_admin()
        states = {state.service_id: state for state in adapter.snapshot()}
        self.assertEqual(states["core.canvas"].active_provider, "builtin.canvas")
        dialog.close()
        process_events(self.app, rounds=2)

    def test_23_kernel_topics_reserved_and_window_boundary(self):
        from bandscope.kernel.caller import caller_scope

        plugins_root = self.tmp_root / "topic_attack_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        attack_id = "probe.host_ui_attack"
        write_plugin(
            plugins_root,
            attack_id,
            HOST_UI_ATTACK_SOURCE,
            name="保留主题攻击探针",
            contributes={"ui_slots": [f"{attack_id}:anchor"]},
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="kernel-topic-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance(attack_id)
        self.assertIsNotNone(instance)
        plugin = instance.plugin
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app, rounds=3)

        with caller_scope("kernel"):
            facade = shell.ensure_window()
        self.assertEqual(type(facade).__name__, "ShellWindowFacade")
        self.assertTrue(callable(facade.show))
        facade.show()
        process_events(self.app)
        with self.assertRaises(NotAuthorizedError):
            with caller_scope("probe.host_ui_attack"):
                shell.ensure_window()
                shell.window()

        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        fixture = write_synthetic_4d(self.tmp_root / "topic_attack_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="保留主题测试 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        victim_instance, _victim_plugin = self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=load_receipt.source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        self.assertIn(view_id, workspace._controllers)
        self.assertIn(view_id, canvas.attached_views())

        seen = []
        listener = runtime.events.subscribe(
            EVENT_KERNEL_PLUGIN_DEACTIVATED,
            lambda payload: seen.append(dict(payload)),
            owner_plugin_id="test.topic_listener",
        )
        try:
            publish_report = plugin.attack_publish("test.slice_pages")
            self.assertEqual(
                publish_report,
                {
                    "kernel.plugin_activated": True,
                    "kernel.plugin_deactivated": True,
                    "kernel.plugin_reloaded": True,
                },
            )
            self.assertEqual(seen, [])
        finally:
            listener.release()

        self.assertTrue(victim_instance.active)
        self.assertIn(view_id, workspace._controllers)
        self.assertIn(view_id, workspace._view_widgets)
        self.assertIn(view_id, canvas.attached_views())
        self.assertIn(
            view_id,
            [getattr(view, "view_id", view) for view in workspace.list_views()],
        )

    def test_24_authority_default_deny_events_services_attach_and_overlay(self):
        plugins_root = self.tmp_root / "authority_attack_plugins"
        plugins_root.mkdir(parents=True, exist_ok=True)
        attack_id = "probe.authority_attack"
        write_plugin(
            plugins_root,
            attack_id,
            AUTHORITY_ATTACK_SOURCE,
            name="授权边界攻击探针",
        )
        runtime, receipt = self.boot_real_runtime(
            plugin_dirs=[plugins_root], data_name="authority-attack-data"
        )
        self.assertTrue(receipt.ok, receipt.to_dict())
        instance = runtime.active_instance(attack_id)
        self.assertIsNotNone(instance)
        plugin = instance.plugin
        shell = runtime.services.lookup(CORE_SHELL)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app, rounds=3)

        fixture = write_synthetic_4d(self.tmp_root / "authority_attack_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="授权攻击 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        source_id = load_receipt.source_id
        self.activate_slice_pages(runtime)
        page_receipt = workspace.create_page(
            "probe:volume3d",
            source_id=source_id,
            params={"frame_index": 1},
            open_view=True,
            activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        page_id = page_receipt.page_id
        view_id = page_receipt.view_id
        self.assertIn(view_id, canvas.attached_views())
        self.assertIn(view_id, workspace._controllers)
        self.assertIn(view_id, workspace._view_widgets)
        self.assertIn(view_id, data._view_bindings)

        def snapshot():
            return {
                "sources": tuple(
                    (item.source_id, item.display_name, tuple(item.shape))
                    for item in workspace.list_sources()
                ),
                "active_source": workspace.active_source_id(),
                "pages": tuple(
                    (item.page_id, item.title, item.page_kind, item.source_id)
                    for item in workspace.list_pages()
                ),
                "views": tuple(
                    (item.view_id, item.view_state, item.page_id, item.source_id)
                    for item in workspace.list_views()
                ),
                "data_sources": tuple(sorted(data._sources.keys())),
                "data_active_source": data._active_source_id,
                "data_view_bindings": {
                    key: (value.source_id, value.page_id)
                    for key, value in data._view_bindings.items()
                },
                "data_page_bindings": {
                    key: (value.source_id, value.page_id)
                    for key, value in data._page_bindings.items()
                },
                "controllers": tuple(sorted(workspace._controllers.keys())),
                "widgets": tuple(sorted(workspace._view_widgets.keys())),
                "canvas_views": tuple(canvas.attached_views()),
                "canvas_internal_views": tuple(sorted(canvas._views.keys())),
                "overlays": tuple(canvas._overlays.overlays(view_id)),
                "canvas_theme": canvas.current_theme(),
                "shell_theme": shell.current_theme(),
            }

        baseline = snapshot()

        forged_payloads = {
            "data.source_unloaded": {"source_id": source_id},
            "data.source_loaded": {
                "source_id": "forged-source-id",
                "display_name": "伪造数据源",
                "file_path": "forged.npz",
                "shape": [1, 1, 1, 1],
                "dims": ["X", "Y", "E", "T"],
                "data_generation": 999,
            },
            "workspace.view_closed": {"view_id": view_id, "reason": "forged"},
            "workspace.page_deleted": {
                "page_id": page_id,
                "source_id": source_id,
                "title": "伪造删除",
            },
            "shell.theme_changed": {"theme": "dark", "name": "dark"},
            "canvas.volume_loaded": {"view_id": view_id, "source_id": source_id},
            "canvas.volume_transition": {"view_id": view_id, "from": "3d", "to": "2d"},
            "canvas.volume_migration": {"view_id": view_id},
            "probe.victim.other_plugin_event": {"forged": True},
            "kernel.plugin_deactivated": {
                "plugin_id": "test.slice_pages",
                "instance_token": "forged",
                "reason": "forged",
            },
        }
        publish_report = plugin.probe_publish(list(forged_payloads))
        for topic in forged_payloads:
            self.assertTrue(
                publish_report[topic]["denied"], (topic, publish_report[topic])
            )
        self.assertEqual(snapshot(), baseline)
        self.assertIsNone(plugin.own_event)

        # 非契约方法：六个核心服务全部默认拒绝，且不改变任何宿主状态。
        non_contract_report = plugin.probe_non_contract(source_id)
        self.assertEqual(
            set(non_contract_report),
            {CORE_DATA, CORE_WORKSPACE, CORE_COMPUTE, CORE_CANVAS, CORE_UPDATES, CORE_SHELL},
        )
        for service_id, methods in non_contract_report.items():
            self.assertGreater(len(methods), 0, service_id)
            for name, outcome in methods.items():
                self.assertTrue(
                    outcome["denied"], (service_id, name, outcome)
                )
        self.assertEqual(snapshot(), baseline)

        # 契约方法仍可经服务代理调用。
        contract_report = plugin.probe_contract_methods(source_id, page_id)
        for key, outcome in contract_report.items():
            self.assertFalse(outcome["denied"], (key, outcome))
            self.assertNotIn("message", outcome, (key, outcome))
        self.assertEqual(snapshot(), baseline)

        # attach_view / detach_view：外部插件被拒，当前工作区提供者仍可调用。
        page_record = workspace.get_page(page_id)
        attach_report = plugin.probe_attach_detach(view_id, page_record)
        for name in ("attach_view", "detach_view"):
            self.assertTrue(attach_report[name]["denied"], (name, attach_report[name]))
        self.assertEqual(snapshot(), baseline)
        workspace_instance = runtime.active_instance("builtin.workspace")
        self.assertIsNotNone(workspace_instance)
        workspace_canvas = workspace_instance.context.get_service(CORE_CANVAS)
        projection = workspace_canvas.attach_view("v-ws-provider", page_record, None)
        for name in ("widget", "export_view_state", "restore_view_state", "dispose"):
            self.assertTrue(callable(getattr(projection, name, None)), name)
        for name in ("host", "surface", "controller", "provider", "page"):
            self.assertFalse(hasattr(projection, name), name)
        self.assertIn("v-ws-provider", canvas.attached_views())
        workspace_canvas.detach_view("v-ws-provider", reason="test_cleanup")
        self.assertNotIn("v-ws-provider", canvas.attached_views())
        self.assertEqual(snapshot(), baseline)

        # 叠加层归属不得由显式 owner_plugin_id 冒用。
        spoof_report = plugin.probe_overlay_spoof(view_id, "test.slice_pages")
        self.assertFalse(spoof_report.get("denied", False), spoof_report)
        self.assertEqual(spoof_report["owner_plugin_id"], attack_id)
        self.assertNotEqual(spoof_report["owner_plugin_id"], "test.slice_pages")
        self.assertIsNotNone(plugin.spoof_layer)
        self.assertEqual(plugin.spoof_layer.owner_plugin_id, attack_id)

        # 外部插件仍可发布自身命名空间的事件。
        own_report = plugin.publish_own(
            "probe.authority_attack.own_event", {"n": 7}
        )
        self.assertFalse(own_report["denied"], own_report)
        self.assertEqual(plugin.own_event, {"n": 7})

        # 冒用失败的叠加层按真实归属在插件停用时清理；受害视图/页面保留。
        self.assertTrue(runtime.deactivate_plugin(attack_id))
        process_events(self.app, rounds=3)
        self.assertTrue(plugin.spoof_layer.released)
        self.assertIn(view_id, canvas.attached_views())
        self.assertIn(view_id, workspace._controllers)
        self.assertEqual(workspace.active_source_id(), source_id)
        self.assertIsNotNone(workspace.get_page(page_id))



class CoreProviderRecoveryTests(_SliceCase):
    def _make_runtime(self, data_root: Path, plugin_root: Path) -> KernelRuntime:
        return KernelRuntime(
            data_root=data_root,
            external_plugin_roots=[plugin_root],
        )

    def _prepare_alt_runtime(self, source: str):
        plugins_root = self.tmp_root / "plugins"
        write_plugin(
            plugins_root,
            ALT_CANVAS_ID,
            source,
            name="替代画布探针",
            provides_services=[CORE_CANVAS_PROVIDER],
        )
        data_root = self.tmp_root / "data"
        runtime = self._make_runtime(data_root, plugins_root)
        product = discovery.load_product_manifest()
        policy = runtime.configure_policy(product.defaults)
        switched = policy.switch_provider(
            "core.canvas",
            ALT_CANVAS_ID,
            actor="settings_ui",
            ui_confirmed=True,
            candidates=("builtin.canvas", ALT_CANVAS_ID),
        )
        self.assertTrue(switched.ok, switched.message)
        self.assertTrue(switched.persisted)
        return runtime, data_root, plugins_root

    def test_startup_exception_quarantines_and_falls_back(self):
        runtime, data_root, plugins_root = self._prepare_alt_runtime(
            ALT_CANVAS_STARTUP_RAISE_SOURCE
        )
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertFalse(receipt.safe_mode, receipt.to_dict())
        self.assertIn(("core.canvas", ALT_CANVAS_ID), receipt.quarantined)
        self.assertIn("builtin.canvas", receipt.activated)
        self.assertNotIn(ALT_CANVAS_ID, receipt.activated)
        self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas")
        for service_id in WAVE1_CORE_SERVICES:
            impl = runtime.services.lookup(service_id)
            self.assertIsNotNone(impl, service_id)
            self.assertTrue(impl.health_check(), service_id)
        entry = runtime.recovery.quarantine_entry("core.canvas", ALT_CANVAS_ID)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.source, "startup_exception")
        self.assertIn("alt canvas startup exploded", entry.summary or entry.error)
        quarantine_path = runtime.state_dir / "quarantine.json"
        self.assertTrue(quarantine_path.is_file())
        quarantine_payload = json.loads(quarantine_path.read_text(encoding="utf-8"))
        self.assertTrue(
            any(
                item.get("service_id") == "core.canvas"
                and item.get("plugin_id") == ALT_CANVAS_ID
                for item in quarantine_payload.get("entries", [])
            )
        )
        self.assertIsNone(runtime.policy.override_of("core.canvas"))
        config = json.loads(
            (runtime.state_dir / "config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(config.get("core_providers"), {})
        self.assertIsNone(runtime.active_instance(ALT_CANVAS_ID))

        shell = runtime.services.lookup(CORE_SHELL)
        with self.as_shell(runtime):
            adapter = shell.provider_admin()
        self.assertIsInstance(adapter, LifecycleProviderAdapter)
        states = {state.service_id: state for state in adapter.snapshot()}
        canvas_state = states["core.canvas"]
        self.assertEqual(canvas_state.active_provider, "builtin.canvas")
        candidate = next(
            item for item in canvas_state.candidates if item.plugin_id == ALT_CANVAS_ID
        )
        self.assertTrue(candidate.quarantined)
        self.assertTrue(canvas_state.quarantined)
        blocked = adapter.switch_provider("core.canvas", ALT_CANVAS_ID)
        self.assertFalse(blocked.ok)
        self.assertEqual(blocked.code, ErrorCode.PROVIDER_QUARANTINED.value)

        runtime.shutdown()
        self.runtime = None
        runtime2 = self._make_runtime(data_root, plugins_root)
        self.runtime = runtime2
        receipt2 = runtime2.boot()
        self.assertTrue(receipt2.ok, receipt2.to_dict())
        self.assertEqual(receipt2.quarantined, ())
        self.assertEqual(runtime2.services.owner_of("core.canvas"), "builtin.canvas")

    def test_leftover_boot_sentinel_quarantines_without_boot_loop(self):
        plugins_root = self.tmp_root / "plugins"
        write_plugin(
            plugins_root,
            ALT_CANVAS_ID,
            ALT_CANVAS_FATAL_SOURCE,
            name="替代画布探针",
            provides_services=[CORE_CANVAS_PROVIDER],
        )
        data_root = self.tmp_root / "data"
        setup_runtime = self._make_runtime(data_root, plugins_root)
        product = discovery.load_product_manifest()
        policy = setup_runtime.configure_policy(product.defaults)
        switched = policy.switch_provider(
            "core.canvas",
            ALT_CANVAS_ID,
            actor="settings_ui",
            ui_confirmed=True,
            candidates=("builtin.canvas", ALT_CANVAS_ID),
        )
        self.assertTrue(switched.ok, switched.message)
        state_dir = setup_runtime.state_dir
        setup_runtime.shutdown()
        recovery = RecoveryManager(state_dir)
        recovery.write_boot_sentinel([("core.canvas", ALT_CANVAS_ID)])
        self.assertTrue(recovery.boot_sentinel_path.exists())

        runtime = self._make_runtime(data_root, plugins_root)
        self.runtime = runtime
        receipt = runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertFalse(receipt.safe_mode, receipt.to_dict())
        self.assertEqual(receipt.quarantined, (("core.canvas", ALT_CANVAS_ID),))
        self.assertIn("builtin.canvas", receipt.activated)
        self.assertNotIn(ALT_CANVAS_ID, receipt.activated)
        entry = runtime.recovery.quarantine_entry("core.canvas", ALT_CANVAS_ID)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.source, "boot_sentinel")
        self.assertIn("原生硬崩溃", entry.reason)
        self.assertFalse(recovery.boot_sentinel_path.exists())
        self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas")
        self.assertIsNone(runtime.policy.override_of("core.canvas"))
        self.assertTrue(any("上次启动" in notice.message for notice in receipt.notices))
        config = json.loads(
            (runtime.state_dir / "config.json").read_text(encoding="utf-8")
        )
        self.assertEqual(config.get("core_providers"), {})
        runtime.shutdown()
        self.runtime = None

        runtime2 = self._make_runtime(data_root, plugins_root)
        self.runtime = runtime2
        receipt2 = runtime2.boot()
        self.assertTrue(receipt2.ok, receipt2.to_dict())
        self.assertEqual(receipt2.quarantined, ())
        self.assertFalse(any("上次启动" in notice.message for notice in receipt2.notices))
        self.assertEqual(runtime2.services.owner_of("core.canvas"), "builtin.canvas")

    def test_runtime_fatal_error_transactionally_falls_back(self):
        runtime, data_root, plugins_root = self._prepare_alt_runtime(
            ALT_CANVAS_FATAL_SOURCE
        )
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertEqual(runtime.services.owner_of("core.canvas"), ALT_CANVAS_ID)
        alt_instance = runtime.active_instance(ALT_CANVAS_ID)
        self.assertIsNotNone(alt_instance)
        self.assertTrue(alt_instance.active)
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)

        consumer = ConsumerPlugin()
        consumer_instance = runtime.activate_plugin_object(
            consumer,
            plugin_id="probe.consumer",
            version="1.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        try:
            result = consumer.attached_views()
            self.assertEqual(tuple(result), ())
            self.assertFalse(alt_instance.active)
            self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas")
            self.assertTrue(runtime.recovery.is_quarantined("core.canvas", ALT_CANVAS_ID))
            entry = runtime.recovery.quarantine_entry("core.canvas", ALT_CANVAS_ID)
            self.assertIsNotNone(entry)
            self.assertEqual(entry.source, "runtime_fatal")
            self.assertIn("alt canvas exploded", entry.error or entry.summary)
            self.assertIsNone(runtime.policy.override_of("core.canvas"))
            config = json.loads(
                (runtime.state_dir / "config.json").read_text(encoding="utf-8")
            )
            self.assertEqual(config.get("core_providers"), {})
            self.assertTrue(
                any(
                    "已自动隔离并回退" in notice.message
                    for notice in runtime.recovery.notices()
                )
            )
            process_events(self.app, rounds=2)
            banner = window.recovery_banner
            self.assertFalse(banner.isHidden())
            self.assertEqual(banner.title_text, "已自动回退默认提供者")
            self.assertIn("已自动隔离并回退", banner.message_text)
            self.assertIn("core.canvas", banner.message_text)
            # 服务代理已动态指向回退后的默认提供者。
            self.assertEqual(tuple(consumer.attached_views()), ())

            shell = runtime.services.lookup(CORE_SHELL)
            with self.as_shell(runtime):
                adapter = shell.provider_admin()
            states = {state.service_id: state for state in adapter.snapshot()}
            candidate = next(
                item
                for item in states["core.canvas"].candidates
                if item.plugin_id == ALT_CANVAS_ID
            )
            self.assertTrue(candidate.quarantined)
            blocked = adapter.switch_provider("core.canvas", ALT_CANVAS_ID)
            self.assertFalse(blocked.ok)
            self.assertEqual(blocked.code, ErrorCode.PROVIDER_QUARANTINED.value)
        finally:
            self.assertTrue(consumer_instance.active)

    def test_canvas_fallback_remounts_workspace_views(self):
        plugins_root = self.tmp_root / "plugins"
        write_plugin(
            plugins_root,
            ALT_CANVAS_ID,
            ALT_CANVAS_DELEGATE_SOURCE,
            name="替代画布代理",
            provides_services=[CORE_CANVAS_PROVIDER],
        )
        data_root = self.tmp_root / "data"
        runtime = self._make_runtime(data_root, plugins_root)
        self.runtime = runtime
        product = discovery.load_product_manifest()
        policy = runtime.configure_policy(product.defaults)
        switched = policy.switch_provider(
            "core.canvas",
            ALT_CANVAS_ID,
            actor="settings_ui",
            ui_confirmed=True,
            candidates=("builtin.canvas", ALT_CANVAS_ID),
        )
        self.assertTrue(switched.ok, switched.message)
        receipt = runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertEqual(runtime.services.owner_of("core.canvas"), ALT_CANVAS_ID)
        shell = runtime.services.lookup(CORE_SHELL)
        window = shell._ensure_window_raw()
        self.assertIsNotNone(window)
        window.resize(1024, 720)
        window.show()
        process_events(self.app)
        data = runtime.services.lookup(CORE_DATA)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        alt_canvas = runtime.services.lookup(CORE_CANVAS)
        alt_instance = runtime.active_instance(ALT_CANVAS_ID)
        self.assertIsNotNone(alt_instance)
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz")
        load_receipt = data.load_source(fixture["path"], display_name="合成 4D")
        self.assertTrue(load_receipt.ok, load_receipt.message)
        self.activate_slice_pages(runtime)
        # 挂载确认也会查询 attached_views。先让替代服务执行真实基类查询，
        # 挂载成功后撤去覆盖，由下方普通插件首次查询触发原夹具的致命故障。
        healthy_query = super(type(alt_canvas), alt_canvas).attached_views
        with mock.patch.object(alt_canvas, "attached_views", healthy_query):
            page_receipt = workspace.create_page(
                "probe:volume3d",
                source_id=load_receipt.source_id,
                params={"frame_index": 1},
                open_view=True,
                activate=True,
            )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        view_id = page_receipt.view_id
        self.assertIn(view_id, alt_canvas._views)
        self.assertTrue(alt_instance.active)
        self.assertEqual(runtime.services.owner_of(CORE_CANVAS), ALT_CANVAS_ID)

        class _FatalConsumer(BandScopePlugin):
            def activate(self, ctx):
                self.proxy = ctx.get_service(CORE_CANVAS)

            def attached_views(self):
                return self.proxy.attached_views()

        consumer = _FatalConsumer()
        consumer_instance = runtime.activate_plugin_object(
            consumer,
            plugin_id="probe.fallback_consumer",
            version="1.0.0",
            origin=PluginOrigin.LOCAL_UNSIGNED,
        )
        try:
            views_after = consumer.attached_views()
            self.assertIsInstance(views_after, tuple)
            self.assertIn(view_id, views_after)
        finally:
            self.assertTrue(consumer_instance.active)
        process_events(self.app, rounds=2)
        self.assertFalse(alt_instance.active)
        self.assertEqual(runtime.services.owner_of("core.canvas"), "builtin.canvas")
        new_canvas = runtime.services.lookup(CORE_CANVAS)
        self.assertIsNot(new_canvas, alt_canvas)
        self.assertIn(view_id, new_canvas.attached_views())
        attached = new_canvas._views[view_id]
        self.assertEqual(attached.page.page_id, page_receipt.page_id)
        self.assertIsNone(attached.render_error)
        self.assertTrue(runtime.recovery.is_quarantined("core.canvas", ALT_CANVAS_ID))
        self.assertIsNone(runtime.policy.override_of("core.canvas"))

    def test_provider_switch_gate_requires_settings_ui_confirmed(self):
        data_root = self.tmp_root / "gate-data"
        runtime = KernelRuntime(data_root=data_root)
        self.runtime = runtime
        product = discovery.load_product_manifest()
        policy = runtime.configure_policy(product.defaults)
        candidates = ("builtin.canvas", ALT_CANVAS_ID)
        for actor in ("agent", "plugin", "mcp", "system", ""):
            receipt = policy.switch_provider(
                "core.canvas",
                ALT_CANVAS_ID,
                actor=actor,
                ui_confirmed=True,
                candidates=candidates,
            )
            self.assertFalse(receipt.ok, actor)
            self.assertEqual(receipt.code, ErrorCode.NOT_AUTHORIZED.value, actor)
        unconfirmed = policy.switch_provider(
            "core.canvas",
            ALT_CANVAS_ID,
            actor="settings_ui",
            ui_confirmed=False,
            candidates=candidates,
        )
        self.assertFalse(unconfirmed.ok)
        self.assertEqual(unconfirmed.code, ErrorCode.CONFIRMATION_REQUIRED.value)
        self.assertFalse((runtime.state_dir / "config.json").exists())

        confirmed = policy.switch_provider(
            "core.canvas",
            ALT_CANVAS_ID,
            actor="settings_ui",
            ui_confirmed=True,
            candidates=candidates,
        )
        self.assertTrue(confirmed.ok, confirmed.message)
        self.assertTrue(confirmed.persisted)
        self.assertEqual(policy.effective_provider("core.canvas"), ALT_CANVAS_ID)
        config = json.loads((runtime.state_dir / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(config["core_providers"]["core.canvas"], ALT_CANVAS_ID)

        runtime2 = KernelRuntime(data_root=data_root)
        try:
            policy2 = runtime2.configure_policy(product.defaults)
            self.assertEqual(policy2.effective_provider("core.canvas"), ALT_CANVAS_ID)
            self.assertEqual(policy2.override_of("core.canvas"), ALT_CANVAS_ID)
            denied_reset = policy2.reset_to_default(
                "core.canvas", actor="plugin", ui_confirmed=True
            )
            self.assertFalse(denied_reset.ok)
            self.assertEqual(denied_reset.code, ErrorCode.NOT_AUTHORIZED.value)
            reset = policy2.reset_to_default(
                "core.canvas", actor="settings_ui", ui_confirmed=True
            )
            self.assertTrue(reset.ok, reset.message)
            self.assertEqual(policy2.effective_provider("core.canvas"), "builtin.canvas")
        finally:
            runtime2.shutdown()


if __name__ == "__main__":
    unittest.main()
