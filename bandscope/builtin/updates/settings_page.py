# -*- coding: utf-8 -*-
"""「更新设置」设置页（迁入 builtin.updates）：更新源、MatElab 账号与检查更新。

页内所有编辑先保留为面板草稿；「保存」或「检查更新」才写入 `UpdateService` 的设置
存储；「取消」恢复最近保存的设置。检查更新在后台线程运行，结果以状态行与非模态
Toast 呈现，不弹出阻塞式对话框；仅 MatElab 账号编辑使用模态输入框（用户主动点击）。
"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtCore import Qt, QThread, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.app_metadata import APP_VERSION
from bandscope.builtin.updates.matelab_source import MatelabCredentials
from bandscope.builtin.updates.sources import (
    DEFAULT_SOURCE,
    SOURCE_LABELS,
    SOURCE_MATELAB,
    normalize_source,
)


def _style_buttons(buttons: QDialogButtonBox, primary: QPushButton) -> None:
    for button in buttons.buttons():
        theme.style_push_button(button, "primary" if button is primary else "secondary")
        button.setMinimumHeight(32)
        button.setAutoDefault(False)
    primary.setDefault(True)


class MatelabLoginDialog(QDialog):
    """编辑 MatElab 账号；不预填密码，不在此处联网或写入设置。"""

    def __init__(self, parent: Optional[QWidget] = None, username: str = "") -> None:
        super().__init__(parent)
        self.setWindowTitle("设置 MatElab 账号")
        self.setMinimumWidth(460)
        layout = QFormLayout(self)
        layout.setContentsMargins(20, 20, 20, 16)
        layout.setSpacing(12)
        hint = QLabel(
            "使用你的物质科学电子实验室账号。\n"
            "账号密码仅保存在本机，密码做基本混淆存储。\n"
            "检查更新、获取官方插件目录与下载插件包时会使用此账号登录。",
            self,
        )
        self._hint_label = hint
        hint.setWordWrap(True)
        layout.addRow(hint)
        self.username_edit = QLineEdit(str(username or ""), self)
        self.username_edit.setPlaceholderText("中文姓名或电子邮箱")
        self.password_edit = QLineEdit(self)
        self.password_edit.setEchoMode(QLineEdit.Password)
        self.password_edit.setPlaceholderText("请输入密码")
        layout.addRow("用户名", self.username_edit)
        layout.addRow("密码", self.password_edit)
        self.error_label = QLabel("用户名和密码不能为空。", self)
        self.error_label.setStyleSheet(f"color: {theme.WARNING};")
        self.error_label.hide()
        layout.addRow(self.error_label)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self.buttons.button(QDialogButtonBox.Ok).setText("确定")
        self.buttons.button(QDialogButtonBox.Cancel).setText("取消")
        _style_buttons(self.buttons, self.buttons.button(QDialogButtonBox.Ok))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addRow(self.buttons)
        self.apply_theme()

    def apply_theme(self) -> None:
        self.setStyleSheet(
            f"QDialog {{ background-color: {theme.BG_0}; }}"
            f" QLabel {{ color: {theme.TEXT_1}; background: transparent; }}"
        )
        self._hint_label.setStyleSheet(f"color: {theme.TEXT_2};")
        self.error_label.setStyleSheet(f"color: {theme.WARNING};")

    def _current_credentials(self) -> Optional[MatelabCredentials]:
        username = self.username_edit.text().strip()
        password = self.password_edit.text()
        if not username or not password:
            return None
        return MatelabCredentials(username=username, password=password)

    def credentials(self) -> Optional[MatelabCredentials]:
        """公开读取当前输入（用户名去空格；为空时返回 None）。"""
        return self._current_credentials()

    def accept(self) -> None:
        if self._current_credentials() is None:
            self.error_label.show()
            field = (
                self.username_edit
                if not self.username_edit.text().strip()
                else self.password_edit
            )
            field.setFocus()
            return
        super().accept()


class _UpdateCheckThread(QThread):
    """后台检查更新：网络与解析都不在界面线程做。"""

    completed = pyqtSignal(object)

    def __init__(self, service: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service

    def run(self) -> None:
        try:
            payload = self._service.check_for_update()
        except Exception as exc:  # noqa: BLE001 - 线程里兜底转成失败回执
            payload = {
                "ok": False,
                "code": "update_check_failed",
                "message": str(exc),
                "update_available": False,
                "latest_version": "",
                "current_version": getattr(self._service, "app_version", ""),
            }
        self.completed.emit(dict(payload or {}))


class UpdatesSettingsPage(QWidget):
    """可嵌入设置窗口的更新设置页。"""

    def __init__(self, service: Any, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._service = service
        self.setObjectName("UpdateSettingsPage")
        self.apply_theme()
        self._saved_source = normalize_source(service.current_source())
        self._credentials = service.stored_matelab_credentials()
        self._saved_credentials = self._credentials
        self._username = (
            self._credentials.username
            if self._credentials is not None
            else service.stored_matelab_username()
        )
        self._saved_username = self._username
        self._active = False
        self._busy = False
        self._check_thread: Optional[_UpdateCheckThread] = None
        self.last_check_result: Optional[dict] = None
        self._controller = getattr(service, "controller", None)

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(14)

        heading = QLabel("更新设置", self)
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        root.addWidget(heading)

        form = QFormLayout()
        self.source_combo = QComboBox(self)
        self.source_combo.setObjectName("UpdateSourceCombo")
        labels = service.source_labels()
        for source_id, label in labels.items():
            self.source_combo.addItem(label, source_id)
        self.source_combo.setCurrentIndex(
            max(0, self.source_combo.findData(self._saved_source))
        )
        form.addRow("更新源", self.source_combo)
        root.addLayout(form)

        self.source_hint = QLabel("", self)
        self.source_hint.setWordWrap(True)
        self.source_hint.setStyleSheet(f"color: {theme.TEXT_2};")
        root.addWidget(self.source_hint)

        self.account_group = QGroupBox("MatElab 账号", self)
        account_layout = QVBoxLayout(self.account_group)
        account_layout.setSpacing(12)
        self.account_label = QLabel("", self.account_group)
        self.account_label.setTextFormat(Qt.PlainText)
        self.account_label.setWordWrap(True)
        self.account_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        account_layout.addWidget(self.account_label)
        account_buttons = QHBoxLayout()
        self.edit_account_button = QPushButton("设置账号…", self.account_group)
        self.clear_account_button = QPushButton("清除本机账号", self.account_group)
        for button in (self.edit_account_button, self.clear_account_button):
            theme.style_push_button(button, "secondary")
            button.setMinimumHeight(32)
            button.setAutoDefault(False)
            account_buttons.addWidget(button)
        account_buttons.addStretch()
        self.edit_account_button.clicked.connect(self._edit_account)
        self.clear_account_button.clicked.connect(self._clear_account)
        account_layout.addLayout(account_buttons)
        root.addWidget(self.account_group)

        update_row = QHBoxLayout()
        self.version_label = QLabel(f"当前版本：v{service.app_version}", self)
        self.version_label.setStyleSheet(f"color: {theme.TEXT_2};")
        self.check_updates_button = QPushButton("检查更新", self)
        self.check_updates_button.setObjectName("UpdateCheckButton")
        self.check_updates_button.setToolTip("应用当前设置并检查更新")
        theme.style_push_button(self.check_updates_button, "secondary")
        self.check_updates_button.setMinimumHeight(32)
        self.check_updates_button.setAutoDefault(False)
        self.check_updates_button.clicked.connect(self._request_update_check)
        update_row.addWidget(self.version_label)
        update_row.addStretch()
        update_row.addWidget(self.check_updates_button)
        root.addLayout(update_row)

        hint = QLabel("「保存」或「检查更新」会应用当前修改；「取消」恢复最近保存的设置。", self)
        hint.setStyleSheet(f"color: {theme.TEXT_3};")
        root.addWidget(hint)

        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Save | QDialogButtonBox.Cancel, self
        )
        self.buttons.button(QDialogButtonBox.Save).setText("保存")
        self.buttons.button(QDialogButtonBox.Cancel).setText("取消")
        _style_buttons(self.buttons, self.buttons.button(QDialogButtonBox.Save))
        self.buttons.accepted.connect(self._request_save)
        self.buttons.rejected.connect(self._cancel)
        root.addWidget(self.buttons)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("UpdateSettingsStatus")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        root.addWidget(self.status_label)
        root.addStretch(1)

        self.source_combo.currentIndexChanged.connect(self._refresh_source)
        self._refresh_source()
        self._refresh_account()
        controller = self._controller
        if controller is not None:
            controller.busy_changed.connect(self._on_controller_busy_changed)
            controller.status_changed.connect(self._on_controller_status)
            controller.check_completed.connect(self._on_check_completed)
            controller.credentials_changed.connect(self._on_controller_credentials_changed)
            controller.attach_page(self)

    # -- 查询 -------------------------------------------------------------

    def selected_source(self) -> str:
        return str(self.source_combo.currentData() or DEFAULT_SOURCE)

    def _current_credentials(self) -> Optional[MatelabCredentials]:
        return self._credentials

    def is_active(self) -> bool:
        return self._active

    def _set_active(self, active: bool) -> None:
        self._active = bool(active)

    def is_busy(self) -> bool:
        return self._busy

    def _set_busy(self, busy: bool) -> None:
        busy = bool(busy)
        if busy == self._busy:
            return
        self._busy = busy
        enabled = not busy
        self.source_combo.setEnabled(enabled)
        self.account_group.setEnabled(enabled)
        self.buttons.button(QDialogButtonBox.Save).setEnabled(enabled)
        self.check_updates_button.setEnabled(enabled)
        self._refresh_account()

    # -- 操作 -------------------------------------------------------------

    def _request_save(self) -> None:
        if self._busy:
            return
        receipt = self._service.save_settings(self.selected_source(), self._current_credentials())
        if getattr(receipt, "ok", False):
            self._mark_saved()
            self._set_status("更新设置已保存。")
            self._notify("success", "更新设置已保存。")
        else:
            message = str(getattr(receipt, "message", "") or "保存更新设置失败。")
            self._set_status(message)
            self._notify("warning", message)

    def _request_update_check(self) -> None:
        if self._busy:
            return
        receipt = self._service.save_settings(self.selected_source(), self._current_credentials())
        if not getattr(receipt, "ok", False):
            self._set_status(str(getattr(receipt, "message", "") or "保存更新设置失败。"))
            return
        self._mark_saved()
        controller = self._controller
        if controller is not None:
            self._set_status("正在检查更新……")
            started = bool(controller.check_for_updates(manual=True))
            if not started and self._status_source == "正在检查更新……":
                self._set_status("已取消或暂不能检查更新。")
            return
        if (
            self._service.current_source() == SOURCE_MATELAB
            and self._service.stored_matelab_credentials() is None
        ):
            credentials = self._prompt_for_matelab_login()
            if credentials is None:
                self._set_status("未设置 MatElab 账号，已取消检查更新。")
                self._notify("warning", self.status_label.text())
                return
            self._service.store_matelab_credentials(credentials)
            self._set_saved_credentials(credentials)
        thread = _UpdateCheckThread(self._service, self)
        thread.completed.connect(self._on_check_completed)
        thread.finished.connect(self._on_check_thread_finished)
        self._check_thread = thread
        self._set_busy(True)
        self._set_status("正在检查更新……")
        thread.start()

    def _prompt_for_matelab_login(self) -> Optional[MatelabCredentials]:
        dialog = MatelabLoginDialog(self, username=self._username)
        try:
            if dialog.exec_() != QDialog.Accepted:
                return None
            return dialog.credentials()
        finally:
            dialog.deleteLater()

    def _cancel(self) -> None:
        self._restore_saved()

    def _mark_saved(self) -> None:
        self._saved_source = self.selected_source()
        self._saved_credentials = self._credentials
        self._saved_username = self._username
        self._refresh_account()

    def _restore_saved(self) -> None:
        index = self.source_combo.findData(self._saved_source)
        if index >= 0:
            self.source_combo.setCurrentIndex(index)
        self._credentials = self._saved_credentials
        self._username = self._saved_username
        self._refresh_source()
        self._refresh_account()

    def _set_saved_credentials(self, credentials: Optional[MatelabCredentials]) -> None:
        self._credentials = credentials
        self._saved_credentials = credentials
        self._username = credentials.username if credentials is not None else ""
        self._saved_username = self._username
        self._refresh_account()

    def _discard_and_deactivate(self) -> None:
        self._restore_saved()
        self._set_active(False)

    # -- 活动态（G6-044）：页面可见时视为活动，自动检查据此暂停 ------------

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 事件名
        self._set_active(True)
        super().showEvent(event)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt 事件名
        self._set_active(False)
        super().hideEvent(event)

    # -- 内部 -------------------------------------------------------------

    def _set_status(self, text: str) -> None:
        self._status_source = str(text or "")
        self.status_label.setText(self._status_source)

    def _notify(self, level: str, message: str) -> None:
        # 面板嵌入设置窗口时通过窗口所属外壳服务显示非模态 Toast（若可用）。
        parent = self.parentWidget()
        while parent is not None and not hasattr(parent, "_service"):
            parent = parent.parentWidget()
        shell = getattr(parent, "_service", None) if parent is not None else None
        show = getattr(shell, "show_toast", None)
        if callable(show):
            try:
                show(level, message)
            except Exception:
                pass

    def _refresh_source(self) -> None:
        matelab = self.selected_source() == SOURCE_MATELAB
        self.account_group.setVisible(matelab)
        self.source_hint.setText(
            "更新源同时决定安装包与官方插件目录的来源。MatElab 需要所内账号；"
            "未设置账号时，手动检查更新会提示填写。"
            if matelab
            else "更新源同时决定安装包与官方插件目录的来源。GitHub 无需账号；"
            "已保存的 MatElab 账号会保留。"
        )

    def _refresh_account(self) -> None:
        credentials = self._credentials
        if credentials is None:
            text = "未设置账号" if self._saved_credentials is None else "保存后将清除本机账号"
        else:
            prefix = "已保存账号" if credentials == self._saved_credentials else "待保存账号"
            text = f"{prefix}：{credentials.username}"
        self.account_label.setText(text)
        self.edit_account_button.setText("设置账号…" if credentials is None else "更换账号…")
        self.clear_account_button.setEnabled(
            not self._busy and (credentials is not None or bool(self._username))
        )

    def _edit_account(self) -> None:
        dialog = MatelabLoginDialog(self, username=self._username)
        try:
            if dialog.exec_() != QDialog.Accepted:
                return
            credentials = dialog.credentials()
            if credentials is not None:
                self._credentials = credentials
                self._username = credentials.username
                self._refresh_account()
        finally:
            dialog.deleteLater()

    def _clear_account(self) -> None:
        self._credentials = None
        self._username = ""
        self._refresh_account()

    def _on_controller_busy_changed(self, busy: bool) -> None:
        self._set_busy(bool(busy))

    def _on_controller_status(self, level: str, text: str) -> None:
        message = str(text or "")
        changed = getattr(self, "_status_source", "") != message
        self._set_status(message)
        if level and changed:
            self._notify(str(level), message)

    def _on_controller_credentials_changed(self) -> None:
        credentials = self._service.stored_matelab_credentials()
        self._set_saved_credentials(credentials)
        if credentials is None:
            username = self._service.stored_matelab_username()
            self._username = username
            self._saved_username = username
            self._refresh_account()

    def _on_check_completed(self, payload: Any) -> None:
        data = dict(payload or {})
        self.last_check_result = data
        if not data.get("ok"):
            message = str(data.get("message") or "检查更新失败。")
            self._set_status(f"检查更新失败：{message}")
            self._notify("warning", f"检查更新失败：{message}")
            return
        current = str(data.get("current_version") or self._service.app_version)
        latest = str(data.get("latest_version") or "")
        source_label = str(data.get("source_label") or "")
        if data.get("update_available"):
            message = (
                f"发现新版本 v{latest}（当前 v{current}，{data.get('flavor') or ''}）"
                + (f"，来源 {source_label}。" if source_label else "。")
            )
            self._set_status(message)
            self._notify("info", message)
        else:
            message = (
                f"已经是最新版本：当前 v{current}"
                + (f"；{source_label} 最新正式版 v{latest}。" if latest else "。")
            )
            self._set_status(message)
            self._notify("success", message)

    def _on_check_thread_finished(self) -> None:
        thread = self.sender()
        if thread is not self._check_thread:
            if thread is not None:
                thread.deleteLater()
            return
        self._check_thread = None
        self._set_busy(False)
        if thread is not None:
            thread.deleteLater()

    def shutdown(self) -> None:
        """设置页隐藏/关闭/外壳停用时的清理钩子：等待后台检查线程退出。"""
        self._set_active(False)
        thread = self._check_thread
        self._check_thread = None
        if thread is not None:
            try:
                if thread.isRunning():
                    thread.requestInterruption()
                    if not thread.wait(2000):
                        thread.terminate()
                        thread.wait(500)
                thread.deleteLater()
            except RuntimeError:
                pass
        self._set_busy(False)

    def apply_theme(self) -> None:
        self.setStyleSheet(
            f"QWidget#UpdateSettingsPage {{ background-color: {theme.BG_0}; }}"
            f" QLabel {{ color: {theme.TEXT_1}; background: transparent; }}"
            f" QGroupBox {{ color: {theme.TEXT_2}; border: 1px solid {theme.BORDER_HEX};"
            " border-radius: 8px; margin-top: 12px; padding: 16px 12px 12px; }"
            f" QGroupBox::title {{ subcontrol-origin: margin; left: 12px;"
            f" padding: 0 4px; background: {theme.BG_0}; }}"
            f" QLineEdit, QComboBox {{ color: {theme.TEXT_1}; background: {theme.BG_1};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: {theme.R_S}px;"
            " min-height: 30px; padding: 0 10px; }"
            f" QLineEdit:focus, QComboBox:focus {{ border-color: {theme.ACCENT}; }}"
            f" QComboBox QAbstractItemView {{ color: palette(text);"
            f" background: {theme.BG_2}; selection-background-color: {theme.ACCENT_SOFT};"
            " selection-color: palette(text); }"
        )
        if hasattr(self, "source_hint"):
            self.source_hint.setStyleSheet(f"color: {theme.TEXT_2};")
