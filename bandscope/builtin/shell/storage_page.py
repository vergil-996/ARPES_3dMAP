"""Storage management for the built-in shell. All disk mutations go through the kernel."""
from __future__ import annotations

import queue
import shutil
import threading
from pathlib import Path

from PyQt5.QtCore import Qt, QSignalBlocker, QTimer, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QHeaderView,
    QLabel, QLineEdit, QMessageBox, QPushButton, QTabWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from bandscope.core import i18n
from bandscope.ui import theme
from bandscope.ui.i18n import display_text


def _tr(source, **values):
    return i18n.tr(source, scope="builtin.shell", **values)


def _diagnostic(message):
    """A skipped file can have a literal name followed by a kernel diagnostic."""
    prefix, separator, detail = str(message).rpartition(" · ")
    if not separator:
        return display_text(str(message))
    if prefix == "缓存目录不可用":
        return _tr("缓存目录不可用 · {v1}", v1=display_text(detail))
    return prefix + separator + display_text(detail)


def _size(amount):
    value = float(amount)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{value:.0f} B" if unit == "B" else f"{value:.2f} {unit}"
        value /= 1024


def _button(label, slot, primary=False):
    button = QPushButton(label)
    button.setAutoDefault(False)
    button.setMinimumHeight(32)
    button.setCursor(Qt.PointingHandCursor)
    theme.style_push_button(button, "primary" if primary else "secondary")
    button.clicked.connect(slot)
    return button


def _text(message):
    label = QLabel(message)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _dynamic_label():
    label = _text("")
    # These fields may include paths. Rebuild only the surrounding prose.
    label.setProperty("i18nSkip", True)
    return label


def _table(*titles):
    table = QTreeWidget()
    table.source_titles = titles
    table.setHeaderLabels([_tr(title) for title in titles])
    table.setRootIsDecorated(False)
    table.setMinimumHeight(160)
    table.setUniformRowHeights(True)
    table.header().setStretchLastSection(False)
    table.header().setSectionResizeMode(QHeaderView.ResizeToContents)
    table.header().setSectionResizeMode(0, QHeaderView.Stretch)
    return table


def _confirm(parent, title, message):
    box = QMessageBox(QMessageBox.Question, _tr(title), message, QMessageBox.Yes | QMessageBox.Cancel, parent)
    box.setDefaultButton(QMessageBox.Cancel)
    box.setTextFormat(Qt.PlainText)
    return box.exec_() == QMessageBox.Yes


class CleanupPreview(QDialog):
    def __init__(self, rows, parent=None):
        super().__init__(parent)
        self.setWindowTitle("核对清理清单")
        self.resize(760, 450)
        layout = QVBoxLayout(self)
        layout.addWidget(_text("只删除已勾选的项目。旧版安装包和诊断日志默认保留，文件发生变化时会跳过。"))
        self.table = _table("文件名", "分类", "占用")
        self.table.setTextElideMode(Qt.ElideMiddle)
        layout.addWidget(self.table, 1)
        self.detail = _dynamic_label()
        layout.addWidget(self.detail)
        self.table.currentItemChanged.connect(self._detail)
        self._rows = []
        for row in rows:
            item = QTreeWidgetItem(self.table, [Path(row["path"]).name, row["group"], _size(row["size"])])
            item.setToolTip(0, row["path"])
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(0, Qt.Checked if row["selected"] else Qt.Unchecked)
            self._rows.append((item, row))
        self.summary = _dynamic_label()
        self.submit = _button("确认清理", self.accept, True)
        footer = QHBoxLayout()
        footer.addWidget(self.summary, 1)
        footer.addWidget(_button("取消", self.reject))
        footer.addWidget(self.submit)
        layout.addLayout(footer)
        self.table.itemChanged.connect(self._refresh)
        self.retranslate_ui()

    def _detail(self):
        item = self.table.currentItem()
        self.detail.setText(item.toolTip(0) if item else _tr("选择文件可查看完整路径。"))

    def retranslate_ui(self):
        with QSignalBlocker(self.table):
            self.table.setHeaderLabels([_tr(title) for title in self.table.source_titles])
            for item, row in self._rows:
                item.setText(1, _tr(row["group"]))
        self._detail()
        self._refresh()

    def _refresh(self):
        selected = [r for item, r in self._rows if item.checkState(0) == Qt.Checked]
        self.keys = [r["id"] for r in selected]
        self.summary.setText(_tr("选中 {v1} 项，预计释放 {v3}",
                                 v1=len(selected), v3=_size(sum(r['size'] for r in selected))))
        self.submit.setEnabled(bool(selected))


class StoragePage(QWidget):
    def __init__(self, service, parent=None):
        super().__init__(parent)
        self.setObjectName("StoragePage")
        self._service = service
        self._cancel = threading.Event()
        self._timer = QTimer(self)
        self._timer.setInterval(60)
        self._timer.timeout.connect(self._poll)
        self._started = False
        self._snapshot = {}
        self._history_items = []
        self._space_labels = []
        self._status_text = lambda: ""
        self._busy = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(10)
        heading = _text("存储管理")
        heading.setStyleSheet("font-size: 20px; font-weight: 600")
        layout.addWidget(heading)
        if not service:
            layout.addWidget(_text("当前运行环境没有启用存储管理。"))
            return
        self.content = QWidget()
        body = QVBoxLayout(self.content)
        body.setContentsMargins(0, 0, 0, 0)
        self.grid = QGridLayout()
        body.addLayout(self.grid)
        self._paths = service.locations()
        for i, (label, kind) in enumerate((("程序", "install"), ("用户数据", "data"), ("缓存", "cache"))):
            path = self._paths[kind]
            if not path:
                continue
            self.grid.addWidget(QLabel(label), i, 0)
            value = QLineEdit(path)
            value.setProperty("i18nSkip", True)
            value.setReadOnly(True)
            value.setCursorPosition(0)
            value.setToolTip(path)
            self.grid.addWidget(value, i, 1)
            try:
                free = _size(shutil.disk_usage(path).free) + " 可用"
            except OSError:
                free = "暂时不可用"
            free_label = QLabel(free)
            if free.endswith(" 可用"):
                free_label.setProperty("i18nSkip", True)
                self._space_labels.append((free_label, free[:-3]))
            self.grid.addWidget(free_label, i, 2)
            self.grid.addWidget(_button("打开", lambda _, p=path: self._open(p)), i, 3)
            if kind != "install" and self._paths["managed"]:
                self.grid.addWidget(_button("更改", lambda _, k=kind: self._move(k)), i, 4)
        self.grid.setColumnStretch(1, 1)
        self.note = _dynamic_label()
        body.addWidget(self.note)
        self.tabs = QTabWidget()
        summary = QWidget()
        pane = QVBoxLayout(summary)
        self.totals = _dynamic_label()
        pane.addWidget(self.totals)
        self.usage = _table("内容", "已占用", "可选清理")
        pane.addWidget(self.usage, 1)
        self.folder_hint = _dynamic_label()
        pane.addWidget(self.folder_hint)
        bar = QHBoxLayout()
        bar.addWidget(_button("刷新", self.refresh))
        bar.addStretch()
        self.by_group = _button("清理所选分类…", self._category)
        self.quick = _button("一键安全清理…", lambda: self._preview(), True)
        self.by_group.setEnabled(False)
        self.quick.setEnabled(False)
        self.usage.currentItemChanged.connect(self._selection)
        bar.addWidget(self.by_group)
        bar.addWidget(self.quick)
        pane.addLayout(bar)
        self.tabs.addTab(summary, "空间占用与清理")
        if self._paths["managed"]:
            self._history_tab()
        body.addWidget(self.tabs, 1)
        layout.addWidget(self.content, 1)
        footer = QHBoxLayout()
        self.status = _dynamic_label()
        footer.addWidget(self.status, 1)
        self.stop = _button("取消", lambda: self._cancel.set())
        self.stop.hide()
        footer.addWidget(self.stop)
        layout.addLayout(footer)
        self.retranslate_ui()

    def _location_note(self):
        info = self._paths
        if info["pending"]:
            self.note.setText(_tr("下次启动时切换到 {target}。请先保存工作并退出所有窗口。",
                                  target=info["pending"]["target"]))
            return
        elif info["verifying"]:
            message = "新位置等待正常启动验证，原目录已保留。"
        elif info["later"]:
            message = "正在沿用旧位置。点击用户数据旁的“更改”可迁移到安装目录。"
        elif not info["managed"]:
            message = "当前为源码或隔离运行。更改安装版存储位置请使用正式安装的程序。"
        else:
            message = "数据和缓存可分别更改。用户数据、迁移备份和已安装插件不参加缓存清理。"
        self.note.setText(_tr(message))

    def _history_tab(self):
        tab = QWidget()
        pane = QVBoxLayout(tab)
        self.locations = QComboBox()
        self.locations.setProperty("i18nSkip", True)
        self.locations.setMinimumContentsLength(15)
        self.locations.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.locations.currentIndexChanged.connect(self._reset_history)
        bar = QHBoxLayout()
        bar.addWidget(self.locations, 1)
        bar.addWidget(_button("打开", self._open_history))
        bar.addWidget(_button("核对差异", self._compare))
        pane.addLayout(bar)
        self.history = _table("旧文件", "状态", "占用")
        pane.addWidget(self.history, 1)
        bar = QHBoxLayout()
        self.copy = _button("另存勾选文件…", self._recover)
        self.remove = _button("移除已验证旧副本…", self._remove)
        self.copy.setEnabled(False)
        self.remove.setEnabled(False)
        bar.addStretch()
        bar.addWidget(self.copy)
        bar.addWidget(self.remove)
        pane.addLayout(bar)
        self.tabs.addTab(tab, "历史目录")

    def _open(self, path):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            self._set_status("无法打开该位置。")

    def _open_history(self):
        record = self.locations.currentData()
        if record:
            self._open(record["source"])

    def showEvent(self, event):
        super().showEvent(event)
        if self._service and not self._started and not self._busy:
            self._started = True
            self.refresh()

    def shutdown(self):
        self._started = False
        self._cancel.set()

    def _run(self, description, work, done, *, cancellable=False):
        if self._busy:
            return
        self._busy = True
        self.content.setEnabled(False)
        self.stop.setVisible(cancellable)
        self._set_status(description)
        self._cancel = threading.Event()
        self._done = done
        output = self._output = queue.SimpleQueue()

        def run():
            try:
                output.put((work(), None))
            except Exception as exc:
                output.put((None, str(exc) or type(exc).__name__))

        threading.Thread(target=run, name="BandScope-storage").start()
        self._timer.start()

    def _poll(self):
        if self._output.empty():
            return
        self._timer.stop()
        result, error = self._output.get()
        self.content.setEnabled(True)
        self.stop.hide()
        self._busy = False
        done, self._done = self._done, None
        if not self._started:
            if self.isVisible():
                self._started = True
                self.refresh()
            return
        if error:
            self._set_status(lambda: _diagnostic(error))
            return
        self._set_status("")
        done(result)

    def _set_status(self, text):
        self._status_text = text if callable(text) else lambda: _tr(text)
        self.status.setText(self._status_text())

    def retranslate_ui(self):
        if not self._service:
            return
        for label, amount in self._space_labels:
            label.setText(i18n.tr("可用空间 {amount}", amount=amount) if i18n.current_language() != "zh"
                          else amount + " 可用")
        self._location_note()
        self.status.setText(self._status_text())
        self.usage.setHeaderLabels([_tr(t) for t in self.usage.source_titles])
        for index in range(self.usage.topLevelItemCount()):
            item = self.usage.topLevelItem(index)
            item.setText(0, _tr(item.data(0, Qt.UserRole)))
        if self._snapshot:
            total = sum(self._snapshot["groups"].values())
            default = sum(r["size"] for r in self._snapshot["items"] if r["selected"])
            self.totals.setText(_tr("已统计 {v1}    ·    默认清理预计释放 {v3}", v1=_size(total), v3=_size(default)))
        else:
            self.totals.setText(_tr("点击刷新即可统计磁盘占用。"))
        self._selection()
        if self._paths["managed"]:
            self.history.setHeaderLabels([_tr(t) for t in self.history.source_titles])
            for index in range(self.history.topLevelItemCount()):
                item = self.history.topLevelItem(index)
                item.setText(1, _tr(item.data(1, Qt.UserRole)))
                item.setToolTip(0, item.text(0) + "\n" + _diagnostic(item.data(0, Qt.UserRole)))
            with QSignalBlocker(self.locations):
                self.locations.setPlaceholderText(_tr("暂无历史目录"))
                for index in range(self.locations.count()):
                    record = self.locations.itemData(index)
                    suffix = _tr("（位置失联或已变化）") if record.get("offline") else ""
                    self.locations.setItemText(index, record["source"] + suffix)

    def refresh(self, _checked=False, *, result=""):
        service = self._service
        self._run("正在核对各类文件…", lambda: (service.scan(self._cancel.is_set), service.history()),
                  lambda pair: self._display(*pair, result), cancellable=True)

    def _display(self, snapshot, history, message=""):
        self._snapshot = snapshot
        self.usage.clear()
        rows = snapshot["items"]
        groups = snapshot["groups"]
        for group, size in sorted(groups.items(), key=lambda p: -p[1]):
            possible = sum(r["size"] for r in rows if r["group"] == group)
            item = QTreeWidgetItem(self.usage, [group, _size(size), _size(possible) if possible else "—"])
            item.setData(0, Qt.UserRole, group)
            item.setToolTip(0, "\n".join(snapshot.get("locations", {}).get(group, ())))
        self.quick.setEnabled(bool(rows))
        if self._paths["managed"]:
            self.locations.clear()
            for record in history:
                self.locations.addItem(record["source"], record)
        skipped = snapshot["skipped"]
        def summary():
            result = message() if callable(message) else _tr(message)
            if skipped:
                result += _tr("  {v1} 项未计入。{v3}", v1=len(skipped), v3=_diagnostic(skipped[0]))
            return result
        self._set_status(summary)
        self.retranslate_ui()

    def _selection(self):
        item = self.usage.currentItem()
        group = item.data(0, Qt.UserRole) if item else None
        locations = self._snapshot.get("locations", {}).get(group, ())
        self.folder_hint.setText(locations[0] + (_tr(" 等位置") if len(locations) > 1 else "")
                                 if locations else _tr("选择分类查看存储位置。"))
        self.by_group.setEnabled(bool(item and any(r["group"] == group
                                                   for r in self._snapshot.get("items", ()))))

    def _category(self):
        item = self.usage.currentItem()
        if item:
            self._preview(item.data(0, Qt.UserRole))

    def _preview(self, group=None):
        rows = [row for row in self._snapshot["items"] if not group or row["group"] == group]
        preview = CleanupPreview(rows, self)
        if preview.exec_() == QDialog.Accepted and preview.keys:
            token = self._snapshot["preview"]
            self._run("正在逐项核对并清理…",
                      lambda: self._service.clean(token, preview.keys, self._cancel.is_set),
                      self._result, cancellable=True)

    def _result(self, receipt):
        skipped = receipt["skipped"]
        def result_text():
            text = _tr("已处理 {v1} 项，共 {v3}。跳过 {v5} 项。", v1=receipt["count"],
                       v3=_size(receipt["bytes"]), v5=len(skipped))
            return text + (" " + _diagnostic(skipped[0]) if skipped else "")
        if skipped:
            details = QMessageBox(QMessageBox.Information, _tr("部分项目已跳过"), result_text(), parent=self)
            details.setTextFormat(Qt.PlainText)
            details.setDetailedText("\n".join(map(_diagnostic, skipped)))
            details.exec_()
        self.refresh(result=result_text)

    def _move(self, kind):
        start = self._paths["default"] if kind == "data" else self._paths["install"]
        folder = QFileDialog.getExistingDirectory(self, _tr("选择独立的空目录"), start,
                                                  QFileDialog.ShowDirsOnly | QFileDialog.DontResolveSymlinks)
        if not folder:
            return

        def prepared(info):
            text = _tr("原位置　{v1}\n新位置　{v3}\n\n", v1=info["source"], v3=info["target"])
            if kind == "data":
                text += _tr("将复制 {v1} 个文件，共 {v3}。\n可用空间 {v5}。缓存和 {v7} 个其他文件留在原位置。\n"
                            "验证成功后再决定是否清理原件。", v1=info["files"], v3=_size(info["bytes"]),
                            v5=_size(info["free_bytes"]), v7=info["unknown_count"])
            else:
                text += _tr("新下载和临时工作文件将使用新位置。旧位置的下载和日志会保留。")
            if _confirm(self, "下次启动时更改位置？", text):
                self._run("正在保存选择…", lambda: self._service.schedule(kind, folder), queued)

        def queued(_):
            self._paths = self._service.locations()
            self._location_note()

        self._run("正在核对目标和可用空间…", lambda: self._service.prepare(kind, folder), prepared)

    def _reset_history(self):
        self.history.clear()
        self._history_items.clear()
        self.copy.setEnabled(False)
        self.remove.setEnabled(False)

    def _compare(self):
        record = self.locations.currentData()
        if record:
            self._run("正在核对文件内容…", lambda: self._service.compare(record["id"]), self._differences)

    def _differences(self, rows):
        self._reset_history()
        titles = {"identical": "已验证一致", "changed": "存在变化", "old_only": "仅旧目录",
                  "unknown": "无法核实", "removed": "已移除"}
        for row in rows:
            title = titles[row["status"]]
            item = QTreeWidgetItem(self.history, [row["relative"], _tr(title), _size(row["size"])])
            item.setData(0, Qt.UserRole, row["reason"])
            item.setData(1, Qt.UserRole, title)
            item.setToolTip(0, row["relative"] + "\n" + _diagnostic(row["reason"]))
            if row["recoverable"]:
                item.setCheckState(0, Qt.Unchecked)
                self._history_items.append((item, row["relative"]))
        self._removable = [row for row in rows if row["removable"]]
        self.copy.setEnabled(bool(self._history_items))
        self.remove.setEnabled(bool(self._removable))
        count, removable = len(rows), len(self._removable)
        self._set_status(lambda: _tr("共 {v1} 项，可单独移除 {v3} 份一致的旧副本。", v1=count, v3=removable))

    def _recover(self):
        key = self.locations.currentData()["id"]
        names = [name for item, name in self._history_items if item.checkState(0) == Qt.Checked]
        if not names:
            self._set_status("请勾选要找回的旧文件。")
            return
        folder = QFileDialog.getExistingDirectory(self, _tr("另存到独立目录（保留原件，不覆盖已有文件）"))
        if folder:
            self._run("正在另存文件…", lambda: self._service.recover(key, names, folder), self._result)

    def _remove(self):
        record = self.locations.currentData()
        amount = _size(sum(r["size"] for r in self._removable))
        if _confirm(self, "移除旧副本？",
                    _tr("{v0}\n将复核并移除全部 {v2} 份一致的旧副本，最多释放 {v4}。"
                        "勾选框仅用于另存。已变化的文件保留。",
                        v0=record["source"], v2=len(self._removable), v4=amount)):
            self._run("正在复核旧副本…", lambda: self._service.remove_verified(record["id"]), self._result)
