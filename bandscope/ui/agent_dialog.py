"""Modeless agent chat bound to a window-level task controller.

Three columns: session history on the left, the conversation and composer in the middle,
tool call history in a collapsible panel on the right. The dialog is a view over the
TaskController contract (plan §8.6): it forwards commands, renders entry/card/state/notice
events and keeps no task business state of its own.
"""
from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from PyQt5 import sip
from PyQt5.QtCore import (
    QEvent, QPoint, QRectF, QSize, QStandardPaths, Qt, QTimer, QUrl, pyqtSignal, qVersion,
)
from PyQt5.QtGui import (
    QColor, QDesktopServices, QFontMetrics, QPainter, QPen, QPixmap, QStandardItem,
    QStandardItemModel, QTextCursor,
)
from PyQt5.QtWidgets import (
    QActionGroup, QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
    QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem, QMenu, QMessageBox, QPushButton,
    QScrollArea, QSizePolicy, QStyledItemDelegate, QVBoxLayout, QWidget,
)

from bandscope.agent import export
from bandscope.agent.deepseek import ENDPOINT, list_models
from bandscope.agent.sessions import Session, auto_title, tool_entry
from bandscope.agent.tools import Rejected
from bandscope.app.mcp_bridge import WindowBridge
from bandscope.ui import theme
from bandscope.ui.agent_cards import (
    CARD_ENTRY_KINDS, CARD_KINDS, ENTRY_CARD_KINDS, _project_missing, make_card,
)
from bandscope.ui.agent_common import (
    WAITING_STATES, _FlowLayout, _Fold, _HINTS, _Markdown, _Prompt, WheelLockedComboBox,
    _bubble, _button, _icon_button, _line, _mono, _note, _plot_label, card_waits_for_user,
    format_tokens, measurement_text, open_skill_store, snapshot_pending_cards,
    snapshot_skill_ids, snapshot_sources, task_state_kind,
)
from bandscope.ui.agent_export_dialog import ExportDialog
from bandscope.ui.agent_pet import AgentPet, activity_state

#: Marks the provider caption rows of the model list; model rows carry (provider id, model).
_CAPTION = Qt.UserRole + 1

_BUILTIN_LABELS = {"plan": "计划模式", "goal": "目标模式"}
_BUILTIN_SUMMARIES = {
    "plan": "先讨论并制定计划，确认后执行",
    "goal": "描述要达到的结果和限制，我会持续执行并核验",
}
_BUILTIN_NAMES = ("计划模式", "目标模式")
_WORK_MODES = (("处理分析", "analysis"), ("插件制作", "authoring"))
_POLICY_LABELS = {"ask": "每次询问", "auto": "自动授权", "always": "始终允许"}
POLICY_WARNING = ("插件制作模式下选择「始终允许」：生成的 Python 标准插件会自动在主程序内运行，"
                  "拥有当前系统用户的权限。请只在检查源码并信任后继续。")
_SNAPSHOT_DEFAULTS = {
    "running": False, "state": "idle", "work_mode": "analysis", "policy": "auto",
    "builtin": None, "skills": [], "sources": [], "source_count": 0, "usage": {},
    "can_send": True, "can_stop": False, "pending_cards": [], "restorable": False,
    "session_id": None, "title": None, "tokens": 0, "project": None,
}
_CHIP_TEXT_WIDTH = 150
_CHIP_PUNCTUATION = "，。；：、（(【[「『"


def _normalise_snapshot(snapshot):
    data = dict(_SNAPSHOT_DEFAULTS)
    if isinstance(snapshot, dict):
        data.update(snapshot)
    data["skills"] = snapshot_skill_ids(data)
    data["sources"] = snapshot_sources(data)
    if not isinstance(data.get("source_count"), int) or isinstance(data.get("source_count"), bool):
        data["source_count"] = len(data["sources"])
    data["pending_cards"] = snapshot_pending_cards(data)
    if not isinstance(data.get("usage"), dict):
        data["usage"] = data.get("usage") if data.get("usage") is not None else {}
    return data


class _FallbackController:
    """Contract-shaped stand-in used only while the real TaskController module is absent."""

    def __init__(self, window, config, *, store=None, listener=None, clock=None, transport=None):
        self.window = window
        self.config = config
        self.listener = listener
        self._snapshot = dict(_SNAPSHOT_DEFAULTS, skills=[], sources=[])

    def snapshot(self):
        return dict(self._snapshot)

    def tick(self):
        return None

    def send(self, text):
        return None

    def stop(self):
        return None

    def pause(self):
        return None

    def resume(self):
        return None

    def set_work_mode(self, mode):
        return None

    def set_policy(self, level):
        return None

    def set_builtin(self, name):
        return None

    def set_skills(self, ids):
        return None

    def toggle_source(self, source_id, on):
        return None

    def set_directory(self, path):
        return None

    def answer(self, card_id, answers):
        return None

    def cancel_card(self, card_id):
        return None

    def plan_action(self, card_id, version, action):
        return None

    def skill_action(self, card_id, action, **edits):
        return None

    def plugin_action(self, card_id, action):
        return None

    def choice_action(self, card_id, choice):
        return None

    def approve(self, card_id):
        return None

    def decline(self, card_id):
        return None

    def set_project(self, project_id):
        return None

    def recent_projects(self):
        return []

    def select_session(self, session_id):
        return None

    def set_effort(self, effort):
        return None

    def restore_continue(self):
        return None

    def restore_end(self):
        return None

    def close(self):
        return None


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


def _bubble_qss():
    return (
        f"QPushButton {{ background: {theme.BG_2}; color: {theme.TEXT_1};"
        f" border: 1px solid {theme.BORDER_HEX}; border-radius: 13px;"
        " padding: 0 12px; min-height: 26px; font-size: 12px; text-align: left; }"
        f"QPushButton:hover {{ background: {theme.BG_3}; }}"
        f"QPushButton:disabled {{ color: {theme.TEXT_3}; }}"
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


class _Chip(QFrame):
    """One selected Skill inside the input box: elided name and a close button."""

    def __init__(self, key, text, full_text, on_close, *, closable=True, close_tip="", parent=None):
        super().__init__(parent)
        self.key = key
        self.full_name = full_text
        self._on_close = on_close
        self.setObjectName("agentChip")
        self.setStyleSheet(
            f"QFrame#agentChip {{ background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 2, 4, 2)
        layout.setSpacing(4)
        self.label_widget = QLabel(text)
        self.label_widget.setTextFormat(Qt.PlainText)
        self.label_widget.setToolTip(full_text)
        self.label_widget.setAccessibleName(full_text)
        self.label_widget.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        metrics = QFontMetrics(self.label_widget.font())
        elided = metrics.elidedText(full_text, Qt.ElideRight, _CHIP_TEXT_WIDTH)
        self.label_widget.setText(elided)
        layout.addWidget(self.label_widget)
        self.close_button = QPushButton("×")
        self.close_button.setObjectName("chipClose")
        self.close_button.setFixedSize(18, 18)
        self.close_button.setCursor(Qt.PointingHandCursor)
        self.close_button.setAutoDefault(False)
        self.close_button.setDefault(False)
        self.close_button.setAccessibleName(f"关闭 {full_text}")
        self.close_button.setToolTip(close_tip or f"移除 {full_text}")
        self.close_button.setEnabled(bool(closable))
        self.close_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 13px; padding: 0; min-width: 18px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
            f"QPushButton:disabled {{ color: {theme.TEXT_3}; }}")
        self.close_button.clicked.connect(self._clicked)
        layout.addWidget(self.close_button)

    def _clicked(self):
        if self.close_button.isEnabled() and callable(self._on_close):
            self._on_close()

    @property
    def text(self):
        return self.label_widget.text()


class _ChipRow(QWidget):
    """Wrapping container for selected Skill chips; hidden entirely when nothing is selected."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.flow = _FlowLayout(self, margin=0, h_spacing=6, v_spacing=4)
        self.setLayout(self.flow)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.hide()

    def clear(self):
        while self.flow.count():
            item = self.flow.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()

    def add_chip(self, chip):
        self.flow.addWidget(chip)
        self._sync_height()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_height()

    def _sync_height(self):
        width = self.width() if self.width() > 0 else 320
        self.setFixedHeight(max(24, self.flow.heightForWidth(width)))


class AgentDialog(QDialog):
    models_ready = pyqtSignal(str, list)
    models_failed = pyqtSignal(str, str)
    external_changed = pyqtSignal()
    activity_changed = pyqtSignal(str, str)
    skills_changed = pyqtSignal()

    def __init__(self, window, controller=None, skill_store=None):
        super().__init__(window)
        self.setWindowTitle("BandScope Agent")
        self.setWindowFlag(Qt.WindowMinMaxButtonsHint)
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry().width() if screen is not None else 1280
        self.resize(min(1180, max(820, available - 80)), 760)
        self.host = window
        self.config = window.agent_config
        self._built = False
        self._closed = False
        self._confirming = False
        self._awaiting_name = ""
        self._unread = False
        self._unread_text = ""
        self._mcp_seen = 0.0
        self._surface = "window"
        self._collapsing = False
        self._collapse_pending = False
        self._state, self._detail = "idle", "空闲"
        self._live = []
        self._dirty = []
        self._follow = True
        self._all = []
        self._tool_items = {}
        self._fetching = set()
        self._shown = None
        self._external_text = "未启用"
        self._external_config = ""
        self._scope = None
        self._turn_index = 0
        self._cards = {}
        self._card_widgets = {}
        self._entry_widgets = {}
        self._waiting_widget = None
        self._card = None
        self._pending = None
        self._suggest_items = []
        self._suggest_span = None
        self._suppress_suggest = False
        self._chip_signature = None
        self._chip_widgets = {}
        self._work_mode = "analysis"
        self._policy = "auto"
        self._selecting_session = False
        self._deferred_events = []
        self._recent_projects_cache = []
        self._recent_rows = []
        self.current = None
        self.sources = set()
        self._snapshot = _normalise_snapshot({})
        if skill_store is None:
            skill_store = getattr(self.config, "skill_store", None)
        if skill_store is None:
            skill_store = getattr(window, "skill_store", None)
        self.skills_store = skill_store if skill_store is not None else open_skill_store()
        self.bridge = WindowBridge(
            self, self._pair, lambda name, args, data: self._report(
                name, args, data, "mcp", client=getattr(self.bridge.protocol, "client", "")))
        if controller is None:
            controller = self._make_controller()
        self.controller = controller
        snapshot = self._safe_snapshot()
        if snapshot:
            self._snapshot = _normalise_snapshot(snapshot)
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config.changed.connect(self._config_changed)
        self._build()
        self.pet = AgentPet(window, self)
        self.pet.open_requested.connect(self.expand)
        self.pet.hide_requested.connect(self.hide_pet)
        self.activity_changed.connect(self.pet.refresh)
        self._apply_snapshot(self._snapshot)
        self._reload_sessions()
        self._config_changed()
        self._emit_activity()
        self.timer = QTimer(self, interval=50)
        self.timer.timeout.connect(self._tick)
        self.timer.start()

    # ---------------------------------------------------------------- controller

    def _make_controller(self):
        try:
            from bandscope.app.agent_task_controller import TaskController
        except Exception:
            return _FallbackController(self.host, self.config, listener=self._on_event)
        return TaskController(self.host, self.config, listener=self._on_event)

    def _safe_snapshot(self):
        getter = getattr(self.controller, "snapshot", None)
        if not callable(getter):
            return {}
        try:
            snapshot = getter()
        except Exception:
            return {}
        return snapshot if isinstance(snapshot, dict) else {}

    def _read_snapshot(self):
        snapshot = self._safe_snapshot()
        if snapshot:
            self._apply_snapshot(snapshot)

    def _cmd(self, command, *args, **kwargs):
        method = getattr(self.controller, command, None)
        result = None
        if callable(method):
            result = method(*args, **kwargs)
        self._read_snapshot()
        return result

    def _tick(self):
        if not self._built:
            return
        self._flush()
        tick = getattr(self.controller, "tick", None)
        if callable(tick):
            tick()

    def _on_event(self, event):
        if not isinstance(event, dict) or not self._built:
            return
        if self._selecting_session:
            self._deferred_events.append(event)
            return
        kind = str(event.get("type") or "")
        if kind == "state":
            snapshot = event.get("snapshot")
            if isinstance(snapshot, dict):
                self._apply_snapshot(snapshot)
                self._refresh_sessions_from_state()
        elif kind == "entry":
            entry = event.get("entry")
            if isinstance(entry, dict):
                self._apply_entry(entry)
        elif kind == "card":
            card = event.get("card")
            if isinstance(card, dict):
                self._apply_card(card)
        elif kind == "notice":
            self._handle_notice_event(event)

    def _handle_notice_event(self, event):
        text = str(event.get("text") or "")
        if not text:
            return
        last = self.current.entries[-1] if self.current and self.current.entries else None
        if last and last.get("kind") == "notice" and last.get("text") == text:
            return
        entry = {"kind": "notice", "text": text, "time": time.time(), "turn": self._turn_index}
        code = event.get("code")
        if code is not None:
            entry["code"] = str(code)[:64]
        self._apply_entry(entry)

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
        self._built = True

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
            "QListWidget { background: transparent; border: none; }"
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
        page.setMinimumWidth(320)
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

        self.recent_panel = QFrame()
        self.recent_panel.setObjectName("recentProjects")
        self.recent_panel.setStyleSheet(
            f"QFrame#recentProjects {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}")
        recent_layout = QVBoxLayout(self.recent_panel)
        recent_layout.setContentsMargins(12, 10, 12, 10)
        recent_layout.setSpacing(8)
        recent_head = QHBoxLayout()
        recent_head.setContentsMargins(0, 0, 0, 0)
        recent_head.setSpacing(6)
        recent_title = QLabel("最近作品")
        recent_title.setStyleSheet(theme.card_title_qss())
        self.open_projects_dir_button = _button("打开制作目录", self._open_projects_directory,
                                                "quiet")
        recent_head.addWidget(recent_title)
        recent_head.addStretch(1)
        recent_head.addWidget(self.open_projects_dir_button)
        recent_layout.addLayout(recent_head)
        self.recent_body = QWidget()
        self.recent_body_layout = QVBoxLayout(self.recent_body)
        self.recent_body_layout.setContentsMargins(0, 0, 0, 0)
        self.recent_body_layout.setSpacing(6)
        recent_layout.addWidget(self.recent_body)
        self.recent_panel.hide()
        layout.addWidget(self.recent_panel)

        self.restore_bar = QFrame()
        self.restore_bar.setObjectName("restoreBar")
        self.restore_bar.setStyleSheet(
            f"QFrame#restoreBar {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}")
        restore_row = QHBoxLayout(self.restore_bar)
        restore_row.setContentsMargins(10, 6, 10, 6)
        restore_row.setSpacing(6)
        self.restore_label = _note("")
        restore_row.addWidget(self.restore_label, 1)
        self.restore_continue_button = _button("继续", lambda: self._cmd("restore_continue"), "primary")
        self.restore_end_button = _button("结束任务", lambda: self._cmd("restore_end"), "quiet")
        restore_row.addWidget(self.restore_continue_button)
        restore_row.addWidget(self.restore_end_button)
        self.restore_bar.hide()
        layout.addWidget(self.restore_bar)

        self.policy_warning = QLabel(POLICY_WARNING)
        self.policy_warning.setWordWrap(True)
        self.policy_warning.setTextFormat(Qt.PlainText)
        self.policy_warning.setStyleSheet(
            f"color: {theme.WARNING}; font-size: 12px; padding: 4px 6px;"
            f" background: {theme.BG_2}; border: 1px solid {theme.WARNING}; border-radius: {theme.R_M}px;")
        self.policy_warning.hide()
        layout.addWidget(self.policy_warning)

        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        self.work_bubble = QPushButton("处理分析 ▾")
        self.work_bubble.setObjectName("workModeBubble")
        self.work_bubble.setAccessibleName("工作模式：处理分析")
        self.work_bubble.setCursor(Qt.PointingHandCursor)
        self.work_bubble.setStyleSheet(_bubble_qss())
        self.work_bubble.setToolTip("切换工作模式")
        self.work_bubble.clicked.connect(self._open_work_menu)
        self.source_bubble = QPushButton("数据源 · 0 ▾")
        self.source_bubble.setObjectName("sourceBubble")
        self.source_bubble.setAccessibleName("数据源")
        self.source_bubble.setCursor(Qt.PointingHandCursor)
        self.source_bubble.setStyleSheet(_bubble_qss())
        self.source_bubble.setToolTip("选择 Agent 可以访问的数据源")
        self.source_bubble.clicked.connect(self._open_source_menu)
        self.project_chip = QFrame()
        self.project_chip.setObjectName("projectChip")
        self.project_chip.setStyleSheet(
            f"QFrame#projectChip {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        chip_layout = QHBoxLayout(self.project_chip)
        chip_layout.setContentsMargins(8, 2, 4, 2)
        chip_layout.setSpacing(4)
        self.project_label = QLabel("")
        self.project_label.setTextFormat(Qt.PlainText)
        self.project_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        self.project_clear_button = QPushButton("×")
        self.project_clear_button.setObjectName("projectClear")
        self.project_clear_button.setFixedSize(18, 18)
        self.project_clear_button.setCursor(Qt.PointingHandCursor)
        self.project_clear_button.setAutoDefault(False)
        self.project_clear_button.setDefault(False)
        self.project_clear_button.setToolTip("解除作品绑定")
        self.project_clear_button.setAccessibleName("解除作品绑定")
        self.project_clear_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 13px; padding: 0; min-width: 18px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}")
        self.project_clear_button.clicked.connect(self._clear_project)
        chip_layout.addWidget(self.project_label)
        chip_layout.addWidget(self.project_clear_button)
        self.project_chip.hide()
        # 数据源紧贴在工作模式右侧；绑定的作品标签跟在数据源之后。
        top.addWidget(self.work_bubble)
        top.addWidget(self.source_bubble)
        top.addWidget(self.project_chip)
        top.addStretch(1)
        layout.addLayout(top)

        composer = QFrame()
        composer.setObjectName("composer")
        composer.setStyleSheet(
            f"QFrame#composer {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        self.composer = composer
        box = QVBoxLayout(composer)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(6)
        self.prompt = _Prompt()
        self.prompt.setPlaceholderText("描述你想进行的分析…")
        self.prompt.setMinimumHeight(48)
        self.prompt.setMaximumHeight(132)
        self.prompt.setStyleSheet(
            "QPlainTextEdit { background: transparent; border: none; padding: 2px 4px; }")
        self.prompt.submitted.connect(self.start)
        self.prompt.textChanged.connect(self._update_suggest)
        self.prompt.cursorPositionChanged.connect(self._update_suggest)
        self.prompt.compositionChanged.connect(self._composition_changed)
        self.prompt.key_handler = self._prompt_key
        box.addWidget(self.prompt)
        self.chips_row = _ChipRow(composer)
        row = QHBoxLayout()
        row.setSpacing(4)
        self.plus = _button("＋", self._open_skill_menu, "quiet")
        self.plus.setFixedSize(28, 26)
        self.plus.setStyleSheet(self.plus.styleSheet() + "QPushButton { font-size: 16px; padding: 0; }")
        self.plus.setAccessibleName("Skill")
        self.plus.setToolTip("选择 Skill")
        self.model = WheelLockedComboBox()
        self.model.setModel(QStandardItemModel(self.model))
        self.model.setItemDelegate(_ModelPopup(self.model))
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.model.setCompleter(None)
        self.model.setMaxVisibleItems(14)
        self.model.setMinimumWidth(90)
        self.model.setMaximumWidth(240)
        self.model.lineEdit().setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; padding: 0; color: {theme.TEXT_1}; }}")
        self.model.view().setMinimumWidth(260)
        self.model.setToolTip("模型")
        self.effort = WheelLockedComboBox()
        for title, value in (("关闭", "off"), ("low", "low"), ("medium", "medium"),
                             ("high", "high"), ("xhigh", "xhigh"), ("max", "max")):
            self.effort.addItem(title, value)
        self.effort.setCurrentIndex(5)
        self.effort.setMinimumWidth(64)
        self.mode = WheelLockedComboBox()
        for title, value, tip in (
                ("每次询问", "ask", "每一步操作前都询问"),
                ("自动授权", "auto", "发送图片、导出、删除页面、点工具栏、菜单或插件命令时询问"),
                ("始终允许", "always", "授权范围内直接发送图片、导出和删除页面。登记科研结果仍需确认")):
            self.mode.addItem(title, value)
            self.mode.setItemData(self.mode.count() - 1, tip, Qt.ToolTipRole)
        self.mode.setCurrentIndex(1)
        self.mode.setMinimumWidth(84)
        self.pause_button = _button("暂停", self._pause_or_resume, "quiet")
        self.pause_button.setToolTip("暂停任务")
        self.pause_button.hide()
        self.go = _icon_button("ic_fluent_send_regular", "发送 (Enter)", self._send_or_stop, "primary")
        self.usage = _ContextRing()
        for combo in (self.model, self.effort, self.mode):
            combo.setStyleSheet(_bar_combo_qss())
        row.addWidget(self.plus)
        row.addWidget(self.model)
        row.addWidget(self.effort)
        row.addWidget(self.mode)
        row.addWidget(self.pause_button)
        row.addStretch(1)
        row.addWidget(self.usage)
        row.addWidget(self.go)
        box.addLayout(row)
        self._style_go(False)
        layout.addWidget(composer)

        self.suggest = QListWidget(self)
        self.suggest.setObjectName("skillSuggest")
        self.suggest.setFocusPolicy(Qt.NoFocus)
        self.suggest.setStyleSheet(
            f"QListWidget {{ background: {theme.BG_2}; color: {theme.TEXT_1};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: {theme.R_M}px;"
            " font-size: 12px; outline: none; }"
            f"QListWidget::item {{ padding: 4px 8px; }}"
            f"QListWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}")
        self.suggest.hide()
        self.suggest.itemClicked.connect(self._suggest_clicked)

        self.model.activated.connect(self._model_chosen)
        self.model.lineEdit().editingFinished.connect(self._model_chosen)
        self.effort.currentIndexChanged.connect(self._effort_changed)
        self.mode.currentIndexChanged.connect(self._policy_changed)
        return page

    def _style_go(self, stop):
        theme.style_push_button(self.go, "secondary" if stop else "primary")
        # A round, borderless action button beside the context ring.
        self.go.setStyleSheet(self.go.styleSheet() + "QPushButton { border-radius: 13px;"
                              " border-color: transparent; }"
                              "QPushButton:hover, QPushButton:focus { border-color: transparent; }")
        theme.set_button_icon(self.go, "ic_fluent_stop_regular" if stop else "ic_fluent_send_regular",
                              16, on_accent=not stop)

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

    # ------------------------------------------------------------------ snapshot

    def _task_active(self, snapshot=None):
        snapshot = snapshot or self._snapshot
        kind = task_state_kind(snapshot.get("state"))
        return bool(snapshot.get("running")) or kind in (
            "preparing", "running", "waiting_answer", "waiting_approval", "waiting_plan",
            "waiting_background")

    def _work_mode_locked(self, snapshot=None):
        snapshot = snapshot or self._snapshot
        kind = task_state_kind(snapshot.get("state"))
        if kind in ("paused", "done", "stopped", "idle"):
            return False
        return self._task_active(snapshot) or kind in ("preparing", "running")

    def _running_actively(self, snapshot=None):
        snapshot = snapshot or self._snapshot
        kind = task_state_kind(snapshot.get("state"))
        if kind in ("paused", "done", "stopped", "idle"):
            return False
        return bool(snapshot.get("running")) or kind not in ("paused",)

    def _apply_snapshot(self, snapshot):
        if not self._built:
            self._snapshot = _normalise_snapshot(snapshot)
            return
        previous = self._snapshot
        snap = _normalise_snapshot(snapshot)
        self._snapshot = snap
        self.sources = set(snap["sources"])
        policy = str(snap.get("policy") or "auto")
        if policy not in _POLICY_LABELS:
            policy = "auto"
        self._policy = policy
        index = self.mode.findData(policy)
        if index >= 0 and index != self.mode.currentIndex():
            self.mode.blockSignals(True)
            self.mode.setCurrentIndex(index)
            self.mode.blockSignals(False)
        work_mode = str(snap.get("work_mode") or "analysis")
        if work_mode not in ("analysis", "authoring"):
            work_mode = "analysis"
        self._work_mode = work_mode
        mode_label = "插件制作" if work_mode == "authoring" else "处理分析"
        self.work_bubble.setText(f"{mode_label} ▾")
        self.work_bubble.setAccessibleName(f"工作模式：{mode_label}")
        locked = self._work_mode_locked(snap)
        self.work_bubble.setToolTip("任务运行中，请先暂停或结束任务再切换工作模式" if locked
                                    else "切换工作模式")
        self.work_bubble.setEnabled(True)
        self.work_bubble.setProperty("locked", locked)
        sources = snap["sources"]
        count = snap.get("source_count")
        if not isinstance(count, int) or isinstance(count, bool):
            count = len(sources)
        if sources:
            count = len(sources)
        self.source_bubble.setText(f"数据源 · {count} ▾")
        self._sync_source_tooltip()
        self._sync_policy_warning(policy, work_mode)
        self._sync_controls(snap)
        self._sync_chips(snap)
        self._sync_restore(snap)
        self._sync_usage()
        self._sync_hint()
        self._sync_session_metadata(snap)
        self._sync_project_indicator(snap)
        self._sync_recent_panel()
        scope = self._current_scope(snap)
        if self._scope is not None and scope != self._scope:
            self._disconnect()
        self._scope = scope
        previous_active = self._task_active(previous)
        now_active = self._task_active(snap)
        new_kind = task_state_kind(snap.get("state"))
        if previous_active and not now_active and not self.isVisible():
            text = None
            entries = self.current.entries if self.current is not None else []
            last = entries[-1] if entries else None
            if last is not None and last.get("kind") == "notice":
                text = last.get("text") or None
            elif new_kind == "done":
                text = "任务已完成，点开查看"
            elif last is not None and last.get("kind") == "assistant":
                text = "回复已完成，点开查看"
            self._mark_unread(text)
        self._update_pending_widget()
        self._emit_activity()

    def _sync_policy_warning(self, policy, work_mode):
        self.policy_warning.setVisible(policy == "always" and work_mode == "authoring")

    def _sync_controls(self, snap):
        kind = task_state_kind(snap.get("state"))
        active = self._task_active(snap)
        paused = kind == "paused"
        stop_available = active or paused or bool(snap.get("can_stop"))
        self._style_go(stop_available)
        self.go.setToolTip("停止" if stop_available else "发送 (Enter)")
        self.pause_button.setVisible(active or paused)
        self.pause_button.setText("继续" if paused else "暂停")
        self.pause_button.setToolTip("继续任务" if paused else "暂停任务")
        self.pause_button.setEnabled(active or paused)
        for widget in (self.sessions, self.fresh, self.search):
            widget.setEnabled(not active)
        if active and not paused:
            self.busy.setText("正在后台计算…" if kind == "waiting_background" else "正在思考…")
            self.busy.show()
        else:
            self.busy.hide()

    def _sync_restore(self, snap):
        restorable = snap.get("restorable")
        if restorable:
            text = "上次的任务尚未完成。可选择继续或结束任务。"
            if isinstance(restorable, dict):
                goal = restorable.get("goal") or restorable.get("title")
                if goal:
                    text = f"上次的任务尚未完成：{goal}"
            self.restore_label.setText(text)
            self.restore_bar.show()
        else:
            self.restore_bar.hide()

    def _current_scope(self, snap=None):
        snap = snap or self._snapshot
        provider = self.config.current()
        provider_key = (provider.id if provider is not None else None,
                        provider.endpoint if provider is not None else "",
                        provider.model if provider is not None else "")
        return (str(snap.get("policy") or "auto"),
                tuple(sorted(str(item) for item in (snap.get("sources") or []))),
                self.config.directory, bool(self.config.chat_only), provider_key)

    def _sync_session_metadata(self, snap):
        sid = snap.get("session_id")
        switched = False
        if isinstance(sid, str) and sid and (self.current is None or self.current.id != sid):
            stored = None
            try:
                stored = self.config.sessions.load(sid)
            except (OSError, ValueError):
                stored = None
            if stored is None:
                stored = next((s for s in self._all if s.id == sid), None)
            if stored is not None:
                self.current = stored
                switched = True
        changed = False
        if self.current is not None:
            title = snap.get("title")
            if isinstance(title, str) and title and self.current.title != title:
                self.current.title = title
                changed = True
            tokens = snap.get("tokens")
            if isinstance(tokens, int) and not isinstance(tokens, bool) and tokens >= 0 \
                    and self.current.tokens != tokens:
                self.current.tokens = tokens
                changed = True
        if switched:
            self._render_current()
        elif changed and self._built:
            self._render_sessions()

    def _refresh_sessions_from_state(self):
        if not self._built:
            return
        try:
            listing = self.config.sessions.list()
        except OSError:
            listing = []
        self._all = listing
        if self.current is not None:
            stored = next((s for s in self._all if s.id == self.current.id), None)
            if stored is not None:
                snap = self._snapshot
                if not isinstance(snap.get("title"), str) or not snap.get("title"):
                    self.current.title = stored.title
                tokens = snap.get("tokens")
                if not isinstance(tokens, int) or isinstance(tokens, bool):
                    self.current.tokens = stored.tokens
                elif tokens == 0 and stored.tokens:
                    self.current.tokens = stored.tokens
        self._render_sessions()

    # -------------------------------------------------------------- project binding

    def _sync_project_indicator(self, snap=None):
        if not self._built:
            return
        snap = snap or self._snapshot
        project = snap.get("project")
        if not isinstance(project, dict) or not (project.get("project_id") or project.get("name")):
            self.project_chip.hide()
            self.project_label.setText("")
            self.project_label.setToolTip("")
            self.project_chip.setToolTip("")
            return
        pid = str(project.get("project_id") or "")
        name = str(project.get("name") or "").strip()
        version = str(project.get("version") or "").strip()
        if _project_missing(project):
            text = f"作品缺失：{name or pid}"
            color = theme.WARNING
        else:
            text = name or pid
            if version:
                text += f" v{version}"
            color = theme.TEXT_1
        self.project_label.setText(text)
        self.project_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        tooltip = pid or name
        self.project_label.setToolTip(tooltip)
        self.project_chip.setToolTip(tooltip)
        self.project_chip.show()

    def _clear_project(self):
        return self._cmd("set_project", None)

    def _recent_blank(self):
        return self._work_mode == "authoring" and (self.current is None or not self.current.entries)

    def _refresh_recent_projects(self):
        getter = getattr(self.controller, "recent_projects", None)
        items = []
        if callable(getter):
            try:
                items = getter()
            except Exception:
                items = []
        if not isinstance(items, (list, tuple)):
            items = []
        self._recent_projects_cache = [dict(item) for item in items if isinstance(item, dict)]
        return self._recent_projects_cache

    def _sync_recent_panel(self):
        if not self._built or not hasattr(self, "recent_panel"):
            return
        if not self._recent_blank():
            self.recent_panel.hide()
            return
        self._refresh_recent_projects()
        self._render_recent_panel()
        self.recent_panel.show()

    def _render_recent_panel(self):
        while self.recent_body_layout.count():
            item = self.recent_body_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._recent_rows = []
        items = self._recent_projects_cache
        if not items:
            self.recent_body_layout.addWidget(_note("还没有制作过的作品。"))
            return
        bound_id = None
        project = self._snapshot.get("project")
        if isinstance(project, dict):
            bound_id = str(project.get("project_id") or "")
        for item in items:
            pid = str(item.get("project_id") or "")
            name = str(item.get("name") or pid or "未命名作品")
            version = str(item.get("version") or "")
            row = QFrame()
            row.setObjectName("recentRow")
            row.setStyleSheet(
                f"QFrame#recentRow {{ background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX};"
                f" border-radius: {theme.R_M}px; }}")
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(8, 6, 8, 6)
            row_layout.setSpacing(8)
            text_col = QVBoxLayout()
            text_col.setContentsMargins(0, 0, 0, 0)
            text_col.setSpacing(2)
            title_parts = [name]
            if version:
                title_parts.append(f"v{version}")
            if pid and pid == bound_id:
                title_parts.append("（当前绑定）")
            title_label = QLabel(" ".join(title_parts))
            title_label.setTextFormat(Qt.PlainText)
            title_label.setStyleSheet(
                f"color: {theme.TEXT_1}; font-size: 12px; font-weight: 600;")
            title_label.setToolTip(pid)
            text_col.addWidget(title_label)
            meta_parts = []
            modified = item.get("modified")
            if isinstance(modified, (int, float)) and not isinstance(modified, bool) and modified > 0:
                meta_parts.append(time.strftime("%Y-%m-%d %H:%M", time.localtime(modified)))
            installed = str(item.get("installed_version") or "").strip()
            if installed:
                meta_parts.append(f"已安装 v{installed}")
            else:
                meta_parts.append("未安装")
            if item.get("complete") is False:
                meta_parts.append("工程不完整")
            meta_label = _note(" · ".join(meta_parts))
            meta_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            text_col.addWidget(meta_label)
            row_layout.addLayout(text_col, 1)
            button = _button("继续", lambda _checked=False, p=pid: self._continue_project(p),
                             "secondary")
            button.setProperty("projectId", pid)
            row_layout.addWidget(button)
            self.recent_body_layout.addWidget(row)
            self._recent_rows.append({"project": dict(item), "button": button, "widget": row})

    def _continue_project(self, project_id):
        if not project_id:
            return False
        self._cmd("set_project", project_id)
        return True

    def _open_projects_directory(self):
        hook = getattr(self.controller, "open_projects_directory", None)
        if callable(hook):
            try:
                hook()
            except Exception:
                pass
            return True
        self._refresh_recent_projects()
        self._render_recent_panel()
        return False

    def _show_window(self):
        if self.surface != "window" or not self.isVisible():
            self.expand()
        else:
            opener = getattr(self.host, "open_agent", None)
            if callable(opener):
                opener()
            else:
                self.raise_()
                self.activateWindow()
        self._unread = False
        self._emit_activity()

    def continue_authoring(self, plugin_id):
        """Show the window, switch to 插件制作 (pausing/ending a running task first) and bind a project."""
        self._show_window()
        if self._work_mode_locked():
            self._notice("任务运行中，请先暂停或结束任务再切换到插件制作模式。")
            return False
        if not self._choose_work_mode("authoring"):
            return False
        if plugin_id:
            self._cmd("set_project", plugin_id)
        self._sync_recent_panel()
        return True

    # ------------------------------------------------------------------ skill store

    def _skill_items(self):
        try:
            items = list(self.skills_store.list())
        except Exception:
            return []
        return [item for item in items if getattr(item, "name", "") not in _BUILTIN_NAMES]

    def _skill_name(self, skill_id):
        try:
            item = self.skills_store.get(skill_id)
        except Exception:
            item = None
        if item is not None and getattr(item, "name", ""):
            return item.name
        for item in self._skill_items():
            if getattr(item, "id", None) == skill_id:
                return item.name
        return skill_id

    # ------------------------------------------------------------------ input area

    def _sync_chips(self, snapshot=None):
        snapshot = snapshot or self._snapshot
        builtin = snapshot.get("builtin")
        if builtin not in _BUILTIN_LABELS:
            builtin = None
        skill_ids = []
        for sid in snapshot.get("skills") or []:
            if sid not in skill_ids:
                skill_ids.append(sid)
        running_active = self._running_actively(snapshot)
        specs = []
        if builtin is not None:
            label = _BUILTIN_LABELS[builtin]
            closable = not running_active
            tip = (f"请先暂停或结束任务，再关闭「{label}」" if not closable else f"关闭{label}")
            specs.append((("builtin", builtin), label, label, closable, tip, builtin))
        for sid in skill_ids:
            name = self._skill_name(sid)
            specs.append((("skill", sid), name, name, True, f"移除 {name}", sid))
        signature = [(spec[0], spec[1], spec[3], spec[4]) for spec in specs]
        if signature == self._chip_signature:
            return
        self._chip_signature = signature
        self.chips_row.clear()
        self.chip_widgets = {}
        for key, label, full, closable, tip, value in specs:
            if key[0] == "builtin":
                callback = (lambda name=value: self._close_builtin(name))
            else:
                callback = (lambda sid=value: self._close_skill(sid))
            chip = _Chip(key, label, full, callback, closable=closable, close_tip=tip,
                         parent=self.chips_row)
            self.chips_row.add_chip(chip)
            self.chip_widgets[key] = chip
        box = self.composer.layout()
        if specs:
            if box.indexOf(self.chips_row) == -1:
                box.insertWidget(1, self.chips_row)
            self.chips_row.show()
            QTimer.singleShot(0, self._safe_chip_height)
        else:
            if box.indexOf(self.chips_row) != -1:
                box.removeWidget(self.chips_row)
            self.chips_row.hide()

    def _close_builtin(self, name):
        if self._snapshot.get("builtin") != name:
            return False
        if self._running_actively():
            return False
        self._cmd("set_builtin", None)
        return True

    def _close_skill(self, skill_id):
        ids = list(self._snapshot.get("skills") or [])
        if skill_id in ids:
            ids = [item for item in ids if item != skill_id]
            self._cmd("set_skills", ids)
        return True

    def _choose_builtin(self, name):
        if name not in _BUILTIN_LABELS:
            return False
        if self._snapshot.get("builtin") == name:
            return True
        self._cmd("set_builtin", name)
        return True

    def _toggle_skill(self, skill_id):
        ids = list(self._snapshot.get("skills") or [])
        if skill_id in ids:
            ids = [item for item in ids if item != skill_id]
        else:
            if skill_id in ids:
                return False
            ids = ids + [skill_id]
        self._cmd("set_skills", ids)
        return True

    def _work_menu(self):
        menu = QMenu(self)
        locked = self._work_mode_locked()
        current = self._snapshot.get("work_mode", "analysis")
        group = QActionGroup(menu)
        group.setExclusive(True)
        for label, mode in _WORK_MODES:
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(current == mode)
            action.setEnabled(not locked)
            action.setData(mode)
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, m=mode: self._choose_work_mode(m))
        return menu

    def _open_work_menu(self):
        if self._work_mode_locked():
            self._notice("任务运行中，请先暂停或结束任务再切换工作模式。")
            return
        self._work_menu().exec_(self.work_bubble.mapToGlobal(QPoint(0, self.work_bubble.height())))

    def _choose_work_mode(self, mode):
        if mode not in ("analysis", "authoring"):
            return False
        if self._work_mode_locked():
            return False
        if self._snapshot.get("work_mode", "analysis") == mode:
            return True
        self._cmd("set_work_mode", mode)
        return True

    def _source_menu(self):
        menu = QMenu(self)
        selected = set(self._snapshot.get("sources") or [])
        for source in self.host.source_manager:
            action = menu.addAction(f"{source.alias}  ·  {source.session_id[:8]}")
            action.setCheckable(True)
            action.setChecked(source.session_id in selected)
            action.setData(source.session_id)
            action.toggled.connect(lambda on, sid=source.session_id: self._toggle_source(sid, on))
        menu.addSeparator()
        refresh = menu.addAction("刷新列表", self.refresh_sources)
        refresh.setData("refresh")
        return menu

    def _open_source_menu(self):
        self._source_menu().exec_(self.source_bubble.mapToGlobal(
            QPoint(0, self.source_bubble.height())))

    def _skill_menu(self):
        menu = QMenu(self)
        builtin = self._snapshot.get("builtin")
        group = QActionGroup(menu)
        group.setExclusive(True)
        for value, label in (("plan", "计划模式"), ("goal", "目标模式")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(builtin == value)
            action.setData(("builtin", value))
            action.setToolTip(_BUILTIN_SUMMARIES[value])
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, v=value: self._choose_builtin(v))
        selected = set(self._snapshot.get("skills") or [])
        for item in self._skill_items():
            action = menu.addAction(item.name)
            action.setCheckable(True)
            action.setChecked(item.id in selected)
            action.setData(("skill", item.id))
            if getattr(item, "summary", ""):
                action.setToolTip(item.summary)
            action.triggered.connect(lambda _checked=False, sid=item.id: self._toggle_skill(sid))
        return menu

    def _open_skill_menu(self):
        self._skill_menu().exec_(self.plus.mapToGlobal(QPoint(0, -self.plus.height() * 2)))

    def _open_source_menu_action(self):
        return self._open_source_menu()

    def _policy_changed(self):
        if not self._built:
            return
        level = self.mode.currentData()
        if level and level != self._snapshot.get("policy"):
            self._cmd("set_policy", level)

    # ------------------------------------------------------------------ slash

    def _composition_changed(self, _composing):
        self._update_suggest()

    def _prompt_key(self, event):
        if self._suggest_open():
            key = event.key()
            if key in (Qt.Key_Up, Qt.Key_Down):
                self._suggest_move(-1 if key == Qt.Key_Up else 1)
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter) and not event.modifiers() & Qt.ShiftModifier:
                self._choose_suggest(self.suggest.currentRow())
                return True
            if key == Qt.Key_Escape:
                self._close_suggest()
                return True
        return False

    def _suggest_open(self):
        return not self.suggest.isHidden() and self.suggest.count() > 0

    def _command_fragment(self):
        cursor = self.prompt.textCursor()
        if cursor.hasSelection():
            return None
        text = self.prompt.toPlainText()
        position = cursor.position()
        if position > len(text):
            return None
        before = text[:position]
        line_start = before.rfind("\n") + 1
        line = before[line_start:]
        slash = line.rfind("/")
        if slash < 0:
            return None
        fragment = line[slash:]
        if any(ch.isspace() for ch in fragment):
            return None
        if slash > 0:
            previous = line[slash - 1]
            if not (previous.isspace() or previous in _CHIP_PUNCTUATION or ord(previous) > 127):
                return None
        return line_start + slash, position, fragment[1:]

    def _candidate_items(self, query):
        needle = query.casefold()
        items = []
        for value, label in (("plan", "计划模式"), ("goal", "目标模式")):
            if needle in label.casefold():
                items.append(("builtin", value, label, _BUILTIN_SUMMARIES[value]))
        for skill in self._skill_items():
            name = getattr(skill, "name", "")
            if needle in name.casefold():
                items.append(("skill", skill.id, name, getattr(skill, "summary", "") or ""))
        return items

    def _update_suggest(self):
        if not self._built:
            return
        if self._suppress_suggest or self.prompt.is_composing():
            self._close_suggest()
            return
        fragment = self._command_fragment()
        if fragment is None:
            self._close_suggest()
            return
        start, end, query = fragment
        items = self._candidate_items(query)
        if not items:
            self._close_suggest()
            return
        self._suggest_span = (start, end)
        self._suggest_items = items
        self.suggest.clear()
        for kind, value, name, summary in items:
            entry = QListWidgetItem(name)
            entry.setData(Qt.UserRole, (kind, value))
            if summary:
                entry.setToolTip(summary)
            self.suggest.addItem(entry)
        self.suggest.setCurrentRow(0)
        width = min(420, max(220, self.prompt.width()))
        height = min(200, max(28, len(items) * 26 + 6))
        self.suggest.setFixedSize(width, height)
        anchor = self.prompt.mapTo(self, QPoint(0, 0))
        self.suggest.move(anchor.x(), max(0, anchor.y() - height))
        self.suggest.show()
        self.suggest.raise_()

    def _close_suggest(self):
        self.suggest.hide()
        self.suggest.clear()
        self._suggest_items = []
        self._suggest_span = None

    def _suggest_move(self, delta):
        count = self.suggest.count()
        if count <= 0:
            return
        row = (self.suggest.currentRow() + delta) % count
        self.suggest.setCurrentRow(row)

    def _suggest_clicked(self, item):
        row = self.suggest.row(item)
        self._choose_suggest(row)

    def _choose_suggest(self, index):
        if index < 0 or index >= len(self._suggest_items):
            return False
        kind, value, name, _summary = self._suggest_items[index]
        span = self._suggest_span
        if span is not None:
            start, end = span
            self._suppress_suggest = True
            try:
                cursor = self.prompt.textCursor()
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.KeepAnchor)
                cursor.insertText("/" + name)
                self.prompt.setTextCursor(cursor)
            finally:
                self._suppress_suggest = False
        self._close_suggest()
        if kind == "builtin":
            if self._snapshot.get("builtin") != value:
                self._cmd("set_builtin", value)
        else:
            ids = list(self._snapshot.get("skills") or [])
            if value not in ids:
                self._cmd("set_skills", ids + [value])
        self.prompt.setFocus()
        return True

    # ------------------------------------------------------------------ sending

    def _pause_or_resume(self):
        kind = task_state_kind(self._snapshot.get("state"))
        if kind == "paused":
            return self._cmd("resume")
        return self._cmd("pause")

    def _send_or_stop(self):
        kind = task_state_kind(self._snapshot.get("state"))
        if self._task_active() or kind == "paused" or bool(self._snapshot.get("can_stop")):
            return self._cmd("stop")
        return self.start()

    def _notice(self, text, code=""):
        entry = {"kind": "notice", "text": str(text), "time": time.time(), "turn": self._turn_index}
        if code:
            entry["code"] = str(code)[:64]
        self._apply_entry(entry)

    def start(self):
        prompt = self.prompt.toPlainText().strip()
        if not prompt:
            return False
        if not self._snapshot.get("can_send", True):
            return False
        self._close_suggest()
        method = getattr(self.controller, "send", None)
        try:
            result = method(prompt) if callable(method) else None
        except Rejected as exc:
            code = getattr(exc, "code", "operation_failed")
            self._notice(_HINTS.get(code, str(code)), str(code)[:64])
            if code not in ("write_unknown", "result_missing"):
                self._open_settings()
            return False
        except (OSError, ValueError) as exc:
            code = getattr(exc, "code", "请检查模型地址和输出目录。")
            self._notice(_HINTS.get(code, str(code)), str(code)[:64])
            return False
        failed = result is False or (isinstance(result, dict) and result.get("ok") is False)
        if failed:
            if isinstance(result, dict):
                code = str(result.get("error") or result.get("code") or "")
                if code:
                    self._notice(_HINTS.get(code, code), code[:64])
            return False
        self._suppress_suggest = True
        try:
            self.prompt.clear()
        finally:
            self._suppress_suggest = False
        self._close_suggest()
        self._read_snapshot()
        if self._snapshot.get("skills"):
            # The selection for this message is snapshotted by the controller; ordinary Skills
            # leave the input on success. Built-in Skills stay until the task completes.
            try:
                self._cmd("set_skills", [])
            except Exception:
                pass
        return True

    def _send_or_stop_clicked(self):
        return self._send_or_stop()

    # ------------------------------------------------------------------ cards/entries

    def _card_from_entry(self, entry):
        if not isinstance(entry, dict):
            return None
        raw = entry.get("card") or entry.get("payload") or entry.get("data")
        if isinstance(raw, dict):
            card = dict(raw)
        else:
            card = {key: value for key, value in entry.items()
                    if key not in ("kind", "time", "turn", "id")}
        kind = entry.get("kind")
        if not card.get("kind"):
            card["kind"] = ENTRY_CARD_KINDS.get(kind, kind)
        if kind == "skill" or card.get("kind") == "skill":
            card["kind"] = "skill_preview"
        if card.get("id") is None and entry.get("id") is not None:
            card["id"] = entry.get("id")
        return card if card.get("kind") in CARD_KINDS else None

    def _latest_plan_id(self):
        latest = None
        if self.current is None:
            return None
        for entry in self.current.entries:
            if self._entry_is_card(entry):
                card = self._card_from_entry(entry)
                if card is not None and card.get("kind") == "plan":
                    latest = str(card.get("id") or "")
        return latest

    @staticmethod
    def _entry_is_card(entry):
        return isinstance(entry, dict) and entry.get("kind") in ENTRY_CARD_KINDS

    def _card_dispatch(self, command, *args, **kwargs):
        if command == "locate_artifact":
            return self._locate_artifact(*args, **kwargs)
        result = self._cmd(command, *args, **kwargs)
        if command == "skill_action":
            self.skills_changed.emit()
        return result

    def _locate_artifact(self, artifact):
        host = self.host
        for attr in ("locate_artifact", "open_artifact"):
            hook = getattr(host, attr, None)
            if callable(hook):
                try:
                    return hook(artifact)
                except TypeError:
                    continue
        if isinstance(artifact, dict):
            ref = str(artifact.get("ref") or "")
            if ref and Path(ref).exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(ref))
                return True
            label = artifact.get("label") or ref or "未提供位置"
        else:
            label = str(artifact)
        self._notice(f"无法定位产物：{label}")
        return False

    def _merge_card_data(self, card):
        if not isinstance(card, dict) or not card.get("kind"):
            return None
        cid = str(card.get("id") or "")
        if not cid:
            return None
        if self.current is None:
            self.current = self._blank()
        entry_kind = CARD_ENTRY_KINDS.get(card.get("kind"), "card")
        target = None
        for item in self.current.entries:
            if item.get("kind") == entry_kind:
                item_card = self._card_from_entry(item)
                if item_card is not None and str(item_card.get("id") or "") == cid:
                    target = item
                    break
        flat = {"kind": entry_kind, "id": cid}
        for key, value in card.items():
            if key != "kind":
                flat[key] = value
        if target is None:
            target = dict(flat, time=time.time(), turn=self._turn_index)
            self.current.entries.append(target)
        else:
            stamp = target.get("time")
            turn = target.get("turn")
            target.clear()
            target.update(flat)
            target["time"] = stamp if isinstance(stamp, (int, float)) else time.time()
            if isinstance(turn, int):
                target["turn"] = turn
        return target

    def _apply_card(self, card, entry=None):
        if not isinstance(card, dict) or not card.get("kind"):
            return None
        cid = str(card.get("id") or "")
        if not cid:
            return None
        target = self._merge_card_data(card)
        if target is None:
            return None
        self._cards[cid] = card
        widget = self._card_widgets.get(cid)
        if widget is not None and not sip.isdeleted(widget):
            widget.update_card(card)
            self._entry_widgets[id(target)] = widget
        else:
            active = True
            if card.get("kind") == "plan":
                active = (cid == self._latest_plan_id())
            widget = make_card(card, self._card_dispatch, active=active)
            if widget is not None:
                self._add(widget)
                self._card_widgets[cid] = widget
                self._entry_widgets[id(target)] = widget
        if card.get("kind") == "plan":
            self._refresh_plan_activity()
        self._update_pending_widget()
        self._sync_recent_panel()
        self._emit_activity()
        return target

    def _refresh_plan_activity(self):
        latest = self._latest_plan_id()
        for cid, widget in list(self._card_widgets.items()):
            if sip.isdeleted(widget):
                continue
            card = getattr(widget, "card", None)
            if not isinstance(card, dict) or card.get("kind") != "plan":
                continue
            active = (cid == latest)
            if getattr(widget, "active", None) != active:
                widget.active = active
                widget.update_card(card)

    def _apply_entry(self, entry):
        if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
            return
        if self._entry_is_card(entry):
            card = self._card_from_entry(entry)
            if card is not None:
                self._apply_card(card, entry=entry)
                return
        if self.current is None:
            self.current = self._blank()
        existing = None
        entry_id = entry.get("id")
        if entry_id is not None:
            for item in self.current.entries:
                if item is entry:
                    existing = item
                    break
                if item.get("id") == entry_id and item.get("kind") == entry.get("kind"):
                    existing = item
                    break
        if existing is not None and existing is not entry:
            existing.update(entry)
            self._replace_widget_for_entry(existing)
        elif not any(item is entry for item in self.current.entries):
            self.current.entries.append(entry)
            self._append(entry)
        else:
            self._append(entry)
        if entry.get("kind") == "tool":
            if id(entry) not in self._tool_items:
                self.tool_layout.insertWidget(self.tool_layout.count() - 1, self._tool_item(entry))
            self._sync_tool_button()
        self._sync_hint()
        self._update_pending_widget()
        self._sync_recent_panel()
        self._emit_activity()

    def _replace_widget_for_entry(self, entry):
        old = self._entry_widgets.get(id(entry))
        if old is None or sip.isdeleted(old):
            self._entry_widgets[id(entry)] = self._append(entry)
            return
        if entry.get("kind") in CARD_ENTRY_KINDS:
            card = self._card_from_entry(entry) or {}
            cid = str(card.get("id") or "")
            widget = self._card_widgets.get(cid)
            if widget is not None and not sip.isdeleted(widget):
                widget.update_card(card)
                return
        index = self.feed_layout.indexOf(old)
        new = self._widget(entry)
        if index >= 0:
            self.feed_layout.removeWidget(old)
            old.hide()
            old.setParent(None)
            old.deleteLater()
            self.feed_layout.insertWidget(index, new)
        else:
            self._add(new)
        self._entry_widgets[id(entry)] = new
        if entry.get("kind") in CARD_ENTRY_KINDS:
            card = self._card_from_entry(entry) or {}
            cid = str(card.get("id") or "")
            if cid:
                self._card_widgets[cid] = new

    def _update_pending_widget(self):
        widget = None
        latest_plan = self._latest_plan_id()
        for cid, card in self._cards.items():
            if card.get("kind") == "plan" and cid != latest_plan:
                continue
            if card_waits_for_user(card):
                candidate = self._card_widgets.get(cid)
                if candidate is not None and not sip.isdeleted(candidate):
                    widget = candidate
                    break
        if widget is None and self._snapshot.get("restorable") and self.restore_bar.isVisible():
            widget = self.restore_bar
        self._waiting_widget = widget
        self._card = widget

    def _skill_caption(self, entry):
        names = []
        builtin = entry.get("builtin")
        if builtin in _BUILTIN_LABELS:
            names.append(_BUILTIN_LABELS[builtin])
        raw = entry.get("skill_names") or entry.get("skills") or []
        if isinstance(raw, str):
            raw = [raw]
        for item in raw:
            if isinstance(item, dict):
                label = item.get("name") or item.get("label")
                if label:
                    names.append(str(label))
            elif isinstance(item, str) and item:
                text = item
                if len(text) >= 16 and all(ch in "0123456789abcdef" for ch in text.lower()):
                    text = self._skill_name(text)
                names.append(text)
        if not names:
            return ""
        unique = []
        for name in names:
            if name not in unique:
                unique.append(name)
        return "Skill：" + "、".join(unique)

    def _widget(self, entry):
        kind = entry.get("kind")
        if kind == "user":
            holder = _bubble(entry.get("text", ""))
            caption = self._skill_caption(entry)
            if caption:
                wrap = QWidget()
                layout = QVBoxLayout(wrap)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(2)
                layout.addWidget(holder)
                label = QLabel(caption)
                label.setAlignment(Qt.AlignRight)
                label.setTextFormat(Qt.PlainText)
                label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
                layout.addWidget(label)
                return wrap
            return holder
        if kind == "assistant":
            return self._markdown(entry.get("text", ""))
        if kind == "reasoning":
            return _Fold("思考过程", self._markdown(entry.get("text", "")))
        if kind == "tool":
            return self._tool_line(entry)
        if kind == "approval":
            return _line(f"已{'允许' if entry.get('approved') else '拒绝'} {entry.get('name', '')}")
        if kind == "notice":
            return _line(entry.get("text", ""))
        return _line(entry.get("text", ""))

    # ------------------------------------------------------------------ sessions

    @staticmethod
    def _blank():
        return Session()

    @staticmethod
    def _entry_equivalent(first, second):
        if not isinstance(first, dict) or not isinstance(second, dict):
            return False
        left = {key: value for key, value in first.items() if key not in ("time", "turn")}
        right = {key: value for key, value in second.items() if key not in ("time", "turn")}
        return left == right

    def _merge_entry_data(self, entry, remaining=None):
        if not isinstance(entry, dict) or not isinstance(entry.get("kind"), str):
            return
        if self._entry_is_card(entry):
            card = self._card_from_entry(entry)
            if card is not None:
                self._merge_card_data(card)
            return
        if self.current is None:
            self.current = self._blank()
        entry_id = entry.get("id")
        if entry_id is not None:
            for item in self.current.entries:
                if item.get("id") == entry_id and item.get("kind") == entry.get("kind"):
                    item.update(entry)
                    return
        if remaining:
            for index, item in enumerate(remaining):
                if self._entry_equivalent(item, entry):
                    remaining.pop(index)
                    return
        if not any(item is entry for item in self.current.entries):
            self.current.entries.append(entry)

    def _activate_session(self, session, *, render_list=True):
        self.current = session
        self._deferred_events = []
        self._selecting_session = True
        hook = getattr(self.controller, "select_session", None)
        try:
            if callable(hook):
                try:
                    hook(session.id if session is not None else None)
                except TypeError:
                    hook(session)
        finally:
            self._selecting_session = False
        pending = self._deferred_events
        self._deferred_events = []
        remaining = list(session.entries) if session is not None else []
        for event in pending:
            kind = event.get("type")
            if kind == "entry":
                entry = event.get("entry")
                if isinstance(entry, dict):
                    self._merge_entry_data(entry, remaining)
            elif kind == "card":
                card = event.get("card")
                if isinstance(card, dict):
                    self._merge_card_data(card)
        self._read_snapshot()
        if render_list:
            self._refresh_sessions_from_state()
        self._render_current()
        for event in pending:
            kind = event.get("type")
            if kind == "state":
                snapshot = event.get("snapshot")
                if isinstance(snapshot, dict):
                    self._apply_snapshot(snapshot)
            elif kind == "notice":
                self._handle_notice_event(event)

    def _reload_sessions(self):
        try:
            self._all = self.config.sessions.list()
        except OSError:
            self._all = []
        match = next((s for s in self._all if self.current is not None and s.id == self.current.id), None)
        if match is not None:
            self.current = match
        elif self.current is not None and self.current.entries:
            pass
        else:
            self.current = self._all[0] if self._all else self._blank()
        self._activate_session(self.current)

    def _matches(self, session, needle):
        if needle in session.title.lower():
            return True
        return any(needle in (entry.get("text") or entry.get("name") or "").lower()
                   for entry in session.entries)

    @staticmethod
    def _session_unfinished(session):
        task = getattr(session, "task", None)
        if not isinstance(task, dict) or not task:
            return False
        state = task.get("state")
        if isinstance(state, str) and state.strip():
            return task_state_kind(state) not in ("done", "stopped")
        return bool(task.get("goal") or task.get("id"))

    @staticmethod
    def _session_task_detail(session):
        task = getattr(session, "task", None)
        if not isinstance(task, dict):
            return ""
        state = str(task.get("state") or "").strip()
        kind = task_state_kind(state)
        labels = {
            "preparing": "准备中", "running": "执行中", "waiting_answer": "等待回答",
            "waiting_approval": "等待操作许可", "waiting_plan": "等待计划批准",
            "waiting_background": "等待后台结果", "paused": "暂停", "blocked": "受阻",
        }
        return labels.get(kind, state)

    def _render_sessions(self):
        if self.current is None or not self._built:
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
            unfinished = self._session_unfinished(session)
            item = QListWidgetItem(f"● {session.title}（未完成）" if unfinished else session.title)
            item.setSizeHint(QSize(self.sessions.viewport().width(), 32))
            item.setData(Qt.UserRole, session.id)
            tooltip = (time.strftime("%Y-%m-%d %H:%M", time.localtime(session.updated))
                       + f" · {format_tokens(session.tokens)} tokens")
            if unfinished:
                detail = self._session_task_detail(session)
                marker = "未完成任务" + (f" · 当前状态：{detail}" if detail else "")
                tooltip = marker + " · " + tooltip
            item.setToolTip(tooltip)
            self.sessions.addItem(item)
            if session.id == self.current.id:
                self.sessions.setCurrentItem(item)
        self.sessions.blockSignals(False)

    def _session_selected(self, current, _previous):
        if current is None or self._task_active():
            return
        session_id = current.data(Qt.UserRole)
        if self.current is not None and session_id == self.current.id:
            return
        session = next((s for s in self._all if s.id == session_id), None)
        if session is None:
            return
        previous = self.current
        self._activate_session(session, render_list=False)
        if previous is not None and previous.id not in {s.id for s in self._all}:
            self._drop_session_row(previous.id)

    def _drop_session_row(self, session_id):
        for row in range(self.sessions.count()):
            if self.sessions.item(row).data(Qt.UserRole) == session_id:
                self.sessions.takeItem(row)
                return

    def _new_session(self):
        if self._task_active() or (self.current is not None and not self.current.entries):
            return
        self.search.clear()
        self._activate_session(self._blank())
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
        if item is None or self._task_active():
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
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_3};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}")
        button.clicked.connect(lambda: self._reveal_tool(entry))
        return button

    def _clear_feed(self):
        for index in reversed(range(self.feed_layout.indexOf(self.hint))):
            widget = self.feed_layout.itemAt(index).widget()
            if widget is not None and widget is not self.busy:
                self.feed_layout.takeAt(index)
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._live.clear()
        self._reply = self._thought = None
        self._entry_widgets = {}
        self._card_widgets = {}
        self._waiting_widget = None

    def _render_current(self):
        self._clear_feed()
        self._cards = {}
        if self.current is not None:
            cards = {}
            for entry in self.current.entries:
                if self._entry_is_card(entry):
                    card = self._card_from_entry(entry)
                    if card is not None and card.get("id") is not None:
                        cards[str(card.get("id"))] = card
            self._cards = cards
            latest_plan = self._latest_plan_id()
            for entry in self.current.entries:
                if self._entry_is_card(entry):
                    card = self._card_from_entry(entry)
                    if card is None:
                        continue
                    cid = str(card.get("id") or "")
                    payload = self._cards.get(cid, card) if cid else card
                    active = (cid == latest_plan) if payload.get("kind") == "plan" else True
                    widget = make_card(payload, self._card_dispatch, active=active)
                    if widget is None:
                        continue
                    self._add(widget)
                    if cid:
                        self._card_widgets[cid] = widget
                    self._entry_widgets[id(entry)] = widget
                else:
                    self._append(entry)
        self._render_tools()
        self._sync_hint()
        self._sync_usage()
        self._update_pending_widget()
        self._sync_recent_panel()
        self._emit_activity()
        self._follow = True
        QTimer.singleShot(0, self._safe_to_end)

    def _append(self, entry):
        widget = self._widget(entry)
        self._add(widget)
        self._entry_widgets[id(entry)] = widget
        if self._entry_is_card(entry):
            card = self._card_from_entry(entry)
            if card is not None and card.get("id") is not None:
                self._card_widgets[str(card.get("id"))] = widget
        return widget

    def _record(self, entry):
        entry.setdefault("time", time.time())
        entry.setdefault("turn", self._turn_index)
        if self.current is None:
            self.current = self._blank()
        self.current.entries.append(entry)
        return self._append(entry)

    def _add(self, widget):
        if widget is None:
            return
        self.feed_layout.insertWidget(self.feed_layout.indexOf(self.hint), widget)
        self.hint.hide()
        self._follow = True
        QTimer.singleShot(0, self._safe_to_end)

    def _line(self, text):
        self._add(_line(text))

    def _to_end(self):
        bar = self.scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _safe_to_end(self):
        try:
            if not sip.isdeleted(self):
                self._to_end()
        except RuntimeError:
            pass

    def _safe_chip_height(self):
        try:
            if not sip.isdeleted(self) and not sip.isdeleted(self.chips_row):
                self.chips_row._sync_height()
        except RuntimeError:
            pass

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

    def _flush(self):
        if not self._dirty:
            return
        for widget in list(self._dirty):
            try:
                if not sip.isdeleted(widget):
                    widget.render()
            except RuntimeError:
                pass
        self._dirty.clear()
        # A selection in a streaming reply must not be scrolled out from under the pointer.
        if self._follow and not self._selecting():
            QTimer.singleShot(0, self._safe_to_end)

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
        origin = "外部 MCP" if entry.get("origin") == "mcp" else "Agent"
        body = _mono(json.dumps({"arguments": entry["args"], "result": entry["result"]},
                                ensure_ascii=False, indent=2))
        fold = _Fold(f"{stamp} · {origin} · {entry['name']}  ·  {entry['summary']}", body)
        self._tool_items[id(entry)] = fold
        return fold

    def _render_tools(self):
        for index in reversed(range(self.tool_layout.count() - 1)):
            widget = self.tool_layout.takeAt(index).widget()
            if widget is not None:
                widget.hide()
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
        if self.current is None:
            self.current = self._blank()
        entry = tool_entry(name, args, data, self._summarize(name, data), origin, time.time(),
                           call_id=call_id, duration=duration, turn=self._turn_index, client=client)
        widget = self._record(entry)
        self._entry_widgets[id(entry)] = widget
        self.tool_layout.insertWidget(self.tool_layout.count() - 1, self._tool_item(entry))
        self._sync_tool_button()
        if origin == "mcp":
            self._mcp_seen = time.monotonic()
        self._emit_activity()

    # ------------------------------------------------------------------- service

    def _config_changed(self):
        if not self._built:
            return
        scope = self._current_scope()
        if self._scope is not None and scope != self._scope:
            self._disconnect()
        self._scope = scope
        provider = self.config.current()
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
        try:
            self.config.effort = self.effort.currentData()
        except Exception:
            pass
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
        if not self._built:
            return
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

    def _usage_values(self):
        usage = self._snapshot.get("usage") if isinstance(self._snapshot, dict) else None
        used = None
        tokens = None
        window = None
        if isinstance(usage, dict):
            for key in ("context_tokens", "used"):
                value = usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    used = int(value)
                    break
            for key in ("tokens", "total_tokens", "session_tokens"):
                value = usage.get(key)
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    tokens = int(value)
                    break
            value = usage.get("context_window")
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                window = int(value)
        if used is None:
            used = self.current.context_tokens if self.current is not None else 0
        if tokens is None:
            snapshot_tokens = self._snapshot.get("tokens") if isinstance(self._snapshot, dict) else None
            if not isinstance(snapshot_tokens, int) or isinstance(snapshot_tokens, bool):
                snapshot_tokens = 0
            current_tokens = self.current.tokens if self.current is not None else 0
            if current_tokens or not snapshot_tokens:
                tokens = current_tokens
            else:
                tokens = snapshot_tokens
        if window is None:
            window = self.config.context_tokens
        return used, tokens, window

    def context_usage(self):
        used, _tokens, window = self._usage_values()
        return used, window

    def _sync_usage(self):
        """The ring shows the share of the context window; the tooltip keeps the exact counts."""
        if not self._built:
            return
        used, tokens, window = self._usage_values()
        self.usage.set_usage(used, window)
        text = f"上下文 {format_tokens(used)} / {format_tokens(window)}"
        if self.config.session_tokens:
            text += (f" · 本会话 {format_tokens(tokens)} /"
                     f" {format_tokens(self.config.session_tokens)}")
        elif tokens:
            text += f" · 本会话累计 {format_tokens(tokens)} tokens"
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

    def _effort_changed(self):
        if not self._built:
            return
        effort = self.effort.currentData()
        try:
            self.config.effort = effort
        except Exception:
            pass
        setter = getattr(self.controller, "set_effort", None)
        if callable(setter):
            setter(effort)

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

    # -------------------------------------------------------------------- sources

    def refresh_sources(self):
        self._read_snapshot()
        self._sync_source_tooltip()

    def _sync_source_tooltip(self):
        if not self._built:
            return
        selected = set(self._snapshot.get("sources") or [])
        count = len(selected)
        if not selected:
            value = self._snapshot.get("source_count", count)
            if isinstance(value, int) and not isinstance(value, bool):
                count = value
        names = [source.alias for source in self.host.source_manager
                 if getattr(source, "session_id", None) in selected]
        self.source_bubble.setText(f"数据源 · {count} ▾")
        if names:
            self.source_bubble.setToolTip("已选数据源：" + "、".join(names))
        elif count:
            self.source_bubble.setToolTip(f"数据源（已选 {count} 个）")
        else:
            self.source_bubble.setToolTip("选择 Agent 可以访问的数据源")

    def _sync_plus(self):
        self._sync_source_tooltip()

    def _toggle_source(self, session_id, on):
        self._cmd("toggle_source", session_id, bool(on))

    def _source_names(self):
        selected = set(self._snapshot.get("sources") or [])
        names = [source.alias for source in self.host.source_manager
                 if getattr(source, "session_id", None) in selected]
        return "、".join(names) or "（未选择数据源）"

    def _set_folder(self, path):
        self._cmd("set_directory", path)

    # ------------------------------------------------------------------- confirm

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

    def _show_preview(self, png, receipt):
        if png is not None:
            pixmap = QPixmap()
            if not pixmap.loadFromData(png, "PNG"):
                raise Rejected("empty_plot")
            self._add(_plot_label(pixmap))
        self._add(_line(measurement_text(receipt)))

    def _approve_mcp(self, name, args, *, png=None, recipient=None):
        if png is not None:
            title = f"外部 MCP 请求发送图片 · {name}"
            preview, detail = self._plot_details(recipient, png, args)
            detail += "\n仅发送一次，发送后无法撤回。拒绝后本次连接不再取图。"
            return self._confirm(f"{title}\n{detail}", preview=preview)
        title = f"外部 MCP 请求执行 {name}"
        detail = (measurement_text(args) if name == "commit_result"
                  else json.dumps(args, ensure_ascii=False, indent=2))
        if name == "export_1d" and self.config.directory:
            detail += f"\n\n导出目录 {self.config.directory}"
        return self._confirm(f"{title}\n{detail}")

    def _mcp_grant(self, client):
        hook = getattr(self.controller, "pair_mcp", None) or getattr(self.controller, "mcp_grant", None)
        if callable(hook):
            return hook(client)
        from bandscope.app.agent_operations import AgentSession
        policy = str(self._snapshot.get("policy") or "auto")
        recipient = None
        try:
            settings = self.config.settings()
        except (Rejected, OSError):
            settings = None
        if settings is not None and settings.supports_plot():
            recipient = f"{settings.endpoint} · {settings.model}"
        return AgentSession(
            self.host, set(self._snapshot.get("sources") or []), self.config.directory,
            mode=policy,
            confirm=lambda name, args: self._approve_mcp(name, args),
            show_preview=self._show_preview,
            approve_image=(lambda png, page: self._approve_mcp(
                page["tool"], page, png=png, recipient=recipient)) if recipient else None)

    # ----------------------------------------------------------------- external

    def _external_status(self, text):
        self._external_text = text
        self.external_changed.emit()

    def external_state(self):
        return self._external_text, self._external_config

    def _enable(self):
        if not self.sources:
            self._external_status("请先在右上角「数据源」气泡中选择数据源。")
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
        policy = str(self._snapshot.get("policy") or "auto")
        images = ("授权范围内的图片将直接发送，不再逐图询问。" if policy == "always"
                  else "发送图片前会逐图询问。")
        policy_label = _POLICY_LABELS.get(policy, "自动授权")
        if not self._confirm(f"允许本机客户端（自报名称 {client}）访问以下数据源？\n{self._source_names()}"
                             f"\n{policy_label}\n导出目录 {self.config.directory or '无'}\n"
                             f"{images}对方可能将摘要和图片发往外部模型。"):
            return None
        try:
            grant = self._mcp_grant(client)
        except OSError:
            return None
        self._scope = self._current_scope()
        self._external_status(f"已授权 {client}。切换授权设置或关闭 Agent 会断开。")
        socket = getattr(self.bridge, "socket", None)
        if socket is not None:
            socket.disconnected.connect(self._disconnected)
        return grant

    def _disconnected(self):
        self._external_status("客户端已断开，重新连接需确认。")

    def _disconnect(self):
        self.bridge.stop()
        self._external_config = ""
        self._external_status("未启用")

    # ------------------------------------------------------------------- surface

    @property
    def surface(self):
        """Agent 此刻所在的位置：``window`` 窗口、``pet`` 浮标、``hidden`` 浮标被用户隐藏。"""
        return self._surface

    def activity(self):
        """给浮标与顶部栏标记用的状态和一行说明；只读，不改任何状态。"""
        return activity_state(self)

    def _emit_activity(self):
        if not self._built:
            return
        state, detail = self.activity()
        previous, self._state, self._detail = self._state, state, detail
        self.activity_changed.emit(state, detail)
        if state == "waiting" and previous != "waiting" and self._surface == "hidden":
            self._notify_hidden()

    def collapse(self):
        """最小化按钮：收成浮标。窗口只是隐藏，任务、MCP 连接和临时密钥都保留。"""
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
        QTimer.singleShot(0, self._reveal_pending)
        self._emit_activity()

    def hide_pet(self):
        """浮标右键「隐藏浮标」：Agent 继续运行，屏幕上只留顶部栏的状态标记。"""
        self._surface = "hidden"
        self.pet.set_wanted(False)
        self._emit_activity()

    def _notify_hidden(self):
        """浮标被隐藏时进入等待：顶部栏标记之外再给一条提示，Agent 正卡在用户这里。"""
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

    def _mark_unread(self, text=None):
        """窗口不在眼前时结束的任务留一个未读标记；重新打开窗口时清掉。"""
        if self.isVisible():
            return
        if not text:
            entries = self.current.entries if self.current is not None else []
            last = entries[-1] if entries else None
            if last is not None and last.get("kind") == "notice":
                text = last.get("text") or ""
            elif last is not None and last.get("kind") == "assistant":
                text = "回复已完成，点开查看"
        self._unread_text = text or "回复已完成，点开查看"
        self._unread = True

    def closeEvent(self, event):
        try:
            self.done(QDialog.Rejected)
        except RuntimeError:
            pass
        event.accept()

    def showEvent(self, event):
        super().showEvent(event)
        self.config.reload()
        if not self._task_active():
            self._reload_sessions()
        # 最小化里的 show() 会把显示事件留到收起之后才送到；窗口已经不可见时不能据此改状态。
        if not self._collapsing and self.isVisible():
            if self._surface != "window":
                # 任何途径重新显示窗口（浮标、顶部栏按钮）都回到「窗口」这一态。
                self._surface = "window"
                self.pet.set_wanted(False)
            self._unread = False
            self._sync_recent_panel()
            self._emit_activity()
            if self._waiting_widget is not None:
                QTimer.singleShot(0, self._reveal_pending)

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

    def _reveal_pending(self):
        try:
            if sip.isdeleted(self):
                return
            widget = self._waiting_widget
            if widget is not None:
                self._reveal_card(widget)
        except RuntimeError:
            pass

    def _reveal_card(self, card):
        """重新显示窗口后把挂起的卡片滚进可视区；卡片可能已经随对话重绘被销毁。"""
        try:
            if card is not None and not sip.isdeleted(card):
                self.scroll.ensureWidgetVisible(card)
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ export

    def _export_session(self, session):
        """Write one redacted record of the session the user picked; nothing is uploaded."""
        if self._task_active():
            return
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
        if self._closed:
            return
        self._closed = True
        self.timer.stop()
        close = getattr(self.controller, "close", None)
        if callable(close):
            try:
                close()
            except Exception:
                pass
        self._disconnect()
        self.config.clear_temp_keys()
        # 关闭是真正的收尾：浮标与顶部栏标记都收起，隐藏与未读清零，下次折叠时浮标重新出现。
        self._surface = "window"
        self._unread = False
        self._unread_text = ""
        self._confirming = False
        self._awaiting_name = ""
        self.pet.set_wanted(False)
        self._emit_activity()
        super().done(code)
