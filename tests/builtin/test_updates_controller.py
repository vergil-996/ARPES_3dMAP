# -*- coding: utf-8 -*-
"""builtin.updates 更新控制器测试：启动调度、离线静默、更新提示按钮与持久化。"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent, QTimer, QUrl
from PyQt5.QtWidgets import QApplication, QMessageBox, QPushButton

from bandscope.app_metadata import GITHUB_RELEASES_URL
from bandscope.builtin.updates.catalog import FetchedCatalog, parse_catalog
from bandscope.builtin.updates.controller import (
    AUTO_CHECK_INITIAL_DELAY_MS,
    AUTO_CHECK_POLL_INTERVAL_MS,
    UpdateController,
    is_smoke_invocation,
)
from bandscope.builtin.updates.service import (
    FAILURE_SNOOZE_SETTING,
    LAST_CHECK_SETTING,
    NEW_VERSION_SNOOZE_SETTING,
    SKIPPED_VERSION_SETTING,
    UpdateService,
)
from bandscope.builtin.updates.sources import SOURCE_MATELAB
from bandscope.builtin.updates.upgrade import InstalledPluginView
from bandscope.builtin.updates.update_service import (
    ReleaseAsset,
    ReleaseInfo,
    SemanticVersion,
    UpdateCheckResult,
)
from tests.builtin.test_updates_support import (
    FakeCatalogClient,
    make_catalog_payload,
    make_entry,
    make_keys,
    signed_catalog_bytes,
)
from tests.support.plugin2_harness import HarnessKernel, HarnessSettingsStore

APP_VERSION_FOR_TEST = "1.28.0"


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _in(delta: timedelta) -> str:
    return _iso(datetime.now(timezone.utc) + delta)


class _DummyCtx:
    def __init__(self, store):
        self._store = store
        self.logger = logging.getLogger("test.updates.controller")
        self.events = []

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.events.append((topic, dict(payload)))


class _FakeGithubClient:
    def __init__(self, result=None, error=None, delay=0.0, gate=None):
        self.result = result
        self.error = error
        self.delay = float(delay)
        self.gate = gate
        self.calls = []

    def check_for_update(self, current_version, flavor):
        self.calls.append((current_version, flavor))
        if self.gate is not None:
            self.gate.wait(5.0)
        if self.delay:
            time.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.result


def _check_result(*, update: bool, notes: str = "全面插件化"):
    current = SemanticVersion.parse(APP_VERSION_FOR_TEST)
    if not update:
        release = ReleaseInfo(
            version=SemanticVersion.parse(APP_VERSION_FOR_TEST),
            tag_name="v1.28.0",
            title="BandScope 1.28.0",
            notes="",
            page_url="https://github.com/example/bandscope/releases/tag/v1.28.0",
            published_at="",
            assets=(),
        )
        return UpdateCheckResult(current, release, None)
    release = ReleaseInfo(
        version=SemanticVersion.parse("2.0.0"),
        tag_name="v2.0.0",
        title="BandScope 2.0.0",
        notes=notes,
        page_url="https://github.com/example/bandscope/releases/tag/v2.0.0",
        published_at="2026-12-16T00:00:00Z",
        assets=(),
    )
    installer = ReleaseAsset(
        name="BandScope-2.0.0-Windows-x64-CPU-Setup.exe",
        download_url=(
            "https://github.com/example/bandscope/releases/download/v2.0.0/"
            "BandScope-2.0.0-Windows-x64-CPU-Setup.exe"
        ),
        size=10,
        sha256="a" * 64,
    )
    return UpdateCheckResult(current, release, installer)


def _update_payload(*, notes: str = "第一行\n第二行", page_url="https://example.com/release"):
    return {
        "ok": True,
        "code": "ok",
        "message": "",
        "source": "github",
        "source_label": "GitHub（默认）",
        "current_version": APP_VERSION_FOR_TEST,
        "flavor": "CPU",
        "update_available": True,
        "latest_version": "2.0.0",
        "release": {
            "version": "2.0.0",
            "tag_name": "v2.0.0",
            "title": "BandScope 2.0.0",
            "notes": notes,
            "page_url": page_url,
            "published_at": "2026-12-16T00:00:00Z",
        },
        "installer": {
            "name": "BandScope-2.0.0-Windows-x64-CPU-Setup.exe",
            "size": 10,
            "sha256": "a" * 64,
            "download_url": (
                "https://github.com/example/bandscope/releases/download/v2.0.0/"
                "BandScope-2.0.0-Windows-x64-CPU-Setup.exe"
            ),
        },
        "plugin_impact": {
            "ok": True,
            "report": None,
            "text": "可继续使用（1）：探针插件 1.0.0",
            "catalog_available": True,
            "catalog_error": "",
            "has_blocking": False,
        },
    }


def _pump(app, predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()

    def _service(self, **kwargs):
        store = kwargs.pop("settings_store", None)
        if store is None:
            store = HarnessSettingsStore()
        self.store = store
        self.ctx = _DummyCtx(store)
        tmp = kwargs.pop("tmp", None)
        if tmp is None:
            tmp = tempfile.TemporaryDirectory()
            self.addCleanup(tmp.cleanup)
        self.tmp = tmp
        kwargs.setdefault("app_version", APP_VERSION_FOR_TEST)
        kwargs.setdefault("flavor", "CPU")
        kwargs.setdefault("cache_dir", Path(tmp.name) / "cache")
        return UpdateService(self.ctx, **kwargs)

    def _controller(self, service, **kwargs):
        controller = UpdateController(service, **kwargs)
        self.addCleanup(self._dispose_controller, controller)
        return controller

    def _dispose_controller(self, controller):
        try:
            controller.shutdown()
        finally:
            controller.deleteLater()
            if self.app is not None:
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                self.app.processEvents()


class ControllerSchedulingTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Exercise the real scheduler against this suite's fake clients.
        self.enterContext(patch.dict(os.environ, {"BANDSCOPE_SMOKE": ""}))

    def test_constants_and_due_gate(self):
        self.assertEqual(AUTO_CHECK_INITIAL_DELAY_MS, 5000)
        self.assertEqual(AUTO_CHECK_POLL_INTERVAL_MS, 60 * 60 * 1000)
        github = _FakeGithubClient(result=_check_result(update=False))
        service = self._service(github_client=github)
        controller = self._controller(service)
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-1)))
        self.assertFalse(controller.check_automatically())
        self.assertEqual(github.calls, [])
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
        self.assertTrue(controller.check_automatically())
        self.assertTrue(
            _pump(self.app, lambda: controller.last_check_payload is not None and not controller.is_busy())
        )
        self.assertEqual(github.calls, [(APP_VERSION_FOR_TEST, "CPU")])
        self.assertTrue(controller.last_check_payload["ok"])

    def test_start_schedules_delay_and_periodic_timer(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service)
        self.assertFalse(controller.is_started())
        self.assertTrue(
            controller.start(initial_delay_ms=60000, poll_interval_ms=60000)
        )
        self.assertTrue(controller.is_started())
        self.assertIsNotNone(controller._auto_timer)
        self.assertTrue(controller._auto_timer.isActive())
        timer = controller._auto_timer
        self.assertTrue(controller.start(initial_delay_ms=60000, poll_interval_ms=60000))
        self.assertIs(controller._auto_timer, timer)
        controller.shutdown()
        self.assertIsNone(controller._auto_timer)

    def test_start_triggers_due_check_via_timer(self):
        github = _FakeGithubClient(result=_check_result(update=False))
        service = self._service(github_client=github)
        controller = self._controller(service)
        self.assertTrue(controller.start(initial_delay_ms=0, poll_interval_ms=0))
        self.assertTrue(
            _pump(self.app, lambda: controller.last_check_payload is not None and not controller.is_busy())
        )
        self.assertEqual(github.calls, [(APP_VERSION_FOR_TEST, "CPU")])
        self.assertTrue(controller.last_check_payload["ok"])

    def test_start_skips_smoke_invocation(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service)
        with patch("bandscope.builtin.updates.controller.is_smoke_invocation", return_value=True):
            self.assertFalse(controller.start(initial_delay_ms=0, poll_interval_ms=0))
        self.assertFalse(controller.is_started())
        self.assertIsNone(controller._auto_timer)
        with patch.dict(os.environ, {"BANDSCOPE_SMOKE": ""}, clear=False):
            self.assertTrue(is_smoke_invocation(["--smoke", "--data-root", "x"]))
            self.assertFalse(is_smoke_invocation([]))

    def test_no_qcoreapplication_does_not_start_controller_or_plugin_scheduler(self):
        script = (
            "import json, os, sys\n"
            "os.environ['QT_QPA_PLATFORM'] = 'offscreen'\n"
            "from PyQt5.QtCore import QCoreApplication\n"
            "from tests.support.plugin2_harness import HarnessKernel\n"
            "from bandscope.builtin.updates.controller import UpdateController\n"
            "from bandscope.builtin.updates.entry import UpdatesPlugin\n"
            "class _Service:\n"
            "    app_version = '1.0.0'\n"
            "    flavor = 'CPU'\n"
            "    def automatic_check_due(self):\n"
            "        return True\n"
            "controller = UpdateController(_Service())\n"
            "direct_started = bool(controller.start(initial_delay_ms=0, poll_interval_ms=0))\n"
            "plugin = UpdatesPlugin()\n"
            "kernel = HarnessKernel()\n"
            "instance = kernel.activate(plugin, plugin_id='builtin.updates', version='2.0.0')\n"
            "result = {\n"
            "    'has_app': QCoreApplication.instance() is not None,\n"
            "    'direct_started': direct_started,\n"
            "    'plugin_controller': plugin.controller is not None,\n"
            "    'service_registered': plugin.service is not None,\n"
            "}\n"
            "instance.deactivate()\n"
            "kernel.shutdown()\n"
            "print(json.dumps(result))\n"
        )
        env = dict(os.environ)
        env["QT_QPA_PLATFORM"] = "offscreen"
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(Path(__file__).resolve().parents[2]),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr[-2000:])
        result = json.loads(completed.stdout.strip().splitlines()[-1])
        self.assertFalse(result["has_app"])
        self.assertFalse(result["direct_started"])
        self.assertFalse(result["plugin_controller"])
        self.assertTrue(result["service_registered"])

    def test_plugin_entry_starts_controller_with_app_and_skips_smoke(self):
        from bandscope.builtin.updates.entry import UpdatesPlugin

        kernel = HarnessKernel()
        plugin = UpdatesPlugin()
        instance = kernel.activate(plugin, plugin_id="builtin.updates", version="2.0.0")
        try:
            self.assertIsNotNone(plugin.controller)
            self.assertTrue(plugin.controller.is_started())
            self.assertIs(plugin.service.controller, plugin.controller)
            controller = plugin.controller
        finally:
            instance.deactivate()
            kernel.shutdown()
        self.assertIsNone(controller._auto_timer)
        self.assertTrue(controller._closing)

        kernel2 = HarnessKernel()
        plugin2 = UpdatesPlugin()
        with patch.object(sys, "argv", ["BandScope", "--smoke"]):
            instance2 = kernel2.activate(plugin2, plugin_id="builtin.updates", version="2.0.0")
        try:
            self.assertIsNone(plugin2.controller)
            self.assertIsNotNone(plugin2.service)
            self.assertIsNone(plugin2.service.controller)
        finally:
            instance2.deactivate()
            kernel2.shutdown()

    def test_settings_page_busy_suppresses_automatic_check(self):
        github = _FakeGithubClient(result=_check_result(update=False))
        service = self._service(github_client=github)
        controller = self._controller(service)

        class _BusyPage:
            def is_busy(self):
                return True

        page = _BusyPage()
        controller.attach_page(page)
        self.assertFalse(controller.check_automatically())
        self.assertEqual(github.calls, [])

    def test_active_check_blocks_duplicate_automatic_and_manual_check(self):
        gate = threading.Event()
        github = _FakeGithubClient(result=_check_result(update=False), gate=gate)
        service = self._service(github_client=github)
        controller = self._controller(service)
        controller._show_message = Mock(return_value=False)
        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(controller.is_busy())
        self.assertFalse(controller.check_automatically())
        self.assertFalse(controller.check_for_updates(manual=True))
        controller._show_message.assert_called_once()
        self.assertEqual(controller._show_message.call_args[0][0], "检查更新")
        self.assertTrue(_pump(self.app, lambda: len(github.calls) == 1))
        gate.set()
        self.assertTrue(
            _pump(self.app, lambda: controller.last_check_payload is not None and not controller.is_busy())
        )
        self.assertEqual(len(github.calls), 1)

    def test_offline_automatic_check_failure_is_visible_with_proxy_hint_and_snooze(self):
        github = _FakeGithubClient(error=RuntimeError("无法连接 GitHub 更新服务：模拟断网"))
        service = self._service(github_client=github)
        controller = self._controller(service)
        controller._show_message = Mock(return_value=False)
        statuses = []
        controller.status_changed.connect(lambda level, text: statuses.append((level, text)))
        self.assertTrue(controller.start(initial_delay_ms=0, poll_interval_ms=0))
        self.assertTrue(
            _pump(self.app, lambda: controller.last_check_payload is not None and not controller.is_busy())
        )
        self.assertFalse(controller.last_check_payload["ok"])
        self.assertIn("模拟断网", controller.last_check_payload["message"])
        controller._show_message.assert_called_once()
        args, kwargs = controller._show_message.call_args
        self.assertEqual(args[0], "自动检查更新失败")
        self.assertIn("模拟断网", args[1])
        self.assertIn("VPN 或网络代理", args[1])
        self.assertEqual(kwargs.get("extra_button"), "三天内不再提示")
        self.assertTrue(any(level == "warning" for level, _text in statuses))
        self.assertTrue(self.store.get(LAST_CHECK_SETTING))

        # 点击「三天内不再提示」写入三天免打扰，后台检查不被跳过
        self.store.delete(LAST_CHECK_SETTING)
        calls_before = len(github.calls)
        controller._show_message = Mock(return_value=True)
        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(
            _pump(
                self.app,
                lambda: len(github.calls) == calls_before + 1 and not controller.is_busy(),
            )
        )
        controller._show_message.assert_called_once()
        self.assertTrue(service.failure_snoozed())
        deadline = datetime.fromisoformat(
            str(self.store.get(FAILURE_SNOOZE_SETTING)).replace("Z", "+00:00")
        )
        self.assertAlmostEqual(
            (deadline - datetime.now(timezone.utc)).total_seconds(),
            timedelta(days=3).total_seconds(),
            delta=60,
        )

        # 免打扰期内自动失败静默，但 12 小时周期到点仍照常发起检查
        self.store.delete(LAST_CHECK_SETTING)
        controller._show_message = Mock(return_value=False)
        statuses.clear()
        calls_before = len(github.calls)
        self.assertTrue(controller.check_automatically())
        self.assertTrue(
            _pump(
                self.app,
                lambda: len(github.calls) == calls_before + 1 and not controller.is_busy(),
            )
        )
        controller._show_message.assert_not_called()
        self.assertFalse(any(level == "warning" for level, _text in statuses))
        self.assertTrue(self.store.get(LAST_CHECK_SETTING))

    def test_check_thread_with_update_available_evaluates_impact_and_prompts(self):
        github = _FakeGithubClient(result=_check_result(update=True))
        service = self._service(
            github_client=github,
            catalog_client_factory=lambda *_args: FakeCatalogClient(error=RuntimeError("断网")),
            installed_plugins_provider=lambda: [
                InstalledPluginView(
                    plugin_id="probe.plugin",
                    name="探针插件",
                    version="1.0.0",
                    requires_app=">=2.0.0,<3.0.0",
                    api_version="2.0",
                )
            ],
        )
        controller = self._controller(service, frozen=False)
        controller._prompt_for_update = Mock()
        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller.last_check_payload is not None
                and not controller.is_busy()
                and controller._prompt_for_update.called,
            )
        )
        payload = controller._prompt_for_update.call_args[0][0]
        self.assertTrue(payload["update_available"])
        self.assertEqual(payload["latest_version"], "2.0.0")
        self.assertTrue(payload["plugin_impact"]["ok"])
        self.assertIn("兼容性无法确认", payload["plugin_impact"]["text"])
        self.assertIn("插件目录获取失败", payload["plugin_impact"]["text"])
        self.assertTrue(payload["plugin_impact"]["has_blocking"])

    def test_matelab_automatic_check_without_credentials_skips_quietly(self):
        github = _FakeGithubClient(result=_check_result(update=False))
        service = self._service(github_client=github)
        service.set_source(SOURCE_MATELAB)
        controller = self._controller(service)
        controller._prompt_matelab_login = Mock(return_value=None)
        self.assertFalse(controller.check_for_updates(manual=False))
        controller._prompt_matelab_login.assert_not_called()
        self.assertFalse(controller.is_busy())


class UpdatePromptTests(_AppMixin, unittest.TestCase):
    def test_prompt_box_contains_notes_impact_and_all_buttons(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service, frozen=True)
        payload = _update_payload(notes="第一行\n第二行")
        box, buttons = controller._make_update_prompt_box(payload)
        try:
            self.assertEqual(box.windowTitle(), "BandScope 更新")
            self.assertIn("发现 BandScope v2.0.0", box.text())
            details = box.detailedText()
            self.assertIn("更新说明：\n第一行\n第二行", details)
            self.assertIn("插件影响：\n可继续使用（1）：探针插件 1.0.0", details)
            texts = {button.text() for button in box.findChildren(QPushButton)}
            self.assertTrue({"下载并安装", "稍后", "跳过此版本", "一周内不再提示"} <= texts)
            self.assertEqual(buttons["primary"].text(), "下载并安装")
            self.assertEqual(box.defaultButton(), buttons["primary"])
            self.assertEqual(box.escapeButton(), buttons["later"])
        finally:
            box.deleteLater()

    def test_source_build_prompt_uses_open_release_page_and_blocking_defaults_later(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service, frozen=False)
        payload = _update_payload()
        payload["plugin_impact"] = {
            "ok": True,
            "report": None,
            "text": "升级后部分插件会被暂停加载。\n兼容性无法确认（1）：探针插件 1.0.0",
            "catalog_available": False,
            "catalog_error": "断网",
            "has_blocking": True,
        }
        box, buttons = controller._make_update_prompt_box(payload)
        try:
            self.assertEqual(buttons["primary"].text(), "打开 Release 页面")
            self.assertEqual(box.defaultButton(), buttons["later"])
            self.assertIn("插件影响：", box.detailedText())
            self.assertIn("兼容性无法确认", box.detailedText())
        finally:
            box.deleteLater()

    def _buttons(self):
        return {
            "primary": object(),
            "later": object(),
            "skip": object(),
            "snooze": object(),
        }

    def test_later_skip_and_week_snooze_persist_to_update_settings(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service, frozen=True)
        buttons = self._buttons()
        payload = _update_payload()

        controller._handle_update_choice(buttons["later"], buttons, payload)
        self.assertIsNone(self.store.get(SKIPPED_VERSION_SETTING))
        self.assertIsNone(self.store.get(NEW_VERSION_SNOOZE_SETTING))

        controller._handle_update_choice(buttons["snooze"], buttons, payload)
        deadline = datetime.fromisoformat(
            str(self.store.get(NEW_VERSION_SNOOZE_SETTING)).replace("Z", "+00:00")
        )
        self.assertAlmostEqual(
            (deadline - datetime.now(timezone.utc)).total_seconds(),
            timedelta(days=7).total_seconds(),
            delta=60,
        )
        self.assertFalse(service.should_prompt_for_version("2.0.0", manual=False))
        self.assertFalse(service.should_prompt_for_version("2.0.1", manual=False))
        self.assertTrue(service.should_prompt_for_version("2.0.0", manual=True))
        now = datetime.now(timezone.utc) + timedelta(days=8)
        self.assertTrue(service.should_prompt_for_version("2.0.0", manual=False, now=now))

        self.store.delete(NEW_VERSION_SNOOZE_SETTING)
        controller._handle_update_choice(buttons["skip"], buttons, payload)
        self.assertEqual(self.store.get(SKIPPED_VERSION_SETTING), "2.0.0")
        self.assertFalse(service.should_prompt_for_version("2.0.0", manual=False))
        self.assertTrue(service.should_prompt_for_version("2.0.0", manual=True))
        self.assertTrue(service.should_prompt_for_version("2.0.1", manual=False))
        self.assertFalse(service.should_prompt_for_version("2.0.0", manual=False, now=now))
        service.snooze_new_version()

        # 持久化跨服务实例可读
        restarted = UpdateService(
            _DummyCtx(self.store),
            app_version=APP_VERSION_FOR_TEST,
            flavor="CPU",
            cache_dir=Path(self.tmp.name) / "cache",
        )
        self.assertEqual(restarted.skipped_version(), "2.0.0")
        self.assertTrue(restarted.new_version_snoozed())

    def test_prompt_executes_and_dispatches_actions(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service, frozen=True)
        payload = _update_payload()
        buttons = self._buttons()

        class _FakeBox:
            def __init__(self, clicked):
                self.clicked = clicked
                self.exec_called = False

            def exec_(self):
                self.exec_called = True
                return 0

            def clickedButton(self):
                return self.clicked

        box = _FakeBox(buttons["snooze"])
        with patch.object(controller, "_make_update_prompt_box", return_value=(box, buttons)):
            controller._prompt_for_update(payload)
        self.assertTrue(box.exec_called)
        self.assertTrue(service.new_version_snoozed())

        box = _FakeBox(buttons["skip"])
        with patch.object(controller, "_make_update_prompt_box", return_value=(box, buttons)):
            controller._prompt_for_update(payload)
        self.assertEqual(service.skipped_version(), "2.0.0")

        controller._start_download = Mock()
        box = _FakeBox(buttons["primary"])
        with patch.object(controller, "_make_update_prompt_box", return_value=(box, buttons)):
            controller._prompt_for_update(payload)
        self.assertIsNone(self.store.get(SKIPPED_VERSION_SETTING))
        controller._start_download.assert_called_once_with(payload)

        # 源码版：主按钮打开 Release 页面
        source_controller = self._controller(service, frozen=False)
        with patch("bandscope.builtin.updates.controller.QDesktopServices.openUrl") as open_url:
            source_controller._handle_update_choice(buttons["primary"], buttons, payload)
        open_url.assert_called_once()
        url = open_url.call_args[0][0]
        self.assertIsInstance(url, QUrl)
        self.assertEqual(url.toString(), "https://example.com/release")

        fallback = _update_payload(page_url="")
        with patch("bandscope.builtin.updates.controller.QDesktopServices.openUrl") as open_url:
            source_controller._handle_update_choice(buttons["primary"], buttons, fallback)
        self.assertEqual(open_url.call_args[0][0].toString(), GITHUB_RELEASES_URL)

    def test_skip_and_snooze_only_suppress_automatic_prompt(self):
        service = self._service(github_client=_FakeGithubClient(result=_check_result(update=False)))
        controller = self._controller(service, frozen=True)
        controller._prompt_for_update = Mock()
        payload = _update_payload()
        payload["plugin_impact"] = {}
        service.skip_version("2.0.0")
        controller._manual_check = False
        controller._on_check_completed(payload)
        controller._prompt_for_update.assert_not_called()
        controller._manual_check = True
        controller._on_check_completed(payload)
        controller._prompt_for_update.assert_called_once()

        service.clear_skipped_version()
        service.snooze_new_version()
        controller._manual_check = False
        controller._on_check_completed(payload)
        self.assertEqual(controller._prompt_for_update.call_count, 1)
        controller._manual_check = True
        controller._on_check_completed(payload)
        self.assertEqual(controller._prompt_for_update.call_count, 2)

    def test_service_evaluate_plugin_impact_uses_catalog_and_upgrade_assessment(self):
        key, keys = make_keys()
        catalog_payload = make_catalog_payload(
            [
                make_entry("probe.plugin", "1.1.0", name="探针插件"),
                make_entry("blocked.plugin", "1.0.0", name="受阻插件", requires_app=">=3.0.0,<4.0.0"),
            ]
        )
        fetched = FetchedCatalog(
            catalog=parse_catalog(catalog_payload),
            payload=catalog_payload,
            signature=signed_catalog_bytes(key, catalog_payload),
            verified_at="2026-12-16T10:00:00+00:00",
        )
        views = [
            InstalledPluginView(
                plugin_id="probe.plugin",
                name="探针插件",
                version="1.0.0",
                requires_app=">=2.0.0,<3.0.0",
                api_version="2.0",
            ),
            InstalledPluginView(
                plugin_id="blocked.plugin",
                name="受阻插件",
                version="1.0.0",
                requires_app=">=3.0.0,<4.0.0",
                api_version="2.0",
            ),
        ]
        service = self._service(
            github_client=_FakeGithubClient(result=_check_result(update=False)),
            trusted_keys=keys,
            catalog_client_factory=lambda *_args: FakeCatalogClient(fetched),
            installed_plugins_provider=lambda: views,
        )
        impact = service.evaluate_plugin_impact("2.0.0")
        self.assertTrue(impact["ok"])
        self.assertTrue(impact["catalog_available"])
        self.assertTrue(impact["has_blocking"])
        self.assertIn("升级后部分插件会被暂停加载。", impact["text"])
        self.assertIn("探针插件", impact["text"])
        self.assertIn("受阻插件", impact["text"])
        self.assertEqual(impact["catalog_error"], "")
        cached = service.evaluate_plugin_impact("2.0.0", refresh_catalog=False)
        self.assertTrue(cached["ok"])
        self.assertIn("受阻插件", cached["text"])

        offline = self._service(
            github_client=_FakeGithubClient(result=_check_result(update=False)),
            trusted_keys=keys,
            cache_dir=Path(self.tmp.name) / "offline-cache",
            catalog_client_factory=lambda *_args: FakeCatalogClient(
                error=RuntimeError("模拟断网")
            ),
            installed_plugins_provider=lambda: views,
        )
        offline_impact = offline.evaluate_plugin_impact("2.0.0")
        self.assertTrue(offline_impact["ok"])
        self.assertFalse(offline_impact["catalog_available"])
        self.assertTrue(offline_impact["has_blocking"])
        self.assertIn("没有可用的官方插件目录", offline_impact["report"].notes[0])
        self.assertIn("兼容性无法确认", offline_impact["text"])
        self.assertIn("插件目录获取失败：模拟断网", offline_impact["text"])


if __name__ == "__main__":
    unittest.main()
