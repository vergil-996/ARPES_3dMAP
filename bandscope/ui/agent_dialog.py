"""Modeless agent chat: session history on the left, the conversation in the middle,
tool calls in a collapsible panel on the right.
"""
from __future__ import annotations

import json
import queue
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlsplit

from PyQt5.QtCore import QEventLoop, QPoint, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QApplication, QComboBox, QDialog, QFrame, QHBoxLayout, QInputDialog, QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QScrollArea, QVBoxLayout,
    QWidget,
)

from bandscope.agent.deepseek import ENDPOINT, Turn, list_models
from bandscope.agent.sessions import Session, auto_title, clean_history, tool_entry
from bandscope.agent.tools import Rejected
from bandscope.app.agent_operations import AgentSession
from bandscope.app.mcp_bridge import WindowBridge
from bandscope.ui import theme
from bandscope.ui.agent_common import (
    _Approval, _Fold, _HINTS, _Markdown, _Prompt, _bubble, _button, _icon_button, _line, _mono,
    _note, _request, format_tokens,
)
from bandscope.ui.ui_controls import ChevronComboBox


class _SessionList(QListWidget):
    """Session titles are as wide as the list, so long ones elide instead of scrolling sideways."""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.viewport().width()
        changed = False
        for row in range(self.count()):
            item = self.item(row)
            if item.sizeHint().width() != width:
                item.setSizeHint(QSize(width, 32))
                changed = True
        if changed:
            self.scheduleDelayedItemsLayout()


class AgentDialog(QDialog):
    delta = pyqtSignal(str, str)
    compacted = pyqtSignal(int, bool)
    models_ready = pyqtSignal(str, list)
    models_failed = pyqtSignal(str, str)
    external_changed = pyqtSignal()

    def __init__(self, window):
        super().__init__(window)
        self.setWindowTitle("BandScope Agent")
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint)
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry().width() if screen is not None else 1280
        self.resize(min(1180, max(820, available - 80)), 760)
        self.host = window
        self.config = window.agent_config
        self._pending = self._card = None
        self._reply = self._thought = None
        self._live = []
        self._dirty = []
        self._follow = True
        self._all = []
        self._tool_items = {}
        self._external_text = "未启用"
        self._external_config = ""
        self.turn = self.session = self.replies = None
        self.current = None
        self.sources = set()
        self.bridge = WindowBridge(
            self, self._pair, lambda name, args, data: self._report(name, args, data, "mcp"))
        self.timer = QTimer(self, interval=80)
        self.timer.timeout.connect(self._poll)
        self.delta.connect(self._on_delta)
        self.compacted.connect(self._on_compacted)
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config.changed.connect(self._config_changed)
        self._build()
        self.refresh_sources()
        self._reload_sessions()
        self._config_changed()
        self._running(False)

    # -------------------------------------------------------------------- layout

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._sidebar())
        body.addWidget(self._chat_column(), 1)
        self.tool_panel = self._tool_panel()
        body.addWidget(self.tool_panel)
        outer.addLayout(body)

    def _sidebar(self):
        side = QFrame()
        side.setObjectName("agentSidebar")
        side.setFixedWidth(236)
        side.setStyleSheet(f"QFrame#agentSidebar {{ background: {theme.BG_2};"
                           f" border-right: 1px solid {theme.BORDER_HEX}; }}")
        layout = QVBoxLayout(side)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        self.fresh = _button("新建会话", self._new_session, "primary")
        theme.set_button_icon(self.fresh, "ic_fluent_add_regular", 16, on_accent=True)
        self.search = QLineEdit()
        self.search.setPlaceholderText("搜索会话")
        self.search.setClearButtonEnabled(True)
        self.search.setStyleSheet(theme.value_input_qss())
        self.sessions = _SessionList()
        self.sessions.setFrameShape(QFrame.NoFrame)
        self.sessions.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sessions.setAccessibleName("会话历史")
        self.sessions.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; }}"
            f"QListWidget::item {{ padding: 6px 8px; border-radius: {theme.R_M}px; color: {theme.TEXT_1}; }}"
            f"QListWidget::item:hover {{ background: {theme.BG_3}; }}"
            f"QListWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}")
        row = QHBoxLayout()
        row.setSpacing(6)
        self.rename = _button("重命名", self._rename_session, "quiet")
        self.remove = _button("删除", self._delete_session, "quiet")
        row.addWidget(self.rename)
        row.addWidget(self.remove)
        row.addStretch(1)
        layout.addWidget(self.fresh)
        layout.addWidget(self.search)
        layout.addWidget(self.sessions, 1)
        layout.addLayout(row)
        self.search.textChanged.connect(self._render_sessions)
        self.sessions.currentItemChanged.connect(self._session_selected)
        return side

    def _chat_column(self):
        page = QWidget()
        page.setMinimumWidth(520)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)
        head = QHBoxLayout()
        head.addStretch(1)
        self.tools_toggle = _button("工具调用", self._toggle_tools, "quiet")
        self.gear = _icon_button("ic_fluent_settings_regular", "Agent 设置", self._open_settings)
        head.addWidget(self.tools_toggle)
        head.addWidget(self.gear)
        layout.addLayout(head)

        self.hint = _note("")
        self.hint.setAlignment(Qt.AlignCenter)
        self.hint.setFixedWidth(440)
        self.busy = _line("正在思考…")
        self.busy.hide()
        self.feed = QWidget()
        self.feed_layout = QVBoxLayout(self.feed)
        self.feed_layout.setContentsMargins(4, 4, 4, 4)
        self.feed_layout.setSpacing(10)
        self.feed_layout.addWidget(self.hint, 0, Qt.AlignHCenter)
        self.feed_layout.addStretch(1)
        self.feed_layout.addWidget(self.busy)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.feed)
        self.scroll.verticalScrollBar().rangeChanged.connect(self._follow_range)
        self.scroll.verticalScrollBar().valueChanged.connect(self._follow_value)
        layout.addWidget(self.scroll, 1)

        composer = QFrame()
        composer.setObjectName("composer")
        composer.setStyleSheet(
            f"QFrame#composer {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        box = QVBoxLayout(composer)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(6)
        self.prompt = _Prompt()
        self.prompt.setPlaceholderText("问点什么…  Enter 发送，Shift+Enter 换行")
        self.prompt.setMinimumHeight(48)
        self.prompt.setMaximumHeight(132)
        self.prompt.setStyleSheet(
            "QPlainTextEdit { background: transparent; border: none; padding: 2px 4px; }")
        self.prompt.submitted.connect(self.start)
        box.addWidget(self.prompt)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.plus = _button("+", self._pick_sources, "secondary")
        self.plus.setFixedSize(28, 26)
        self.plus.setStyleSheet(self.plus.styleSheet() + "QPushButton { font-size: 16px; padding: 0; }")
        self.plus.setAccessibleName("数据源")
        self.provider = ChevronComboBox()
        self.provider.setToolTip("提供商")
        self.provider.setMinimumWidth(104)
        self.provider.setMaximumWidth(170)
        self.model = ChevronComboBox()
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.model.setMinimumWidth(140)
        self.model.setMaximumWidth(240)
        self.model.lineEdit().setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0; }")
        self.model.setToolTip("模型")
        self.effort = ChevronComboBox()
        for title, value in (("关闭", "off"), ("低", "low"), ("高", "high"), ("最高", "max")):
            self.effort.addItem(title, value)
        self.effort.setCurrentIndex(3)
        self.mode = ChevronComboBox()
        for title, value, tip in (
                ("主动询问", "ask", "每一步操作前都询问"),
                ("自动授权", "auto", "导出、删除页面、点工具栏、菜单或插件命令时询问"),
                ("始终授权", "always", "授权范围内不再询问，包括导出和删除页面")):
            self.mode.addItem(title, value)
            self.mode.setItemData(self.mode.count() - 1, tip, Qt.ToolTipRole)
        self.mode.setCurrentIndex(1)
        self.go = _icon_button("ic_fluent_send_regular", "发送 (Enter)", self._send_or_stop, "primary")
        row.addWidget(self.plus)
        row.addWidget(self.provider)
        row.addWidget(self.model)
        row.addWidget(self.effort)
        row.addWidget(self.mode)
        row.addStretch(1)
        row.addWidget(self.go)
        box.addLayout(row)
        self.usage = _note("")
        self.usage.setAlignment(Qt.AlignRight)
        self.usage.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        box.addWidget(self.usage)
        layout.addWidget(composer)

        self.provider.activated.connect(self._provider_chosen)
        self.model.activated.connect(self._model_chosen)
        self.model.lineEdit().editingFinished.connect(self._model_chosen)
        self.effort.currentIndexChanged.connect(self._effort_changed)
        self.mode.currentIndexChanged.connect(self._grant_changed)
        return page

    def _tool_panel(self):
        panel = QFrame()
        panel.setObjectName("agentTools")
        panel.setFixedWidth(330)
        panel.setStyleSheet(f"QFrame#agentTools {{ background: {theme.BG_2};"
                            f" border-left: 1px solid {theme.BORDER_HEX}; }}")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)
        head = QHBoxLayout()
        title = QLabel("工具调用历史")
        title.setStyleSheet(theme.card_title_qss())
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(_button("收起", self._toggle_tools, "quiet"))
        layout.addLayout(head)
        self.tool_empty = _note("本次会话还没有工具调用。")
        layout.addWidget(self.tool_empty)
        self.tool_list = QWidget()
        self.tool_layout = QVBoxLayout(self.tool_list)
        self.tool_layout.setContentsMargins(0, 0, 0, 0)
        self.tool_layout.setSpacing(6)
        self.tool_layout.addStretch(1)
        self.tool_scroll = QScrollArea()
        self.tool_scroll.setWidgetResizable(True)
        self.tool_scroll.setFrameShape(QFrame.NoFrame)
        self.tool_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.tool_scroll.setWidget(self.tool_list)
        layout.addWidget(self.tool_scroll, 1)
        panel.hide()
        return panel

    def _toggle_tools(self):
        self._set_tools_visible(not self.tool_panel.isVisible())

    def _set_tools_visible(self, visible):
        self.tool_panel.setVisible(visible)

    def _sync_tool_button(self):
        count = sum(1 for entry in self.current.entries if entry["kind"] == "tool") if self.current else 0
        self.tools_toggle.setText(f"工具调用 ({count})" if count else "工具调用")
        self.tool_empty.setVisible(not count)

    # ------------------------------------------------------------------ sessions

    @staticmethod
    def _blank():
        return Session()

    def _reload_sessions(self):
        try:
            self._all = self.config.sessions.list()
        except OSError:
            self._all = []
        match = next((s for s in self._all if self.current is not None and s.id == self.current.id), None)
        self.current = match or (self._all[0] if self._all else self._blank())
        self._render_sessions()
        self._render_current()

    def _matches(self, session, needle):
        if needle in session.title.lower():
            return True
        return any(needle in (entry.get("text") or entry.get("name") or "").lower()
                   for entry in session.entries)

    def _render_sessions(self):
        if self.current is None:
            return
        needle = self.search.text().strip().lower()
        self.sessions.blockSignals(True)
        self.sessions.clear()
        ordered = [self.current] + [s for s in self._all if s.id != self.current.id]
        for session in ordered:
            if needle and not self._matches(session, needle):
                continue
            item = QListWidgetItem(session.title)
            item.setSizeHint(QSize(self.sessions.viewport().width(), 32))
            item.setData(Qt.UserRole, session.id)
            item.setToolTip(time.strftime("%Y-%m-%d %H:%M", time.localtime(session.updated))
                            + f" · {format_tokens(session.tokens)} tokens")
            self.sessions.addItem(item)
            if session.id == self.current.id:
                self.sessions.setCurrentItem(item)
        self.sessions.blockSignals(False)
        idle = self.turn is None and self.current.saved
        self.rename.setEnabled(idle)
        self.remove.setEnabled(idle)

    def _session_selected(self, current, _previous):
        if current is None or self.turn is not None:
            return
        session_id = current.data(Qt.UserRole)
        if self.current is not None and session_id == self.current.id:
            return
        session = next((s for s in self._all if s.id == session_id), None)
        if session is None:
            return
        self.current = session
        self._render_sessions()
        self._render_current()

    def _new_session(self):
        if self.turn is not None or (self.current is not None and not self.current.entries):
            return
        self.current = self._blank()
        self.search.clear()
        self._render_sessions()
        self._render_current()
        self.prompt.setFocus()

    def _rename_session(self):
        if self.current is None or not self.current.saved:
            return
        title, accepted = QInputDialog.getText(self, "重命名会话", "名称", text=self.current.title)
        title = title.strip()
        if not accepted or not title or title == self.current.title:
            return
        self.current.title = title[:60]
        self._save_current()

    def _delete_session(self):
        if self.current is None or not self.current.saved:
            return
        if not self._confirm(f"删除会话「{self.current.title}」？此操作无法撤销。"):
            return
        self.config.sessions.delete(self.current.id)
        self.current = None
        self._reload_sessions()

    def _save_current(self):
        session = self.current
        if session is None or (not session.entries and not session.saved):
            return
        session.updated = time.time()
        try:
            self.config.sessions.save(session)
        except (OSError, ValueError, TypeError):
            self._line("会话未能保存到磁盘。")
            return
        self._all = sorted([session] + [s for s in self._all if s.id != session.id],
                           key=lambda s: s.updated, reverse=True)
        self._render_sessions()

    # ---------------------------------------------------------------- transcript

    def _markdown(self, text):
        widget = _Markdown()
        widget.text = text
        widget.render()
        return widget

    def _tool_line(self, entry):
        button = QPushButton(f"{entry['name']}  ·  {entry['summary']}")
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip("在右侧工具调用历史中查看参数与返回")
        button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_3};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }}"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}")
        button.clicked.connect(lambda: self._reveal_tool(entry))
        return button

    def _widget(self, entry):
        kind = entry["kind"]
        if kind == "user":
            return _bubble(entry["text"])
        if kind == "assistant":
            return self._markdown(entry["text"])
        if kind == "reasoning":
            return _Fold("思考过程", self._markdown(entry["text"]))
        if kind == "tool":
            return self._tool_line(entry)
        if kind == "approval":
            return _line(f"已{'允许' if entry['approved'] else '拒绝'} {entry['name']}")
        return _line(entry["text"])

    def _clear_feed(self):
        for index in reversed(range(self.feed_layout.indexOf(self.hint))):
            widget = self.feed_layout.itemAt(index).widget()
            if widget is not None and widget is not self.busy:
                self.feed_layout.takeAt(index)
                widget.setParent(None)
                widget.deleteLater()
        self._live.clear()
        self._reply = self._thought = None

    def _render_current(self):
        self._clear_feed()
        if self.current is not None:
            for entry in self.current.entries:
                self._append(entry)
        self._render_tools()
        self._sync_hint()
        self._sync_usage()
        self._follow = True
        QTimer.singleShot(0, self._to_end)

    def _append(self, entry):
        widget = self._widget(entry)
        self._add(widget)
        return widget

    def _record(self, entry):
        self.current.entries.append(entry)
        return self._append(entry)

    def _add(self, widget):
        self.feed_layout.insertWidget(self.feed_layout.indexOf(self.hint), widget)
        self.hint.hide()
        self._follow = True
        QTimer.singleShot(0, self._to_end)

    def _line(self, text):
        self._add(_line(text))

    def _to_end(self):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _follow_range(self, _minimum, maximum):
        if self._follow:
            self.scroll.verticalScrollBar().setValue(maximum)

    def _follow_value(self, value):
        self._follow = value >= self.scroll.verticalScrollBar().maximum() - 24

    # --------------------------------------------------------------- tool calls

    @staticmethod
    def _summarize(name, data):
        if not data["ok"]:
            return "× " + _HINTS.get(data["error_code"], data["error_code"])
        if name == "get_workspace":
            return f"已读取 {len(data['sources'])} 个数据源"
        if name == "describe_page":
            return f"{data['kind']} · {len(data['selection_ids'])} 个选区"
        if name == "run_selection_edc":
            suffix = "已建页" if data["result_page_id"] else "试算完成"
            return f"{len(data['curves'])} 条曲线 · {suffix}"
        if name == "export_1d":
            return "已保存 " + data["filename"]
        return data.get("summary", "已执行")

    def _tool_item(self, entry):
        stamp = time.strftime("%H:%M:%S", time.localtime(entry["time"])) if entry["time"] else ""
        origin = "外部 MCP" if entry["origin"] == "mcp" else "Agent"
        body = _mono(json.dumps({"arguments": entry["args"], "result": entry["result"]},
                                ensure_ascii=False, indent=2))
        fold = _Fold(f"{stamp} · {origin} · {entry['name']}  ·  {entry['summary']}", body)
        self._tool_items[id(entry)] = fold
        return fold

    def _render_tools(self):
        for index in reversed(range(self.tool_layout.count() - 1)):
            widget = self.tool_layout.takeAt(index).widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._tool_items.clear()
        if self.current is not None:
            for entry in self.current.entries:
                if entry["kind"] == "tool":
                    self.tool_layout.insertWidget(self.tool_layout.count() - 1, self._tool_item(entry))
        self._sync_tool_button()

    def _reveal_tool(self, entry):
        self._set_tools_visible(True)
        fold = self._tool_items.get(id(entry))
        if fold is not None:
            fold.toggle.setChecked(True)
            self.tool_scroll.ensureWidgetVisible(fold)

    def _report(self, name, args, data, origin="agent"):
        entry = tool_entry(name, args, data, self._summarize(name, data), origin, time.time())
        self._record(entry)
        self.tool_layout.insertWidget(self.tool_layout.count() - 1, self._tool_item(entry))
        self._sync_tool_button()
        if origin == "mcp":
            self._save_current()

    # ------------------------------------------------------------------- service

    def _config_changed(self):
        provider = self.config.current()
        self.provider.blockSignals(True)
        self.provider.clear()
        for item in self.config.providers:
            self.provider.addItem(item.name, item.id)
        if not self.config.providers and self.config.unsaved is not None:
            self.provider.addItem("临时服务", None)
        index = self.provider.findData(self.config.active_id) if self.config.active_id else 0
        self.provider.setCurrentIndex(index if self.provider.count() else -1)
        self.provider.blockSignals(False)
        self.provider.setEnabled(self.provider.count() > 1)
        current = self.model.currentText().strip() or (provider.model if provider else "")
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItems(self.config.models.get(provider.id, []) if provider else [])
        self.model.setCurrentText(current)
        self.model.blockSignals(False)
        self._sync_effort()
        self._sync_hint()
        self._sync_usage()
        if provider is not None and self.config.models.get(provider.id) is None:
            self._load_models()

    def _settings(self):
        return self.config.settings()

    def _sync_effort(self):
        provider = self.config.current()
        official = urlsplit(provider.endpoint if provider else ENDPOINT).hostname == "api.deepseek.com"
        self.effort.setEnabled(official)
        self.effort.setToolTip("思考强度" if official else "思考强度仅适用于 DeepSeek 官方服务")

    def _sync_hint(self):
        try:
            self.config.settings()
        except (Rejected, OSError):
            if self.config.unavailable:
                self.hint.setText(_HINTS["profile_unavailable"])
            else:
                self.hint.setText("还没有配置模型服务。\n"
                                  "点右上角的设置，在「Agent → 模型服务」里添加提供商和密钥。")
            self.hint.setVisible(not (self.current is not None and self.current.entries))
        else:
            self.hint.clear()
            self.hint.hide()

    def _sync_usage(self):
        if self.current is None:
            self.usage.clear()
            return
        text = f"上下文 {format_tokens(self.current.context_tokens)} / {format_tokens(self.config.context_tokens)}"
        if self.config.session_tokens:
            text += (f" · 本会话 {format_tokens(self.current.tokens)} /"
                     f" {format_tokens(self.config.session_tokens)}")
        elif self.current.tokens:
            text += f" · 本会话累计 {format_tokens(self.current.tokens)} tokens"
        self.usage.setText(text)

    def _provider_chosen(self):
        provider_id = self.provider.currentData()
        if provider_id:
            self.config.set_active(provider_id)

    def _model_chosen(self):
        model = self.model.currentText().strip()
        if not model:
            return
        self.config.set_model(model)
        if self.turn:
            self.turn.settings = replace(self.turn.settings, model=model)

    def _effort_changed(self):
        if self.turn:
            self.turn.effort = self.effort.currentData()

    def _load_models(self):
        provider = self.config.current()
        try:
            settings = self.config.settings()
        except (Rejected, OSError):
            return
        threading.Thread(target=self._fetch_models,
                         args=(provider.id, settings.key, settings.endpoint), daemon=True).start()

    def _fetch_models(self, provider_id, key, endpoint):
        try:
            ids = list_models(key, endpoint)
        except Exception as exc:
            self.models_failed.emit(provider_id, _HINTS.get(getattr(exc, "code", ""),
                                                             "读取失败，可手动输入模型名。"))
        else:
            self.models_ready.emit(provider_id, ids)

    def _apply_models(self, provider_id, ids):
        self.config.set_models(provider_id, ids)

    def _models_failed(self, _provider_id, _text):
        pass

    def _open_settings(self):
        dialog = self.host.open_settings()
        if dialog is not None:
            dialog.select_page("agent")

    # -------------------------------------------------------------------- grants

    def refresh_sources(self):
        alive = {source.session_id for source in self.host.source_manager}
        selected = self.sources & alive
        if not selected and self.host.source_manager.active_id:
            selected = {self.host.source_manager.active_id}
        if selected != self.sources:
            self.sources = selected
            self._grant_changed()
        self._sync_plus()

    def _pick_sources(self):
        menu = QMenu(self)
        for source in self.host.source_manager:
            action = menu.addAction(f"{source.alias}  ·  {source.session_id[:8]}")
            action.setCheckable(True)
            action.setChecked(source.session_id in self.sources)
            action.toggled.connect(lambda on, sid=source.session_id: self._toggle_source(sid, on))
        menu.addSeparator()
        menu.addAction("刷新列表", self.refresh_sources)
        menu.exec_(self.plus.mapToGlobal(QPoint(0, self.plus.height())))

    def _toggle_source(self, session_id, on):
        (self.sources.add if on else self.sources.discard)(session_id)
        self._grant_changed()

    def _sync_plus(self):
        count = len(self.sources)
        self.plus.setToolTip(f"数据源（已选 {count} 个）" if count else "选择 Agent 可以访问的数据源")

    def _source_names(self):
        return "、".join(s.alias for s in self.host.source_manager if s.session_id in self.sources)

    def _set_folder(self, path):
        self.config.set_directory(path)

    def _grant_changed(self):
        if self.session:
            self.session.update(self.sources, self.config.directory, self.mode.currentData())
        self._disconnect()
        self._sync_plus()

    def _confirm(self, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("BandScope Agent")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        dialog.setDefaultButton(QMessageBox.No)
        return dialog.exec_() == QMessageBox.Yes

    def _grant(self, actor):
        def confirm(name, args):
            if actor == "Agent":
                return self._approve(actor, name, args)
            return self._confirm(f"{actor} 请求 {name}\n{json.dumps(args, ensure_ascii=False)}\n"
                                 + (str(self.config.directory) if name == "export_1d" else ""))
        return AgentSession(self.host, self.sources, self.config.directory,
                            mode=self.mode.currentData(), confirm=confirm)

    def _approve(self, actor, name, args):
        detail = json.dumps(args, ensure_ascii=False, indent=2)
        if name == "export_1d" and self.config.directory:
            detail += f"\n\n导出目录 {self.config.directory}"
        card = _Approval(f"{actor} 请求执行 {name}", detail)
        self._add(card)
        loop = QEventLoop(self)
        card.decided.connect(loop.exit)
        self._card, self._pending = card, loop
        loop.exec_()
        self._card = self._pending = None
        approved = card.approved and self.turn is not None
        self.current.entries.append({"kind": "approval", "name": name, "args": args, "approved": approved})
        return approved

    # ----------------------------------------------------------------- external

    def _external_status(self, text):
        self._external_text = text
        self.external_changed.emit()

    def external_state(self):
        return self._external_text, self._external_config

    def _enable(self):
        if not self.sources:
            self._external_status("请先在对话框左下角的 + 中选择数据源。")
            return
        try:
            name = self.bridge.open()
        except OSError:
            self._external_status("无法启用本机连接。")
            return
        args = ["--agent-mcp", name]
        if not getattr(sys, "frozen", False):
            args.insert(0, str(Path(__file__).resolve().parents[2] / "start.py"))
        self._external_config = json.dumps(
            {"mcpServers": {"bandscope": {"command": sys.executable, "args": args}}},
            indent=2, ensure_ascii=False)
        self._external_status("等待本机客户端连接。请勿分享此临时配置。")

    def _copy_config(self):
        if self._external_config:
            QApplication.clipboard().setText(self._external_config)

    def _pair(self, client):
        if not self._confirm(f"允许本机客户端（自报名称 {client}）访问以下数据源？\n{self._source_names()}"
                             f"\n{self.mode.currentText()}\n导出目录 {self.config.directory or '无'}\n"
                             "对方可能将返回的摘要发往外部模型。"):
            return None
        try:
            grant = self._grant("外部 MCP")
        except OSError:
            return None
        self._external_status(f"已授权 {client}。切换授权设置或关闭 Agent 会断开。")
        self.bridge.socket.disconnected.connect(self._disconnected)
        return grant

    def _disconnected(self):
        self._external_status("客户端已断开，重新连接需确认。")

    def _disconnect(self):
        self.bridge.stop()
        self._external_config = ""
        self._external_status("未启用")

    # ---------------------------------------------------------------------- run

    def _running(self, running):
        self.go.setToolTip("停止" if running else "发送 (Enter)")
        theme.style_push_button(self.go, "secondary" if running else "primary")
        theme.set_button_icon(self.go, "ic_fluent_stop_regular" if running else "ic_fluent_send_regular",
                              16, on_accent=not running)
        for widget in (self.sessions, self.fresh, self.search):
            widget.setEnabled(not running)
        self._render_sessions()

    def _send_or_stop(self):
        if self.turn:
            self.cancel()
        else:
            self.start()

    def showEvent(self, event):
        super().showEvent(event)
        self.config.reload()
        if self.turn is None:
            self._reload_sessions()

    def start(self):
        prompt = self.prompt.toPlainText().strip()
        if self.turn or not prompt:
            return
        try:
            settings = self.config.settings()
            if settings.key and settings.key in prompt:
                raise Rejected("请勿在提问中发送密钥")
            if settings.endpoint != ENDPOINT and not self._confirm(
                    "将向以下服务发送请求和配置的密钥\n" + settings.endpoint):
                return
            if self.config.session_tokens and self.current.tokens >= self.config.session_tokens:
                raise Rejected("budget_exceeded")
            self.session = self._grant("Agent")
            focus = None
            if not self.config.chat_only and self.host.source_manager.active_id in self.sources:
                focus = {"source_id": self.host.source_manager.active_id,
                         "page_id": self.host.left_workspace.current_page_id}
            self.turn = Turn(settings, {} if self.config.chat_only else self.session.available(),
                             prompt, effort=self.effort.currentData(), focus=focus,
                             history=self.current.messages, steps=self.config.steps,
                             budget=self.config.remaining(self.current.tokens),
                             context=self.config.context_tokens,
                             on_compact=lambda count, ok: self.compacted.emit(count, ok))
        except (Rejected, OSError, ValueError) as exc:
            self.session = None
            code = getattr(exc, "code", "请检查模型地址和输出目录。")
            self._record({"kind": "notice", "text": _HINTS.get(code, code)})
            self._save_current()
            self._open_settings()
            return
        self._running(True)
        self.session.cancelled = lambda: self.turn is None or time.monotonic() >= self.turn.deadline
        self.prompt.clear()
        if not self.current.saved and self.current.title == "新对话":
            self.current.title = auto_title(prompt)
        self._record({"kind": "user", "text": prompt})
        self._reply = self._thought = None
        self.timer.start()

    def _on_delta(self, name, text):
        if not self.turn:
            return
        if name == "reasoning_content":
            if self._thought is None:
                entry = {"kind": "reasoning", "text": ""}
                self._thought = self._record(entry)
                self._live.append((self._thought.body, entry))
            target = self._thought.body
        else:
            if self._reply is None:
                entry = {"kind": "assistant", "text": ""}
                self._reply = self._record(entry)
                self._live.append((self._reply, entry))
            target = self._reply
        target.text += text
        if target not in self._dirty:
            self._dirty.append(target)

    def _on_compacted(self, count, summarized):
        # The worker thread may finish right after the reply, so a late notice still counts.
        if self.current is None:
            return
        suffix = "" if summarized else "（摘要失败，已直接省略）"
        self._record({"kind": "notice", "text": f"已自动压缩较早的 {count} 条对话记录。{suffix}"})
        if self.turn is None:
            self._save_current()

    def _flush(self):
        if not self._dirty:
            return
        for widget in self._dirty:
            widget.render()
        self._dirty.clear()
        if self._follow:
            QTimer.singleShot(0, self._to_end)

    def _answer(self, text):
        if self._reply is None:
            entry = {"kind": "assistant", "text": ""}
            self._reply = self._record(entry)
            self._live.append((self._reply, entry))
        self._reply.text = text
        self._reply.render()

    def _start_request(self, turn):
        self.busy.show()
        self.replies = queue.Queue()
        threading.Thread(target=_request, args=(turn, self.replies, self.delta.emit),
                         daemon=True).start()

    def _poll(self):
        turn = self.turn
        if not turn:
            return
        self._flush()
        try:
            turn.check()
            if turn.pending:
                self.timer.stop()
                self.busy.hide()
                name, args, data = turn.execute_next(self.session)
                if self.turn is not turn:
                    return
                self._report(name, args, data)
                if data.get("error_code") in ("declined", "stale_target", "revoked", "not_authorized"):
                    raise Rejected(data["error_code"])
                self.timer.start()
            elif self.replies is None:
                self._start_request(turn)
            elif not self.replies.empty():
                response, error = self.replies.get_nowait()
                self.replies = None
                self.busy.hide()
                if error:
                    raise Rejected(error)
                self._flush()
                answer = turn.receive(response)
                self.current.context_tokens = turn.used
                self._sync_usage()
                if answer is None:
                    self._reply = self._thought = None
                    return
                self._answer(answer)
                self._finish()
        except (Rejected, TypeError, ValueError, AttributeError, KeyError, IndexError, RecursionError) as exc:
            code = getattr(exc, "code", "响应格式错误")
            self._record({"kind": "notice", "text": "已停止 · " + _HINTS.get(code, code)})
            self._finish()

    def cancel(self):
        if self.turn:
            self._record({"kind": "notice", "text": "已停止后续操作，已发出的请求仍可能计费。"})
        self._finish()

    def _finish(self):
        self.timer.stop()
        self._flush()
        if self._card:
            self._card.cancel()
        if self._pending:
            self._pending.exit(0)
        self._card = self._pending = None
        for widget, entry in self._live:
            entry["text"] = widget.text
        self._live.clear()
        turn = self.turn
        if turn is not None:
            self.current.messages = clean_history(turn.messages[1:])
            self.current.tokens += turn.tokens
            self.current.context_tokens = turn.used
        if self.session:
            self.session.revoke()
        self.turn = self.session = self.replies = None
        self._reply = self._thought = None
        self.busy.hide()
        self._running(False)
        self._sync_usage()
        self._save_current()

    def done(self, code):
        self.cancel()
        self._disconnect()
        self.config.clear_temp_keys()
        self._save_current()
        super().done(code)
