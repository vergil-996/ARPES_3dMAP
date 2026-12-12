"""Modeless, per-window assistant and external-client grant controls."""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
from pathlib import Path

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QListWidget, QListWidgetItem, QMessageBox, QPlainTextEdit,
    QPushButton, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from bandscope.agent.credentials import ProfileStore
from bandscope.agent.deepseek import ENDPOINT, MODEL, Settings, Turn
from bandscope.agent.tools import Rejected
from bandscope.app.agent_operations import AgentSession
from bandscope.app.mcp_bridge import WindowBridge
from bandscope.ui import theme


_HINTS = {
    "view_limit": "已打开六个视图。关闭一格后即可继续，原页面仍保留。",
    "view_not_open": "此页面当前没有打开的视图。",
    "inactive_source": "请先切换到目标数据源。",
    "invalid_value": "控件参数超出范围或格式不正确。",
    "unknown_control": "控件已失效，请重新查询当前页面。",
    "render_pending": "请等待当前页面计算完成。",
    "protected_page": "不能通过助手删除来源主页或受保护的页面。",
    "stale_target": "来源或选区已经改变。请核对页面后重新发起分析。",
    "declined": "你已拒绝本次操作。",
    "not_authorized": "请核对可见来源及导出目录。",
    "no_selections": "请先在来源页框选区域。",
    "file_exists": "该文件已存在，请选择新文件名。",
    "step_limit": "已达到单轮请求上限。",
    "repeated_operation": "模型重复请求相同操作，已阻止重复执行。",
    "budget_exceeded": "已达到时间或用量上限。",
    "missing_key": "请填写 API 密钥。",
    "invalid_key": "请检查密钥，不能包含换行或非 ASCII 字符。",
    "profile_too_large": "配置过长，无法保存到 Windows 凭据管理器。",
    "profile_unavailable": "无法读取已保存的凭据，请检查 Windows 凭据管理器或手动填写密钥。",
    "profile_changed": "已保存的配置发生变化，请重新打开助手。",
    "invalid_service": "请填写 HTTPS 或本机服务地址及模型名。",
    "HTTP 401": "服务拒绝了密钥，请重新填写。",
    "HTTP 402": "请检查模型服务账户余额。",
    "HTTP 429": "服务请求过于频繁，请稍后重试。",
}


def _button(title, callback):
    button = QPushButton(title)
    button.setAutoDefault(False)
    button.clicked.connect(callback)
    return button


def _row(*widgets):
    row = QHBoxLayout()
    for widget in widgets:
        row.addWidget(widget)
    return row


def _note(text):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.PlainText)
    return label


def _request(turn, replies):
    try:
        replies.put((turn.request(), None))
    except Rejected as exc:
        replies.put((None, exc.code))
    except Exception:
        replies.put((None, "服务不可达、超时或响应无效"))


class AgentDialog(QDialog):
    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("BandScope · 分析助手")
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint)
        self.resize(540, 620)
        self.host = window
        self.profile_store = ProfileStore()
        self._saved_endpoint = None
        self._restore_on_open = True
        self.session = self.turn = self.replies = None
        self.history = []
        self.records = []
        self.directory = None
        self.bridge = WindowBridge(self, self._pair, self._report)
        self.timer = QTimer(self, interval=80)
        self.timer.timeout.connect(self._poll)
        outer = QVBoxLayout(self)
        self.tabs = QTabWidget()
        outer.addWidget(self.tabs)
        chat, grants, mcp = QWidget(), QWidget(), QWidget()
        self.tabs.addTab(chat, "分析")
        self.tabs.addTab(grants, "模型与授权")
        self.tabs.addTab(mcp, "外部 MCP")
        layout = QVBoxLayout(chat)
        self.status = _note("")
        layout.addWidget(self.status)
        self.transcript = QPlainTextEdit()
        self.transcript.setReadOnly(True)
        self.transcript.setPlaceholderText(
            "可以让助手新建视图、切片、调整色带和相机、操作控件，或对选区做分析。\n\n"
            "下方快捷按钮只填写问题。发送后可查看每一步的参数和结果。")
        self.transcript.setMaximumBlockCount(1200)
        layout.addWidget(self.transcript)
        self.details = QCheckBox("显示工具参数与返回摘要")
        self.details.toggled.connect(self._show_details)
        layout.addWidget(self.details)
        self.inspector = QPlainTextEdit()
        self.inspector.setReadOnly(True)
        self.inspector.setMaximumHeight(150)
        self.inspector.hide()
        layout.addWidget(self.inspector)
        layout.addLayout(_row(
            _button("新建视图", lambda: self.prompt.setPlainText("新建一个当前页的独立视图，保留原视图。")),
            _button("试算 EDC", lambda: self.prompt.setPlainText("用当前页全部选区试算 EDC，不建页。")),
            _button("建页并导出", lambda: self.prompt.setPlainText(
                "用当前页全部选区生成 EDC 结果页，导出 CSV 和 PDF，保持当前焦点。"))))
        self.prompt = QPlainTextEdit()
        self.prompt.setMaximumHeight(92)
        self.prompt.setPlaceholderText("例如：新建一个独立视图，把新图的色带改成 inferno，保留原图。")
        layout.addWidget(self.prompt)
        self.go = _button("发送", self.start)
        theme.style_push_button(self.go, "primary")
        self.pause = _button("暂停", self._pause)
        self.stop = _button("停止", self.cancel)
        self.clear = _button("新对话", self._clear)
        layout.addLayout(_row(self.clear, self.pause, self.stop, self.go))

        layout = QVBoxLayout(grants)
        form = QFormLayout()
        self.endpoint = QLineEdit(ENDPOINT)
        self.model = QLineEdit(MODEL)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.key.setPlaceholderText("输入后点击保存，下次自动使用")
        self.endpoint.textChanged.connect(self.key.clear)
        self.save_api = _button("保存配置", self._save_profile)
        self.forget_api = _button("删除已保存配置", self._forget_profile)
        self.forget_api.setEnabled(False)
        self.mode = QComboBox()
        for title, value in (("辅助 · 每步确认", "assist"), ("半自主 · 导出前确认", "semi"),
                             ("高自主 · 授权目录内自动新建文件", "auto")):
            self.mode.addItem(title, value)
        self.mode.setCurrentIndex(1)
        self.steps = QSpinBox()
        self.steps.setRange(1, 30)
        self.steps.setValue(12)
        self.chat_only = QCheckBox("仅问答，不发送工作区或工具")
        form.addRow("API 根地址", self.endpoint)
        form.addRow("模型", self.model)
        form.addRow("密钥", self.key)
        form.addRow("", _row(self.save_api, self.forget_api))
        form.addRow("权限", self.mode)
        form.addRow("单轮请求上限", self.steps)
        form.addRow(self.chat_only)
        layout.addLayout(form)
        self.notice = _note("")
        layout.addWidget(self.notice)
        layout.addWidget(_note("DeepSeek 默认使用 deepseek-flash · max。可读取授权源的轴、选区、控件与计算摘要，"
                               "操作当前窗口。删除页面、调用插件或操作标定弹窗需确认。"
                               "每轮最多 5 分钟、累计 64000 tokens 后停止。"))
        layout.addLayout(_row(QLabel("可见数据源"), _button("刷新列表", self.refresh_sources)))
        self.sources = QListWidget()
        layout.addWidget(self.sources)
        self.folder = _note("未授权导出")
        layout.addWidget(self.folder)
        back = _button("返回分析", lambda: self.tabs.setCurrentIndex(0))
        theme.style_push_button(back, "primary")
        layout.addLayout(_row(_button("选择导出目录", self._folder),
                              _button("撤销目录", lambda: self._set_folder(None)),
                              back))
        layout = QVBoxLayout(mcp)
        layout.addWidget(_note("仅连接本机当前窗口。先在“模型与授权”勾选来源，选好目录后启用。"
                               "复制下方配置到外部客户端，首次连接须在此窗口确认。配置只在本次启用期间有效。"))
        self.config = QPlainTextEdit()
        self.config.setReadOnly(True)
        self.config.setPlaceholderText("连接已关闭")
        layout.addWidget(self.config)
        self.external = _note("未启用")
        layout.addWidget(self.external)
        layout.addLayout(_row(_button("启用 / 重新配对", self._enable),
                              _button("复制配置", self._copy_config),
                              _button("撤销连接", self._disconnect)))
        self.refresh_sources()
        self.sources.itemChanged.connect(self._changed)
        self.mode.currentIndexChanged.connect(self._changed)
        self.model.textChanged.connect(self._changed)
        self.endpoint.textChanged.connect(self._changed)
        self.endpoint.textChanged.connect(self._profile_status)
        self.key.textChanged.connect(self._changed)
        self.chat_only.toggled.connect(self._changed)
        self._running(False)
        self.tabs.setCurrentIndex(1)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._restore_on_open:
            return
        self._restore_on_open = False
        self._saved_endpoint = None
        self.notice.clear()
        try:
            saved = self.profile_store.load()
        except OSError:
            self.notice.setText(_HINTS["profile_unavailable"])
            self.tabs.setCurrentIndex(1)
        else:
            if saved:
                self._saved_endpoint = saved.endpoint
                self.endpoint.setText(saved.endpoint)
                self.model.setText(saved.model)
            self.tabs.setCurrentIndex(0 if saved else 1)
        self._profile_status()

    def _profile_status(self):
        matches = self._saved_endpoint == self.endpoint.text().strip()
        self.forget_api.setEnabled(matches)
        self.key.setPlaceholderText("已保存 · 留空沿用，输入新密钥后保存可更换" if matches
                                    else "输入后点击保存，下次自动使用")

    def _settings(self):
        endpoint = self.endpoint.text().strip()
        key = self.key.text().strip()
        # Never put a saved secret back into a widget. Re-read it so deletion
        # or rotation in another window takes effect on the next request.
        if not key and self._saved_endpoint == endpoint:
            try:
                saved = self.profile_store.load()
            except OSError:
                raise Rejected("profile_unavailable") from None
            if not saved or saved.endpoint != endpoint:
                self._saved_endpoint = None
                self._profile_status()
                raise Rejected("profile_changed")
            key = saved.key
        settings = Settings(key, endpoint, self.model.text().strip())
        settings.url()
        return settings

    def _save_profile(self):
        try:
            settings = self._settings()
            if not settings.key:
                raise Rejected("missing_key")
            if self._saved_endpoint and settings.endpoint != self._saved_endpoint:
                if not self._confirm("保存到新地址将替换原服务的配置和密钥。继续保存？"):
                    return
            self.profile_store.save(settings)
        except Rejected as exc:
            self.notice.setText(_HINTS.get(exc.code, "请检查 API 配置。"))
            return
        except (OSError, ValueError):
            self.notice.setText("保存失败，请检查服务地址和 Windows 凭据管理器。未写入明文设置。")
            return
        self._saved_endpoint = settings.endpoint
        self.key.clear()
        self._profile_status()
        self.notice.setText("API 配置已保存到本机 Windows 凭据管理器，下次自动使用。")

    def _forget_profile(self):
        if not self._confirm("从本机删除已保存的 API 配置和密钥？这不会注销服务商的密钥。"):
            return
        try:
            current = self.profile_store.load()
            if current and current.endpoint != self._saved_endpoint:
                self.notice.setText(_HINTS["profile_changed"])
                return
            self.profile_store.delete()
        except OSError:
            self.notice.setText("删除失败，请检查 Windows 凭据管理器。")
            return
        self._saved_endpoint = None
        self.key.clear()
        self._profile_status()
        self._changed()
        self.notice.setText("已删除本机保存的 API 配置。")

    def refresh_sources(self):
        selected = self._selected()
        self.sources.blockSignals(True)
        self.sources.clear()
        for source in self.host.source_manager:
            item = QListWidgetItem(f"{source.alias}  ·  {source.session_id[:8]}")
            item.setData(Qt.UserRole, source.session_id)
            checked = (source.session_id in selected if selected else
                       source.session_id == self.host.source_manager.active_id)
            item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
            self.sources.addItem(item)
        self.sources.blockSignals(False)
        if selected != self._selected():
            self._changed()

    def _selected(self):
        return tuple(self.sources.item(i).data(Qt.UserRole) for i in range(self.sources.count())
                     if self.sources.item(i).checkState() == Qt.Checked)

    def _folder(self):
        path = QFileDialog.getExistingDirectory(self, "授权新建 CSV 和 PDF")
        if path:
            self._set_folder(path)

    def _set_folder(self, path):
        self.directory = path
        self.folder.setText(path or "未授权导出")
        self._changed()

    def _changed(self):
        self.notice.clear()
        self.cancel()
        self._disconnect()
        self.history.clear()
        self._status()

    def _source_names(self):
        return "、".join(s.alias for s in self.host.source_manager if s.session_id in self._selected())

    def _status(self):
        model = self.model.text() + (" · max" if self.endpoint.text() == ENDPOINT else "")
        self.status.setText(f"{model}   ·   {self.mode.currentText()}   ·   "
                            f"{len(self._selected())} 个来源   ·   "
                            + ("可导出" if self.directory else "未授权导出"))
        self.status.setToolTip(self._source_names())

    def _confirm(self, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("BandScope · 确认授权")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        dialog.setDefaultButton(QMessageBox.No)
        return dialog.exec_() == QMessageBox.Yes

    def _grant(self, actor):
        def confirm(name, args):
            return self._confirm(f"{actor} 请求 {name}\n{json.dumps(args, ensure_ascii=False)}\n"
                                 + (str(self.directory) if name == "export_1d" else ""))
        return AgentSession(self.host, self._selected(), self.directory,
                            mode=self.mode.currentData(), confirm=confirm)

    def _enable(self):
        if not self._selected():
            self.external.setText("请先勾选要授权的数据源。")
            return
        try:
            name = self.bridge.open()
        except OSError:
            self.external.setText("无法启用本机连接。")
            return
        args = ["--agent-mcp", name]
        if not getattr(sys, "frozen", False):
            args.insert(0, str(Path(__file__).resolve().parents[2] / "start.py"))
        config = {"mcpServers": {"bandscope": {"command": sys.executable, "args": args}}}
        self.config.setPlainText(json.dumps(config, indent=2, ensure_ascii=False))
        self.external.setText("等待本机客户端连接。请勿分享此临时配置。")

    def _copy_config(self):
        if self.config.toPlainText():
            QApplication.clipboard().setText(self.config.toPlainText())

    def _pair(self, client):
        if not self._confirm(f"允许本机客户端（自报名称 {client}）访问以下数据源？\n{self._source_names()}"
                             f"\n{self.mode.currentText()}\n导出目录 {self.directory or '无'}\n"
                             "对方可能将返回的摘要发往外部模型。"):
            return None
        try:
            grant = self._grant("外部 MCP")
        except OSError:
            return None
        self.external.setText(f"已授权 {client}。切换授权设置或关闭助手会断开。")
        self.bridge.socket.disconnected.connect(self._disconnected)
        return grant

    def _disconnected(self):
        self.external.setText("客户端已断开，重新连接需确认。")

    def _disconnect(self):
        self.bridge.stop()
        self.config.clear()
        self.external.setText("未启用")

    def _running(self, running):
        self.go.setEnabled(not running)
        self.clear.setEnabled(not running)
        self.pause.setEnabled(running)
        self.stop.setEnabled(running)
        self.tabs.widget(1).setEnabled(not running)
        self.pause.setText("暂停")
        self._status()

    def _clear(self):
        self.transcript.clear()
        self.history.clear()
        self.records.clear()
        self.inspector.clear()

    def start(self):
        prompt = self.prompt.toPlainText().strip()
        if self.turn or not prompt:
            return
        try:
            settings = self._settings()
            if settings.key and settings.key in prompt:
                raise Rejected("请勿在提问中发送密钥")
            if settings.endpoint != ENDPOINT and not self._confirm(
                    "将向以下服务发送请求和配置的密钥\n" + settings.endpoint):
                return
            self.session = self._grant("内置助手")
            focus = None
            if not self.chat_only.isChecked() and self.host.source_manager.active_id in self._selected():
                focus = {"source_id": self.host.source_manager.active_id,
                         "page_id": self.host.left_workspace.current_page_id}
            self.turn = Turn(settings, {} if self.chat_only.isChecked() else self.session.available(),
                             prompt, focus=focus, history=self.history[-6:], steps=self.steps.value())
        except (Rejected, OSError, ValueError) as exc:
            code = getattr(exc, "code", "请检查模型地址和输出目录。")
            self.notice.setText(_HINTS.get(code, code))
            self.tabs.setCurrentIndex(1)
            self.key.setFocus()
            return
        self._running(True)
        self.session.cancelled = lambda: self.turn is None or time.monotonic() >= self.turn.deadline
        self.prompt.clear()
        self.transcript.appendPlainText("你  ·  " + prompt)
        self.history.append({"role": "user", "content": prompt})
        self.timer.start()

    def _show_details(self):
        self.inspector.setVisible(self.details.isChecked())
        if self.details.isChecked():
            self.inspector.setPlainText(json.dumps(self.records, ensure_ascii=False, indent=2))
            self.inspector.verticalScrollBar().setValue(self.inspector.verticalScrollBar().maximum())

    def _report(self, name, args, data):
        self.records.append({"action": name, "arguments": args, "result": data})
        self.records = self.records[-100:]
        self._show_details()
        if not data["ok"]:
            text = "× " + _HINTS.get(data["error_code"], data["error_code"])
        elif name == "get_workspace":
            text = f"已读取 {len(data['sources'])} 个数据源"
        elif name == "describe_page":
            text = f"{data['kind']} · {len(data['selection_ids'])} 个选区"
        elif name == "run_selection_edc":
            suffix = "已建页" if data["result_page_id"] else "试算完成"
            text = f"{len(data['curves'])} 条曲线 · {suffix}"
        elif name == "export_1d":
            text = "已保存 " + data["filename"]
        else:
            text = data.get("summary", "已执行")
        self.transcript.appendPlainText(f"  {name}   ·   {text}")

    def _poll(self):
        turn = self.turn
        if not turn:
            return
        try:
            turn.check()
            if turn.pending:
                self.timer.stop()
                name, args, data = turn.execute_next(self.session)
                if self.turn is not turn:
                    return
                self._report(name, args, data)
                if data.get("error_code") in ("declined", "stale_target", "revoked", "not_authorized"):
                    raise Rejected(data["error_code"])
                self.timer.start()
            elif self.replies is None:
                self.status.setText(f"{turn.settings.model} · 等待响应 · 已使用 {turn.tokens} tokens")
                self.replies = queue.Queue()
                threading.Thread(target=_request, args=(turn, self.replies), daemon=True).start()
            elif not self.replies.empty():
                response, error = self.replies.get_nowait()
                self.replies = None
                if error:
                    raise Rejected(error)
                answer = turn.receive(response)
                if answer is not None:
                    self.history.append({"role": "assistant", "content": answer})
                    self.transcript.appendPlainText(f"助手 · {turn.tokens} tokens\n{answer}\n")
                    self._finish()
        except (Rejected, TypeError, ValueError, AttributeError, KeyError, IndexError, RecursionError) as exc:
            code = getattr(exc, "code", "响应格式错误")
            self.transcript.appendPlainText("已停止 · " + _HINTS.get(code, code))
            self._finish()

    def _pause(self):
        if self.timer.isActive():
            self.timer.stop()
            self.pause.setText("继续")
            self.status.setText("已暂停后续操作，已发出的请求仍可能计费。")
        else:
            self.pause.setText("暂停")
            self.timer.start()

    def _finish(self):
        self.timer.stop()
        if self.session:
            self.session.revoke()
        self.turn = self.session = self.replies = None
        self._running(False)

    def cancel(self):
        if self.turn:
            self.transcript.appendPlainText("已停止后续操作，已发出的请求仍可能计费。")
        self._finish()

    def done(self, code):
        self.cancel()
        self._disconnect()
        self.key.clear()
        self._clear()
        self.prompt.clear()
        self._restore_on_open = True
        super().done(code)
