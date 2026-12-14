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

from PyQt5 import sip
from PyQt5.QtCore import (
    QEvent, QEventLoop, QPoint, QRectF, QSize, QStandardPaths, Qt, QTimer, QUrl, pyqtSignal, qVersion,
)
from PyQt5.QtGui import (
    QColor, QDesktopServices, QFontMetrics, QPainter, QPen, QPixmap, QStandardItem, QStandardItemModel,
)
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout, QInputDialog,
    QLabel, QLineEdit,
    QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton, QScrollArea,
    QStyledItemDelegate, QVBoxLayout, QWidget,
)

from bandscope.agent import export
from bandscope.agent.deepseek import ENDPOINT, Turn, list_models
from bandscope.agent.flows import FlowError, draft_from_calls
from bandscope.agent.sessions import (
    MAX_PROMPTS, MAX_PROMPT_TEXT, Session, auto_title, clean_history, tool_entry,
)
from bandscope.agent.tools import Rejected
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.mcp_bridge import WindowBridge
from bandscope.ui import theme
from bandscope.ui.agent_common import (
    _Approval, _Fold, _HINTS, _Markdown, _Prompt, _bubble, _button, _icon_button, _line, _mono,
    _note, _plot_label, _request, format_tokens, measurement_text,
)
from bandscope.ui.agent_export_dialog import ExportDialog
from bandscope.ui.agent_flow_dialog import FlowDraftDialog, flow_error_text
from bandscope.ui.agent_pet import AgentPet, activity_state
from bandscope.ui.ui_controls import ChevronComboBox


#: Marks the provider caption rows of the model list; model rows carry (provider id, model).
_CAPTION = Qt.UserRole + 1


def _bar_combo_qss():
    """Borderless controls for the composer row: plain text until hovered."""
    return (
        "QComboBox { background: transparent; border: 1px solid transparent; border-radius: 6px;"
        f" color: {theme.TEXT_2}; min-height: 26px; padding: 0 6px 0 8px; }}"
        f"QComboBox:hover {{ background: {theme.BG_3}; color: {theme.TEXT_1}; }}"
        "QComboBox:focus { border-color: transparent; }"
        f"QComboBox:disabled {{ color: {theme.TEXT_3}; }}"
        "QComboBox::drop-down { width: 18px; border: none; }"
    )


class _ContextRing(QWidget):
    """Context use as one ring: the arc is the share of the window, the number is the percentage."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(28, 28)
        self.setAccessibleName("上下文占用")
        self.share = 0.0
        self.label = "0%"

    def set_usage(self, used, window):
        share = min(1.0, max(0.0, used / window)) if window > 0 else 0.0
        percent = int(share * 100)
        label = f"{percent}%" if percent or not used else "<1%"
        if (share, label) != (self.share, self.label):
            self.share, self.label = share, label
            self.update()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        inset = 3
        box = QRectF(inset, inset, self.width() - 2 * inset, self.height() - 2 * inset)
        pen = QPen(QColor(theme.BORDER_HEX), 2)
        painter.setPen(pen)
        painter.drawEllipse(box)
        if self.share > 0:
            pen.setColor(QColor(theme.WARNING if self.share >= 0.8 else theme.ACCENT))
            painter.setPen(pen)
            painter.drawArc(box, 90 * 16, -round(360 * 16 * self.share))
        # Three digits and a sign have to stay inside the ring, so the number shrinks for them.
        font = painter.font()
        for size in (9, 8, 7):
            font.setPixelSize(size)
            if QFontMetrics(font).horizontalAdvance(self.label) <= self.width() - 8:
                break
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_2))
        painter.drawText(self.rect(), Qt.AlignCenter, self.label)


class _ModelPopup(QStyledItemDelegate):
    """Each provider is a small grey caption under a faint dashed rule; its models are the rows below."""

    def sizeHint(self, option, index):
        return QSize(0, 32 if index.data(_CAPTION) else 26)

    def paint(self, painter, option, index):
        if not index.data(_CAPTION):
            super().paint(painter, option, index)
            return
        painter.save()
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1, Qt.DashLine))
        top = option.rect.top() + 7
        painter.drawLine(option.rect.left() + 10, top, option.rect.right() - 10, top)
        font = painter.font()
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_3))
        painter.drawText(option.rect.adjusted(12, 8, -10, 0), Qt.AlignLeft | Qt.AlignVCenter, index.data())
        painter.restore()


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
    delta = pyqtSignal(object, str, str)
    compacted = pyqtSignal(object, int, bool)
    models_ready = pyqtSignal(str, list)
    models_failed = pyqtSignal(str, str)
    external_changed = pyqtSignal()
    activity_changed = pyqtSignal(str, str)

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
        self._confirming = False
        self._awaiting_name = ""
        self._unread = False
        self._unread_text = ""
        self._mcp_seen = 0.0
        self._surface = "window"
        self._collapsing = False
        self._collapse_pending = False
        self._state, self._detail = "idle", "空闲"
        self._reply = self._thought = None
        self._live = []
        self._dirty = []
        self._follow = True
        self._all = []
        self._tool_items = {}
        self._fetching = set()
        self._shown = None
        self._external_text = "未启用"
        self._external_config = ""
        self.turn = self.session = self.replies = None
        # Observation of the running turn: which turn entries belong to, when it began,
        # why it stopped and what its tool calls and image sends added up to.
        self._turn_index = 0
        self._turn_started = 0.0
        self._stop_code = ""
        self._turn_stats = {"calls": 0, "failures": 0, "images": 0}
        self._memory = TaskMemory()
        self._scope = None
        self._flow_dialog = None
        self.current = None
        self.sources = set()
        self.bridge = WindowBridge(
            self, self._pair, lambda name, args, data: self._report(
                name, args, data, "mcp", client=getattr(self.bridge.protocol, "client", "")))
        self.timer = QTimer(self, interval=80)
        self.timer.timeout.connect(self._poll)
        self.delta.connect(lambda turn, name, text: self._on_delta(name, text) if self.turn is turn else None)
        self.compacted.connect(lambda turn, n, ok: self._on_compacted(n, ok) if self.turn is turn else None)
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config.changed.connect(self._config_changed)
        self._build()
        self.refresh_sources()
        self._reload_sessions()
        self._config_changed()
        self._running(False)
        self.pet = AgentPet(window, self)
        self.pet.open_requested.connect(self.expand)
        self.pet.hide_requested.connect(self.hide_pet)
        self.activity_changed.connect(self.pet.refresh)
        self._emit_activity()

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
        self.sessions.setContextMenuPolicy(Qt.CustomContextMenu)
        self.sessions.customContextMenuRequested.connect(self._session_menu)
        self.sessions.setStyleSheet(
            f"QListWidget {{ background: transparent; border: none; }}"
            f"QListWidget::item {{ padding: 6px 8px; border-radius: {theme.R_M}px; color: {theme.TEXT_1}; }}"
            f"QListWidget::item:hover {{ background: {theme.BG_3}; }}"
            f"QListWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}")
        layout.addWidget(self.fresh)
        layout.addWidget(self.search)
        layout.addWidget(self.sessions, 1)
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
        self.make_flow = _button("保存为流程", self.save_flow, "quiet")
        self.make_flow.setToolTip("把最近一个有工具调用的一回合里成功的步骤整理成带参数的流程草稿")
        self.tools_toggle = _button("工具调用", self._toggle_tools, "quiet")
        self.gear = _icon_button("ic_fluent_settings_regular", "Agent 设置", self._open_settings)
        head.addWidget(self.make_flow)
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
        row.setSpacing(4)
        self.plus = _button("+", self._pick_sources, "quiet")
        self.plus.setFixedSize(28, 26)
        self.plus.setStyleSheet(self.plus.styleSheet() + "QPushButton { font-size: 16px; padding: 0; }")
        self.plus.setAccessibleName("数据源")
        self.model = ChevronComboBox()
        self.model.setModel(QStandardItemModel(self.model))
        self.model.setItemDelegate(_ModelPopup(self.model))
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.model.setCompleter(None)
        self.model.setMaxVisibleItems(14)
        self.model.setMinimumWidth(150)
        self.model.setMaximumWidth(240)
        self.model.lineEdit().setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; padding: 0; color: {theme.TEXT_1}; }}")
        self.model.view().setMinimumWidth(260)
        self.model.setToolTip("模型")
        self.effort = ChevronComboBox()
        for title, value in (("关闭", "off"), ("low", "low"), ("medium", "medium"),
                             ("high", "high"), ("xhigh", "xhigh"), ("max", "max")):
            self.effort.addItem(title, value)
        self.effort.setCurrentIndex(5)
        self.mode = ChevronComboBox()
        for title, value, tip in (
                ("主动询问", "ask", "每一步操作前都询问"),
                ("自动授权", "auto", "发送图片、导出、删除页面、点工具栏、菜单或插件命令时询问"),
                ("始终授权", "always", "授权范围内直接发送图片、导出和删除页面。登记科研结果仍需确认")):
            self.mode.addItem(title, value)
            self.mode.setItemData(self.mode.count() - 1, tip, Qt.ToolTipRole)
        self.mode.setCurrentIndex(1)
        self.draft = QCheckBox("允许制作草稿")
        self.draft.setToolTip("勾选后，本轮内置助手与外部 MCP 的会话可保存和校验流程草稿；"
                              "制作草稿不读取实验数据。")
        self.draft.setStyleSheet(f"QCheckBox {{ color: {theme.TEXT_2}; font-size: 11px; spacing: 4px; }}")
        self.synthetic = QCheckBox("允许合成测试")
        self.synthetic.setToolTip("勾选后，本轮助手与外部 MCP 的会话可用声明里的合成样例试跑算法；"
                                  "不读取实验数据。")
        self.synthetic.setStyleSheet(self.draft.styleSheet())
        self.go = _icon_button("ic_fluent_send_regular", "发送 (Enter)", self._send_or_stop, "primary")
        self.usage = _ContextRing()
        for combo in (self.model, self.effort, self.mode):
            combo.setStyleSheet(_bar_combo_qss())
        row.addWidget(self.plus)
        row.addWidget(self.model)
        row.addWidget(self.effort)
        row.addWidget(self.mode)
        row.addWidget(self.draft)
        row.addWidget(self.synthetic)
        row.addStretch(1)
        row.addWidget(self.usage)
        row.addWidget(self.go)
        box.addLayout(row)
        layout.addWidget(composer)

        self.model.activated.connect(self._model_chosen)
        self.model.lineEdit().editingFinished.connect(self._model_chosen)
        self.effort.currentIndexChanged.connect(self._effort_changed)
        self.mode.currentIndexChanged.connect(self._grant_changed)
        self.draft.toggled.connect(self._grant_changed)
        self.synthetic.toggled.connect(self._grant_changed)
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
        self._turn_index = len(self.current.turns)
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
        # Keep the stored order (most recently updated first): switching sessions only moves
        # the highlight, it never lifts the chosen session to the top. A new session that is
        # not saved yet is the only one placed in front.
        ordered = self._all
        if self.current.id not in {s.id for s in self._all}:
            ordered = [self.current] + self._all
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

    def _session_selected(self, current, _previous):
        if current is None or self.turn is not None:
            return
        session_id = current.data(Qt.UserRole)
        if self.current is not None and session_id == self.current.id:
            return
        session = next((s for s in self._all if s.id == session_id), None)
        if session is None:
            return
        previous = self.current
        self.current = session
        self._turn_index = len(session.turns)
        if previous is not None and previous.id not in {s.id for s in self._all}:
            # An unsaved new session is not in the stored list: drop its row on the way out
            # and leave every other row where it is.
            self._drop_session_row(previous.id)
        self._render_current()

    def _drop_session_row(self, session_id):
        for row in range(self.sessions.count()):
            if self.sessions.item(row).data(Qt.UserRole) == session_id:
                self.sessions.takeItem(row)
                return

    def _new_session(self):
        if self.turn is not None or (self.current is not None and not self.current.entries):
            return
        self.current = self._blank()
        self._turn_index = 0
        self.search.clear()
        self._render_sessions()
        self._render_current()
        self.prompt.setFocus()

    def _session_at(self, item):
        """The saved session a row stands for; a new conversation that is not stored yet has none."""
        session_id = item.data(Qt.UserRole)
        if self.current is not None and self.current.id == session_id:
            return self.current if self.current.saved else None
        return next((s for s in self._all if s.id == session_id), None)

    def _session_menu(self, pos):
        """Right-click acts on the row under the pointer; the conversation on screen stays as it is."""
        item = self.sessions.itemAt(pos)
        if item is None or self.turn is not None:
            return
        session = self._session_at(item)
        if session is None:
            return
        menu = QMenu(self)
        menu.addAction("重命名", lambda: self._rename_session(session))
        menu.addAction("导出…", lambda: self._export_session(session))
        menu.addAction("删除", lambda: self._delete_session(session))
        menu.exec_(self.sessions.viewport().mapToGlobal(pos))

    def _rename_session(self, session):
        title, accepted = QInputDialog.getText(self, "重命名会话", "名称", text=session.title)
        title = title.strip()
        if not accepted or not title or title == session.title:
            return
        session.title = title[:60]
        # Renaming leaves the row where it is: the order follows the last message, not the last edit.
        if self._persist(session):
            self._render_sessions()

    def _delete_session(self, session):
        if not self._confirm(f"删除会话「{session.title}」？此操作无法撤销。"):
            return
        self.config.sessions.delete(session.id)
        self._all = [s for s in self._all if s.id != session.id]
        if self.current is not None and self.current.id == session.id:
            self.current = None
            self._reload_sessions()
        else:
            self._render_sessions()

    def _persist(self, session):
        try:
            self.config.sessions.save(session)
        except (OSError, ValueError, TypeError):
            self._line("会话未能保存到磁盘。")
            return False
        return True

    def _save_current(self):
        session = self.current
        if session is None or (not session.entries and not session.saved):
            return
        session.updated = time.time()
        if not self._persist(session):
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
        entry.setdefault("time", time.time())
        entry.setdefault("turn", self._turn_index)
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

    def _selecting(self):
        """True while the user has text selected in a reply that is still streaming."""
        # The scroll bar can report a new range while the window is being torn down.
        return any(not sip.isdeleted(widget) and widget.textCursor().hasSelection()
                   for widget, _entry in self._live)

    def _follow_range(self, _minimum, maximum):
        if self._follow and not self._selecting():
            self.scroll.verticalScrollBar().setValue(maximum)

    def _follow_value(self, value):
        self._follow = value >= self.scroll.verticalScrollBar().maximum() - 24

    # --------------------------------------------------------------- tool calls

    @staticmethod
    def _summarize(name, data):
        if not data["ok"]:
            hint = data.get("next_action") or _HINTS.get(data["error_code"], data["error_code"])
            return "× " + (data["field"] + " · " if data.get("field") else "") + hint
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

    def _report(self, name, args, data, origin="agent", *, call_id="", duration=0.0, client=""):
        entry = tool_entry(name, args, data, self._summarize(name, data), origin, time.time(),
                           call_id=call_id, duration=duration, turn=self._turn_index, client=client)
        self._record(entry)
        self.tool_layout.insertWidget(self.tool_layout.count() - 1, self._tool_item(entry))
        self._sync_tool_button()
        if origin == "mcp":
            self._mcp_seen = time.monotonic()
            self._save_current()
        else:
            self._turn_stats["calls"] += 1
            self._turn_stats["failures"] += 0 if data["ok"] else 1
        self._emit_activity()

    # --------------------------------------------------------------- 制作流程

    def _last_calls(self):
        """最近一个有工具调用的一回合里成功的调用；没有时返回空列表。"""
        entries = self.current.entries if self.current is not None else []
        turns = [entry.get("turn") for entry in entries
                 if entry.get("kind") == "tool" and isinstance(entry.get("turn"), int)]
        if not turns:
            return []
        latest = max(turns)
        calls = []
        for entry in entries:
            if entry.get("kind") != "tool" or entry.get("turn") != latest:
                continue
            result = entry.get("result")
            if isinstance(result, dict) and result.get("ok"):
                calls.append({"name": entry.get("name"), "args": entry.get("args") or {},
                              "result": result})
        return calls

    def save_flow(self):
        """把成功的一回合交给审阅对话框，变成一条带参数的流程草稿。"""
        if self.turn is not None:
            self._flow_note("当前回合还没有结束，等它停下来再保存为流程。")
            return None
        library = self.host.__dict__.get("_personal_library")
        if library is None:
            self._flow_note("此窗口没有个人插件库，暂时不能保存流程。")
            return None
        calls = self._last_calls()
        if not calls:
            self._flow_note("最近一回合没有成功的工具调用，先完成一次分析再保存。")
            return None
        try:
            draft = draft_from_calls(calls, name=self.current.title if self.current else "")
        except FlowError as exc:
            self._flow_note("无法把这一回合保存为流程：" + flow_error_text(exc))
            return None
        dialog = FlowDraftDialog(draft, library, self, on_result=self._flow_saved)
        self._flow_dialog = dialog
        dialog.show()
        return dialog

    def _flow_saved(self, result):
        state = "已发布" if result.get("published") else "已保存草案"
        self._flow_note(f"流程 {result.get('plugin_id')} v{result.get('version')} {state}。"
                        "在插件管理的「个人插件」页可以改默认版本或运行。")

    def _flow_note(self, text):
        self._record({"kind": "notice", "text": text})
        self._save_current()

    # ------------------------------------------------------------------- service

    def _config_changed(self):
        provider = self.config.current()
        if self._scope is not None and (not provider or self._scope != self._grant_scope(provider)):
            self._grant_changed()
        # Keep what was typed or picked while the same provider stays active; another provider
        # brings its own saved model.
        shown = provider.id if provider is not None else None
        text = self.model.currentText().strip() if shown == self._shown else ""
        self._shown = shown
        self.model.blockSignals(True)
        self._fill_models()
        self.model.setCurrentText(text or (provider.model if provider is not None else ""))
        self.model.blockSignals(False)
        self._sync_effort()
        self._sync_hint()
        self._sync_usage()
        self._load_models()

    def _providers(self):
        """Saved providers in order, or the unsaved fallback when nothing could be saved."""
        if self.config.providers:
            return [(item.name, item) for item in self.config.providers]
        return [("临时服务", self.config.unsaved)] if self.config.unsaved is not None else []

    def _fill_models(self):
        """One list for every provider: a caption, then the models it offers."""
        self.model.clear()
        items = self.model.model()
        for name, provider in self._providers():
            caption = QStandardItem(name)
            caption.setFlags(Qt.ItemIsEnabled)
            caption.setData(True, _CAPTION)
            items.appendRow(caption)
            names = list(self.config.models.get(provider.id, []))
            if provider.model and provider.model not in names:
                names.insert(0, provider.model)
            for model in names:
                row = QStandardItem(model)
                row.setData((provider.id, model), Qt.UserRole)
                items.appendRow(row)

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
        """The ring shows the share of the context window; the tooltip keeps the exact counts."""
        if self.current is None:
            self.usage.set_usage(0, self.config.context_tokens)
            self.usage.setToolTip("")
            return
        used, window = self.current.context_tokens, self.config.context_tokens
        self.usage.set_usage(used, window)
        text = f"上下文 {format_tokens(used)} / {format_tokens(window)}"
        if self.config.session_tokens:
            text += (f" · 本会话 {format_tokens(self.current.tokens)} /"
                     f" {format_tokens(self.config.session_tokens)}")
        elif self.current.tokens:
            text += f" · 本会话累计 {format_tokens(self.current.tokens)} tokens"
        self.usage.setToolTip(text)
        self._emit_activity()

    def _model_chosen(self, index=None):
        """A row was picked, or a name was typed: keep the model on the provider that offers it."""
        if index is None:
            provider_id, model = self.config.active_id, self.model.currentText().strip()
        else:
            provider_id, model = self.model.itemData(index) or (None, "")
        if not model:
            return
        if provider_id and provider_id != self.config.active_id:
            self.config.set_active(provider_id)
        self.config.set_model(model)
        self.model.setCurrentText(model)
        if self.turn:
            self.turn.settings = replace(self.turn.settings, model=model)

    def _effort_changed(self):
        if self.turn:
            self.turn.effort = self.effort.currentData()

    def _load_models(self):
        """Ask every provider that has not answered yet for its model list."""
        for _name, provider in self._providers():
            if self.config.models.get(provider.id) is not None or provider.id in self._fetching:
                continue
            self._fetching.add(provider.id)
            threading.Thread(target=self._fetch_models,
                             args=(provider.id, provider.key or self.config.temp_keys.get(provider.id, ""),
                                   provider.endpoint), daemon=True).start()

    def _fetch_models(self, provider_id, key, endpoint):
        try:
            ids = list_models(key, endpoint)
        except Exception as exc:
            self.models_failed.emit(provider_id, _HINTS.get(getattr(exc, "code", ""),
                                                             "读取失败，可手动输入模型名。"))
        else:
            self.models_ready.emit(provider_id, ids)

    def _apply_models(self, provider_id, ids):
        self._fetching.discard(provider_id)
        self.config.set_models(provider_id, ids)

    def _models_failed(self, provider_id, _text):
        # An empty answer stops the retries; the saved model stays listed and names can be typed.
        self._fetching.discard(provider_id)
        self.config.set_models(provider_id, [])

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
        self._memory.clear()
        self._scope = None
        if self.session:
            self.session.update(self.sources, self.config.directory, self.mode.currentData())
            if self.replies is not None or self.turn.pending or self.session.busy or self.turn.summary:
                self.cancel()
        self._disconnect()
        self._sync_plus()

    def _confirm(self, text, *, preview=None):
        if self._surface != "window":
            # 窗口收起时确认框会挂在一个隐藏的父窗口上：先回到窗口再问，用户看得见是谁在问。
            self.expand()
        dialog = QMessageBox(self)
        dialog.setWindowTitle("BandScope Agent")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        dialog.setDefaultButton(QMessageBox.No)
        if preview is not None:
            dialog.setIconPixmap(preview.scaled(440, 300, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            # Reserve space for the recipient and scope beside the preview.
            grid = dialog.layout()
            grid.setColumnMinimumWidth(grid.columnCount() - 1, 310)
        self._confirming, self._awaiting_name = True, self._confirm_label(text)
        self._emit_activity()
        try:
            return dialog.exec_() == QMessageBox.Yes
        finally:
            dialog.deleteLater()
            self._confirming, self._awaiting_name = False, ""
            self._emit_activity()

    @staticmethod
    def _plot_details(recipient, png, page):
        preview = QPixmap()
        if not preview.loadFromData(png, "PNG"):
            raise Rejected("empty_plot")
        details = [f"接收方：{recipient}", f"{page['kind']} · PNG · "
                   f"{preview.width()} × {preview.height()} · {len(png) / 1024:.1f} KiB"]
        interval = page["time_interval"]
        if "low" in interval and "up" in interval:
            scan_label = page["axes"].get("delay", {}).get("label", "Scan")
            details.append(f"{scan_label}：{interval['low']:.6g} – {interval['up']:.6g}")
        region = page.get("region")
        if region:
            bounds = []
            for index, key in enumerate(region["axes"]):
                low, high = region["bounds"][index * 2:index * 2 + 2]
                bounds.append(f"{page['axes'][key]['label']}：{low:.6g} – {high:.6g}")
            details.append(" · ".join(bounds))
            if region["valid"]:
                details.append(f"有效点 {region['valid']} · 总和 {region['total']:.6g} · 均值 {region['mean']:.6g}")
            else:
                details.append("此范围没有有效样本")
        return preview, "\n".join(details)

    def _grant_scope(self, settings):
        return (self.current.id, self.config.active_id, settings.endpoint, settings.model,
                frozenset(self.sources), self.config.directory, self.mode.currentData(),
                self.draft.isChecked(), self.synthetic.isChecked(), self.config.chat_only)

    def _show_preview(self, png, receipt):
        if png is not None:
            pixmap = QPixmap()
            if not pixmap.loadFromData(png, "PNG"):
                raise Rejected("empty_plot")
            self._add(_plot_label(pixmap))
        self._add(_line(measurement_text(receipt)))

    def _grant(self, actor, *, settings=None, client=None, goal=""):
        recipient = None
        if settings and settings.supports_plot():
            recipient = f"{settings.endpoint} · {settings.model}"
        elif client is not None:
            recipient = f"外部 MCP（自报名称 {client}，可能转发给其他服务）"
        return AgentSession(self.host, self.sources, self.config.directory,
                            mode=self.mode.currentData(), goal=goal,
                            extra_scopes=({"draft"} if self.draft.isChecked() else set())
                            | ({"synthetic"} if self.synthetic.isChecked() else set()),
                            confirm=lambda name, args: self._approve(actor, name, args),
                            memory=self._memory if actor == "Agent" else None,
                            show_preview=self._show_preview,
                            approve_image=(lambda png, page: self._approve(
                                actor, page["tool"], page, png=png, recipient=recipient))
                            if recipient else None)

    def _approve(self, actor, name, args, *, png=None, recipient=None):
        preview = None
        if png is not None:
            title = f"{actor} 请求发送图片 · {name}"
            preview, detail = self._plot_details(recipient, png, args)
            scope = "本轮" if actor == "Agent" else "本次连接"
            detail += f"\n仅发送一次，发送后无法撤回。拒绝后{scope}不再取图。"
        else:
            title = f"{actor} 请求执行 {name}"
            detail = (measurement_text(args) if name == "commit_result"
                      else json.dumps(args, ensure_ascii=False, indent=2))
            if name == "export_1d" and self.config.directory:
                detail += f"\n\n导出目录 {self.config.directory}"
        if actor != "Agent":
            return self._confirm(f"{title}\n{detail}", preview=preview)
        card = _Approval(title, detail, preview=preview)
        self._add(card)
        loop = QEventLoop(self)
        card.decided.connect(loop.exit)
        self._card, self._pending = card, loop
        self._awaiting_name = name
        self._emit_activity()
        loop.exec_()
        self._card = self._pending = None
        self._awaiting_name = ""
        self._emit_activity()
        approved = card.approved and self.turn is not None
        entry = {"kind": "approval", "name": name, "args": {}, "approved": approved,
                 "actor": "agent", "time": time.time(), "turn": self._turn_index}
        if recipient:
            entry["recipient"] = recipient[:120]
        self.current.entries.append(entry)
        if png is not None and approved:
            self._turn_stats["images"] += 1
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
        images = ("授权范围内的图片将直接发送，不再逐图询问。" if self.mode.currentData() == "always"
                  else "发送图片前会逐图询问。")
        if not self._confirm(f"允许本机客户端（自报名称 {client}）访问以下数据源？\n{self._source_names()}"
                             f"\n{self.mode.currentText()}\n导出目录 {self.config.directory or '无'}\n"
                             f"{images}对方可能将摘要和图片发往外部模型。"):
            return None
        try:
            grant = self._grant("外部 MCP", client=client)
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
        # A round, borderless action button beside the context ring.
        self.go.setStyleSheet(self.go.styleSheet() + "QPushButton { border-radius: 13px;"
                              " border-color: transparent; }"
                              "QPushButton:hover, QPushButton:focus { border-color: transparent; }")
        theme.set_button_icon(self.go, "ic_fluent_stop_regular" if running else "ic_fluent_send_regular",
                              16, on_accent=not running)
        self.make_flow.setEnabled(not running)
        for widget in (self.sessions, self.fresh, self.search):
            widget.setEnabled(not running)
        self._render_sessions()
        self._emit_activity()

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
        # 最小化里的 show() 会把显示事件留到收起之后才送到；窗口已经不可见时不能据此改状态。
        if not self._collapsing and self.isVisible():
            if self._surface != "window":
                # 任何途径重新显示窗口（浮标、顶部栏按钮）都回到「窗口」这一态。
                self._surface = "window"
                self.pet.set_wanted(False)
            self._unread = False
            self._emit_activity()
            card = self._card
            if card is not None:
                QTimer.singleShot(0, lambda: self._reveal_card(card))

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and self.isMinimized() and not self._collapse_pending:
            # showMinimized() 发出状态事件之后还会再 show() 一次：推迟到下一拍再收起，
            # 那时窗口确实处于最小化；原生标题栏的最小化走同一条路径。
            self._collapse_pending = True
            QTimer.singleShot(0, self._collapse_now)

    def _collapse_now(self):
        self._collapse_pending = False
        if self.isMinimized():
            self.collapse()

    def _reveal_card(self, card):
        """重新显示窗口后把挂起的授权卡片滚进可视区；卡片可能已经随对话重绘被销毁。"""
        try:
            if not sip.isdeleted(card):
                self.scroll.ensureWidgetVisible(card)
        except RuntimeError:
            pass

    # ------------------------------------------------------------------- surface

    @property
    def surface(self):
        """Agent 此刻所在的位置：``window`` 窗口、``pet`` 浮标、``hidden`` 浮标被用户隐藏。"""
        return self._surface

    def activity(self):
        """给浮标与顶部栏标记用的状态和一行说明；只读，不改任何状态。"""
        return activity_state(self)

    def _emit_activity(self):
        state, detail = self.activity()
        previous, self._state, self._detail = self._state, state, detail
        self.activity_changed.emit(state, detail)
        if state == "waiting" and previous != "waiting" and self._surface == "hidden":
            self._notify_hidden()

    def collapse(self):
        """最小化按钮：收成浮标。窗口只是隐藏，回合、MCP 连接和临时密钥都保留。"""
        if self._collapsing:
            return
        self._collapsing = True
        try:
            self.hide()
            self.setWindowState(Qt.WindowNoState)
            if self.isVisible():
                self.hide()
        finally:
            self._collapsing = False
        self._surface = "pet"
        self.pet.set_wanted(True)
        self._emit_activity()

    def expand(self):
        """回到窗口：浮标单击、右键菜单、顶部栏按钮和收起期间的确认框都走这里。"""
        self._surface = "window"
        self.pet.set_wanted(False)
        opener = getattr(self.host, "open_agent", None)
        if callable(opener):
            opener()
        else:
            self.refresh_sources()
            self.showNormal()
            self.raise_()
            self.activateWindow()
        self._emit_activity()

    def hide_pet(self):
        """浮标右键「隐藏浮标」：Agent 继续运行，屏幕上只留顶部栏的状态标记。"""
        self._surface = "hidden"
        self.pet.set_wanted(False)
        self._emit_activity()

    def _notify_hidden(self):
        """浮标被隐藏时进入待确认：顶部栏标记之外再给一条提示，Agent 正卡在用户这里。"""
        manager = getattr(self.host, "toast_manager", None)
        if manager is None:
            return
        try:
            manager.show(f"Agent {self._detail}", level="info", title="Agent")
        except (RuntimeError, TypeError):
            pass

    @staticmethod
    def _confirm_label(text):
        first = text.splitlines()[0].strip() if text else ""
        return first if len(first) <= 24 else first[:23] + "…"

    def _mark_unread(self):
        """窗口不在眼前时结束的回合留一个未读标记；重新打开窗口时清掉。"""
        if self.isVisible():
            return
        entries = self.current.entries if self.current is not None else []
        last = entries[-1] if entries else None
        if last is not None and last.get("kind") == "notice":
            self._unread_text = last.get("text", "")
        else:
            self._unread_text = "回复已完成，点开查看"
        self._unread = True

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
            scope = self._grant_scope(settings)
            if scope != self._scope:
                self._memory.clear()
                self._scope = scope
            continuing = prompt.lower().startswith(("继续", "接着", "重试", "continue", "resume", "retry"))
            if not continuing:
                self._memory.writes.clear()
                self._memory.uncertain = False
            verified = self._memory.verify(self.host.source_manager, self.config.directory)
            self.session = self._grant("Agent", settings=settings, goal=prompt)
            focus = None
            if not self.config.chat_only and self.host.source_manager.active_id in self.sources:
                focus = {"source_id": self.host.source_manager.active_id,
                         "page_id": self.host.left_workspace.current_page_id}
            if verified:
                focus = dict(focus or {}, verified_writes=verified)
            turn = Turn(settings, {} if self.config.chat_only else self.session.available(),
                             prompt, effort=self.effort.currentData(), focus=focus,
                             history=self.current.messages, steps=self.config.steps,
                             budget=self.config.remaining(self.current.tokens),
                             context=self.config.context_tokens,
                             on_compact=lambda count, ok: self.compacted.emit(turn, count, ok))
            self.turn = turn
            self._turn_started = time.time()
            self._stop_code = ""
            self._turn_stats = {"calls": 0, "failures": 0, "images": 0}
        except (Rejected, OSError, ValueError) as exc:
            self.session = None
            code = getattr(exc, "code", "请检查模型地址和输出目录。")
            self._record({"kind": "notice", "text": _HINTS.get(code, code), "code": str(code)[:64]})
            self._save_current()
            if code not in ("write_unknown", "result_missing"):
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
        self._record({"kind": "notice", "text": f"已自动压缩较早的 {count} 条对话记录。{suffix}",
                      "code": "compacted"})
        if self.turn is None:
            self._save_current()

    def _flush(self):
        if not self._dirty:
            return
        for widget in self._dirty:
            widget.render()
        self._dirty.clear()
        # A selection in a streaming reply must not be scrolled out from under the pointer.
        if self._follow and not self._selecting():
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
        self._emit_activity()
        self.replies = queue.Queue()
        threading.Thread(target=_request, args=(turn, self.replies,
                                                lambda name, text: self.delta.emit(turn, name, text)),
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
                self._emit_activity()
                started = time.monotonic()
                name, args, data = turn.execute_next(self.session)
                duration = time.monotonic() - started
                if self.turn is not turn:
                    return
                self._report(name, args, data, call_id=turn.last_call_id, duration=duration)
                if turn.recovery.stop and not turn.pending:
                    raise Rejected(turn.recovery.stop)
                self.timer.start()
            elif self.replies is None:
                self._start_request(turn)
            elif not self.replies.empty():
                response, error = self.replies.get_nowait()
                self.replies = None
                self.busy.hide()
                self._emit_activity()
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
            reason = _HINTS.get(code, code)
            if turn.recovery.last_failure and code == turn.recovery.stop:
                name, data = turn.recovery.last_failure
                detail = data.get("next_action") or reason
                reason = f"已完成 {len(turn.summary)} 步 · {name} · {detail}"
                if code == "recovery_limit":
                    reason += " " + _HINTS[code]
            if code in ("budget_exceeded", "step_limit", "context_exceeded", "incomplete_response"):
                pages = dict.fromkeys(r["result_page_id"] for r in turn.summary
                                      if r.get("verified") and r.get("result_page_id"))
                if pages:
                    reason += " 宿主已登记并回读结果页 " + "、".join(pages) + "。可输入“继续”核对。"
            self._stop_code = str(code)[:64]
            self._record({"kind": "notice", "text": "已停止 · " + reason, "code": self._stop_code})
            self._finish()

    def cancel(self):
        self._memory.plots.clear()
        self._memory.versions.clear()
        if self.turn:
            if self.session:
                self.session.runs.end("cancelled")
            self._stop_code = "cancelled"
            self._record({"kind": "notice", "text": "已停止后续操作，已发出的请求仍可能计费。",
                          "code": "cancelled"})
        self._finish()

    def _finish(self):
        self.timer.stop()
        self._flush()
        if self._card:
            self._card.cancel()
        if self._pending:
            self._pending.exit(0)
        self._card = self._pending = None
        self._awaiting_name = ""
        for widget, entry in self._live:
            entry["text"] = widget.text
        self._live.clear()
        turn = self.turn
        if turn is not None:
            self.current.messages = clean_history(turn.messages[1:])
            self.current.tokens += turn.tokens
            self.current.context_tokens = turn.used
            self._record_turn(turn)
        if self.session:
            self.session.revoke(end_turn=True)
        self.turn = self.session = self.replies = None
        self._reply = self._thought = None
        self.busy.hide()
        self._running(False)
        self._sync_usage()
        self._save_current()
        self._mark_unread()
        self._emit_activity()

    def _record_turn(self, turn):
        """One observation per finished turn: model, prompt, tools, usage and why it stopped."""
        report = turn.report()
        self.current.turns.append({
            "index": len(self.current.turns),
            "started": self._turn_started,
            "ended": time.time(),
            "actor": "agent",
            "endpoint_host": report["endpoint_host"],
            "model": report["model"],
            "effort": report["effort"],
            "prompt_fingerprint": report["prompt_fingerprint"],
            "tools": report["tools"],
            "tool_fingerprint": report["tool_fingerprint"],
            "context_window": report["context_window"],
            "steps_limit": report["steps_limit"],
            "budget": report["budget"],
            "chat_only": bool(self.config.chat_only),
            "grant_mode": str(self.mode.currentData() or ""),
            "source_count": len(self.sources),
            "requests": report["requests"],
            "compactions": report["compactions"],
            "tool_calls": self._turn_stats["calls"],
            "tool_failures": self._turn_stats["failures"],
            "images_approved": self._turn_stats["images"],
            "stop_code": self._stop_code,
            "recovery_rounds": report["recovery_rounds"],
            "tokens": report["tokens"],
            "context_tokens": report["context_tokens"],
        })
        instruction = report["instruction"]
        if len(self.current.prompts) < MAX_PROMPTS and len(instruction) <= MAX_PROMPT_TEXT:
            self.current.prompts.setdefault(report["prompt_fingerprint"], instruction)
        self._turn_index = len(self.current.turns)

    def _export_session(self, session):
        """Write one redacted record of the session the user picked; nothing is uploaded."""
        if self.turn is not None:
            return
        if session is self.current:
            self._save_current()
        secrets = [provider.key for provider in self.config.providers] + list(self.config.temp_keys.values())
        if self.config.unsaved is not None:  # a provider whose save failed is in use for this session
            secrets.append(self.config.unsaved.key)
        try:
            dialog = ExportDialog(session, secrets=secrets, context={"qt": qVersion()}, parent=self)
            if dialog.exec_() != QDialog.Accepted:
                return
            bundle = dialog.bundle()
        except ValueError:
            QMessageBox.warning(self, "BandScope Agent", "这份会话记录过大，无法导出。")
            return
        folder = self.config.export_directory() or QStandardPaths.writableLocation(QStandardPaths.DocumentsLocation)
        path, _ = QFileDialog.getSaveFileName(
            self, "导出会话记录", str(Path(folder) / export.default_filename(session)), "ZIP 压缩包 (*.zip)")
        if not path:
            return
        try:
            export.write_bundle(path, bundle)
        except OSError:
            QMessageBox.warning(self, "BandScope Agent", "导出失败：无法写入所选位置。")
            return
        self.config.set_export_directory(str(Path(path).parent))
        self._export_done(path)

    def _export_done(self, path):
        box = QMessageBox(self)
        box.setWindowTitle("导出会话记录")
        box.setTextFormat(Qt.PlainText)
        box.setText(f"已导出到\n{path}\n\n压缩包不会自动上传，请检查后再发送。")
        reveal = box.addButton("打开所在文件夹", QMessageBox.ActionRole)
        box.addButton(QMessageBox.Ok)
        box.exec_()
        if box.clickedButton() is reveal:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def done(self, code):
        self.cancel()
        dialog, self._flow_dialog = self._flow_dialog, None
        if dialog is not None:
            try:
                dialog.close()
            except RuntimeError:
                pass
        self._memory.clear()
        self._scope = None
        self._disconnect()
        self.config.clear_temp_keys()
        self._save_current()
        # 关闭是真正的收尾：浮标与顶部栏标记都收起，隐藏与未读清零，下次折叠时浮标重新出现。
        self._surface = "window"
        self._unread = False
        self._unread_text = ""
        self._confirming = False
        self._awaiting_name = ""
        self.pet.set_wanted(False)
        self._emit_activity()
        super().done(code)
