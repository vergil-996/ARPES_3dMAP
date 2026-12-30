# -*- coding: utf-8 -*-
"""builtin.updates 应用安装包下载/校验/启动流程测试（全部离线、临时目录）。"""
from __future__ import annotations

import logging
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QCoreApplication, QEvent
from PyQt5.QtWidgets import QApplication, QMessageBox

from bandscope.builtin.updates import net
from bandscope.builtin.updates.controller import UpdateController, _InstallerDownloadThread
from bandscope.builtin.updates.service import (
    CODE_INSTALLER_DOWNLOAD_FAILED,
    CODE_INSTALLER_INTEGRITY_FAILED,
    CODE_INSTALLER_LAUNCH_FAILED,
    CODE_INSTALLER_MISSING,
    CODE_INSTALLER_VERIFICATION_FAILED,
    UpdateService,
)
from bandscope.builtin.updates.update_service import (
    DownloadIntegrityError,
    InstallerVerification,
    ReleaseAsset,
    UpdateError,
)
from tests.support.plugin2_harness import HarnessSettingsStore

APP_VERSION_FOR_TEST = "1.28.0"
INSTALLER_NAME = "BandScope-2.0.0-Windows-x64-CPU-Setup.exe"
INSTALLER = {
    "name": INSTALLER_NAME,
    "download_url": (
        "https://github.com/example/bandscope/releases/download/v2.0.0/"
        "BandScope-2.0.0-Windows-x64-CPU-Setup.exe"
    ),
    "size": 16,
    "sha256": "b" * 64,
}


class _DummyCtx:
    def __init__(self, store):
        self._store = store
        self.logger = logging.getLogger("test.updates.installer")

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        pass


class _FakeDownloadClient:
    def __init__(self, *, content=b"FAKE-INSTALLER!!", digest="b" * 64, error=None, progress_steps=((5, 10), (10, 10))):
        self.content = content
        self.digest = digest
        self.error = error
        self.progress_steps = tuple(progress_steps)
        self.calls = []

    def check_for_update(self, current_version, flavor):
        raise AssertionError("该测试不应检查更新")

    def download_installer(self, asset, destination_dir=None, *, progress=None):
        self.calls.append((asset, Path(destination_dir) if destination_dir else None, progress))
        if progress is not None:
            for received, total in self.progress_steps:
                progress(received, total)
        if self.error is not None:
            raise self.error
        directory = Path(destination_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / asset.name
        path.write_bytes(self.content)
        return path, self.digest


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

    def _setup(self, **service_kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = HarnessSettingsStore()
        self.ctx = _DummyCtx(self.store)
        self.installer_dir = self.root / "installers"
        service_kwargs.setdefault("app_version", APP_VERSION_FOR_TEST)
        service_kwargs.setdefault("flavor", "CPU")
        service_kwargs.setdefault("cache_dir", self.root / "cache")
        service_kwargs.setdefault("installer_dir", self.installer_dir)
        self.service = UpdateService(self.ctx, **service_kwargs)
        return self.service

    def _controller(self, service=None, **kwargs):
        controller = UpdateController(service if service is not None else self.service, **kwargs)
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


class InstallerServiceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = HarnessSettingsStore()
        self.ctx = _DummyCtx(self.store)

    def _service(self, client=None, **kwargs):
        kwargs.setdefault("app_version", APP_VERSION_FOR_TEST)
        kwargs.setdefault("flavor", "CPU")
        kwargs.setdefault("cache_dir", self.root / "cache")
        kwargs.setdefault("installer_dir", self.root / "installers")
        if client is not None:
            kwargs.setdefault("github_client", client)
        return UpdateService(self.ctx, **kwargs)

    def test_download_installer_reports_progress_and_preserves_unowned_files(self):
        client = _FakeDownloadClient()
        service = self._service(client)
        destination = self.root / "downloads"
        destination.mkdir()
        old_installer = destination / "BandScope-1.0.0-Windows-x64-CPU-Setup.exe"
        old_installer.write_bytes(b"old")
        stale_part = destination / (INSTALLER_NAME + ".part")
        stale_part.write_bytes(b"part")
        progress = []
        result = service.download_installer(
            INSTALLER,
            destination_dir=destination,
            progress=lambda received, total: progress.append((received, total)),
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["code"], "ok")
        self.assertEqual(result["path"], str(destination / INSTALLER_NAME))
        self.assertEqual(result["sha256"], "b" * 64)
        self.assertEqual(result["name"], INSTALLER_NAME)
        self.assertEqual(progress, [(5, 10), (10, 10)])
        asset, passed_dir, passed_progress = client.calls[0]
        self.assertIsInstance(asset, ReleaseAsset)
        self.assertEqual(asset.name, INSTALLER_NAME)
        self.assertEqual(passed_dir, destination)
        self.assertTrue(callable(passed_progress))
        self.assertEqual(old_installer.read_bytes(), b"old")
        self.assertEqual(stale_part.read_bytes(), b"part")

    def test_download_installer_missing_and_failures_return_receipts(self):
        service = self._service(_FakeDownloadClient())
        missing = service.download_installer(None)
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["code"], CODE_INSTALLER_MISSING)

        for error, expected_code in (
            (DownloadIntegrityError("摘要不符"), CODE_INSTALLER_INTEGRITY_FAILED),
            (UpdateError("下载已取消。"), CODE_INSTALLER_DOWNLOAD_FAILED),
            (RuntimeError("模拟断网"), CODE_INSTALLER_DOWNLOAD_FAILED),
        ):
            with self.subTest(error=type(error).__name__):
                service = self._service(_FakeDownloadClient(error=error))
                result = service.download_installer(INSTALLER)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], expected_code)
                self.assertIn(str(error), result["message"])

    def test_verify_installer_checks_digest_and_signature_via_update_service(self):
        service = self._service(_FakeDownloadClient())
        target = self.root / "x.exe"
        target.write_bytes(b"x")
        verification = InstallerVerification("b" * 64, "Valid", "SIGNERFP")
        with patch(
            "bandscope.builtin.updates.update_service.verify_installer",
            return_value=verification,
        ) as verifier:
            result = service.verify_installer(target, "b" * 64)
        self.assertTrue(result["ok"])
        self.assertEqual(result["sha256"], "b" * 64)
        self.assertEqual(result["signature_status"], "Valid")
        self.assertTrue(result["signature_valid"])
        args, kwargs = verifier.call_args
        self.assertEqual(args[0], target)
        self.assertEqual(args[1], "b" * 64)
        self.assertEqual(
            kwargs["trusted_signer_sha256"],
            __import__(
                "bandscope.builtin.updates.update_service", fromlist=["TRUSTED_SIGNER_CERT_SHA256"]
            ).TRUSTED_SIGNER_CERT_SHA256,
        )

    def test_verify_installer_failure_returns_explicit_receipt(self):
        def _fail(_path, _expected):
            raise DownloadIntegrityError("安装包签名证书与 BandScope 信任的发布证书不一致。")

        service = self._service(_FakeDownloadClient(), installer_verifier=_fail)
        result = service.verify_installer(self.root / "x.exe", "b" * 64)
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], CODE_INSTALLER_VERIFICATION_FAILED)
        self.assertIn("信任的发布证书不一致", result["message"])

    def test_launch_installer_success_and_failure(self):
        launched = []
        service = self._service(
            _FakeDownloadClient(), installer_launcher=lambda path: launched.append(path)
        )
        target = self.root / "setup.exe"
        self.assertTrue(service.launch_installer(target)["ok"])
        self.assertEqual(launched, [target])

        def _boom(_path):
            raise UpdateError("无法启动安装程序")

        failing = self._service(_FakeDownloadClient(), installer_launcher=_boom)
        receipt = failing.launch_installer(target)
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], CODE_INSTALLER_LAUNCH_FAILED)
        self.assertIn("无法启动安装程序", receipt["message"])


class InstallerControllerFlowTests(_AppMixin, unittest.TestCase):
    def _payload(self):
        return {
            "ok": True,
            "update_available": True,
            "latest_version": "2.0.0",
            "current_version": APP_VERSION_FOR_TEST,
            "flavor": "CPU",
            "source": "github",
            "source_label": "GitHub（默认）",
            "release": {
                "version": "2.0.0",
                "tag_name": "v2.0.0",
                "title": "BandScope 2.0.0",
                "notes": "说明",
                "page_url": "https://example.com/release",
                "published_at": "",
            },
            "installer": dict(INSTALLER),
            "plugin_impact": {
                "ok": True,
                "report": None,
                "text": "可继续使用（1）：探针插件 1.0.0",
                "has_blocking": False,
            },
        }

    def test_download_verify_launch_flow_with_progress(self):
        client = _FakeDownloadClient()
        verified = []
        launched = []

        def verifier(path, expected_sha):
            verified.append((Path(path), expected_sha))
            return InstallerVerification(expected_sha, "Valid", "SIGNERFP")

        service = self._setup(
            github_client=client,
            installer_verifier=verifier,
            installer_launcher=lambda path: launched.append(Path(path)),
        )
        controller = self._controller(service, frozen=True)
        controller._confirm_install = Mock(return_value=True)
        controller._quit_application = Mock()
        progress = []
        controller._on_download_progress = lambda received, total: progress.append(
            (int(received), int(total))
        )
        payload = self._payload()
        controller._start_download(payload)
        self.assertTrue(controller.is_busy())
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        expected_path = self.installer_dir / INSTALLER_NAME
        self.assertTrue(expected_path.is_file())
        self.assertEqual(progress, [(5, 10), (10, 10)])
        self.assertEqual(verified, [(expected_path, "b" * 64)])
        controller._confirm_install.assert_called_once()
        confirm_args = controller._confirm_install.call_args[0]
        self.assertEqual(Path(confirm_args[0]), expected_path)
        self.assertTrue(confirm_args[1]["signature_valid"])
        self.assertIn("升级不会影响插件", confirm_args[2].get("text", ""))
        self.assertIn("插件目录获取失败", confirm_args[2].get("text", ""))
        self.assertEqual(launched, [expected_path])
        controller._quit_application.assert_called_once()

    def test_download_failure_is_reported_explicitly(self):
        client = _FakeDownloadClient(error=RuntimeError("模拟断网"))
        service = self._setup(github_client=client)
        controller = self._controller(service, frozen=True)
        controller._show_message = Mock(return_value=False)
        statuses = []
        controller.status_changed.connect(lambda level, text: statuses.append((level, text)))
        controller._start_download(self._payload())
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        controller._show_message.assert_called_once()
        args, kwargs = controller._show_message.call_args
        self.assertEqual(args[0], "更新下载失败")
        self.assertIn("模拟断网", args[1])
        self.assertEqual(args[2], QMessageBox.Critical)
        self.assertTrue(any(level == "warning" and "模拟断网" in text for level, text in statuses))

    def test_verification_failure_never_launches_installer(self):
        client = _FakeDownloadClient()

        def verifier(_path, _expected):
            raise DownloadIntegrityError("启动安装前的 SHA-256 二次校验失败。")

        launched = []
        service = self._setup(
            github_client=client,
            installer_verifier=verifier,
            installer_launcher=lambda path: launched.append(path),
        )
        controller = self._controller(service, frozen=True)
        controller._show_message = Mock(return_value=False)
        controller._confirm_install = Mock(return_value=True)
        controller._start_download(self._payload())
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        controller._confirm_install.assert_not_called()
        self.assertEqual(launched, [])
        controller._show_message.assert_called_once()
        self.assertIn("SHA-256 二次校验失败", controller._show_message.call_args[0][1])

    def test_cancelled_download_is_not_reported_as_error_but_has_status(self):
        client = _FakeDownloadClient()
        service = self._setup(github_client=client)
        controller = self._controller(service, frozen=True)
        controller._show_message = Mock(return_value=False)
        statuses = []
        controller.status_changed.connect(lambda level, text: statuses.append((level, text)))
        controller._on_download_failed("下载已取消。")
        controller._show_message.assert_not_called()
        self.assertIn(("", "已取消下载。"), statuses)

        class _CancelService:
            def __init__(self):
                self.seen_progress = []

            def download_installer(self, installer, progress=None):
                if progress is not None:
                    progress(1, 2)
                return {"ok": False, "code": "installer_download_failed", "message": "下载已取消。", "path": "", "sha256": "", "name": INSTALLER_NAME}

            def verify_installer(self, path, digest):
                raise AssertionError("取消后不应校验")

        failed = []
        thread = _InstallerDownloadThread(_CancelService(), INSTALLER)
        thread.failed.connect(failed.append)
        thread.start()
        self.assertTrue(thread.wait(3000))
        self.app.processEvents()
        self.assertEqual(failed, ["下载已取消。"])

    def test_progress_callback_raises_cancelled_when_interrupted(self):
        class _Svc:
            pass

        thread = _InstallerDownloadThread(_Svc(), INSTALLER)
        thread.isInterruptionRequested = lambda: True
        with self.assertRaises(UpdateError) as ctx:
            thread._report_progress(1, 2)
        self.assertEqual(str(ctx.exception), "下载已取消。")

    def test_launch_failure_is_reported_and_does_not_quit(self):
        client = _FakeDownloadClient()

        def verifier(path, expected_sha):
            return InstallerVerification(expected_sha, "Valid", "SIGNERFP")

        def launcher(_path):
            raise UpdateError("安装程序启动失败")

        service = self._setup(
            github_client=client,
            installer_verifier=verifier,
            installer_launcher=launcher,
        )
        controller = self._controller(service, frozen=True)
        controller._show_message = Mock(return_value=False)
        controller._confirm_install = Mock(return_value=True)
        controller._quit_application = Mock()
        controller._start_download(self._payload())
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        controller._quit_application.assert_not_called()
        controller._show_message.assert_called_once()
        args = controller._show_message.call_args[0]
        self.assertEqual(args[0], "无法启动安装程序")
        self.assertIn("安装程序启动失败", args[1])

    def test_user_cancelling_install_prompt_does_not_launch(self):
        client = _FakeDownloadClient()

        def verifier(path, expected_sha):
            return InstallerVerification(expected_sha, "Valid", "SIGNERFP")

        launched = []
        service = self._setup(
            github_client=client,
            installer_verifier=verifier,
            installer_launcher=lambda path: launched.append(path),
        )
        controller = self._controller(service, frozen=True)
        controller._confirm_install = Mock(return_value=False)
        controller._quit_application = Mock()
        controller._start_download(self._payload())
        self.assertTrue(
            _pump(
                self.app,
                lambda: controller._download_thread is None
                and controller._progress_dialog is None
                and not controller.is_busy(),
            )
        )
        self.assertEqual(launched, [])
        controller._quit_application.assert_not_called()

    def test_missing_installer_shows_warning_without_starting_thread(self):
        service = self._setup(github_client=_FakeDownloadClient())
        controller = self._controller(service, frozen=True)
        controller._show_message = Mock(return_value=False)
        payload = self._payload()
        payload["installer"] = None
        controller._start_download(payload)
        controller._show_message.assert_called_once()
        args = controller._show_message.call_args[0]
        self.assertEqual(args[0], "无法自动更新")
        self.assertIn("CPU", args[1])
        self.assertIsNone(controller._download_thread)
        self.assertFalse(controller.is_busy())


if __name__ == "__main__":
    unittest.main()
