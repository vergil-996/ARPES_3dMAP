# -*- coding: utf-8 -*-
"""builtin.updates 设置页测试：忙碌禁用编辑、MatElab 登录回执与无控制器回退。"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QDialog, QDialogButtonBox, QLineEdit

from bandscope.builtin.updates.controller import UpdateController
from bandscope.builtin.updates.matelab_source import MatelabCredentials
from bandscope.builtin.updates.service import UpdateService
from bandscope.builtin.updates.settings_page import MatelabLoginDialog, UpdatesSettingsPage
from bandscope.builtin.updates.sources import SOURCE_MATELAB
from bandscope.builtin.updates.update_service import (
    InstallerVerification,
    ReleaseInfo,
    SemanticVersion,
    UpdateCheckResult,
)

APP_VERSION_FOR_TEST = "1.28.0"


class _DummyCtx:
    def __init__(self, store):
        self._store = store
        self.logger = logging.getLogger("test.updates.settings")
        self.data_dir = None

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        pass


class _Store:
    def __init__(self):
        self._values = {}

    def get(self, key, default=None):
        return self._values.get(key, default)

    def set(self, key, value):
        self._values[key] = value

    def delete(self, key):
        self._values.pop(key, None)

    def all(self):
        return dict(self._values)

    def clear(self):
        self._values.clear()


def _no_update_result():
    current = SemanticVersion.parse(APP_VERSION_FOR_TEST)
    release = ReleaseInfo(
        version=current,
        tag_name="v1.28.0",
        title="BandScope 1.28.0",
        notes="",
        page_url="https://github.com/example/bandscope/releases/tag/v1.28.0",
        published_at="",
        assets=(),
    )
    return UpdateCheckResult(current, release, None)


class _SlowGithubClient:
    def __init__(self, delay=0.15):
        self.delay = float(delay)
        self.calls = []

    def check_for_update(self, current_version, flavor):
        self.calls.append((current_version, flavor))
        time.sleep(self.delay)
        return _no_update_result()


class _FakeClient:
    def __init__(self, result=None, error=None):
        self.result = result or _no_update_result()
        self.error = error
        self.calls = []

    def check_for_update(self, current_version, flavor):
        self.calls.append((current_version, flavor))
        if self.error is not None:
            raise self.error
        return self.result


class _GatedDownloadClient:
    def __init__(self, gate):
        self.gate = gate
        self.calls = []

    def check_for_update(self, current_version, flavor):
        raise AssertionError("下载流程不应检查更新")

    def download_installer(self, asset, destination_dir=None, *, progress=None):
        self.calls.append((asset.name, Path(destination_dir)))
        if progress is not None:
            progress(1, 2)
        self.gate.wait(5.0)
        directory = Path(destination_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / asset.name
        path.write_bytes(b"FAKE")
        return path, str(asset.sha256)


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

    def _setup(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = _Store()
        self.ctx = _DummyCtx(self.store)
        kwargs.setdefault("app_version", APP_VERSION_FOR_TEST)
        kwargs.setdefault("flavor", "CPU")
        kwargs.setdefault("cache_dir", self.root / "cache")
        kwargs.setdefault("installer_dir", self.root / "installers")
        return UpdateService(self.ctx, **kwargs)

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


def _pump(app, predicate, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.01)
    app.processEvents()
    return predicate()


class SettingsBusyTests(_AppMixin, unittest.TestCase):
    def _assert_disabled(self, page):
        self.assertTrue(page.is_busy())
        self.assertFalse(page.source_combo.isEnabled())
        self.assertFalse(page.account_group.isEnabled())
        self.assertFalse(page.edit_account_button.isEnabled())
        self.assertFalse(page.clear_account_button.isEnabled())
        self.assertFalse(page.buttons.button(QDialogButtonBox.Save).isEnabled())
        self.assertFalse(page.check_updates_button.isEnabled())

    def _assert_enabled(self, page):
        self.assertFalse(page.is_busy())
        self.assertTrue(page.source_combo.isEnabled())
        self.assertTrue(page.account_group.isEnabled())
        self.assertTrue(page.buttons.button(QDialogButtonBox.Save).isEnabled())
        self.assertTrue(page.check_updates_button.isEnabled())

    def test_checking_disables_editing_until_complete(self):
        client = _SlowGithubClient(delay=0.15)
        service = self._setup(github_client=client)
        controller = self._controller(service)
        service.attach_controller(controller)
        page = self._page(service)
        page._request_update_check()
        self._assert_disabled(page)
        self.assertTrue(controller.is_busy())
        self.assertFalse(controller.check_automatically())
        # 忙碌时再次保存被忽略
        page._request_save()
        self.assertEqual(page.status_label.text(), "正在检查更新……")
        self.assertTrue(
            _pump(
                self.app,
                lambda: page.last_check_result is not None and not controller.is_busy(),
            )
        )
        self._assert_enabled(page)
        self.assertEqual(client.calls, [(APP_VERSION_FOR_TEST, "CPU")])

    def test_page_opened_while_controller_busy_starts_disabled(self):
        client = _SlowGithubClient(delay=0.2)
        service = self._setup(github_client=client)
        controller = self._controller(service)
        service.attach_controller(controller)
        self.assertTrue(controller.check_for_updates(manual=False))
        page = self._page(service)
        self._assert_disabled(page)
        self.assertTrue(
            _pump(
                self.app,
                lambda: page.last_check_result is not None and not controller.is_busy(),
            )
        )
        self._assert_enabled(page)

    def test_download_disables_editing_until_complete(self):
        gate = threading.Event()
        client = _GatedDownloadClient(gate)
        service = self._setup(
            github_client=client,
            installer_verifier=lambda path, expected: InstallerVerification(
                expected, "Valid", "FP"
            ),
            installer_launcher=lambda path: None,
        )
        controller = self._controller(service, frozen=True)
        service.attach_controller(controller)
        controller._confirm_install = Mock(return_value=True)
        controller._quit_application = Mock()
        page = self._page(service)
        payload = {
            "ok": True,
            "update_available": True,
            "latest_version": "2.0.0",
            "current_version": APP_VERSION_FOR_TEST,
            "flavor": "CPU",
            "release": {"version": "2.0.0", "notes": "", "page_url": ""},
            "installer": {
                "name": "BandScope-2.0.0-Windows-x64-CPU-Setup.exe",
                "download_url": "https://github.com/example/x.exe",
                "size": 4,
                "sha256": "c" * 64,
            },
            "plugin_impact": {"ok": True, "text": "", "has_blocking": False},
        }
        controller._start_download(payload)
        self._assert_disabled(page)
        gate.set()
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        self._assert_enabled(page)
        controller._quit_application.assert_called_once()


class MatelabManualCheckTests(_AppMixin, unittest.TestCase):
    def _setup(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = _Store()
        self.ctx = _DummyCtx(self.store)
        kwargs.setdefault("app_version", APP_VERSION_FOR_TEST)
        kwargs.setdefault("flavor", "CPU")
        kwargs.setdefault("cache_dir", self.root / "cache")
        kwargs.setdefault("installer_dir", self.root / "installers")
        return UpdateService(self.ctx, **kwargs)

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

    def test_manual_check_without_matelab_credentials_prompts_and_cancel_reports(self):
        fake_client = _FakeClient()
        service = self._setup(client_factory=lambda source: fake_client)
        service.save_settings(SOURCE_MATELAB, None)
        controller = self._controller(service)
        controller._prompt_matelab_login = Mock(return_value=None)
        service.attach_controller(controller)
        page = self._page(service)
        page.source_combo.setCurrentIndex(page.source_combo.findData(SOURCE_MATELAB))
        page._request_update_check()
        controller._prompt_matelab_login.assert_called_once()
        self.assertIn("未设置 MatElab 账号", page.status_label.text())
        self.assertIn("取消", page.status_label.text())
        self.assertFalse(controller.is_busy())
        self.assertIsNone(page.last_check_result)
        self.assertEqual(fake_client.calls, [])

    def test_manual_check_login_success_saves_credentials_updates_page_and_checks(self):
        fake_client = _FakeClient()
        service = self._setup(client_factory=lambda source: fake_client)
        service.save_settings(SOURCE_MATELAB, None)
        controller = self._controller(service)
        credentials = MatelabCredentials("alice", "secret")
        controller._prompt_matelab_login = Mock(return_value=credentials)
        service.attach_controller(controller)
        page = self._page(service)
        page.source_combo.setCurrentIndex(page.source_combo.findData(SOURCE_MATELAB))
        page._request_update_check()
        controller._prompt_matelab_login.assert_called_once()
        self.assertEqual(service.stored_matelab_credentials(), credentials)
        self.assertEqual(page._current_credentials(), credentials)
        self.assertIn("alice", page.account_label.text())
        self.assertTrue(
            _pump(
                self.app,
                lambda: page.last_check_result is not None and not controller.is_busy(),
            )
        )
        self.assertTrue(page.last_check_result["ok"])
        self.assertEqual(fake_client.calls, [(APP_VERSION_FOR_TEST, "CPU")])

    def test_fallback_page_without_controller_prompts_login_and_reports_cancel(self):
        fake_client = _FakeClient()
        service = self._setup(client_factory=lambda source: fake_client)
        service.save_settings(SOURCE_MATELAB, None)
        page = self._page(service)
        page._prompt_for_matelab_login = Mock(return_value=None)
        page._notify = Mock()
        page.source_combo.setCurrentIndex(page.source_combo.findData(SOURCE_MATELAB))
        page._request_update_check()
        page._prompt_for_matelab_login.assert_called_once()
        self.assertIn("未设置 MatElab 账号", page.status_label.text())
        page._notify.assert_called()
        self.assertIsNone(page._check_thread)
        self.assertEqual(fake_client.calls, [])

    def test_fallback_page_manual_check_runs_in_worker_without_controller(self):
        fake_client = _FakeClient()
        service = self._setup(github_client=fake_client)
        page = self._page(service)
        page._request_update_check()
        self.assertTrue(page.is_busy())
        self.assertTrue(
            _pump(
                self.app,
                lambda: page.last_check_result is not None and not page.is_busy(),
            )
        )
        self.assertTrue(page.last_check_result["ok"])
        self.assertIn("已经是最新版本", page.status_label.text())
        self.assertEqual(fake_client.calls, [(APP_VERSION_FOR_TEST, "CPU")])

    def test_controller_prompt_matelab_login_uses_dialog_and_respects_cancel(self):
        service = self._setup(github_client=_FakeClient())
        service.store_matelab_credentials(MatelabCredentials("saved-user", "old"))
        controller = self._controller(service)
        credentials = MatelabCredentials("alice", "secret")
        rejected = Mock()
        rejected.exec_.return_value = QDialog.Rejected
        rejected.deleteLater = Mock()
        with patch(
            "bandscope.builtin.updates.controller.MatelabLoginDialog",
            return_value=rejected,
        ) as dialog_cls:
            self.assertIsNone(controller._prompt_matelab_login())
        dialog_cls.assert_called_once()
        self.assertEqual(dialog_cls.call_args[1]["username"], "saved-user")
        rejected.deleteLater.assert_called_once()

        accepted = Mock()
        accepted.exec_.return_value = QDialog.Accepted
        accepted.credentials.return_value = credentials
        accepted.deleteLater = Mock()
        with patch(
            "bandscope.builtin.updates.controller.MatelabLoginDialog",
            return_value=accepted,
        ):
            self.assertEqual(controller._prompt_matelab_login(), credentials)

    def test_matelab_login_dialog_credentials_round_trip_and_validation(self):
        dialog = MatelabLoginDialog(username="  saved-user  ")
        self.addCleanup(dialog.deleteLater)
        self.assertEqual(dialog.username_edit.text(), "  saved-user  ")
        self.assertEqual(dialog.password_edit.echoMode(), QLineEdit.Password)
        self.assertIsNone(dialog.credentials())
        dialog.password_edit.setText("secret")
        self.assertEqual(dialog.credentials(), MatelabCredentials("saved-user", "secret"))
        dialog.show()
        dialog.accept()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        empty = MatelabLoginDialog()
        self.addCleanup(empty.deleteLater)
        empty.show()
        empty.accept()
        self.assertNotEqual(empty.result(), QDialog.Accepted)
        self.assertIsNone(empty.credentials())


if __name__ == "__main__":
    unittest.main()
