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
    QAbstractButton, QActionGroup, QApplication, QComboBox, QDialog, QFileDialog, QFrame, QHBoxLayout,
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
_TOOL_LABELS = {
    "get_workspace": "查看工作区", "describe_page": "查看页面", "observe_plot": "查看图",
    "measure": "测量", "preview": "预览", "commit_result": "提交结果", "manage_view": "管理视图",
    "create_result": "创建结果", "inspect_controls": "查看控件", "operate_control": "调整控件",
    "run_selection_edc": "提取能量曲线", "export_1d": "导出曲线", "export_map": "导出图",
    "list_plugin_actions": "查看插件动作", "describe_plugin_action": "查看插件动作",
    "run_plugin_action": "运行插件动作", "task_status": "查看任务进度", "task_stop": "停止任务",
    "ask_user": "向你提问", "present_plan": "提交计划", "update_goal": "更新目标",
    "propose_skill": "提出 Skill", "query_plugin_api": "查询插件接口",
    "list_projects": "列出插件工程", "find_project": "查找插件工程",
    "read_project_file": "查看工程文件", "write_project_file": "写入工程文件",
    "delete_project_file": "删除工程文件", "diff_project": "查看工程差异",
    "check_project": "检查插件工程", "test_project": "测试插件工程",
    "load_project": "加载插件工程", "reload_project": "重新加载插件工程",
    "run_oneshot_code": "一次性计算",
}
_TOOL_FALLBACK_LABEL = "执行操作"
_FAILURE_FALLBACK_HINT = "这一步没能完成。"


def _tool_label(name):
    return _TOOL_LABELS.get(str(name or ""), _TOOL_FALLBACK_LABEL)


def _failure_summary(data):
    code = str(data.get("error_code") or "")
    return "× " + (_HINTS.get(code) or _FAILURE_FALLBACK_HINT)


def _tool_record_text(entry):
    lines = ["操作：" + str(entry.get("name") or "未知")]
    result = entry.get("result") if isinstance(entry.get("result"), dict) else {}
    for label, key in (("错误码", "error_code"), ("位置", "field"), ("原因", "reason"),
                       ("下一步", "next_action")):
        value = result.get(key)
        if value not in (None, ""):
            lines.append(f"{label}：{value}")
    return "\n".join(lines)
_WORK_MODES = (("处理分析", "analysis"), ("插件制作", "authoring"))
_POLICY_LABELS = {"ask": "每次询问", "auto": "自动授权", "always": "始终允许"}
POLICY_WARNING = ("插件制作模式下选择「始终允许」：生成的 Python 标准插件会自动在主程序内运行，"
                  "拥有当前系统用户的权限。请只在检查源码并信任后继续。")
_SNAPSHOT_DEFAULTS = {
    "running": False, "state": "idle", "work_mode": "analysis", "policy": "auto",
    "builtin": None, "skills": [], "sources": [], "source_count": 0, "usage": {},
    "can_send": True, "can_stop": False, "pending_cards": [], "restorable": False,
    "session_id": None, "title": None, "tokens": 0, "project": None,
    "target": None, "target_pages": [], "current_target": None,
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
    if not isinstance(data.get("target_pages"), list):
        data["target_pages"] = []
    if not isinstance(data.get("target"), dict):
        data["target"] = None
    if not isinstance(data.get("current_target"), dict):
        data["current_target"] = None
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


_SESSION_STATUS_ROLE = Qt.UserRole + 2
_SESSION_STATUS_IDLE = "空闲"
_SESSION_STATUS_RUNNING = "运行中"
_SESSION_STATUS_WAITING = "等你确认"
_SESSION_STATUS_DONE = "已完成"
_SESSION_STATUS_PAUSED = "已暂停"


def _status_color(status):
    if status == _SESSION_STATUS_WAITING:
        return QColor(theme.WARNING)
    if status == _SESSION_STATUS_RUNNING:
        return QColor(theme.ACCENT)
    if status == _SESSION_STATUS_DONE:
        return QColor(theme.SUCCESS)
    if status == _SESSION_STATUS_PAUSED:
        return QColor(theme.TEXT_2)
    return QColor(theme.TEXT_3)


def _card_waiting_detail(kind):
    if kind == "question":
        return "正在等你回答"
    if kind == "plan":
        return "正在等你确认计划"
    if kind == "choice":
        return "正在等你选择"
    if kind == "skill_preview":
        return "正在等你确认 Skill"
    return "正在等你确认"


class _SessionList(QListWidget):
    """Session titles are as wide as the list, so long ones elide instead of scrolling sideways."""

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.count() == 0:
            return
        painter = QPainter(self.viewport())
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            font = painter.font()
            font.setPixelSize(11)
            painter.setFont(font)
            metrics = QFontMetrics(font)
            for row in range(self.count()):
                item = self.item(row)
                status = item.data(_SESSION_STATUS_ROLE)
                if not status:
                    continue
                rect = self.visualItemRect(item)
                if not rect.isValid() or rect.bottom() < 0 or rect.top() > self.viewport().height():
                    continue
                text = str(status)
                width = metrics.width(text) + 10
                box = QRectF(rect.right() - width - 4, rect.top() + 5, width, rect.height() - 10)
                painter.setPen(Qt.NoPen)
                painter.setBrush(QColor(theme.BG_2))
                painter.drawRoundedRect(box, 7, 7)
                painter.setPen(_status_color(status))
                painter.drawText(box, Qt.AlignCenter, text)
        finally:
            painter.end()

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
        self._restoring_draft = False
        self._initial_blank = None
        self._session_summaries = {}
        self._pending_confirms = {}
        self._confirm_hooks = {}
        self._confirm_seq = 0
        self.session_host = None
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
        self.bridge = None
        self._export_jobs = []
        self._export_runner = None
        if controller is None:
            try:
                from bandscope.app.agent_session_host import AgentSessionHost
                self.session_host = AgentSessionHost(
                    window, self.config, store=self.config.sessions,
                    skill_store=self.skills_store, listener=self._on_event)
                initial_id = None
                try:
                    listing = self.config.sessions.list()
                except OSError:
                    listing = []
                if listing:
                    initial_id = listing[0].id
                else:
                    blank = self._blank()
                    self._initial_blank = blank
                    initial_id = blank.id
                self.controller = self.session_host.controller_for(initial_id)
                if self.controller is None:
                    self.session_host = None
            except Exception:
                self.session_host = None
        if self.session_host is not None:
            try:
                self.bridge = self.session_host.ensure_bridge(
                    self, pair=self._pair,
                    report=lambda name, args, data: self._report(
                        name, args, data, "mcp",
                        client=getattr(self.bridge.protocol, "client", "")
                        if self.bridge is not None else ""))
            except Exception:
                self.bridge = None
        if self.bridge is None:
            self.bridge = WindowBridge(
                self, self._pair, lambda name, args, data: self._report(
                    name, args, data, "mcp", client=getattr(self.bridge.protocol, "client", "")))
        if controller is not None:
            self.controller = controller
        elif not hasattr(self, "controller") or self.controller is None:
            self.controller = self._make_controller()
        snapshot = self._safe_snapshot()
        if snapshot:
            self._snapshot = _normalise_snapshot(snapshot)
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config.changed.connect(self._config_changed)
        self._build()
        self.prompt.textChanged.connect(self._draft_changed)
        self.pet = AgentPet(window, self)
        self.pet.open_requested.connect(self.expand)
        self.pet.hide_requested.connect(self.hide_pet)
        self.activity_changed.connect(self.pet.refresh)
        self._apply_snapshot(self._snapshot)
        self._reload_sessions()
        self._bind_session_controllers()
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
        if self.session_host is not None and not self.session_host.closed:
            self._bind_session_controllers()
            self.session_host.tick()
        else:
            tick = getattr(self.controller, "tick", None)
            if callable(tick):
                tick()
        self._poll_export_jobs()

    def _on_event(self, event):
        if not isinstance(event, dict) or not self._built or self._closed:
            return
        if self._selecting_session:
            self._deferred_events.append(event)
            return
        if self.session_host is not None:
            event_sid = event.get("session_id")
            current_id = self.current.id if self.current is not None else None
            if event_sid and (current_id is None or str(event_sid) != str(current_id)):
                self._observe_background_event(str(event_sid), event)
                return
        kind = str(event.get("type") or "")
        if kind == "state":
            snapshot = event.get("snapshot")
            if isinstance(snapshot, dict):
                if self.session_host is not None and self.current is not None:
                    snap_sid = snapshot.get("session_id")
                    if snap_sid and str(snap_sid) != str(self.current.id):
                        return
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

    # ------------------------------------------------------- parallel session state

    def _controller_session_id(self, controller):
        if controller is None:
            return None
        bound = getattr(controller, "bound_session_id", None)
        if isinstance(bound, str) and bound:
            return bound
        session = getattr(controller, "session", None)
        sid = getattr(session, "id", None)
        if isinstance(sid, str) and sid:
            return sid
        try:
            snap = controller.snapshot()
        except Exception:
            snap = None
        if isinstance(snap, dict):
            snap_sid = snap.get("session_id")
            if isinstance(snap_sid, str) and snap_sid:
                return snap_sid
        if controller is getattr(self, "controller", None) and self.current is not None:
            return self.current.id
        return None

    def _install_confirm_hook(self, controller, session_id):
        """Route one controller's synchronous confirm hook through the session-aware view.

        Only the session the user is actually looking at may raise a window-level dialog;
        every other session gets a card in its own conversation instead.
        """
        if controller is None or not session_id:
            return
        if not hasattr(controller, "confirm"):
            return
        if getattr(controller, "closed", False):
            return
        sid = str(session_id)
        existing = getattr(controller, "confirm", None)
        record = self._confirm_hooks.get(id(controller))
        ours = record is not None and record[0] is controller and existing is record[2]
        if existing is not None and not ours:
            return
        if ours and record[1] == sid:
            return

        def hook(name, args, _sid=sid, _controller=controller):
            return self._handle_controller_confirm(_sid, _controller, name, args)

        self._confirm_hooks[id(controller)] = (controller, sid, hook)
        try:
            controller.confirm = hook
        except Exception:
            self._confirm_hooks.pop(id(controller), None)

    def _bind_session_controllers(self):
        host = self.session_host
        if host is None or getattr(host, "closed", False):
            return
        getter = getattr(host, "controllers", None)
        if not callable(getter):
            return
        try:
            controllers = list(getter() or [])
        except Exception:
            controllers = []
        for controller in controllers:
            sid = self._controller_session_id(controller)
            if sid:
                self._install_confirm_hook(controller, sid)

    def _fallback_confirm_text(self, name, args):
        label = _tool_label(name)
        detail = ""
        if isinstance(args, dict):
            detail = "、".join(f"{key}={value}" for key, value in list(args.items())[:6])
        elif args:
            detail = str(args)
        heading = f"允许执行「{label}」？"
        return heading + ("\n" + detail if detail else "")

    def _handle_controller_confirm(self, session_id, controller, name, args):
        text = None
        try:
            builder = getattr(controller, "_confirm_text", None)
            if callable(builder):
                text = builder(name, args)
        except Exception:
            text = None
        if not isinstance(text, str) or not text.strip():
            text = self._fallback_confirm_text(name, args)
        foreground = (self.current is not None
                      and str(session_id) == str(self.current.id)
                      and self.controller is controller
                      and self.isVisible()
                      and self._surface == "window"
                      and not self._confirming
                      and not self._selecting_session)
        if foreground:
            return bool(self._confirm(text))
        return bool(self._defer_background_confirm(str(session_id), controller, name, args, text))

    def _defer_background_confirm(self, session_id, controller, name, args, text):
        """Never pop a modal for a background session: leave a permission card in its own feed."""
        self._confirm_seq += 1
        card_id = "bg-confirm-%d" % self._confirm_seq
        card = {
            "kind": "permission", "id": card_id, "status": "open",
            "title": "后台会话需要你确认",
            "target": self._confirm_label(text) or "后台操作",
            "impact": "该操作来自后台会话，没有弹出会挡住其他会话的对话框。",
            "preview": {"说明": text} if text else {},
            "details": {"name": str(name or ""),
                        "args": args if isinstance(args, dict) else {"value": args}},
            "forced": False,
            "note": "原操作未执行；请在这个会话里确认或拒绝。",
        }
        record = {"card": card, "session_id": session_id, "name": name, "text": text}
        self._pending_confirms.setdefault(session_id, {})[card_id] = record
        live = getattr(controller, "session", None)
        if live is None:
            live = next((s for s in self._all
                         if str(getattr(s, "id", "")) == session_id), None)
        if live is not None:
            entries = getattr(live, "entries", None)
            if isinstance(entries, list) and not any(
                    isinstance(item, dict) and str(item.get("id") or "") == card_id
                    for item in entries):
                entries.append({"kind": "permission", "id": card_id, "card": dict(card),
                                "time": time.time(), "turn": 0})
        summary = self._summary_for_update(session_id)
        pending = list(summary.get("pending_cards") or [])
        if card_id not in pending:
            pending.append(card_id)
        summary["pending_cards"] = pending
        summary["unread"] = True
        summary["updated"] = time.time()
        self._refresh_session_statuses()
        self._emit_activity()
        if self.current is not None and str(self.current.id) == session_id:
            self._render_current()
        return False

    def _is_pending_confirm(self, card_id):
        if self.current is None:
            return None
        return (self._pending_confirms.get(str(self.current.id)) or {}).get(str(card_id))

    def _resolve_pending_confirm(self, card_id, approved):
        if self.current is None:
            return False
        sid = str(self.current.id)
        records = self._pending_confirms.get(sid) or {}
        record = records.pop(str(card_id), None)
        if record is None:
            return False
        if not records:
            self._pending_confirms.pop(sid, None)
        status = "approved" if approved else "declined"
        card = dict(record.get("card") or {})
        card["status"] = status
        session = self.current
        if session is not None:
            for entry in session.entries:
                if isinstance(entry, dict) and str(entry.get("id") or "") == str(card_id):
                    entry["status"] = status
                    if isinstance(entry.get("card"), dict):
                        entry["card"]["status"] = status
                    else:
                        entry["card"] = dict(card)
                    break
        summary = self._summary_for_update(sid)
        summary["pending_cards"] = [item for item in (summary.get("pending_cards") or [])
                                    if str(item) != str(card_id)]
        summary["unread"] = False
        summary["updated"] = time.time()
        notice = {"kind": "notice", "time": time.time(), "turn": self._turn_index,
                  "text": ("已确认后台请求；原操作未执行，请在本会话重新发起。" if approved
                           else "已拒绝后台请求。")}
        if session is not None:
            session.entries.append(notice)
            if getattr(session, "saved", False):
                self._persist(session)
        self._apply_card(card)
        self._apply_entry(notice)
        self._refresh_session_statuses()
        self._emit_activity()
        return True

    def _summary_for(self, session_id):
        key = str(session_id or "")
        if not key:
            return None
        summary = self._session_summaries.get(key)
        if not isinstance(summary, dict) and self.session_host is not None:
            getter = getattr(self.session_host, "session_summary", None)
            if callable(getter):
                try:
                    summary = getter(key)
                except Exception:
                    summary = None
        return summary if isinstance(summary, dict) else None

    def _summary_for_update(self, session_id):
        key = str(session_id or "")
        summary = self._session_summaries.get(key)
        if not isinstance(summary, dict):
            base = self._summary_for(key) or {}
            summary = dict(base)
            summary.setdefault("session_id", key)
            summary.setdefault("unread", False)
            summary.setdefault("state", None)
            summary.setdefault("running", False)
            summary.setdefault("pending_cards", [])
            summary.setdefault("title", "")
            summary.setdefault("last_type", "")
            summary.setdefault("updated", 0.0)
            if not isinstance(summary.get("pending_cards"), list):
                summary["pending_cards"] = list(summary.get("pending_cards") or [])
            self._session_summaries[key] = summary
        return summary

    def _controller_for_status(self, session_id):
        sid = str(session_id or "")
        if not sid:
            return None
        current_controller = getattr(self, "controller", None)
        if (self.current is not None and sid == str(self.current.id)
                and current_controller is not None
                and not getattr(current_controller, "closed", False)):
            return current_controller
        host = self.session_host
        if host is None:
            return None
        peek = getattr(host, "peek_controller", None)
        if callable(peek):
            try:
                controller = peek(sid)
            except Exception:
                controller = None
            if controller is not None and not getattr(controller, "closed", False):
                return controller
        getter = getattr(host, "controllers", None)
        if callable(getter):
            try:
                controllers = list(getter() or [])
            except Exception:
                controllers = []
            for controller in controllers:
                if getattr(controller, "closed", False):
                    continue
                if self._controller_session_id(controller) == sid:
                    return controller
        return None

    @staticmethod
    def _open_card_detail(session):
        entries = getattr(session, "entries", None)
        if not isinstance(entries, list):
            return ""
        latest_plan = None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            card = entry.get("card") if isinstance(entry.get("card"), dict) else entry
            if card.get("kind") == "plan" and card_waits_for_user(card):
                latest_plan = str(card.get("id") or "")
        for entry in reversed(entries):
            if not isinstance(entry, dict):
                continue
            card = entry.get("card") if isinstance(entry.get("card"), dict) else entry
            if not isinstance(card, dict) or not card_waits_for_user(card):
                continue
            if card.get("kind") == "plan" and latest_plan is not None \
                    and str(card.get("id") or "") != latest_plan:
                continue
            return _card_waiting_detail(card.get("kind"))
        return ""

    def _session_status_entry(self, session):
        """Return ``(label, waiting_detail, waiting)`` for one session's current state."""
        sid = str(getattr(session, "id", "") or "")
        is_current = self.current is not None and sid == str(self.current.id)
        controller = self.controller if is_current else self._controller_for_status(sid)
        snap = None
        if controller is not None:
            if is_current and self.controller is controller and isinstance(self._snapshot, dict):
                snap = self._snapshot
            else:
                try:
                    snap = controller.snapshot()
                except Exception:
                    snap = None
                if not isinstance(snap, dict):
                    snap = None
        summary = self._summary_for(sid)
        waiting = False
        detail = ""
        if is_current and getattr(self, "_confirming", False):
            waiting = True
            name = getattr(self, "_awaiting_name", "")
            detail = f"正在等你确认：{name}" if name else "正在等你确认"
        if not waiting and is_current:
            cards = self._cards if isinstance(self._cards, dict) else {}
            latest_plan = None
            getter = getattr(self, "_latest_plan_id", None)
            if callable(getter):
                try:
                    latest_plan = getter()
                except Exception:
                    latest_plan = None
            for cid, card in cards.items():
                if not isinstance(card, dict) or not card_waits_for_user(card):
                    continue
                if card.get("kind") == "plan" and latest_plan is not None and cid != latest_plan:
                    continue
                waiting = True
                detail = _card_waiting_detail(card.get("kind"))
                break
        pending_ids = set()
        if snap is not None:
            pending_ids.update(str(cid) for cid in snapshot_pending_cards(snap)
                               if cid is not None)
        if summary is not None and not is_current:
            for cid in summary.get("pending_cards") or []:
                if cid is not None:
                    pending_ids.add(str(cid))
        if self._pending_confirms.get(sid):
            waiting = True
            if not detail:
                detail = "正在等你确认"
        if not waiting and pending_ids:
            waiting = True
            detail = self._open_card_detail(session) or "正在等你确认"
        kind = task_state_kind((snap or {}).get("state"))
        if not waiting and kind in ("waiting_answer", "waiting_approval", "waiting_plan"):
            waiting = True
            detail = {"waiting_answer": "正在等你回答",
                      "waiting_approval": "正在等你确认",
                      "waiting_plan": "正在等你确认计划"}[kind]
        if waiting:
            return _SESSION_STATUS_WAITING, detail or "正在等你确认", True
        if controller is not None and snap is not None:
            if kind == "paused":
                return _SESSION_STATUS_PAUSED, "", False
            if kind in ("preparing", "running", "waiting_background") or snap.get("running"):
                return _SESSION_STATUS_RUNNING, "", False
            if kind == "done":
                return _SESSION_STATUS_DONE, "", False
            if kind == "stopped":
                if summary is not None and summary.get("unread"):
                    return _SESSION_STATUS_DONE, "", False
                return _SESSION_STATUS_IDLE, "", False
        return _SESSION_STATUS_IDLE, "", False

    def waiting_sessions(self):
        """Every session currently waiting for the user, in list order (read-only)."""
        if not self._built:
            return []
        ordered = list(self._all)
        if self.current is not None and self.current.id not in {s.id for s in ordered}:
            ordered = [self.current] + ordered
        seen = set()
        result = []
        for session in ordered:
            sid = str(getattr(session, "id", "") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            label, detail, waiting = self._session_status_entry(session)
            if waiting:
                result.append({"session_id": sid, "title": getattr(session, "title", ""),
                               "detail": detail, "status": label})
        host = self.session_host
        if host is not None:
            try:
                controllers = list(getattr(host, "controllers", lambda: [])() or [])
            except Exception:
                controllers = []
            for controller in controllers:
                sid = str(self._controller_session_id(controller) or "")
                if not sid or sid in seen:
                    continue
                live = getattr(controller, "session", None)
                if live is None:
                    continue
                seen.add(sid)
                label, detail, waiting = self._session_status_entry(live)
                if waiting:
                    result.append({"session_id": sid,
                                   "title": getattr(live, "title", ""),
                                   "detail": detail, "status": label})
        return result

    def running_sessions(self):
        """Sessions whose live controller is currently running a task (read-only)."""
        if not self._built:
            return []
        ordered = list(self._all)
        if self.current is not None and self.current.id not in {s.id for s in ordered}:
            ordered = [self.current] + ordered
        result = []
        seen = set()
        for session in ordered:
            sid = str(getattr(session, "id", "") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            label, _detail, waiting = self._session_status_entry(session)
            if label == _SESSION_STATUS_RUNNING and not waiting:
                result.append({"session_id": sid, "title": getattr(session, "title", "")})
        return result

    def unread_sessions(self):
        """Background sessions that finished with an unread result (read-only)."""
        if not self._built:
            return []
        ordered = list(self._all)
        if self.current is not None and self.current.id not in {s.id for s in ordered}:
            ordered = [self.current] + ordered
        result = []
        seen = set()
        for session in ordered:
            sid = str(getattr(session, "id", "") or "")
            if not sid or sid in seen:
                continue
            seen.add(sid)
            summary = self._summary_for(sid)
            if not isinstance(summary, dict) or not summary.get("unread"):
                continue
            label, _detail, waiting = self._session_status_entry(session)
            if label == _SESSION_STATUS_DONE and not waiting:
                result.append({"session_id": sid, "title": getattr(session, "title", "")})
        return result

    def focus_session(self, session_id):
        """Switch the conversation view to one session (never changes the main window view)."""
        if not session_id:
            return False
        sid = str(session_id)
        if self.current is not None and str(self.current.id) == sid:
            self._reveal_pending()
            return True
        session = next((s for s in self._all if str(s.id) == sid), None)
        if session is None and self.session_host is not None:
            controller = self._controller_for_status(sid)
            live = getattr(controller, "session", None) if controller is not None else None
            if live is not None:
                session = live
        if session is None:
            try:
                session = self.config.sessions.load(sid)
            except (OSError, ValueError):
                session = None
        if session is None:
            return False
        self._activate_session(session)
        self._reveal_pending()
        return True

    def _observe_background_event(self, session_id, event):
        """A hidden session's event only updates its unread/status summary."""
        key = str(session_id)
        summary = self._summary_for_update(key)
        summary["unread"] = True
        summary["updated"] = time.time()
        kind = str(event.get("type") or "")
        if kind:
            summary["last_type"] = kind
        if kind == "state":
            snapshot = event.get("snapshot")
            if isinstance(snapshot, dict):
                summary["state"] = snapshot.get("state")
                summary["running"] = bool(snapshot.get("running"))
                summary["pending_cards"] = list(snapshot.get("pending_cards") or [])
                title = snapshot.get("title")
                if isinstance(title, str):
                    summary["title"] = title
                    for session in self._all:
                        if str(getattr(session, "id", "")) == key and title:
                            session.title = title
        elif kind == "card":
            card = event.get("card")
            if isinstance(card, dict):
                cid = str(card.get("id") or "")
                pending = list(summary.get("pending_cards") or [])
                if cid and card_waits_for_user(card):
                    if cid not in pending:
                        pending.append(cid)
                elif cid:
                    pending = [item for item in pending if str(item) != cid]
                summary["pending_cards"] = pending
        elif kind == "entry":
            entry = event.get("entry")
            if isinstance(entry, dict):
                cid = str(entry.get("id") or "")
                if cid and entry.get("kind") in CARD_ENTRY_KINDS:
                    pending = list(summary.get("pending_cards") or [])
                    card = self._card_from_entry(entry)
                    if card is not None and card_waits_for_user(card):
                        if cid not in pending:
                            pending.append(cid)
                    else:
                        pending = [item for item in pending if str(item) != cid]
                    summary["pending_cards"] = pending
        self._refresh_session_statuses()
        self._emit_activity()

    def session_summary(self, session_id):
        if not session_id:
            return None
        key = str(session_id)
        summary = self._session_summaries.get(key)
        if summary is None and self.session_host is not None:
            summary = self.session_host.session_summary(key)
        return dict(summary) if isinstance(summary, dict) else None

    def _draft_changed(self):
        if self._restoring_draft or self.session_host is None or self.current is None:
            return
        try:
            self.session_host.set_draft(self.current.id, self.prompt.toPlainText())
        except Exception:
            pass

    def _restore_draft(self, session_id):
        if self.session_host is None or not session_id:
            return
        text = self.session_host.draft_for(session_id) or ""
        self._restoring_draft = True
        try:
            if self.prompt.toPlainText() != text:
                self.prompt.setPlainText(text)
        finally:
            self._restoring_draft = False

    def _handle_notice_event(self, event):
        text = str(event.get("text") or "")
        if not text:
            return
        detail = event.get("detail")
        if not isinstance(detail, str) or not detail.strip():
            detail = None
        result_page_id = event.get("result_page_id")
        if not isinstance(result_page_id, str) or not result_page_id.strip():
            result_page_id = None
        result_title = event.get("result_title")
        if not isinstance(result_title, str) or not result_title.strip():
            result_title = None
        last = self.current.entries[-1] if self.current and self.current.entries else None
        if last and last.get("kind") == "notice" and last.get("text") == text \
                and last.get("detail") == detail and last.get("result_page_id") == result_page_id:
            return
        entry = {"kind": "notice", "text": text, "time": time.time(), "turn": self._turn_index}
        if detail is not None:
            entry["detail"] = detail
        if result_page_id is not None:
            entry["result_page_id"] = result_page_id[:128]
            if result_title is not None:
                entry["result_title"] = result_title[:300]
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
        self.tools_toggle = _button("操作记录", self._toggle_tools, "quiet")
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
        self.target_bubble = QPushButton("处理对象 · 未选择")
        self.target_bubble.setObjectName("targetBubble")
        self.target_bubble.setAccessibleName("处理对象")
        self.target_bubble.setCursor(Qt.PointingHandCursor)
        self.target_bubble.setStyleSheet(_bubble_qss())
        self.target_bubble.setToolTip("选择这次任务处理哪张图")
        self.target_bubble.clicked.connect(self._open_target_menu)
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
        top.addWidget(self.target_bubble)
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
        title = QLabel("操作记录")
        title.setStyleSheet(theme.card_title_qss())
        head.addWidget(title)
        head.addStretch(1)
        head.addWidget(_button("收起", self._toggle_tools, "quiet"))
        layout.addLayout(head)
        self.tool_empty = _note("本次会话还没有操作记录。")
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
        self.tools_toggle.setText(f"操作记录 ({count})" if count else "操作记录")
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
        self._sync_target(snap)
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
        self._refresh_session_statuses()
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
        # 会话列表、新建与搜索始终可用：切换/新建只换对话，不打断任何正在运行的任务。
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

    def _target_text(self, target):
        target = target if isinstance(target, dict) else {}
        alias = str(target.get("sample_alias") or "").strip()
        title = str(target.get("page_title") or "").strip()
        if alias and title:
            return alias + " / " + title
        return title or alias or "未命名页面"

    def _sync_target(self, snap=None):
        if not self._built:
            return
        snap = snap if isinstance(snap, dict) else self._snapshot
        target = snap.get("target") if isinstance(snap.get("target"), dict) else {}
        status = str(target.get("status") or "none")
        if status == "ok":
            label = self._target_text(target)
            self.target_bubble.setText("处理对象 · " + label + " ▾")
            self.target_bubble.setToolTip("这次任务处理：" + label + "（点击更换）")
        elif status == "unconfirmed":
            original = self._target_text(target)
            self.target_bubble.setText("处理对象 · 需重新确认（原：" + original + "）")
            self.target_bubble.setToolTip("原来的处理对象已不可用，请重新确认或换一张图")
        else:
            self.target_bubble.setText("处理对象 · 未选择")
            self.target_bubble.setToolTip("选择这次任务处理哪张图")

    def _target_menu(self):
        menu = QMenu(self)
        current = menu.addAction("使用当前显示的图")
        current.setData("current")
        current.triggered.connect(lambda _checked=False: self._use_current_target())
        menu.addSeparator()
        target = self._snapshot.get("target") if isinstance(self._snapshot.get("target"), dict) else {}
        status = str(target.get("status") or "none")
        groups = self._snapshot.get("target_pages") if isinstance(self._snapshot.get("target_pages"), list) else []
        added = False
        for group in groups:
            if not isinstance(group, dict):
                continue
            pages = group.get("pages") if isinstance(group.get("pages"), list) else []
            if not pages:
                continue
            sid = str(group.get("source_id") or "")
            alias = str(group.get("alias") or "").strip() or "未命名数据源"
            menu.addSection(alias)
            for page in pages:
                if not isinstance(page, dict):
                    continue
                pid = str(page.get("page_id") or "")
                if not pid:
                    continue
                title = str(page.get("title") or "").strip() or "未命名页面"
                action = menu.addAction(title)
                action.setCheckable(True)
                action.setChecked(status == "ok" and sid == str(target.get("source_id") or "")
                                  and pid == str(target.get("page_id") or ""))
                action.setData(("page", sid, pid))
                action.triggered.connect(lambda _checked=False, s=sid, p=pid: self._choose_target(s, p))
                added = True
        if not added:
            empty = menu.addAction("还没有允许使用的数据源，请先在「数据源」里允许")
            empty.setEnabled(False)
        menu.addSeparator()
        refresh = menu.addAction("刷新列表", self.refresh_sources)
        refresh.setData("refresh")
        return menu

    def _open_target_menu(self):
        self._target_menu().exec_(self.target_bubble.mapToGlobal(
            QPoint(0, self.target_bubble.height())))

    def _choose_target(self, source_id, page_id):
        return self._cmd("set_target", source_id, page_id)

    def _use_current_target(self):
        return self._cmd("set_target_current")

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
            if self.session_host is not None and not self.session_host.closed:
                self.session_host.set_policy(level)
                self._read_snapshot()
            else:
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
        if args and isinstance(args[0], str) and self._is_pending_confirm(args[0]) is not None:
            if command == "approve":
                return self._resolve_pending_confirm(args[0], True)
            if command in ("decline", "cancel_card"):
                return self._resolve_pending_confirm(args[0], False)
            return False
        if self.session_host is not None and args and isinstance(args[0], str):
            if not self._card_live_for_display(None, args[0]):
                return False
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

    def _card_live_for_display(self, card, card_id=None):
        """Whether a card may be acted on for the displayed session.

        Cards restored from disk (no matching live task/batch in this controller run)
        are shown for reference only; legacy injected controllers keep their old rules.
        """
        ident = str(card_id or (card.get("id") if isinstance(card, dict) else "") or "")
        if ident and self.current is not None:
            if ident in (self._pending_confirms.get(str(self.current.id)) or {}):
                return True
        if self.session_host is None or self.controller is None:
            return True
        checker = getattr(self.controller, "is_card_live", None)
        if not callable(checker):
            return True
        if not ident:
            return False
        try:
            return bool(checker(ident))
        except Exception:
            return False

    @staticmethod
    def _disable_card_widget(widget):
        if widget is None:
            return
        try:
            for button in widget.findChildren(QAbstractButton):
                button.setEnabled(False)
                button.setToolTip("历史卡片，已不可操作")
        except RuntimeError:
            pass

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
            live = self._card_live_for_display(card, cid)
            active = live
            if card.get("kind") == "plan":
                active = live and (cid == self._latest_plan_id())
            widget = make_card(card, self._card_dispatch, active=active)
            if widget is not None:
                if not live:
                    self._disable_card_widget(widget)
                self._add(widget)
                self._card_widgets[cid] = widget
                self._entry_widgets[id(target)] = widget
        if card.get("kind") == "plan":
            self._refresh_plan_activity()
        self._update_pending_widget()
        self._sync_recent_panel()
        self._refresh_session_statuses()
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
            active = (cid == latest) and self._card_live_for_display(card, cid)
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
            text = entry.get("text", "")
            detail = entry.get("detail")
            result_page_id = entry.get("result_page_id")
            result_title = entry.get("result_title")
            has_detail = isinstance(detail, str) and bool(detail.strip())
            has_result = isinstance(result_page_id, str) and bool(result_page_id.strip())
            if has_detail or has_result:
                wrap = QWidget()
                layout = QVBoxLayout(wrap)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(2)
                layout.addWidget(_line(text))
                if has_result:
                    button = QPushButton("查看结果")
                    button.setObjectName("resultButton")
                    button.setCursor(Qt.PointingHandCursor)
                    if isinstance(result_title, str) and result_title.strip():
                        button.setToolTip("打开结果页：" + result_title.strip())
                    button.clicked.connect(
                        lambda _checked=False, pid=result_page_id.strip(): self._open_result(pid))
                    row = QHBoxLayout()
                    row.setContentsMargins(0, 0, 0, 0)
                    row.addWidget(button)
                    row.addStretch(1)
                    layout.addLayout(row)
                if has_detail:
                    layout.addWidget(_Fold("记录", _mono(detail)))
                return wrap
            return _line(text)
        return _line(entry.get("text", ""))

    def _open_result(self, page_id):
        method = getattr(self.controller, "open_result", None)
        if callable(method):
            return self._cmd("open_result", page_id)
        hook = getattr(self.host, "locate_artifact", None)
        if callable(hook):
            try:
                return hook({"kind": "page", "ref": page_id})
            except TypeError:
                pass
        self._notice("暂时无法打开结果页。")
        return False

    # ------------------------------------------------------------------ sessions

    @staticmethod
    def _blank():
        return Session()

    @staticmethod
    def _adopt_live_session(session, live):
        """Refresh the dialog's session object in place from its controller's session."""
        if session is None or live is None or session is live:
            return session
        if getattr(live, "id", None) != getattr(session, "id", None):
            return session
        for name in ("title", "updated", "tokens", "context_tokens", "work_mode",
                     "project_id", "task", "target", "messages", "turns", "prompts"):
            try:
                setattr(session, name, getattr(live, name))
            except Exception:
                pass
        session.entries = live.entries
        return session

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
        previous = self.current
        if (self.session_host is not None and previous is not None
                and session is not previous and not self._restoring_draft):
            try:
                self.session_host.set_draft(previous.id, self.prompt.toPlainText())
            except Exception:
                pass
        self.current = session
        self._deferred_events = []
        self._selecting_session = True
        try:
            if self.session_host is not None and not self.session_host.closed:
                target_id = session.id if session is not None else None
                controller = self.session_host.controller_for(target_id)
                if controller is not None:
                    self.controller = controller
                    hook_sid = target_id or self._controller_session_id(controller)
                    self._install_confirm_hook(controller, hook_sid)
                    live_session = getattr(controller, "session", None)
                    if live_session is not None and getattr(live_session, "id", None) == target_id:
                        if session is None or getattr(session, "id", None) != target_id:
                            self.current = live_session
                            session = live_session
                        else:
                            self._adopt_live_session(session, live_session)
            else:
                hook = getattr(self.controller, "select_session", None)
                if callable(hook):
                    try:
                        hook(session.id if session is not None else None)
                    except TypeError:
                        hook(session)
                self._install_confirm_hook(self.controller,
                                           session.id if session is not None else None)
        finally:
            self._selecting_session = False
        pending = self._deferred_events
        self._deferred_events = []
        remaining = list(session.entries) if session is not None else []
        target_sid = self.current.id if self.current is not None else None
        if self.session_host is not None and target_sid is not None:
            kept = []
            for event in pending:
                event_sid = event.get("session_id")
                if event_sid and str(event_sid) != str(target_sid):
                    self._observe_background_event(str(event_sid), event)
                else:
                    kept.append(event)
            pending = kept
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
        if self.session_host is not None and self.current is not None:
            self.session_host.set_viewed_session(self.current.id)
            self._session_summaries.pop(self.current.id, None)
            self._restore_draft(self.current.id)
        self._render_current()
        for event in pending:
            if self.session_host is not None and target_sid is not None:
                event_sid = event.get("session_id")
                if event_sid and str(event_sid) != str(target_sid):
                    continue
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
        elif self.current is None and self._initial_blank is not None:
            self.current = self._initial_blank
            self._initial_blank = None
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

    def _refresh_session_statuses(self):
        """Update row status badges in place so streaming events never reset the list scroll."""
        if self.current is None or not self._built:
            return
        changed = False
        for row in range(self.sessions.count()):
            item = self.sessions.item(row)
            sid = item.data(Qt.UserRole)
            session = next((s for s in self._all if s.id == sid), None)
            if session is None and str(self.current.id) == str(sid):
                session = self.current
            if session is None:
                continue
            status, _detail, _waiting = self._session_status_entry(session)
            if item.data(_SESSION_STATUS_ROLE) != status:
                item.setData(_SESSION_STATUS_ROLE, status)
                changed = True
        if changed:
            self.sessions.viewport().update()

    def _render_sessions(self):
        if self.current is None or not self._built:
            return
        needle = self.search.text().strip().lower()
        scroll = self.sessions.verticalScrollBar().value()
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
            status, _wait_detail, _waiting = self._session_status_entry(session)
            item.setData(_SESSION_STATUS_ROLE, status)
            tooltip = (time.strftime("%Y-%m-%d %H:%M", time.localtime(session.updated))
                       + f" · 用量 {format_tokens(session.tokens)} · 状态：{status}")
            if unfinished:
                detail = self._session_task_detail(session)
                marker = "未完成任务" + (f" · 当前状态：{detail}" if detail else "")
                tooltip = marker + " · " + tooltip
            item.setToolTip(tooltip)
            self.sessions.addItem(item)
            if session.id == self.current.id:
                self.sessions.setCurrentItem(item)
        self.sessions.blockSignals(False)
        if scroll > 0:
            self.sessions.verticalScrollBar().setValue(
                min(scroll, self.sessions.verticalScrollBar().maximum()))

    def _session_selected(self, current, _previous):
        if current is None:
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
        if self.current is not None and not self.current.entries:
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
        if item is None:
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
        if self.session_host is not None:
            try:
                self.session_host.close_session(session.id)
            except Exception:
                pass
        self._pending_confirms.pop(str(session.id), None)
        self._session_summaries.pop(str(session.id), None)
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
        name = str(entry.get("name") or "")
        result = entry.get("result") if isinstance(entry.get("result"), dict) else {}
        failed = result.get("ok") is False
        summary = _failure_summary(result) if failed else str(entry.get("summary") or "")
        button = QPushButton(f"{_tool_label(name)}  ·  {summary}")
        button.setCursor(Qt.PointingHandCursor)
        button.setToolTip("在右侧操作记录中查看参数与结果")
        button.setAutoDefault(False)
        button.setDefault(False)
        button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_3};"
            " font-size: 12px; padding: 2px 4px; text-align: left; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}")
        button.clicked.connect(lambda: self._reveal_tool(entry))
        unknown = name not in _TOOL_LABELS
        if not failed and not unknown:
            return button
        wrap = QWidget()
        layout = QVBoxLayout(wrap)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(button)
        layout.addWidget(_Fold("记录", _mono(_tool_record_text(entry))))
        return wrap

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
                    live = self._card_live_for_display(payload, cid)
                    active = live and ((cid == latest_plan)
                                       if payload.get("kind") == "plan" else True)
                    widget = make_card(payload, self._card_dispatch, active=active)
                    if widget is None:
                        continue
                    if not live:
                        self._disable_card_widget(widget)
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
        if not data.get("ok"):
            return _failure_summary(data)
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
        if self.session_host is not None:
            try:
                self.session_host.notify_config_changed()
            except Exception:
                pass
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
            text += f" · 本会话累计 {format_tokens(tokens)}"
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
        self._sync_target()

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
            self.expand(locate=False)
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
        if self.session_host is not None and not self.session_host.closed:
            sid = self.current.id if self.current is not None else None
            try:
                grant = self.session_host.pair_mcp(sid, client)
            except Exception:
                grant = None
            if grant is not None:
                return grant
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

    def expand(self, *, locate=True):
        """回到窗口：浮标单击、右键菜单、顶部栏按钮和收起期间的确认框都走这里。"""
        target = None
        if locate:
            waiting = self.waiting_sessions()
            if waiting:
                current_id = str(self.current.id) if self.current is not None else ""
                if not any(str(item.get("session_id")) == current_id for item in waiting):
                    target = waiting[0].get("session_id")
        self._surface = "window"
        self.pet.set_wanted(False)
        if target is not None:
            self.focus_session(target)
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
            if self.current is not None and self.session_host is not None:
                try:
                    self.session_host.set_viewed_session(self.current.id)
                except Exception:
                    pass
                self._session_summaries.pop(str(self.current.id), None)
            self._sync_recent_panel()
            self._refresh_session_statuses()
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
        jobs = self._export_jobs_runner()
        if jobs is None:
            try:
                export.write_bundle(path, bundle)
            except OSError:
                QMessageBox.warning(self, "BandScope Agent", "导出失败：无法写入所选位置。")
                return
            self.config.set_export_directory(str(Path(path).parent))
            self._export_done(path)
            return
        try:
            handle = jobs.submit(
                lambda token, progress: export.write_bundle(path, bundle),
                kind="session-export", timeout=None)
        except Exception:
            QMessageBox.warning(self, "BandScope Agent", "导出失败：无法写入所选位置。")
            return
        self._export_jobs.append((handle, str(path)))

    def _export_jobs_runner(self):
        host = self.session_host
        jobs = getattr(host, "jobs", None) if host is not None else None
        if jobs is not None:
            return jobs
        runner = getattr(self, "_export_runner", None)
        if runner is None:
            try:
                from bandscope.app.agent_jobs import JobRunner
                runner = JobRunner()
            except Exception:
                runner = None
            self._export_runner = runner
        return runner

    def _poll_export_jobs(self):
        pending_jobs = getattr(self, "_export_jobs", None)
        if not pending_jobs:
            return
        runner = self._export_jobs_runner()
        if runner is not None:
            try:
                runner.drain()
            except Exception:
                pass
        pending = []
        for handle, path in pending_jobs:
            if not handle.done():
                pending.append((handle, path))
                continue
            state = str(getattr(handle, "state", ""))
            if state == "succeeded":
                self.config.set_export_directory(str(Path(path).parent))
                self._export_done(path)
            elif state == "failed":
                QMessageBox.warning(self, "BandScope Agent", "导出失败：无法写入所选位置。")
        self._export_jobs = pending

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
        self._export_jobs = []
        runner = getattr(self, "_export_runner", None)
        if runner is not None:
            try:
                runner.close()
            except Exception:
                pass
        host = self.session_host
        host_bridge = getattr(host, "bridge", None) if host is not None else None
        if host is not None:
            try:
                host.close()
            except Exception:
                pass
        else:
            close = getattr(self.controller, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass
        if self.bridge is not None and self.bridge is not host_bridge:
            self._disconnect()
        else:
            self._external_config = ""
            self._external_status("未启用")
        self.config.clear_temp_keys()
        # 关闭是真正的收尾：浮标与顶部栏标记都收起，隐藏与未读清零，下次折叠时浮标重新出现。
        self._surface = "window"
        self._unread = False
        self._unread_text = ""
        self._confirming = False
        self._awaiting_name = ""
        self._pending_confirms = {}
        self._confirm_hooks = {}
        self.pet.set_wanted(False)
        self._emit_activity()
        super().done(code)
