"""Qt-facing update flow for BandScope."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone

from PyQt5.QtCore import QObject, QThread, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication,
    QDialog,
    QMessageBox,
    QProgressDialog,
)

from bandscope.app_metadata import (
    APP_NAME,
    APP_VERSION,
    GITHUB_RELEASES_URL,
    TRUSTED_SIGNER_CERT_SHA256,
    current_build_flavor,
    is_frozen_build,
)
from bandscope.extensions.catalog import CatalogClient
from bandscope.extensions.upgrade import evaluate_upgrade, format_impact
from bandscope.updates.matelab_source import MatelabCredentials, MatelabReleaseClient
from bandscope.updates.update_settings_dialog import MatelabLoginDialog, UpdateSettingsPanel
from bandscope.updates.sources import (
    DEFAULT_SOURCE,
    SOURCE_LABELS,
    SOURCE_MATELAB,
    SOURCE_SETTING,
    normalize_source,
)
from bandscope.updates.update_service import (
    GitHubReleaseClient,
    InstallerVerification,
    UpdateCheckResult,
    UpdateError,
    cleanup_update_cache,
    launch_installer,
    verify_installer,
)


CHECK_INTERVAL = timedelta(hours=12)
FAILURE_SNOOZE_INTERVAL = timedelta(days=3)
NEW_VERSION_SNOOZE_INTERVAL = timedelta(days=7)
LAST_CHECK_SETTING = "updates/last_check_utc"
SKIPPED_VERSION_SETTING = "updates/skipped_version"
FAILURE_SNOOZE_SETTING = "updates/failure_snooze_until_utc"
NEW_VERSION_SNOOZE_SETTING = "updates/new_version_snooze_until_utc"
MATELAB_USERNAME_SETTING = "updates/matelab_username"
#: 密码仅做 base64 混淆存储，界面会明确告知；token 不落盘。
MATELAB_PASSWORD_SETTING = "updates/matelab_password_b64"


class ReleaseCheckThread(QThread):
    completed = pyqtSignal(object, object, str)
    failed = pyqtSignal(str)

    def __init__(self, client, current_version, flavor, parent=None, catalog_client=None):
        super().__init__(parent)
        self.client = client
        self.current_version = current_version
        self.flavor = flavor
        # 目录取不到（断网、没有签名目录）不是检查更新失败：升级提示仍要能弹出，
        # 只是插件影响会显示为“无法确认”。
        self.catalog_client = catalog_client

    def run(self):
        try:
            result = self.client.check_for_update(self.current_version, self.flavor)
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        catalog = None
        catalog_error = ""
        if self.catalog_client is not None:
            try:
                catalog = self.catalog_client.fetch_catalog().catalog
            except Exception as exc:
                catalog_error = str(exc)
        self.completed.emit(result, catalog, catalog_error)


class InstallerDownloadThread(QThread):
    progress_changed = pyqtSignal(object, object)
    completed = pyqtSignal(object, object)
    failed = pyqtSignal(str)

    def __init__(self, client, asset, parent=None):
        super().__init__(parent)
        self.client = client
        self.asset = asset

    def _report_progress(self, received, total):
        if self.isInterruptionRequested():
            raise UpdateError("下载已取消。")
        self.progress_changed.emit(received, total)

    def run(self):
        try:
            path, digest = self.client.download_installer(
                self.asset,
                progress=self._report_progress,
            )
            if self.isInterruptionRequested():
                path.unlink(missing_ok=True)
                raise UpdateError("下载已取消。")
            verification = verify_installer(
                path,
                digest,
                trusted_signer_sha256=TRUSTED_SIGNER_CERT_SHA256,
            )
        except Exception as exc:
            self.failed.emit(str(exc))
            return
        self.completed.emit(path, verification)


class UpdateController(QObject):
    #: 更新源实际改变时发出；插件管理面板据此丢弃旧源的在途结果并重新取目录。
    source_changed = pyqtSignal()

    def __init__(self, window, settings, parent=None):
        super().__init__(parent or window)
        self.window = window
        self.settings = settings
        self.flavor = current_build_flavor()
        self._github_client = GitHubReleaseClient()
        # 官方插件目录与安装包同源：源为 MatElab 时目录与插件包都从 MatElab 记录取；
        # 取不到（未登录、记录里没有插件模块）时沿用“无法确认”降级，不回退 GitHub。
        self.catalog_client = self.create_catalog_client()
        self.client = self._active_client()
        self._check_thread = None
        self._download_thread = None
        self._settings_panel = None
        self._progress_dialog = None
        self._manual_check = False
        self._active_release = None
        #: 最近一次检查到的官方插件目录与目标宿主，用于升级前后重新评估插件影响。
        self._plugin_catalog = None
        self._plugin_catalog_error = ""
        self._plugin_impact = None

        try:
            cleanup_update_cache()
        except OSError:
            # Cache cleanup must never prevent the application from starting.
            pass

    # -- 更新源管理 -----------------------------------------------------------

    def current_source(self):
        return normalize_source(self.settings.value(SOURCE_SETTING, DEFAULT_SOURCE))

    def available_sources(self):
        return tuple(SOURCE_LABELS.items())

    def _active_client(self):
        if self.current_source() == SOURCE_MATELAB:
            return MatelabReleaseClient(self._stored_matelab_credentials)
        return self._github_client

    def create_catalog_client(self):
        """按当前更新源构造官方插件目录客户端；目录来源与安装包来源一致。

        每次调用都新建一个 MatElab 客户端实例：更新检查线程与插件面板各持一个，
        不共享会话与令牌。
        """
        if self.current_source() == SOURCE_MATELAB:
            return CatalogClient(MatelabReleaseClient(self._stored_matelab_credentials))
        return CatalogClient(self._github_client)

    def set_source(self, source):
        source = normalize_source(source)
        if source == self.current_source():
            return
        if self._updates_busy():
            self._show_settings_busy_message()
            return
        self.settings.setValue(SOURCE_SETTING, source)
        self._reset_source_state()
        self.source_changed.emit()
        if source == SOURCE_MATELAB and self._stored_matelab_credentials() is None:
            self._prompt_matelab_login()

    def _updates_busy(self):
        # run() 返回后，结果与 finished 信号仍可能排队；等主线程处理完再放行。
        return self._check_thread is not None or self._download_thread is not None

    def _show_settings_busy_message(self):
        self._show_message("更新设置", "正在检查或下载更新，请结束后再修改更新源或账号。")

    def _reset_source_state(self):
        self.client = self._active_client()
        self.catalog_client = self.create_catalog_client()
        self._active_release = None
        self._plugin_catalog = None
        self._plugin_catalog_error = ""
        self._plugin_impact = None

    def add_settings_action(self, menu):
        action = menu.addAction("更新设置…")
        action.triggered.connect(lambda _checked=False: self.open_settings())
        return action

    def create_settings_panel(self, parent=None):
        if self._settings_panel is None:
            panel = UpdateSettingsPanel(
                parent,
                source=self.current_source(),
                credentials=self._stored_matelab_credentials(),
                username=self.settings.value(MATELAB_USERNAME_SETTING, ""),
            )
            panel.save_requested.connect(lambda: self._save_settings_panel(panel))
            panel.check_requested.connect(lambda: self._check_updates_from_settings(panel))
            panel.destroyed.connect(self._on_settings_panel_destroyed)
            self._settings_panel = panel
            panel.set_busy(self._updates_busy())
        return self._settings_panel

    def open_settings(self):
        settings_dialog = self.window.open_settings()
        panel = self.create_settings_panel(settings_dialog)
        settings_dialog.select_page("updates")
        panel.set_active(True)
        return panel

    def _save_settings_panel(self, panel):
        self._sync_settings_panel_busy()
        if self._updates_busy():
            self._show_settings_busy_message()
            return False
        previous_source = self.current_source()
        self.settings.setValue(SOURCE_SETTING, panel.selected_source())
        credentials = panel.credentials()
        if credentials is None:
            self.settings.remove(MATELAB_USERNAME_SETTING)
            self.settings.remove(MATELAB_PASSWORD_SETTING)
        else:
            self._store_matelab_credentials(credentials)
        self._reset_source_state()
        if self.current_source() != previous_source:
            self.source_changed.emit()
        panel.mark_saved()
        return True

    def _check_updates_from_settings(self, panel):
        if self._save_settings_panel(panel):
            self.check_for_updates(manual=True)

    def _on_settings_panel_destroyed(self):
        self._settings_panel = None

    def _settings_panel_active(self):
        return self._settings_panel is not None and self._settings_panel.is_active()

    def _sync_settings_panel_busy(self):
        if self._settings_panel is not None:
            self._settings_panel.set_busy(self._updates_busy())

    # -- MatElab 凭证 -----------------------------------------------------------

    def _stored_matelab_credentials(self):
        username = str(self.settings.value(MATELAB_USERNAME_SETTING, "") or "")
        encoded = str(self.settings.value(MATELAB_PASSWORD_SETTING, "") or "")
        if not username or not encoded:
            return None
        try:
            password = base64.b64decode(encoded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        return MatelabCredentials(username=username, password=password)

    def _store_matelab_credentials(self, credentials):
        self.settings.setValue(MATELAB_USERNAME_SETTING, credentials.username)
        encoded = base64.b64encode(credentials.password.encode("utf-8")).decode("ascii")
        self.settings.setValue(MATELAB_PASSWORD_SETTING, encoded)

    def _prompt_matelab_login(self):
        dialog = MatelabLoginDialog(
            self.window,
            username=self.settings.value(MATELAB_USERNAME_SETTING, ""),
        )
        try:
            if dialog.exec_() != QDialog.Accepted:
                return None
            credentials = dialog.credentials()
            if credentials is None:
                return None
            self._store_matelab_credentials(credentials)
            if self._settings_panel is not None:
                self._settings_panel.set_saved_credentials(credentials)
            return credentials
        finally:
            dialog.deleteLater()

    def _read_timestamp(self, key):
        value = self.settings.value(key, "", type=str)
        if not value:
            return None
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment

    def _snooze_active(self, key, now=None):
        """Return whether the user asked not to be notified before this moment."""

        deadline = self._read_timestamp(key)
        return deadline is not None and (now or datetime.now(timezone.utc)) < deadline

    def _start_snooze(self, key, interval, now=None):
        deadline = (now or datetime.now(timezone.utc)) + interval
        self.settings.setValue(key, deadline.isoformat().replace("+00:00", "Z"))

    def automatic_check_due(self, now=None):
        last_check = self._read_timestamp(LAST_CHECK_SETTING)
        if last_check is None:
            return True
        return (now or datetime.now(timezone.utc)) - last_check >= CHECK_INTERVAL

    def check_automatically(self):
        if self.automatic_check_due():
            self.check_for_updates(manual=False)

    def check_for_updates(self, manual=True):
        # 更新页处于活动状态时只暂停自动检查；用户仍可明确发起手动检查。
        if not manual and self._settings_panel_active():
            return
        if self._check_thread is not None:
            if manual:
                self._show_message("检查更新", "正在检查更新，请稍候。")
            return
        if self._download_thread is not None:
            if manual:
                self._show_message("更新进行中", "新版安装包正在下载。")
            return

        if self.current_source() == SOURCE_MATELAB:
            if self._stored_matelab_credentials() is None:
                if not manual:
                    # 自动检查不弹登录框；等用户手动检查时再请求登录。
                    return
                if self._prompt_matelab_login() is None:
                    return
            self.client = self._active_client()
        else:
            self.client = self._github_client

        self._manual_check = bool(manual)
        thread = ReleaseCheckThread(
            self.client, APP_VERSION, self.flavor, self, self.catalog_client
        )
        thread.completed.connect(self._on_check_completed)
        thread.failed.connect(self._on_check_failed)
        thread.finished.connect(self._on_check_thread_finished)
        self._check_thread = thread
        self._sync_settings_panel_busy()
        thread.start()

    def _on_check_thread_finished(self):
        thread = self.sender()
        if thread is not self._check_thread:
            if thread is not None:
                thread.deleteLater()
            return
        self._check_thread = None
        self._sync_settings_panel_busy()
        if thread is not None:
            thread.deleteLater()

    def _record_check_time(self):
        timestamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.settings.setValue(LAST_CHECK_SETTING, timestamp)

    def _source_failure_hint(self):
        if self.current_source() == SOURCE_MATELAB:
            return (
                "请确认 MatElab 账号可以正常登录，且当前网络能够访问所内服务器 "
                "eln.iphy.ac.cn；如需修改账号或切换更新源，请使用顶部栏齿轮菜单中的「更新设置…」。"
            )
        return (
            "如果当前网络无法直接访问 GitHub，请先开启 VPN 或网络代理，"
            "再通过顶部栏齿轮菜单打开「更新设置…」，点击「检查更新」。"
        )

    def _on_check_failed(self, message):
        self._record_check_time()
        if self._manual_check:
            self._show_message("检查更新失败", message, QMessageBox.Warning)
            return
        if self._snooze_active(FAILURE_SNOOZE_SETTING):
            return
        # The background check runs without user intent, so it must explain what
        # to do instead of failing silently when the update source is unreachable.
        snoozed = self._show_message(
            "自动检查更新失败",
            f"{message}\n\n" + self._source_failure_hint(),
            QMessageBox.Warning,
            extra_button="三天内不再提示",
        )
        if snoozed:
            # Mutes only this dialog; the 12-hour check keeps running.
            self._start_snooze(FAILURE_SNOOZE_SETTING, FAILURE_SNOOZE_INTERVAL)

    def _on_check_completed(self, result, catalog=None, catalog_error=""):
        self._record_check_time()
        self._plugin_catalog = catalog
        self._plugin_catalog_error = str(catalog_error or "")
        if not isinstance(result, UpdateCheckResult):
            if self._manual_check:
                self._show_message("检查更新失败", "更新服务返回了无法识别的数据。", QMessageBox.Warning)
            return

        if not result.update_available:
            if self._manual_check:
                source_label = (
                    "MatElab" if self.current_source() == SOURCE_MATELAB else "GitHub"
                )
                self._show_message(
                    "已经是最新版本",
                    f"当前版本：v{APP_VERSION}\n{source_label} 最新正式版：v{result.release.version}",
                )
            return

        skipped = self.settings.value(SKIPPED_VERSION_SETTING, "", type=str)
        if not self._manual_check and skipped == str(result.release.version):
            return
        if not self._manual_check and self._snooze_active(NEW_VERSION_SNOOZE_SETTING):
            return
        self._active_release = result.release
        self._plugin_impact = self._evaluate_plugin_impact(result.release.version)
        self._prompt_for_update(result)

    def _plugin_manager(self):
        session = getattr(self.window, "plugin_session", None)
        return getattr(session, "manager", None)

    def _evaluate_plugin_impact(self, target_version):
        """用目录声明的目标宿主评估已安装插件；缺元数据时归入“无法确认”。"""
        manager = self._plugin_manager()
        if manager is None:
            return None
        try:
            return evaluate_upgrade(
                manager,
                self._plugin_catalog,
                target_version=str(target_version),
            )
        except Exception as exc:
            print(f"Plugin upgrade assessment failed: {exc}")
            return None

    def _impact_text(self, report) -> str:
        if report is None:
            return ""
        text = format_impact(report)
        if self._plugin_catalog_error:
            text += f"\n（插件目录获取失败：{self._plugin_catalog_error}）"
        return text

    def _prompt_for_update(self, result):
        release = result.release
        box = QMessageBox(self.window)
        box.setWindowTitle(f"{APP_NAME} 更新")
        box.setIcon(QMessageBox.Information)
        box.setText(
            f"发现 BandScope v{release.version}\n"
            f"当前版本为 v{APP_VERSION}，构建类型为 {self.flavor}。"
        )
        notes = (release.notes or "本次 Release 未填写更新说明。").strip()
        if len(notes) > 1600:
            notes = notes[:1600].rstrip() + "\n……"
        details = ["更新说明：\n" + notes]

        report = self._plugin_impact
        impact = self._impact_text(report)
        if impact:
            details.append("插件影响：\n" + impact)
        box.setDetailedText("\n\n".join(details))

        if is_frozen_build():
            primary = box.addButton("下载并安装", QMessageBox.AcceptRole)
        else:
            primary = box.addButton("打开 Release 页面", QMessageBox.AcceptRole)
        later = box.addButton("稍后", QMessageBox.RejectRole)
        skip = box.addButton("跳过此版本", QMessageBox.DestructiveRole)
        snooze = box.addButton("一周内不再提示", QMessageBox.ActionRole)
        # 有插件会被暂停加载或兼容性无法确认时，默认选“稍后”，由用户明确继续。
        blocking = bool(report is not None and report.has_blocking)
        box.setDefaultButton(later if blocking else primary)
        box.setEscapeButton(later)
        box.exec_()

        clicked = box.clickedButton()
        if clicked is snooze:
            # Mutes only the automatic prompt; the check itself keeps running.
            self._start_snooze(NEW_VERSION_SNOOZE_SETTING, NEW_VERSION_SNOOZE_INTERVAL)
            return
        if clicked is skip:
            self.settings.setValue(SKIPPED_VERSION_SETTING, str(release.version))
            return
        if clicked is not primary:
            return
        self.settings.remove(SKIPPED_VERSION_SETTING)
        if not is_frozen_build():
            QDesktopServices.openUrl(QUrl(release.page_url or GITHUB_RELEASES_URL))
            return
        self._start_download(result)

    def _start_download(self, result):
        asset = result.installer
        if asset is None:
            self._show_message(
                "无法自动更新",
                f"Release 中没有适用于 {self.flavor} 的安装包。",
                QMessageBox.Warning,
            )
            return

        dialog = QProgressDialog("正在下载新版安装包……", "取消", 0, 1000, self.window)
        dialog.setWindowTitle(f"更新 {APP_NAME}")
        dialog.setWindowModality(True)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setValue(0)

        thread = InstallerDownloadThread(self.client, asset, self)
        thread.progress_changed.connect(self._on_download_progress)
        thread.completed.connect(self._on_download_completed)
        thread.failed.connect(self._on_download_failed)
        thread.finished.connect(self._on_download_thread_finished)
        dialog.canceled.connect(thread.requestInterruption)

        self._progress_dialog = dialog
        self._download_thread = thread
        self._sync_settings_panel_busy()
        dialog.show()
        thread.start()

    def _on_download_progress(self, received, total):
        dialog = self._progress_dialog
        if dialog is None:
            return
        received = max(0, int(received))
        total = max(0, int(total))
        if total:
            permille = min(1000, int(received * 1000 / total))
            dialog.setRange(0, 1000)
            dialog.setValue(permille)
            dialog.setLabelText(
                f"正在下载新版安装包…… {received / (1024 ** 2):.1f} / {total / (1024 ** 2):.1f} MiB"
            )
        else:
            dialog.setRange(0, 0)
            dialog.setLabelText(f"正在下载新版安装包…… {received / (1024 ** 2):.1f} MiB")

    def _on_download_failed(self, message):
        if message != "下载已取消。":
            self._show_message("更新下载失败", message, QMessageBox.Critical)

    def _on_download_completed(self, path, verification):
        dialog = self._progress_dialog
        if dialog is not None:
            dialog.setRange(0, 1000)
            dialog.setValue(1000)
        if not isinstance(verification, InstallerVerification):
            self._show_message("安装包校验失败", "无法确认安装包完整性。", QMessageBox.Critical)
            return

        if verification.signature_valid:
            signature_text = "Windows 数字签名有效。"
            icon = QMessageBox.Information
        elif TRUSTED_SIGNER_CERT_SHA256:
            # A pinned signer would already have caused verify_installer to fail.
            signature_text = "Windows 数字签名校验失败。"
            icon = QMessageBox.Critical
        else:
            signature_text = (
                f"尚未配置发布证书校验（签名状态：{verification.signature_status}）。\n"
                "首次正式发布前建议配置代码签名证书。"
            )
            icon = QMessageBox.Warning

        # 从“提示更新”到“下载完成”之间用户可能改过插件状态，这里再评估一次。
        target_version = str(getattr(self._active_release, "version", "") or APP_VERSION)
        self._plugin_impact = self._evaluate_plugin_impact(target_version)
        report = self._plugin_impact

        box = QMessageBox(self.window)
        box.setWindowTitle("安装 BandScope 更新")
        box.setIcon(icon)
        source_label = "MatElab" if self.current_source() == SOURCE_MATELAB else "GitHub"
        box.setText(f"安装包下载完成，{source_label} 记录的 SHA-256 校验已通过。")
        box.setInformativeText(
            f"{signature_text}\n\n启动安装程序后 BandScope 将退出；安装器会在原目录覆盖升级，不会删除用户设置。"
        )
        impact = self._impact_text(report)
        if impact:
            box.setDetailedText("插件影响（已重新评估）：\n" + impact)
        install_button = box.addButton("启动安装程序", QMessageBox.AcceptRole)
        cancel_button = box.addButton("取消", QMessageBox.RejectRole)
        blocking = bool(report is not None and report.has_blocking)
        box.setDefaultButton(
            install_button if verification.signature_valid and not blocking else cancel_button
        )
        box.setEscapeButton(cancel_button)
        box.exec_()
        if box.clickedButton() is not install_button:
            return

        try:
            launch_installer(path)
        except Exception as exc:
            self._show_message("无法启动安装程序", str(exc), QMessageBox.Critical)
            return
        QApplication.quit()

    def _on_download_thread_finished(self):
        thread = self.sender()
        if thread is not self._download_thread:
            if thread is not None:
                thread.deleteLater()
            return
        self._download_thread = None
        self._sync_settings_panel_busy()
        if thread is not None:
            thread.deleteLater()
        dialog = self._progress_dialog
        self._progress_dialog = None
        if dialog is not None:
            dialog.close()
            dialog.deleteLater()

    def _show_message(self, title, text, icon=QMessageBox.Information, extra_button=None):
        """Show a modal box and report whether `extra_button` was the one clicked."""

        if QApplication.closingDown():
            # A failed background check can report back while the window is
            # already going away; there is nobody left to read the message.
            return False
        box = QMessageBox(self.window)
        box.setWindowTitle(title)
        box.setIcon(icon)
        box.setText(str(text))
        box.setStandardButtons(QMessageBox.Ok)
        extra = box.addButton(extra_button, QMessageBox.ActionRole) if extra_button else None
        if extra is not None:
            # Keep Enter and Esc on plain "OK" so the snooze needs a real click.
            box.setDefaultButton(box.button(QMessageBox.Ok))
            box.setEscapeButton(box.button(QMessageBox.Ok))
        box.exec_()
        return extra is not None and box.clickedButton() is extra

    def shutdown(self, wait_ms=2000):
        for thread in (self._check_thread, self._download_thread):
            if thread is not None and thread.isRunning():
                thread.requestInterruption()
                if not thread.wait(wait_ms):
                    # urllib can still be blocked in a socket read.  These
                    # workers touch only the disposable update cache, so a
                    # bounded termination during process shutdown is safer
                    # than destroying a live QThread (which aborts Qt).
                    thread.terminate()
                    thread.wait(1000)
