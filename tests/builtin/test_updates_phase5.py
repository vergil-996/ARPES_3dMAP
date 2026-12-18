# -*- coding: utf-8 -*-
"""第 5 阶段 builtin.updates：自动失败可见 / 三天免打扰 / 活动页暂停 / 切源清理 / 忙碌保护。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.updates.catalog import (
    FetchedCatalog,
    parse_catalog,
    read_cached_catalog,
)
from bandscope.builtin.updates.controller import UpdateController
from bandscope.builtin.updates.matelab_source import MatelabCredentials
from bandscope.builtin.updates.service import (
    CODE_CATALOG_SOURCE_CHANGED,
    CODE_UPDATE_BUSY,
    FAILURE_SNOOZE_SETTING,
    LAST_CHECK_SETTING,
    UpdateService,
)
from bandscope.builtin.updates.settings_page import UpdatesSettingsPage
from bandscope.builtin.updates.sources import SOURCE_GITHUB, SOURCE_MATELAB
from bandscope.builtin.updates.update_service import (
    ReleaseInfo,
    SemanticVersion,
    UpdateCheckResult,
)
from tests.builtin.test_updates_support import (
    make_catalog_payload,
    make_entry,
    make_keys,
    signed_catalog_bytes,
)
from tests.support.plugin2_harness import HarnessSettingsStore

APP_VERSION = "1.28.0"


class _DummyCtx:
    def __init__(self, store):
        self._store = store
        self.events = []
        self.logger = None
        self.data_dir = None

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        self.events.append((topic, dict(payload)))


class _FakeGithubClient:
    def __init__(self, result=None, error=None, gate=None):
        self.result = result
        self.error = error
        self.gate = gate
        self.calls = []

    def check_for_update(self, current_version, flavor):
        self.calls.append((current_version, flavor))
        if self.gate is not None:
            self.gate.wait(5.0)
        if self.error is not None:
            raise self.error
        return self.result


class _GatedCatalogClient:
    def __init__(self, fetched, started, release):
        self.fetched = fetched
        self.started = started
        self.release = release
        self.fetch_calls = 0

    def fetch_catalog(self, destination_dir=None):
        self.fetch_calls += 1
        self.started.set()
        self.release.wait(5.0)
        return self.fetched


def _no_update_result():
    current = SemanticVersion.parse(APP_VERSION)
    release = ReleaseInfo(
        version=current,
        tag_name="v1.28.0",
        title="BandScope 1.28.0",
        notes="",
        page_url="",
        published_at="",
        assets=(),
    )
    return UpdateCheckResult(current, release, None)


def _iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def _in(delta: timedelta) -> str:
    return _iso(datetime.now(timezone.utc) + delta)


def _pump(app, predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


def _fetched_catalog(key, entries=None, revision=1):
    payload = make_catalog_payload(
        entries or [make_entry("demo.plugin", "1.1.0", name="演示插件")],
        revision=revision,
    )
    return FetchedCatalog(
        catalog=parse_catalog(payload),
        payload=payload,
        signature=signed_catalog_bytes(key, payload),
        verified_at="2026-12-16T10:00:00+00:00",
    )


class _AppCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        app = QApplication.instance()
        if app is not None:
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()

    def _setup(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = HarnessSettingsStore()
        self.ctx = _DummyCtx(self.store)
        kwargs.setdefault("app_version", APP_VERSION)
        kwargs.setdefault("flavor", "CPU")
        kwargs.setdefault("cache_dir", self.root / "cache")
        kwargs.setdefault("installer_dir", self.root / "installers")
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

    def _page(self, service):
        page = UpdatesSettingsPage(service)
        self.addCleanup(self._dispose_page, page)
        return page

    def _dispose_page(self, page):
        try:
            page.shutdown()
        finally:
            page.deleteLater()
            if self.app is not None:
                QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
                self.app.processEvents()


class AutomaticFailureVisibilityTests(_AppCase):
    def test_automatic_failure_is_visible_with_source_hint_and_manual_ignores_snooze(self):
        github = _FakeGithubClient(error=RuntimeError("模拟断网"))
        service = self._setup(github_client=github)
        controller = self._controller(service)
        controller._show_message = Mock(return_value=False)
        statuses = []
        controller.status_changed.connect(lambda level, text: statuses.append((level, text)))

        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        controller._show_message.assert_called_once()
        args, kwargs = controller._show_message.call_args
        self.assertEqual(args[0], "自动检查更新失败")
        self.assertIn("模拟断网", args[1])
        self.assertIn("VPN 或网络代理", args[1])
        self.assertEqual(kwargs.get("extra_button"), "三天内不再提示")
        self.assertTrue(any(level == "warning" for level, _text in statuses))
        self.assertFalse(service.failure_snoozed())

        # MatElab 来源给出账号 / 所内服务器提示
        service.set_source(SOURCE_MATELAB)
        service.store_matelab_credentials(MatelabCredentials("alice", "pw"))
        statuses.clear()
        controller._show_message = Mock(return_value=False)
        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        args, _kwargs = controller._show_message.call_args
        self.assertIn("MatElab", args[1])
        self.assertIn("eln.iphy.ac.cn", args[1])

        # 手动失败不受失败免打扰影响，且不会写免打扰
        service.snooze_failure(now=datetime.now(timezone.utc))
        self.assertTrue(service.failure_snoozed())
        controller._show_message = Mock(return_value=False)
        self.assertTrue(controller.check_for_updates(manual=True))
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        controller._show_message.assert_called_once()
        self.assertEqual(controller._show_message.call_args[0][0], "检查更新失败")
        self.assertIsNone(controller._show_message.call_args[1].get("extra_button"))

    def test_clicking_snooze_mutes_for_three_days_but_periodic_check_still_runs(self):
        github = _FakeGithubClient(error=RuntimeError("模拟断网"))
        service = self._setup(github_client=github)
        controller = self._controller(service)
        controller._show_message = Mock(return_value=True)
        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        self.assertTrue(service.failure_snoozed())
        deadline = datetime.fromisoformat(
            str(self.store.get(FAILURE_SNOOZE_SETTING)).replace("Z", "+00:00")
        )
        self.assertAlmostEqual(
            (deadline - datetime.now(timezone.utc)).total_seconds(),
            timedelta(days=3).total_seconds(),
            delta=60,
        )

        # 免打扰期内自动失败静默，但到期仍发起检查
        controller._show_message = Mock(return_value=False)
        statuses = []
        controller.status_changed.connect(lambda level, text: statuses.append((level, text)))
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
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

        # 免打扰过期后再次可见
        self.store.set(
            FAILURE_SNOOZE_SETTING,
            _iso(datetime.now(timezone.utc) - timedelta(hours=1)),
        )
        self.assertFalse(service.failure_snoozed())
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
        controller._show_message = Mock(return_value=False)
        self.assertTrue(controller.check_automatically())
        self.assertTrue(
            _pump(
                self.app,
                lambda: len(github.calls) == calls_before + 2 and not controller.is_busy(),
            )
        )
        controller._show_message.assert_called_once()


class SettingsPageActiveTests(_AppCase):
    def test_page_visible_pauses_automatic_check_but_manual_still_runs(self):
        github = _FakeGithubClient(result=_no_update_result())
        service = self._setup(github_client=github)
        controller = self._controller(service)
        service.attach_controller(controller)
        page = self._page(service)
        self.assertFalse(page.is_active())

        page.show()
        self.app.processEvents()
        self.assertTrue(page.is_active())
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
        self.assertFalse(controller.check_automatically())
        self.assertEqual(github.calls, [])

        self.assertTrue(controller.check_for_updates(manual=True))
        self.assertTrue(
            _pump(
                self.app,
                lambda: len(github.calls) == 1 and not controller.is_busy(),
            )
        )

        page.hide()
        self.app.processEvents()
        self.assertFalse(page.is_active())
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
        self.assertTrue(controller.check_automatically())
        self.assertTrue(
            _pump(
                self.app,
                lambda: len(github.calls) == 2 and not controller.is_busy(),
            )
        )

    def test_active_page_minimal_stub_blocks_automatic_only(self):
        github = _FakeGithubClient(result=_no_update_result())
        service = self._setup(github_client=github)
        controller = self._controller(service)

        class _ActivePage:
            def is_busy(self):
                return False

            def is_active(self):
                return True

        controller.attach_page(_ActivePage())
        self.store.set(LAST_CHECK_SETTING, _in(timedelta(hours=-13)))
        self.assertFalse(controller.check_automatically())
        self.assertEqual(github.calls, [])
        self.assertTrue(controller.check_for_updates(manual=True))
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        self.assertEqual(len(github.calls), 1)


class SourceSwitchTests(_AppCase):
    def test_switch_source_clears_old_catalog_snapshot_cache_and_controller_state(self):
        key, keys = make_keys()
        fetched = _fetched_catalog(key)
        service = self._setup(
            github_client=_FakeGithubClient(result=_no_update_result()),
            trusted_keys=keys,
            catalog_client_factory=lambda *_args: _GatedCatalogClient(
                fetched, threading.Event(), threading.Event()
            ),
        )
        # 先解除 gate 以便获取 github 目录
        release = threading.Event()
        release.set()
        service._catalog_client_factory = lambda *_args: _GatedCatalogClient(
            fetched, threading.Event(), release
        )
        result = service.fetch_official_catalog(installed_versions={})
        self.assertTrue(result["ok"], result)
        self.assertIsNotNone(service._last_catalog)
        self.assertIsNotNone(read_cached_catalog(service._cache_directory(), trusted_keys=keys))

        controller = self._controller(service)
        service.attach_controller(controller)
        controller._active_release = {"latest_version": "2.0.0"}
        controller.last_check_payload = {"ok": True}

        self.assertEqual(service.set_source(SOURCE_MATELAB), SOURCE_MATELAB)
        self.assertEqual(
            self.ctx.events[-1],
            ("builtin.updates.source_changed", {"source": SOURCE_MATELAB}),
        )
        self.assertIsNone(service._last_catalog)
        self.assertIsNone(read_cached_catalog(service._cache_directory(), trusted_keys=keys))
        self.assertIsNone(controller._active_release)
        self.assertIsNone(controller.last_check_payload)
        stale = service.fetch_official_catalog(installed_versions={}, refresh=False)
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["entries"], [])
        self.assertEqual(stale["source"], SOURCE_MATELAB)

        # 无真实变化的切换不重复发事件
        events_before = len(self.ctx.events)
        self.assertEqual(service.set_source(SOURCE_MATELAB), SOURCE_MATELAB)
        self.assertEqual(len(self.ctx.events), events_before)

    def test_in_flight_old_source_catalog_result_is_discarded(self):
        key, keys = make_keys()
        fetched = _fetched_catalog(key)
        started = threading.Event()
        release = threading.Event()
        gated = _GatedCatalogClient(fetched, started, release)
        service = self._setup(
            github_client=_FakeGithubClient(result=_no_update_result()),
            trusted_keys=keys,
            catalog_client_factory=lambda *_args: gated,
        )
        results = {}

        def _fetch():
            results["value"] = service.fetch_official_catalog(installed_versions={})

        worker = threading.Thread(target=_fetch)
        worker.start()
        self.assertTrue(started.wait(5.0))
        # 旧源目录请求在途时切换更新源：请求不阻塞切源，但结果必须丢弃
        self.assertEqual(service.set_source(SOURCE_MATELAB), SOURCE_MATELAB)
        release.set()
        worker.join(5.0)
        self.assertFalse(worker.is_alive())
        result = results["value"]
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], CODE_CATALOG_SOURCE_CHANGED)
        self.assertEqual(result["source"], SOURCE_MATELAB)
        self.assertEqual(result["entries"], [])
        self.assertIsNone(service._last_catalog)
        self.assertIsNone(read_cached_catalog(service._cache_directory(), trusted_keys=keys))


class BusySourceGuardTests(_AppCase):
    def test_service_rejects_source_and_settings_change_while_controller_busy(self):
        gate = threading.Event()
        github = _FakeGithubClient(result=_no_update_result(), gate=gate)
        service = self._setup(github_client=github)
        controller = self._controller(service)
        service.attach_controller(controller)
        service.store_matelab_credentials(MatelabCredentials("alice", "pw"))

        self.assertTrue(controller.check_for_updates(manual=False))
        self.assertTrue(controller.is_busy())
        self.assertTrue(service.is_busy())

        receipt = service.set_source_receipt(SOURCE_MATELAB)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, CODE_UPDATE_BUSY)
        self.assertIn("正在检查或下载更新", receipt.message)
        self.assertEqual(service.set_source(SOURCE_MATELAB), SOURCE_GITHUB)
        self.assertEqual(service.current_source(), SOURCE_GITHUB)

        save = service.save_settings(SOURCE_MATELAB, None)
        self.assertFalse(save.ok)
        self.assertEqual(save.code, CODE_UPDATE_BUSY)
        self.assertEqual(service.current_source(), SOURCE_GITHUB)
        self.assertEqual(
            service.stored_matelab_credentials(), MatelabCredentials("alice", "pw")
        )

        gate.set()
        self.assertTrue(_pump(self.app, lambda: not controller.is_busy()))
        self.assertFalse(service.is_busy())
        ok = service.set_source_receipt(SOURCE_MATELAB)
        self.assertTrue(ok.ok, ok)
        self.assertEqual(service.current_source(), SOURCE_MATELAB)

    def test_service_counts_direct_in_flight_check_as_busy(self):
        gate = threading.Event()
        github = _FakeGithubClient(result=_no_update_result(), gate=gate)
        service = self._setup(github_client=github)
        results = {}
        worker = threading.Thread(
            target=lambda: results.setdefault("value", service.check_for_update())
        )
        worker.start()
        deadline = time.time() + 5.0
        while time.time() < deadline and not service.is_busy():
            time.sleep(0.01)
        self.assertTrue(service.is_busy())
        receipt = service.set_source_receipt(SOURCE_MATELAB)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, CODE_UPDATE_BUSY)
        gate.set()
        worker.join(5.0)
        self.assertTrue(results["value"]["ok"])
        self.assertFalse(service.is_busy())


if __name__ == "__main__":
    unittest.main()
