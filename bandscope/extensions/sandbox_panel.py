"""Plugin manager's trusted development tab. No registry or catalog operations."""
from pathlib import Path

from PyQt5.QtCore import QSettings, Qt, QTimer, QUrl
from PyQt5.QtGui import QDesktopServices, QColor
from PyQt5.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox,
    QPlainTextEdit, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from bandscope.extensions.api import PluginError
from bandscope.extensions.sandbox import TrustDeclined
from bandscope.ui import theme


class SandboxPanel(QWidget):
    DIRECTORY_KEY = "plugins/last_development_directory"

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.session = owner.session
        self.manager = owner.manager
        self._busy = False
        self._timer = QTimer(self)
        self._timer.setInterval(250)
        self._timer.timeout.connect(self.refresh)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 12, 0, 0)
        layout.setSpacing(10)
        heading = QHBoxLayout()
        label = QLabel("本窗口的开发插件")
        label.setStyleSheet("font-weight: 600; font-size: 13px;")
        heading.addWidget(label)
        heading.addStretch()
        self.load_button = owner._button("从文件夹加载…", "primary", self.choose_directory)
        heading.addWidget(self.load_button)
        layout.addLayout(heading)
        warning = QLabel("仅加载你审阅并信任的代码。Python 源码将在 BandScope 进程内运行，"
                         "拥有当前用户的权限。关闭主窗口后失效，不会自动安装。")
        warning.setWordWrap(True)
        layout.addWidget(warning)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["名称", "版本", "状态"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(34)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.itemSelectionChanged.connect(self._selection)
        layout.addWidget(self.table, 1)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setFixedHeight(78)
        self.apply_theme()
        layout.addWidget(self.details)
        actions = QHBoxLayout()
        self.open_button = owner._button("打开目录", "secondary", self.open_directory)
        self.settings_button = owner._button("设置", "secondary", self.open_settings)
        self.reload_button = owner._button("重载", "primary", lambda: self._run("reload"))
        self.unload_button = owner._button("卸载", "danger", lambda: self._run("unload"))
        for button in (self.open_button, self.settings_button, self.reload_button, self.unload_button):
            actions.addWidget(button)
        layout.addLayout(actions)

    def apply_theme(self):
        self.details.setStyleSheet(f"background: {theme.BG_2}; color: {theme.TEXT_2};"
                                   f"border: 1px solid {theme.BORDER_HEX}; border-radius: 6px; padding: 5px;")

    def selected(self):
        item = self.table.item(self.table.currentRow(), 0)
        record = self.manager.record(item.data(Qt.UserRole)) if item else None
        return record if getattr(record, "origin", None) == "sandbox" else None

    def _status(self, record):
        state, reason = self.session.plugin_lifecycle(record.plugin_id)
        if state == "replacing":
            return "等待任务结束", reason, theme.WARNING, True
        if state == "exiting":
            return "等待超时", self.session.errors().get(record.plugin_id, reason), theme.WARNING, True
        if state == "not_running":
            return "未运行", reason, theme.DANGER, False
        return "运行中（仅本次会话）", "保存源码修改后，点击「重载」应用新版本。", theme.TEXT_1, False

    def refresh(self, select=None):
        previous = self.selected()
        key = select or (previous.plugin_id if previous else None)
        records = [r for r in self.manager.plugins() if getattr(r, "origin", "") == "sandbox"]
        waiting = False
        self.table.blockSignals(True)
        try:
            self.table.setRowCount(len(records))
            selected = 0
            for row, record in enumerate(records):
                status, reason, color, busy = self._status(record)
                waiting |= busy
                if record.plugin_id == key:
                    selected = row
                for column, value in enumerate((record.manifest.name, record.version, status)):
                    item = QTableWidgetItem(value)
                    item.setData(Qt.UserRole, record.plugin_id)
                    item.setToolTip(reason if column == 2 else value)
                    if column == 2 and color != theme.TEXT_1:
                        item.setForeground(QColor(color))
                    self.table.setItem(row, column, item)
            if records:
                self.table.setCurrentCell(selected, 0)
        finally:
            self.table.blockSignals(False)
        self._selection()
        if waiting and self.isVisible():
            self._timer.start()
        else:
            self._timer.stop()

    def _selection(self):
        record = self.selected()
        active = False
        if record is None:
            self.details.setPlainText("选择包含 plugin.json 的文件夹。修改源码后可在这里重载，"
                                      "卸载只结束本次试用，保留磁盘文件和已生成的数值结果。")
            self.settings_button.hide()
        else:
            status, reason, _, busy = self._status(record)
            active = not busy and not self._busy
            self.details.setPlainText(f"{record.plugin_id}  ·  {status}\n{record.source_dir}\n{reason}")
            show, enable, why = self.owner._settings_entry_state(record)
            self.settings_button.setVisible(show)
            self.settings_button.setEnabled(active and enable)
            self.settings_button.setToolTip(why)
        self.load_button.setEnabled(not self._busy)
        self.open_button.setEnabled(bool(record))
        self.reload_button.setEnabled(active)
        self.unload_button.setEnabled(active)

    def confirm(self, revision):
        info = revision.manifest
        dialog = QMessageBox(self)
        dialog.setWindowTitle("确认运行可信源码")
        dialog.setIcon(QMessageBox.Warning)
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(f"运行「{info.name}」 {info.version}（{info.plugin_id}）？")
        dialog.setInformativeText(
            f"{revision.directory}\n修订 {revision.digest[:16]}\n\n"
            "这会在 BandScope 进程内直接运行 Python 代码，可访问你的文件和网络。"
            "请先审阅本次修改。重载时旧实例会退出，若新版启动失败，需修复后重新加载。")
        dialog.setDetailedText(f"SHA-256\n{revision.digest}\n\n声明能力\n" + "\n".join(info.capabilities))
        allow = dialog.addButton("信任并运行", QMessageBox.AcceptRole)
        cancel = dialog.addButton("取消", QMessageBox.RejectRole)
        dialog.setDefaultButton(cancel)
        try:
            dialog.exec_()
            return dialog.clickedButton() is allow
        finally:
            dialog.deleteLater()

    def choose_directory(self):
        settings = QSettings("ARPES", "ARPES_3dMAP")
        directory = QFileDialog.getExistingDirectory(
            self, "选择包含 plugin.json 的插件目录", str(settings.value(self.DIRECTORY_KEY, "")))
        if directory:
            settings.setValue(self.DIRECTORY_KEY, directory)
            self._run("load", directory)

    def open_directory(self):
        record = self.selected()
        if record and Path(record.source_dir).is_dir():
            QDesktopServices.openUrl(QUrl.fromLocalFile(record.source_dir))

    def open_settings(self):
        record = self.selected()
        if record:
            self.owner.open_plugin_settings(record.plugin_id)

    def _run(self, action, directory=None):
        record = self.selected()
        if self._busy or (action != "load" and not record):
            return
        self._busy = True
        self._selection()
        select = None
        try:
            if action == "load":
                result = self.session.load_sandbox_plugin(directory, confirm=self.confirm)
            elif action == "reload":
                result = self.session.reload_plugin(record.plugin_id, confirm=self.confirm)
            else:
                result = self.session.unload_plugin(record.plugin_id)
            select = result.plugin_id
            if result.state in ("rejected", "failed"):
                self.owner._report("开发插件未运行", result.message)
        except TrustDeclined:
            return
        except PluginError as exc:
            self.owner._report("操作未完成", str(exc))
        finally:
            self._busy = False
            self.refresh(select=select)

    def showEvent(self, event):
        self.refresh()
        super().showEvent(event)

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)
