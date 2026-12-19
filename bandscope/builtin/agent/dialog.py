# -*- coding: utf-8 -*-
"""BandScope Agent 会话窗口。沿用 1.28 的控件和布局，由当前会话控制器提供数据。"""
from __future__ import annotations

import copy
import json
import threading
from collections import deque
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from PyQt5 import QtCore, QtGui, QtWidgets

from bandscope.ui import theme

from .cards import ENTRY_CARD_KINDS, make_card
from .deepseek import ENDPOINT
from .export_dialog import ExportDialog
from .project_groups import ProjectGroupStore
from .tools import Rejected
from .widgets import (
    _bubble, _button, _icon_button, _line, _mono, _note,
    ChipRow,
    ChipWidget,
    ContextRing,
    FoldWidget,
    MarkdownView,
    PromptEdit,
    WheelLockedComboBox,
    format_tokens,
)

AGENT_DIALOG_OBJECT = "bandscope_agent_panel"

_CAPTION = QtCore.Qt.UserRole + 1
_PROJECT_MIME = "application/x-bandscope-agent-project"
_PROJECT_KIND_ROLE = QtCore.Qt.UserRole
_PROJECT_ID_ROLE = QtCore.Qt.UserRole + 1
_STATE_LABELS = {
    "idle": "空闲",
    "running": "思考/执行中",
    "waiting_permission": "等待操作许可",
    "waiting_question": "等待回答",
    "waiting_plan": "等待计划确认",
    "waiting_background": "等待后台计算",
    "paused": "已暂停",
    "error": "需要检查",
}
_MODE_LABELS = {"analysis": "处理分析", "authoring": "插件制作"}
_BUILTIN_LABELS = {"plan": "计划模式", "goal": "目标模式"}
_BUILTIN_SUMMARIES = {
    "plan": "先讨论并制定计划，确认后执行",
    "goal": "描述要达到的结果和限制，我会持续执行并核验",
}
_POLICY_LABELS = {"ask": "每次询问", "auto": "自动授权", "always": "始终允许"}
_POLICY_TIPS = {
    "ask": "每一步操作前都询问",
    "auto": "发送图片、导出、删除页面、点工具栏、菜单或插件命令时询问",
    "always": "授权范围内直接发送图片、导出和删除页面。登记科研结果仍需确认",
}
POLICY_WARNING = (
    "插件制作模式下选择「始终允许」：生成的 Python 标准插件会自动在主程序内运行，"
    "拥有当前系统用户的权限。请只在检查源码并信任后继续。"
)
_WORK_MODE_LOCK_MESSAGE = "任务运行中，请先暂停或结束任务再切换工作模式。"
_GEOMETRY_KEY = "agent/window_geometry"
_CHIP_PUNCTUATION = "，。；：、（(【[「『"
_CARD_KINDS = frozenset(ENTRY_CARD_KINDS)
_CREDENTIAL_CODES = {
    "missing_credentials", "missing_key", "no_provider", "profile_changed",
    "profile_unavailable", "invalid_key", "invalid_provider", "invalid_service",
    "invalid_endpoint", "auth_error", "unauthorized", "profile_too_large",
}
_OPEN_SETTINGS_CODES = _CREDENTIAL_CODES | {"invalid_limits", "context_exceeded"}

_HINTS = {
    "unpaired_calls": "工具编号缺失或重复，本批没有执行。",
    "recovery_limit": "自动纠错已暂停，请核对目标和参数。",
    "decision_required": "需要确认实际范围或判据后再提交。",
    "not_executed": "前置步骤未完成，已跳过。",
    "write_unknown": "无法确认是否已经写入，请先核对结果页或文件。",
    "result_missing": "先前的结果已变或不存在，请核对原目标。",
    "result_expired": "临时结果已失效，请重新核对页面并试算。",
    "measurement_limit": "测量超过计算或内存上限，请缩小数据范围。",
    "empty_source": "取样范围内没有有效数据。",
    "no_scan": "没有可用的扫描维度。",
    "view_limit": "已打开六个视图。关闭一格后即可继续，原页面仍保留。",
    "view_not_open": "此页面当前没有打开的视图。",
    "inactive_source": "请先切换到目标数据源。",
    "invalid_value": "控件参数超出范围或格式不正确。",
    "unknown_control": "控件已失效，请重新查询当前页面。",
    "render_pending": "请等待当前页面计算完成。",
    "protected_page": "不能通过 Agent 删除来源主页或受保护的页面。",
    "stale_target": "来源或选区已经改变。请核对页面后重新发起分析。",
    "declined": "你已拒绝本次操作。",
    "image_declined": "未发送图片，本轮不再取图。",
    "empty_plot": "所选范围没有可显示的有效样本。",
    "invalid_plot_axis": "图区坐标缺失、重复或非单调，无法可靠定位。请检查坐标轴。",
    "plot_limit": "已达到图片数量或大小上限，请缩小范围或新开一轮。",
    "not_authorized": "请核对可见来源及导出目录。",
    "no_selections": "请先在来源页框选区域。",
    "file_exists": "该文件已存在，请选择新文件名。",
    "step_limit": "已达到单轮请求上限。",
    "repeated_operation": "模型重复请求相同操作，已阻止重复执行。",
    "budget_exceeded": "已达到时间或用量上限。",
    "invalid_limits": "上限设置不合法，请检查单轮请求上限、上下文长度和单会话用量。",
    "context_exceeded": "对话已超出设置的上下文长度。请调大上下文长度，或新开对话。",
    "no_provider": "还没有配置模型服务。请在「Agent → 模型服务」里添加提供商和密钥。",
    "missing_key": "请填写 API 密钥。",
    "invalid_key": "请检查密钥，不能包含换行或非 ASCII 字符。",
    "invalid_provider": "请填写 1–40 个字符的名称，并检查地址、模型和密钥。",
    "profile_too_large": "配置过长，无法保存到 Windows 凭据管理器。",
    "profile_unavailable": "无法读取已保存的凭据，请检查 Windows 凭据管理器或手动填写密钥。",
    "profile_changed": "已保存的配置发生变化，请重新打开 Agent。",
    "invalid_service": "请填写 HTTPS 或本机服务地址及模型名。",
    "missing_credentials": "还没有配置模型服务，请先在设置中填写提供商、地址与密钥。",
    "incomplete_response": "回复被截断或被内容过滤，请缩短任务后重试。",
    "empty_reply": "模型没有返回内容。",
    "unknown_tool": "模型请求了未知的工具。",
    "unexpected_tools": "模型返回了意外的工具调用。",
    "invalid_arguments": "模型给出的工具参数不合法。",
    "busy": "上一项操作尚未完成。",
    "request_conflict": "同一操作编号被用于不同参数。",
    "session_limit": "本次会话的操作记录已满，请新开对话。",
    "unsupported_format": "仅支持导出 CSV 数据和 PDF 图片。",
    "invalid_destination": "文件名不合法，只能在授权目录内新建文件。",
    "revoked": "授权已撤销。",
    "operation_failed": "操作未能完成。",
    "io_error": "读写文件失败。",
    "restore_pending": "上次任务尚未完成，请先选择「继续」或「结束任务」。",
    "append_limit": "待处理的补充指令过多，请等待采纳或先停止任务。",
    "paused": "会话已暂停，请先恢复。",
    "stale_instance": "Agent 控制器已关闭。",
    "not_found": "找不到对应的对象。",
    "no_source_page": "当前没有可处理的来源页面。",
    "invalid_directory": "导出目录不存在或无法访问。",
    "page_not_found": "找不到目标页面。",
    "HTTP 400": "服务拒绝了请求，请检查模型名与参数。",
    "HTTP 401": "服务拒绝了密钥，请重新填写。",
    "HTTP 402": "请检查模型服务账户余额。",
    "HTTP 404": "接口地址或模型名不存在。",
    "HTTP 429": "请求过于频繁，请稍后重试。",
    "HTTP 500": "模型服务暂时不可用，请稍后重试。",
    "HTTP 502": "模型服务网关错误，请稍后重试。",
    "HTTP 503": "模型服务暂时不可用，请稍后重试。",
}


def _setting_get(store: Any, key: str, default: Any = None) -> Any:
    if store is None:
        return default
    try:
        getter = getattr(store, "get", None)
        if callable(getter) and not hasattr(store, "value"):
            return getter(key, default)
        getter = getattr(store, "value", None)
        if callable(getter):
            return getter(key, default)
    except Exception:
        return default
    return default


def _setting_set(store: Any, key: str, value: Any) -> None:
    if store is None:
        return
    try:
        setter = getattr(store, "set", None)
        if callable(setter) and not hasattr(store, "setValue"):
            setter(key, value)
            return
        setter = getattr(store, "setValue", None)
        if callable(setter):
            setter(key, value)
    except Exception:
        pass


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


class _ModelPopup(QtWidgets.QStyledItemDelegate):
    """Each provider is a small grey caption under a faint dashed rule; its models are the rows below."""

    def sizeHint(self, option, index):
        return QtCore.QSize(0, 32 if index.data(_CAPTION) else 26)

    def paint(self, painter, option, index):
        if not index.data(_CAPTION):
            super().paint(painter, option, index)
            return
        painter.save()
        painter.setPen(QtGui.QPen(QtGui.QColor(theme.BORDER_HEX), 1, QtCore.Qt.DashLine))
        top = option.rect.top() + 7
        painter.drawLine(option.rect.left() + 10, top, option.rect.right() - 10, top)
        font = painter.font()
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QtGui.QColor(theme.TEXT_3))
        painter.drawText(option.rect.adjusted(12, 8, -10, 0), QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, index.data())
        painter.restore()


class _SessionList(QtWidgets.QListWidget):
    """Session titles are as wide as the list, so long ones elide instead of scrolling sideways."""

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = self.viewport().width()
        changed = False
        for row in range(self.count()):
            item = self.item(row)
            if item.sizeHint().width() != width:
                item.setSizeHint(QtCore.QSize(width, 32))
                changed = True
        if changed:
            self.scheduleDelayedItemsLayout()


class _ProjectTree(QtWidgets.QTreeWidget):
    """制作中插件的轻量分组树：支持拖拽归组，单击仅选中不打断当前对话。"""

    project_dropped = QtCore.pyqtSignal(str, str)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setColumnCount(1)
        self.setHeaderHidden(True)
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setIndentation(14)
        self.setUniformRowHeights(True)
        self.setIconSize(QtCore.QSize(15, 15))
        self.setTextElideMode(QtCore.Qt.ElideRight)
        self.setSelectionMode(QtWidgets.QAbstractItemView.SingleSelection)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QtWidgets.QAbstractItemView.DragDrop)
        self.setDefaultDropAction(QtCore.Qt.MoveAction)
        self.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.setStyleSheet(
            "QTreeWidget { background: transparent; border: none; outline: none; }"
            f"QTreeWidget::item {{ padding: 4px 6px; border-radius: {theme.R_M}px; color: {theme.TEXT_1}; }}"
            f"QTreeWidget::item:hover {{ background: {theme.BG_3}; }}"
            f"QTreeWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}"
        )

    def startDrag(self, supported_actions: Any) -> None:  # noqa: N802 - Qt API
        item = self.currentItem()
        if item is None or item.data(0, _PROJECT_KIND_ROLE) != "project":
            return
        project_id = str(item.data(0, _PROJECT_ID_ROLE) or "").strip()
        if not project_id:
            return
        drag = QtGui.QDrag(self)
        mime = QtCore.QMimeData()
        mime.setData(_PROJECT_MIME, project_id.encode("utf-8"))
        drag.setMimeData(mime)
        drag.exec_(QtCore.Qt.MoveAction)

    def dragEnterEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasFormat(_PROJECT_MIME):
            event.acceptProposedAction()
            return
        event.ignore()

    def dragMoveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.mimeData().hasFormat(_PROJECT_MIME):
            event.acceptProposedAction()
            return
        event.ignore()

    def dropEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if not event.mimeData().hasFormat(_PROJECT_MIME):
            event.ignore()
            return
        raw = bytes(event.mimeData().data(_PROJECT_MIME))
        project_id = raw.decode("utf-8", errors="ignore").strip()
        if not project_id:
            event.ignore()
            return
        target = self.itemAt(event.pos())
        group_id = ""
        if target is not None:
            if target.data(0, _PROJECT_KIND_ROLE) == "group":
                group_id = str(target.data(0, _PROJECT_ID_ROLE) or "").strip()
            else:
                parent = target.parent()
                if parent is not None and parent.data(0, _PROJECT_KIND_ROLE) == "group":
                    group_id = str(parent.data(0, _PROJECT_ID_ROLE) or "").strip()
        self.project_dropped.emit(project_id, group_id)
        event.acceptProposedAction()


class AgentDialog(QtWidgets.QDialog):
    models_ready = QtCore.pyqtSignal(str, str, list)
    config_changed = QtCore.pyqtSignal()

    def __init__(self, runtime: Any, *, controller: Any = None,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.controller = controller if controller is not None else runtime.controller()
        self._updating_sessions = False
        self.config = runtime.config
        self._shown = None
        self._model_signature = None
        self._fetching = set()
        self._recent_signature = None
        self._recent_rows = []
        self._recent_projects_cache = []
        self._project_session_counts: Dict[str, int] = {}
        self._fallback_project_groups: Optional[ProjectGroupStore] = None
        self._updating_project_tree = False
        self._tool_items = {}
        self._tool_session_id = None
        self.models_ready.connect(self._apply_models)
        self.config_changed.connect(self._config_changed)
        self._restoring_draft = False
        self._restoring_geometry = False
        self._rendered_signature: Any = None
        self._event_queue = deque()
        self._runtime_dirty = False
        self._suggest_items: List[Tuple[str, str, str, str]] = []
        self._suggest_span: Optional[Tuple[int, int]] = None
        self._suppress_suggest = False
        self._chip_widgets: Dict[Tuple[str, str], QtWidgets.QWidget] = {}
        self._chip_signature: Any = None
        self._live_reasoning_fold: Optional[FoldWidget] = None
        self._live_reasoning_view: Optional[MarkdownView] = None
        self._live_assistant_view: Optional[MarkdownView] = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""
        self._feed_session_id: Optional[str] = None
        self._feed_rendered_entries = 0
        self._feed_entry_sigs: List[Any] = []
        self._feed_cards: Dict[str, QtWidgets.QWidget] = {}
        self._feed_card_sigs: Dict[str, Tuple[str, bool, bool]] = {}
        self._follow = True
        self._selected_sources: set = set()
        self._source_signature: Any = None
        self._mcp_config = ""
        self._mcp_text = "外部 MCP：未启用"
        self.setObjectName(AGENT_DIALOG_OBJECT)
        self.setProperty("bandscopeAgentSurface", "dialog")
        self.setWindowTitle("BandScope Agent")
        self.setWindowFlag(QtCore.Qt.WindowMinMaxButtonsHint, True)
        self._build_ui()
        self._restore_geometry()
        if hasattr(self.controller, "add_listener"):
            self.controller.add_listener(self._on_controller_event)
        if hasattr(self.runtime, "add_listener"):
            try:
                self.runtime.add_listener(self._on_runtime_event)
            except Exception:
                pass
        self._scheduler = None
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.config.add_listener(self._on_config_changed)
        self.refresh_providers()
        self.refresh_sessions()
        self._bind_controller(self.controller)
        try:
            self.runtime.set_viewed_session(self._session_id())
        except Exception:
            pass
        self._refresh_sources()
        self.refresh_mcp_status()
        self.refresh_restore()
        self._ensure_runtime_scheduler()

    def _ensure_runtime_scheduler(self) -> None:
        ensure = getattr(self.runtime, "ensure_tick_scheduler", None)
        if callable(ensure):
            try:
                self._scheduler = ensure()
            except Exception:
                pass

    # ------------------------------------------------------------------ 界面构建
    def _build_ui(self) -> None:
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        body = QtWidgets.QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        body.addWidget(self._sidebar())
        body.addWidget(self._chat_column(), 1)
        self.tool_panel = self._tool_panel()
        body.addWidget(self.tool_panel)
        outer.addLayout(body)
        self.mcp_row = QtWidgets.QWidget(self)
        self.mcp_row.setObjectName("agent_mcp_row")
        mcp_row = QtWidgets.QHBoxLayout(self.mcp_row)
        mcp_row.setContentsMargins(10, 2, 10, 4)
        mcp_row.setSpacing(6)
        mcp_row.addWidget(QtWidgets.QLabel("外部 MCP", self.mcp_row))
        self.mcp_status_label = QtWidgets.QLabel(self._mcp_text, self.mcp_row)
        self.mcp_status_label.setObjectName("agent_external_mcp_status")
        self.mcp_status_label.setWordWrap(True)
        mcp_row.addWidget(self.mcp_status_label, 1)
        self.mcp_toggle_button = QtWidgets.QPushButton("启用外部 MCP", self.mcp_row)
        self.mcp_toggle_button.setObjectName("agent_external_mcp_toggle")
        self.mcp_toggle_button.clicked.connect(lambda _checked=False: self.toggle_mcp())
        mcp_row.addWidget(self.mcp_toggle_button)
        self.mcp_copy_button = QtWidgets.QPushButton("复制配置", self.mcp_row)
        self.mcp_copy_button.setObjectName("agent_external_mcp_copy")
        self.mcp_copy_button.clicked.connect(lambda _checked=False: self.copy_mcp_config())
        mcp_row.addWidget(self.mcp_copy_button)
        self.mcp_row.setVisible(False)
        outer.addWidget(self.mcp_row)

        # 2.0 快捷操作只在齿轮的右键菜单中显示，不占用对话区。
        self.gear.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.gear.customContextMenuRequested.connect(self._settings_menu)
        self.new_session_button = self.fresh
        self.session_list = self.sessions
        self.feed_scroll = self.scroll
        self.input = self.prompt
        self.input.installEventFilter(self)
        self.model_combo = self.model
        self.effort_combo = self.effort
        self.usage_ring = self.usage
        self.go_button = self.go
        self._style_go(False)

    def _settings_menu(self, pos: QtCore.QPoint) -> None:
        menu = QtWidgets.QMenu(self)
        menu.addAction("刷新服务", self.refresh_providers)
        menu.addAction("导出目录…", self._choose_directory)
        toggle = menu.addAction("外部 MCP")
        toggle.setCheckable(True)
        toggle.setChecked(self.mcp_row.isVisible())
        toggle.triggered.connect(self._toggle_mcp_section)
        if self._task_active():
            menu.addSeparator()
            menu.addAction("导出当前会话…", lambda: self._request_export())
            parallel = menu.addMenu("并行会话")
            parallel.addAction("新建会话", lambda: self.new_session())
            for item in self.runtime.list_sessions_summary():
                sid = item["session_id"]
                if sid != self._session_id():
                    parallel.addAction(item["title"], lambda _checked=False, key=sid: self._select_session(key))
        menu.exec_(self.gear.mapToGlobal(pos))
        menu.deleteLater()

    def _sidebar(self):
        side = QtWidgets.QFrame()
        side.setObjectName("agentSidebar")
        side.setFixedWidth(236)
        side.setStyleSheet(f"QFrame#agentSidebar {{ background: {theme.BG_2};"
                           f" border-right: 1px solid {theme.BORDER_HEX}; }}")
        layout = QtWidgets.QVBoxLayout(side)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(8)
        self.fresh = _button("新建会话", lambda: self.new_session(), "primary")
        theme.set_button_icon(self.fresh, "ic_fluent_add_regular", 16, on_accent=True)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("搜索会话")
        self.search.setClearButtonEnabled(True)
        self.search.setStyleSheet(theme.value_input_qss())
        self.fresh.setObjectName("agent_new_session_button")
        self.search.setObjectName("agent_session_search")
        self.sessions = _SessionList()
        self.sessions.setObjectName("agent_session_list")
        self.sessions.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.sessions.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.sessions.setAccessibleName("会话历史")
        # 保留 2.0 手动标记，快捷键不在旧版三项菜单内增加常驻项。
        for key, mark in (("Ctrl+U", self.runtime.mark_unread), ("Ctrl+R", self.runtime.clear_unread)):
            shortcut = QtWidgets.QShortcut(QtGui.QKeySequence(key), self.sessions,
                                           context=QtCore.Qt.WidgetShortcut)
            shortcut.activated.connect(lambda fn=mark: self._mark_selected_session(fn))
        self.sessions.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.sessions.customContextMenuRequested.connect(self._session_menu)
        self.sessions.setStyleSheet(
            "QListWidget { background: transparent; border: none; }"
            f"QListWidget::item {{ padding: 6px 8px; border-radius: {theme.R_M}px; color: {theme.TEXT_1}; }}"
            f"QListWidget::item:hover {{ background: {theme.BG_3}; }}"
            f"QListWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}")
        self.sessions.setMinimumHeight(120)

        self.recent_panel = QtWidgets.QFrame()
        self.recent_panel.setObjectName("recentProjects")
        self.recent_panel.setMinimumHeight(120)
        self.recent_panel.setStyleSheet(
            "QFrame#recentProjects { background: transparent; border: none; }")
        recent_layout = QtWidgets.QVBoxLayout(self.recent_panel)
        recent_layout.setContentsMargins(0, 6, 0, 0)
        recent_layout.setSpacing(6)
        recent_head = QtWidgets.QHBoxLayout()
        recent_head.setContentsMargins(2, 0, 0, 0)
        recent_head.setSpacing(4)
        self.projects_title = QtWidgets.QLabel("制作的插件")
        self.projects_title.setObjectName("agent_projects_title")
        self.projects_title.setStyleSheet(
            f"color: {theme.TEXT_2}; font-size: 12px; font-weight: 600;")
        self.new_project_group_button = QtWidgets.QToolButton()
        self.new_project_group_button.setObjectName("agent_new_project_group_button")
        self.new_project_group_button.setProperty("raisedButton", True)
        theme.set_button_icon(self.new_project_group_button, "ic_fluent_folder_add_regular", 18)
        self.new_project_group_button.setIconSize(QtCore.QSize(18, 18))
        self.new_project_group_button.setToolTip("创建分组")
        self.new_project_group_button.setAccessibleName("创建分组")
        self.new_project_group_button.setCursor(QtCore.Qt.PointingHandCursor)
        self.new_project_group_button.setFixedSize(24, 24)
        self.new_project_group_button.clicked.connect(lambda: self._create_project_group_dialog())
        self.open_projects_dir_button = QtWidgets.QToolButton()
        self.open_projects_dir_button.setObjectName("agent_open_projects_dir_button")
        self.open_projects_dir_button.setProperty("raisedButton", True)
        theme.set_button_icon(self.open_projects_dir_button, "ic_fluent_folder_open_regular", 18)
        self.open_projects_dir_button.setIconSize(QtCore.QSize(18, 18))
        self.open_projects_dir_button.setToolTip("打开制作目录")
        self.open_projects_dir_button.setAccessibleName("打开制作目录")
        self.open_projects_dir_button.setCursor(QtCore.Qt.PointingHandCursor)
        self.open_projects_dir_button.setFixedSize(24, 24)
        self.open_projects_dir_button.clicked.connect(self._open_projects_directory)
        recent_head.addWidget(self.projects_title, 1)
        recent_head.addWidget(self.new_project_group_button)
        recent_head.addWidget(self.open_projects_dir_button)
        recent_layout.addLayout(recent_head)

        self.project_tree = _ProjectTree()
        self.project_tree.setObjectName("agent_project_tree")
        self.project_tree.setAccessibleName("制作的插件")
        self.project_tree.customContextMenuRequested.connect(self._project_menu)
        self.project_tree.itemDoubleClicked.connect(self._on_project_double_clicked)
        self.project_tree.itemExpanded.connect(
            lambda item: self._on_project_group_expanded(item, True))
        self.project_tree.itemCollapsed.connect(
            lambda item: self._on_project_group_expanded(item, False))
        self.project_tree.project_dropped.connect(self._move_project_to_group)
        recent_layout.addWidget(self.project_tree, 1)

        self.projects_empty_label = _note("还没有制作的插件。")
        self.projects_empty_label.setObjectName("agent_projects_empty")
        self.projects_empty_label.setAlignment(QtCore.Qt.AlignCenter)
        self.projects_empty_label.setStyleSheet(
            f"color: {theme.TEXT_3}; font-size: 11px; padding: 2px 0;")
        self.projects_empty_label.hide()
        recent_layout.addWidget(self.projects_empty_label)

        self.sidebar_splitter = QtWidgets.QSplitter(QtCore.Qt.Vertical)
        self.sidebar_splitter.setObjectName("agent_sidebar_splitter")
        self.sidebar_splitter.setChildrenCollapsible(False)
        self.sidebar_splitter.setHandleWidth(5)
        self.sidebar_splitter.setStyleSheet(
            f"QSplitter#agent_sidebar_splitter::handle {{ background: transparent; border-top: 1px solid {theme.BORDER_HEX}; margin: 2px 0; }}")
        self.sidebar_splitter.addWidget(self.sessions)
        self.sidebar_splitter.addWidget(self.recent_panel)
        self.sidebar_splitter.setStretchFactor(0, 1)
        self.sidebar_splitter.setStretchFactor(1, 1)
        self.sidebar_splitter.setSizes([340, 260])

        layout.addWidget(self.fresh)
        layout.addWidget(self.search)
        layout.addWidget(self.sidebar_splitter, 1)
        self.search.textChanged.connect(self._on_search_changed)
        self.sessions.currentItemChanged.connect(self._session_selected)
        return side

    def _chat_column(self):
        page = QtWidgets.QWidget()
        page.setMinimumWidth(320)
        layout = QtWidgets.QVBoxLayout(page)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)
        head = QtWidgets.QHBoxLayout()
        head.addStretch(1)
        self.tools_toggle = _button("工具调用", self._toggle_tools, "quiet")
        self.gear = _icon_button("ic_fluent_settings_regular", "Agent 设置", self._open_settings)
        self.gear.setObjectName("agent_settings_button")
        self.tools_toggle.setObjectName("agent_tools_toggle")
        head.addWidget(self.tools_toggle)
        head.addWidget(self.gear)
        layout.addLayout(head)

        self.hint = _note("")
        self.hint.setAlignment(QtCore.Qt.AlignCenter)
        self.hint.setFixedWidth(440)
        self.busy = _line("正在思考…")
        self.busy.hide()
        self.feed = QtWidgets.QWidget()
        self.feed_layout = QtWidgets.QVBoxLayout(self.feed)
        self.feed_layout.setContentsMargins(4, 4, 4, 4)
        self.feed_layout.setSpacing(10)
        self.feed_layout.addWidget(self.hint, 0, QtCore.Qt.AlignHCenter)
        self.feed_layout.addStretch(1)
        self.feed_layout.addWidget(self.busy)
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.scroll.setWidget(self.feed)
        self.scroll.verticalScrollBar().rangeChanged.connect(self._follow_range)
        self.scroll.verticalScrollBar().valueChanged.connect(self._follow_value)
        layout.addWidget(self.scroll, 1)

        self.restore_bar = QtWidgets.QFrame()
        self.restore_bar.setObjectName("restoreBar")
        self.restore_bar.setStyleSheet(
            f"QFrame#restoreBar {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}")
        restore_row = QtWidgets.QHBoxLayout(self.restore_bar)
        restore_row.setContentsMargins(10, 6, 10, 6)
        restore_row.setSpacing(6)
        self.restore_label = _note("")
        restore_row.addWidget(self.restore_label, 1)
        self.restore_continue_button = _button("继续", self._restore_continue, "primary")
        self.restore_end_button = _button("结束任务", self._restore_end, "quiet")
        restore_row.addWidget(self.restore_continue_button)
        restore_row.addWidget(self.restore_end_button)
        self.restore_bar.hide()
        layout.addWidget(self.restore_bar)

        self._plugin_install_card_id = ""
        self.plugin_install_bar = QtWidgets.QFrame()
        self.plugin_install_bar.setObjectName("pluginInstallBar")
        self.plugin_install_bar.setStyleSheet(
            f"QFrame#pluginInstallBar {{ background: {theme.BG_2}; border: 1px solid {theme.ACCENT};"
            f" border-radius: {theme.R_M}px; }}"
        )
        plugin_row = QtWidgets.QHBoxLayout(self.plugin_install_bar)
        plugin_row.setContentsMargins(10, 6, 8, 6)
        plugin_row.setSpacing(6)
        self.plugin_install_label = _note("")
        self.plugin_install_label.setObjectName("pluginInstallLabel")
        plugin_row.addWidget(self.plugin_install_label, 1)
        self.plugin_install_button = _button("安装", self._plugin_install_bar_install, "primary")
        self.plugin_install_button.setObjectName("pluginInstallButton")
        self.plugin_install_locate_button = _button("查看", self._plugin_install_bar_locate, "quiet")
        self.plugin_install_locate_button.setObjectName("pluginInstallLocateButton")
        self.plugin_install_dismiss_button = QtWidgets.QPushButton("×")
        self.plugin_install_dismiss_button.setObjectName("pluginInstallDismissButton")
        self.plugin_install_dismiss_button.setFixedSize(22, 22)
        self.plugin_install_dismiss_button.setCursor(QtCore.Qt.PointingHandCursor)
        self.plugin_install_dismiss_button.setAutoDefault(False)
        self.plugin_install_dismiss_button.setDefault(False)
        self.plugin_install_dismiss_button.setToolTip("暂不安装（内容更新后或再次请求时会重新提示）")
        self.plugin_install_dismiss_button.setAccessibleName("暂不安装")
        self.plugin_install_dismiss_button.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 14px; padding: 0; min-width: 22px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
        )
        self.plugin_install_dismiss_button.clicked.connect(self._plugin_install_bar_dismiss)
        plugin_row.addWidget(self.plugin_install_button)
        plugin_row.addWidget(self.plugin_install_locate_button)
        plugin_row.addWidget(self.plugin_install_dismiss_button)
        self.plugin_install_bar.hide()
        layout.addWidget(self.plugin_install_bar)

        self.policy_warning = QtWidgets.QLabel(POLICY_WARNING)
        self.policy_warning.setWordWrap(True)
        self.policy_warning.setTextFormat(QtCore.Qt.PlainText)
        self.policy_warning.setStyleSheet(
            f"color: {theme.WARNING}; font-size: 12px; padding: 4px 6px;"
            f" background: {theme.BG_2}; border: 1px solid {theme.WARNING}; border-radius: {theme.R_M}px;")
        self.policy_warning.hide()
        layout.addWidget(self.policy_warning)

        top = QtWidgets.QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)
        self.work_bubble = QtWidgets.QPushButton("处理分析 ▾")
        self.work_bubble.setObjectName("workModeBubble")
        self.work_bubble.setAccessibleName("工作模式：处理分析")
        self.work_bubble.setCursor(QtCore.Qt.PointingHandCursor)
        self.work_bubble.setStyleSheet(_bubble_qss())
        self.work_bubble.setToolTip("切换工作模式")
        self.work_bubble.clicked.connect(self._open_work_menu)
        self.source_bubble = QtWidgets.QPushButton("数据源 · 0 ▾")
        self.source_bubble.setObjectName("sourceBubble")
        self.source_bubble.setAccessibleName("数据源")
        self.source_bubble.setCursor(QtCore.Qt.PointingHandCursor)
        self.source_bubble.setStyleSheet(_bubble_qss())
        self.source_bubble.setToolTip("选择 Agent 可以访问的数据源")
        self.source_bubble.clicked.connect(self._open_source_menu)
        self.project_chip = QtWidgets.QFrame()
        self.project_chip.setObjectName("projectChip")
        self.project_chip.setStyleSheet(
            f"QFrame#projectChip {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        chip_layout = QtWidgets.QHBoxLayout(self.project_chip)
        chip_layout.setContentsMargins(8, 2, 4, 2)
        chip_layout.setSpacing(4)
        self.project_label = QtWidgets.QLabel("")
        self.project_label.setTextFormat(QtCore.Qt.PlainText)
        self.project_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        self.project_clear_button = QtWidgets.QPushButton("×")
        self.project_clear_button.setObjectName("projectClear")
        self.project_clear_button.setFixedSize(18, 18)
        self.project_clear_button.setCursor(QtCore.Qt.PointingHandCursor)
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

        composer = QtWidgets.QFrame()
        composer.setObjectName("composer")
        composer.setStyleSheet(
            f"QFrame#composer {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_L}px; }}")
        self.composer = composer
        box = QtWidgets.QVBoxLayout(composer)
        box.setContentsMargins(10, 8, 10, 8)
        box.setSpacing(6)
        self.prompt = PromptEdit()
        self.prompt.setObjectName("agent_input")
        self.prompt.setPlaceholderText("描述你想进行的分析…")
        self.prompt.setMinimumHeight(48)
        self.prompt.setMaximumHeight(132)
        self.prompt.setStyleSheet(
            "QPlainTextEdit { background: transparent; border: none; padding: 2px 4px; }")
        self.prompt.submitted.connect(self.send_message)
        self.prompt.textChanged.connect(self._draft_changed)
        self.prompt.cursorPositionChanged.connect(self._update_suggest)
        self.prompt.compositionChanged.connect(self._update_suggest)
        self.prompt.key_handler = self._prompt_key
        box.addWidget(self.prompt)
        self.chips_row = ChipRow(composer)
        row = QtWidgets.QHBoxLayout()
        row.setSpacing(4)
        self.plus = _icon_button("ic_fluent_add_filled", "选择 Skill", self._open_skill_menu, "quiet")
        self.plus.setAccessibleName("Skill")
        self.model = WheelLockedComboBox()
        self.model.setObjectName("agent_model_combo")
        self.model.setModel(QtGui.QStandardItemModel(self.model))
        self.model.setItemDelegate(_ModelPopup(self.model))
        self.model.setEditable(True)
        self.model.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.model.setCompleter(None)
        self.model.setMaxVisibleItems(14)
        self.model.setMinimumWidth(90)
        self.model.setMaximumWidth(240)
        self.model.lineEdit().setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; padding: 0; color: {theme.TEXT_1}; }}")
        self.model.view().setMinimumWidth(260)
        self.model.setToolTip("模型")
        self.effort = WheelLockedComboBox()
        self.effort.setObjectName("agent_effort_combo")
        for title, value in (("关闭", "off"), ("low", "low"), ("medium", "medium"),
                             ("high", "high"), ("xhigh", "xhigh"), ("max", "max")):
            self.effort.addItem(title, value)
        self.effort.setCurrentIndex(5)
        self.effort.setMinimumWidth(64)
        self.mode = WheelLockedComboBox()
        self.mode.setObjectName("agent_policy_combo")
        for value, title in _POLICY_LABELS.items():
            self.mode.addItem(title, value)
            self.mode.setItemData(self.mode.count() - 1, _POLICY_TIPS[value], QtCore.Qt.ToolTipRole)
        self.mode.setCurrentIndex(1)
        self.mode.setMinimumWidth(84)
        self.pause_button = _button("暂停", self._pause_or_resume, "quiet")
        self.pause_button.setToolTip("暂停任务")
        self.pause_button.hide()
        self.go = _icon_button("ic_fluent_send_regular", "发送 (Enter)", self._send_or_stop, "primary")
        self.usage = ContextRing()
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
        self.go.setObjectName("agent_go_button")
        self.plus.setObjectName("agent_plus_button")
        self.pause_button.setObjectName("agent_pause_button")
        layout.addWidget(composer)

        self.send_hint = _line("")
        self.send_hint.setObjectName("agent_send_hint")
        self.send_hint.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.send_hint.hide()
        layout.addWidget(self.send_hint)

        self.suggest = QtWidgets.QListWidget(self)
        self.suggest.setObjectName("skillSuggest")
        self.suggest.setFocusPolicy(QtCore.Qt.NoFocus)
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

    def _tool_panel(self):
        panel = QtWidgets.QFrame()
        panel.setObjectName("agentTools")
        panel.setFixedWidth(330)
        panel.setStyleSheet(f"QFrame#agentTools {{ background: {theme.BG_2};"
                            f" border-left: 1px solid {theme.BORDER_HEX}; }}")
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(10, 8, 10, 10)
        layout.setSpacing(8)
        head = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("工具调用历史")
        title.setStyleSheet(theme.card_title_qss())
        head.addWidget(title)
        head.addStretch(1)
        self.tool_collapse_button = _button("收起", self._toggle_tools, "quiet")
        head.addWidget(self.tool_collapse_button)
        layout.addLayout(head)
        self.tool_empty = _note("本次会话还没有工具调用。")
        layout.addWidget(self.tool_empty)
        self.tool_list = QtWidgets.QWidget()
        self.tool_layout = QtWidgets.QVBoxLayout(self.tool_list)
        self.tool_layout.setContentsMargins(0, 0, 0, 0)
        self.tool_layout.setSpacing(6)
        self.tool_layout.addStretch(1)
        self.tool_scroll = QtWidgets.QScrollArea()
        self.tool_scroll.setWidgetResizable(True)
        self.tool_scroll.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.tool_scroll.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.tool_scroll.setWidget(self.tool_list)
        layout.addWidget(self.tool_scroll, 1)
        panel.hide()
        return panel

    # ------------------------------------------------------------------ 几何记忆
    def _restore_geometry(self) -> None:
        store = getattr(self.runtime, "settings", None)
        raw = _setting_get(store, _GEOMETRY_KEY, "")
        restored = False
        if isinstance(raw, str) and raw.strip():
            try:
                encoded = QtCore.QByteArray.fromBase64(raw.encode("ascii"))
                restored = bool(self.restoreGeometry(encoded))
            except Exception:
                restored = False
        if not restored:
            try:
                screen = QtWidgets.QApplication.primaryScreen()
                available = screen.availableGeometry().width() if screen is not None else 1280
                self.resize(min(1180, max(820, available - 80)), 760)
            except Exception:
                self.resize(1180, 760)
        self._restoring_geometry = False

    def _save_geometry(self) -> None:
        store = getattr(self.runtime, "settings", None)
        try:
            data = bytes(self.saveGeometry().toBase64()).decode("ascii")
        except Exception:
            return
        _setting_set(store, _GEOMETRY_KEY, data)

    def geometry_remembered(self) -> bool:
        store = getattr(self.runtime, "settings", None)
        raw = _setting_get(store, _GEOMETRY_KEY, "")
        return isinstance(raw, str) and bool(raw.strip())

    # ------------------------------------------------------------------ 事件与轮询
    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802 - Qt API
        if watched is self.input and event.type() == QtCore.QEvent.KeyPress:
            if self.input.is_composing():
                return super().eventFilter(watched, event)
            if event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and not (
                event.modifiers() & QtCore.Qt.ShiftModifier
            ):
                if self._suggest_open():
                    return False
                self.send_message()
                return True
        return super().eventFilter(watched, event)

    def _on_controller_event(self, topic: str, payload: Mapping[str, Any]) -> None:
        if payload.get("session_id", self.controller.session_id) == self.controller.session_id:
            self._event_queue.append((str(topic), dict(payload)))

    def _on_runtime_event(self, topic: str, payload: Any) -> None:
        # 当前会话的逐字增量由控制器发送。后台会话的每个字都不应触发重建会话列表。
        if topic != "builtin.agent.delta":
            self._runtime_dirty = True

    def _tick(self) -> None:
        if self._scheduler is None:
            self.controller.tick()
        dirty = self._runtime_dirty
        self._runtime_dirty = False
        chunks = {}
        while self._event_queue:
            topic, payload = self._event_queue.popleft()
            if topic.endswith(".delta") or topic == "delta":
                kind = payload.get("kind") or "content"
                chunks.setdefault(kind, []).append(str(payload.get("text") or ""))
            else:
                dirty = True
                if topic == "turn_finished":
                    chunks.clear()
                    self._clear_live_widgets()
        if dirty:
            self.refresh_sessions()
            self.refresh_restore()
            self._sync_projects()
        signature = self._signature()
        if signature != self._rendered_signature:
            self.refresh_all()
        # 每帧每类文本仅重排一次 Markdown，保留光标选区与滚动位置。
        for kind, parts in chunks.items():
            self._apply_delta({"kind": kind, "text": "".join(parts)})

    def _signature(self) -> Any:
        try:
            session = self.controller.session
            cards = tuple((card_id, self.controller.cards.get(card_id, {}).get("status"),
                           self.controller.cards.get(card_id, {}).get("updated"))
                          for card_id in self.controller._card_order)
            auth_level = ""
            auth = getattr(self.runtime, "auth", None)
            if auth is not None and hasattr(auth, "level_value"):
                auth_level = auth.level_value()
            return (session.id, len(session.entries), self.controller.state, cards,
                    session.work_mode, session.title, session.project_id, id(session.target),
                    bool(getattr(self.controller, "_restorable_pending", False)),
                    auth_level, getattr(self.controller, "builtin", None),
                    tuple(getattr(self.controller, "skills", []) or ()),
                    getattr(self.controller, "effort", None))
        except Exception:
            return None

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._save_draft()
        self._save_geometry()
        for child in list(self.findChildren(QtWidgets.QDialog)):
            try:
                if child.isVisible():
                    child.close()
            except Exception:
                pass
        self.config.remove_listener(self._on_config_changed)
        try:
            self._timer.stop()
        except Exception:
            pass
        if self.controller is not None and hasattr(self.controller, "remove_listener"):
            try:
                self.controller.remove_listener(self._on_controller_event)
            except Exception:
                pass
        if hasattr(self.runtime, "remove_listener"):
            try:
                self.runtime.remove_listener(self._on_runtime_event)
            except Exception:
                pass
        event.accept()

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if not self._timer.isActive():
            self.config.add_listener(self._on_config_changed)
            self.controller.add_listener(self._on_controller_event)
            self.runtime.add_listener(self._on_runtime_event)
            self._config_changed()
            self._timer.start()
        self._ensure_runtime_scheduler()
        try:
            self.runtime.set_viewed_session(self._session_id())
            self.runtime.clear_unread(self._session_id())
        except Exception:
            pass
        self.refresh_sessions()
        self.refresh_restore()

    # ------------------------------------------------------------------ 窗口展开与活动状态
    def activity(self) -> Tuple[str, str]:
        controller = self.controller
        if controller is None:
            return "idle", "空闲"
        state = str(getattr(controller, "state", "idle") or "idle")
        detail = _STATE_LABELS.get(state, state)
        if state in ("waiting_permission", "waiting_question", "waiting_plan", "paused"):
            return "waiting", detail
        if state in ("running", "waiting_background"):
            return "working", detail
        if state == "error":
            return "error", detail
        try:
            summary = self.runtime.session_summary(self._session_id())
            if summary and summary.get("unread"):
                return "unread", "有新消息"
        except Exception:
            pass
        return "idle", detail

    def expand(self, *, locate: bool = True) -> None:
        if locate:
            try:
                waiting = self.runtime.waiting_sessions()
                current_id = self._session_id()
                target = next((item for item in waiting
                               if str(item.get("session_id")) != str(current_id)), None)
                if target:
                    self._select_session(str(target.get("session_id")))
            except Exception:
                pass
        if self.isMinimized():
            self.showNormal()
        else:
            self.show()
        self.raise_()
        self.activateWindow()
        # 顶栏按钮或状态灯点击发生在主窗口上：在本次事件循环收尾后再补一次置前与激活，
        # 避免主窗口收尾焦点时把 Agent 对话框反压下去造成闪烁。
        QtCore.QTimer.singleShot(0, self._bring_to_front)
        self.refresh_sessions()
        self.refresh_restore()
        self.refresh_all()
        try:
            self.runtime.set_viewed_session(self._session_id())
        except Exception:
            pass

    def _bring_to_front(self) -> None:
        if not self.isVisible():
            return
        self.raise_()
        self.activateWindow()

    # ------------------------------------------------------------------ 控制器绑定
    def _session_id(self) -> str:
        return getattr(self.controller, "session_id", "") if self.controller is not None else ""

    def _save_draft(self) -> None:
        if self.controller is None:
            return
        try:
            self.runtime.set_draft(self._session_id(), self.input.toPlainText())
        except Exception:
            pass

    def _bind_controller(self, controller: Any) -> None:
        previous = self.controller
        if previous is not None and previous is not controller and hasattr(previous, "remove_listener"):
            try:
                previous.remove_listener(self._on_controller_event)
            except Exception:
                pass
        if previous is not controller:
            self._event_queue.clear()
        self.controller = controller
        if hasattr(controller, "add_listener"):
            controller.add_listener(self._on_controller_event)
        session = controller.session
        self._sync_work_mode()
        config = getattr(self.runtime, "config", None)
        effort = getattr(config, "effort", None) or getattr(controller, "effort", "max")
        effort_index = self.effort_combo.findData(effort)
        if effort_index >= 0:
            self.effort_combo.blockSignals(True)
            self.effort_combo.setCurrentIndex(effort_index)
            self.effort_combo.blockSignals(False)
            try:
                controller.set_effort(str(effort))
            except Exception:
                pass
        self._restore_draft(self._session_id())
        self._refresh_sources()
        if self._feed_session_id != self._session_id():
            self._feed_session_id = None
        self._rendered_signature = None
        self.refresh_all()
        self.refresh_restore()

    # ------------------------------------------------------------------ 工作模式 / 锁定
    def _task_active(self) -> bool:
        controller = self.controller
        if controller is None:
            return False
        state = str(getattr(controller, "state", "idle") or "idle")
        return state not in ("idle", "paused", "error", "done", "stopped")

    def _running_actively(self) -> bool:
        controller = self.controller
        if controller is None:
            return False
        if getattr(controller, "paused", False):
            return False
        return self._task_active()

    def _work_mode_locked(self) -> bool:
        controller = self.controller
        if controller is None:
            return False
        if getattr(controller, "paused", False):
            return False
        state = str(getattr(controller, "state", "idle") or "idle")
        if state in ("idle", "paused", "error", "done", "stopped"):
            return False
        return True

    def _sync_work_mode(self) -> None:
        controller = self.controller
        if controller is None:
            return
        mode = str(getattr(controller.session, "work_mode", "analysis") or "analysis")
        label = _MODE_LABELS.get(mode, "处理分析")
        locked = self._work_mode_locked()
        self.work_bubble.setText(label + " ▾")
        self.work_bubble.setAccessibleName("工作模式：" + label)
        self.work_bubble.setToolTip(
            _WORK_MODE_LOCK_MESSAGE if locked else "切换工作模式"
        )
        self.work_bubble.setProperty("locked", locked)

    def _work_menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        locked = self._work_mode_locked()
        current = str(getattr(self.controller.session, "work_mode", "analysis")) if self.controller else "analysis"
        group = QtWidgets.QActionGroup(menu)
        group.setExclusive(True)
        for label, mode in (("处理分析", "analysis"), ("插件制作", "authoring")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(current == mode)
            action.setEnabled(not locked)
            action.setData(mode)
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, m=mode: self._choose_work_mode(m))
        return menu

    def _open_work_menu(self) -> None:
        if self._work_mode_locked():
            self._show_send_hint(_WORK_MODE_LOCK_MESSAGE, "busy")
            return
        self._work_menu().exec_(self.work_bubble.mapToGlobal(QtCore.QPoint(0, self.work_bubble.height())))

    def _choose_work_mode(self, mode: str) -> bool:
        if mode not in ("analysis", "authoring"):
            return False
        if self._work_mode_locked():
            self._show_send_hint(_WORK_MODE_LOCK_MESSAGE, "busy")
            self._sync_work_mode()
            return False
        result = self.set_mode(mode)
        return bool(result.get("ok"))

    def set_mode(self, mode: str) -> Dict[str, Any]:
        if self.controller is None or mode not in ("analysis", "authoring"):
            return {"ok": False}
        if self._work_mode_locked():
            self._sync_work_mode()
            self._show_send_hint(_WORK_MODE_LOCK_MESSAGE, "busy")
            return {"ok": False, "error_code": "busy", "message": _WORK_MODE_LOCK_MESSAGE}
        result = self.controller.set_work_mode(mode)
        if result.get("ok"):
            self._sync_work_mode()
            self.refresh_sessions()
            self.refresh_status()
        else:
            self._sync_work_mode()
            message = str(result.get("message") or _WORK_MODE_LOCK_MESSAGE)
            self._show_send_hint(message, str(result.get("error_code") or "busy"))
        return result

    # ------------------------------------------------------------------ 思考强度 / 提供商 / 模型
    def _sync_effort(self) -> None:
        config = getattr(self.runtime, "config", None)
        if config is None:
            return
        provider = None
        active = getattr(config, "active", None)
        if callable(active):
            try:
                provider = active()
            except Exception:
                provider = None
        if provider is None:
            provider = getattr(config, "unsaved", None)
        endpoint = str(getattr(provider, "endpoint", "") or ENDPOINT)
        try:
            official = urlsplit(endpoint).hostname == "api.deepseek.com"
        except Exception:
            official = False
        self.effort_combo.setEnabled(official)
        self.effort_combo.setToolTip("思考强度" if official else "思考强度仅适用于 DeepSeek 官方服务")

    def _effort_changed(self, _index: int) -> None:
        effort = str(self.effort_combo.currentData() or "max")
        config = getattr(self.runtime, "config", None)
        if config is not None:
            setter = getattr(config, "set_effort", None)
            if callable(setter):
                try:
                    setter(effort)
                except Exception:
                    pass
            else:
                try:
                    config.effort = effort
                except Exception:
                    pass
        if self.controller is not None:
            try:
                self.controller.set_effort(effort)
            except Exception:
                pass
        self.refresh_status()

    def _model_chosen(self, index: Optional[int] = None) -> None:
        if index is None:
            provider_id, model = self.config.active_id, self.model.currentText().strip()
        else:
            provider_id, model = self.model.itemData(index) or (None, "")
        if not model:
            return
        try:
            if provider_id and provider_id != self.config.active_id:
                self.config.set_active(provider_id)
            self.config.set_model(model)
        except (OSError, ValueError, Rejected):
            self._show_send_hint(_HINTS["profile_unavailable"], "profile_unavailable")
            self.refresh_providers()
            return
        self.model.setCurrentText(model)
        self._sync_effort()

    # ------------------------------------------------------------------ 刷新
    def refresh_all(self) -> None:
        if getattr(self, "_source_target", None) is not self.controller.session.target:
            self._refresh_sources()
        self.refresh_status()
        self.refresh_feed()
        self.refresh_tool_history()
        self._sync_hint()
        self._sync_chips()
        self.refresh_restore()
        self.refresh_plugin_install_bar()
        self._rendered_signature = self._signature()

    def _show_send_hint(self, text: str, code: str = "") -> None:
        self._last_hint_code = str(code or "")
        self.send_hint.setText(str(text or ""))
        self.send_hint.setVisible(bool(str(text or "").strip()))

    def _clear_send_hint(self) -> None:
        self._last_hint_code = ""
        self.send_hint.clear()
        self.send_hint.setVisible(False)

    def refresh_restore(self) -> None:
        controller = self.controller
        pending = bool(getattr(controller, "_restorable_pending", False)) if controller is not None else False
        if pending:
            diffs = list(getattr(controller, "_restore_differences", []) or [])
            task = getattr(controller, "task", None)
            goal = str(getattr(task, "goal", "") or "") if task is not None else ""
            text = "上次的任务尚未完成。可选择继续或结束任务。"
            if goal:
                text = "上次的任务尚未完成：" + goal[:80]
            if diffs:
                text += "（需核对差异：" + "；".join(diffs[:4]) + "）"
            self.restore_label.setText(text)
            self.restore_continue_button.setText("继续")
            self.restore_bar.setVisible(True)
        else:
            self.restore_bar.setVisible(False)

    def _restore_continue(self) -> Any:
        if self.controller is None:
            return None
        result = self.controller.restore_continue()
        self._rendered_signature = None
        self.refresh_all()
        return result

    def _restore_end(self) -> Any:
        if self.controller is None:
            return None
        result = self.controller.restore_end()
        self._rendered_signature = None
        self.refresh_all()
        return result

    def refresh_plugin_install_bar(self) -> None:
        controller = self.controller
        card = controller.pending_install_card() if controller is not None and hasattr(controller, "pending_install_card") else None
        if not card:
            self._plugin_install_card_id = ""
            self.plugin_install_bar.setVisible(False)
            return
        self._plugin_install_card_id = str(card.get("card_id") or "")
        info = controller._plugin_install_info(card)
        project = card.get("project") if isinstance(card.get("project"), Mapping) else {}
        name = str(project.get("name") or card.get("name") or card.get("project_id") or "插件").strip()
        version = info["version"]
        installed = info["installed_version"]
        parts = [name]
        if info["trial_loaded"]:
            parts.append(f"试用 v{version}" if version else "当前试用中")
        elif version:
            parts.append(f"v{version}")
        if info["can_update"]:
            parts.append(f"可更新（已安装 v{installed}）")
            self.plugin_install_button.setText("更新安装")
        else:
            parts.append("未安装到「已安装插件」")
            self.plugin_install_button.setText("安装")
        reason = str(card.get("install_reason") or "").strip()
        self.plugin_install_label.setText(" · ".join(parts))
        self.plugin_install_bar.setToolTip(reason or "点击安装即可加入「已安装插件」，下次启动自动加载。")
        self.plugin_install_bar.setVisible(True)

    def _plugin_install_bar_install(self) -> Any:
        card_id = self._plugin_install_card_id
        if not card_id:
            return None
        return self._dispatch("plugin_action", card_id, "install")

    def _plugin_install_bar_locate(self) -> None:
        card_id = self._plugin_install_card_id
        widget = self._feed_cards.get(card_id) if card_id else None
        if widget is None:
            return
        self._follow = False
        try:
            self.feed_scroll.ensureWidgetVisible(widget, 0, 24)
        except Exception:
            pass

    def _plugin_install_bar_dismiss(self) -> None:
        card_id = self._plugin_install_card_id
        if not card_id or self.controller is None:
            return
        self.controller.dismiss_plugin_install(card_id)
        self._rendered_signature = None
        self.refresh_all()

    # ------------------------------------------------------------------ 控制与占用
    def _style_go(self, stop: bool) -> None:
        state = "stop" if stop else "send"
        if self.go.property("goState") == state:
            return
        self.go.setProperty("goState", state)
        self.go.setToolTip("停止" if stop else "发送 (Enter)")
        self.go.setAccessibleName(self.go.toolTip())
        theme.style_push_button(self.go, "secondary" if stop else "primary")
        # A round, borderless action button beside the context ring.
        self.go.setStyleSheet(self.go.styleSheet() + "QPushButton { border-radius: 13px;"
                              " border-color: transparent; }"
                              "QPushButton:hover, QPushButton:focus { border-color: transparent; }")
        theme.set_button_icon(self.go, "ic_fluent_stop_regular" if stop else "ic_fluent_send_regular",
                              16, on_accent=not stop)

    def _sync_controls(self) -> None:
        controller = self.controller
        if controller is None:
            return
        state = str(getattr(controller, "state", "idle") or "idle")
        paused = state == "paused" or bool(getattr(controller, "paused", False))
        active = self._task_active()
        stop_available = active or paused
        self._style_go(stop_available)
        self.pause_button.setVisible(active or paused)
        self.pause_button.setText("继续" if paused else "暂停")
        self.pause_button.setToolTip("继续任务" if paused else "暂停任务")
        self.pause_button.setEnabled(active or paused)
        for widget in (self.sessions, self.fresh, self.search):
            widget.setEnabled(not active)
        self.busy.setText("正在后台计算…" if state == "waiting_background" else "正在思考…")
        self.busy.setVisible(active and not paused)

    def _sync_policy(self) -> None:
        controller = self.controller
        if controller is None:
            return
        level = ""
        auth = getattr(self.runtime, "auth", None)
        if auth is not None and hasattr(auth, "level_value"):
            level = str(auth.level_value() or "")
        index = self.mode.findData(level)
        if index >= 0 and index != self.mode.currentIndex():
            with QtCore.QSignalBlocker(self.mode):
                self.mode.setCurrentIndex(index)
        work_mode = str(getattr(controller.session, "work_mode", "analysis") or "analysis")
        self.policy_warning.setVisible(level == "always" and work_mode == "authoring")

    def _policy_changed(self, index: int) -> None:
        level = self.mode.itemData(index)
        if level in _POLICY_LABELS:
            self.controller.set_policy(level)
        self._sync_policy()

    def _usage_values(self) -> Tuple[int, int, int]:
        controller = self.controller
        config = getattr(self.runtime, "config", None)
        session = getattr(controller, "session", None) if controller is not None else None
        used = int(getattr(session, "context_tokens", 0) or 0)
        tokens = int(getattr(session, "tokens", 0) or 0)
        window = int(getattr(config, "context_tokens", 0) or 0)
        if window <= 0:
            window = 1_000_000
        return used, tokens, window

    def context_usage(self) -> Tuple[int, int]:
        used, _tokens, window = self._usage_values()
        return used, window

    def _sync_usage(self) -> None:
        used, tokens, window = self._usage_values()
        self.usage_ring.set_usage(used, window)
        text = f"上下文 {format_tokens(used)} / {format_tokens(window)}"
        config = getattr(self.runtime, "config", None)
        limit = int(getattr(config, "session_tokens", 0) or 0) if config is not None else 0
        if limit:
            text += f" · 本会话 {format_tokens(tokens)} / {format_tokens(limit)}"
        elif tokens:
            text += f" · 本会话累计 {format_tokens(tokens)} tokens"
        self.usage_ring.setToolTip(text)

    def refresh_status(self) -> None:
        controller = self.controller
        if controller is None:
            return
        session = controller.session
        state = _STATE_LABELS.get(controller.state, controller.state)
        mode = _MODE_LABELS.get(session.work_mode, session.work_mode)
        level = ""
        auth = getattr(self.runtime, "auth", None)
        if auth is not None and hasattr(auth, "level_value"):
            level = str(auth.level_value() or "")
        self.status_label_text = f"{mode} · {state} · 授权 {level}"
        self._sync_work_mode()
        self._sync_controls()
        self._sync_policy()
        self._sync_effort()
        self._sync_usage()
        self.refresh_target()
        self._sync_projects()

    def _open_settings(self) -> bool:
        opener = getattr(self.runtime, "open_settings_page", None)
        if callable(opener):
            try:
                return bool(opener())
            except Exception:
                pass
        shell = getattr(self.runtime, "shell", None)
        if shell is None and getattr(self.runtime, "ctx", None) is not None:
            try:
                from bandscope.contracts.services import CORE_SHELL
                shell = self.runtime.ctx.get_service(CORE_SHELL, required=False)
            except Exception:
                shell = None
        opener = getattr(shell, "open_settings", None)
        if callable(opener):
            try:
                opener("builtin.agent:settings")
                return True
            except Exception:
                pass
        return False

    def _pause_or_resume(self) -> Dict[str, Any]:
        controller = self.controller
        if controller is None:
            return {"ok": False}
        paused = str(getattr(controller, "state", "idle")) == "paused" or bool(getattr(controller, "paused", False))
        result = controller.resume() if paused else controller.pause()
        self._rendered_signature = None
        self.refresh_all()
        return dict(result or {})

    def _send_or_stop(self) -> Dict[str, Any]:
        controller = self.controller
        if controller is None:
            return {"ok": False}
        paused = str(getattr(controller, "state", "idle")) == "paused" or bool(getattr(controller, "paused", False))
        if self._task_active() or paused:
            return self.stop_current()
        return self.send_message()

    def refresh_target(self) -> None:
        target = getattr(self.controller.session, "target", None)
        tooltip = getattr(self, "_source_tooltip", "选择 Agent 可以访问的数据源")
        if isinstance(target, Mapping) and target:
            alias = target.get("sample_alias") or target.get("source_alias") or target.get("source_id") or ""
            title = target.get("page_title") or target.get("page_id") or ""
            tooltip += f"\n处理对象：{alias} / {title}"
        self.source_bubble.setToolTip(tooltip)

    def refresh_providers(self) -> None:
        self.config.reload(emit=False)
        self._config_changed()

    def _on_config_changed(self) -> None:
        # 凭据或模型列表可能由后台刷新，控件始终在对话框线程更新。
        self.config_changed.emit()

    def _config_changed(self) -> None:
        provider = self.config.current()
        shown = provider.id if provider else None
        signature = (shown, tuple((name, p.id, p.endpoint, p.model, tuple(self.config.models.get(p.id, ())))
                                  for name, p in self._providers()))
        if signature != self._model_signature:
            self._model_signature = signature
            typed = self.model.currentText().strip() if shown == self._shown else ""
            self._shown = shown
            with QtCore.QSignalBlocker(self.model):
                self._fill_models()
                self.model.setCurrentText(typed or (provider.model if provider else ""))
        self._sync_effort()
        self._sync_usage()
        self._sync_hint()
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
            caption = QtGui.QStandardItem(name)
            caption.setFlags(QtCore.Qt.ItemIsEnabled)
            caption.setData(True, _CAPTION)
            items.appendRow(caption)
            names = list(self.config.models.get(provider.id, []))
            if provider.model and provider.model not in names:
                names.insert(0, provider.model)
            for model in names:
                row = QtGui.QStandardItem(model)
                row.setData((provider.id, model), QtCore.Qt.UserRole)
                items.appendRow(row)

    def _load_models(self) -> None:
        """异步补齐每个服务的可选模型，列表不可用时仍可手输。"""
        for _, provider in self._providers():
            token = (provider.id, provider.endpoint)
            if provider.id in self.config.models or token in self._fetching:
                continue
            self._fetching.add(token)
            key = provider.key or self.config.temp_keys.get(provider.id, "")
            threading.Thread(target=self._fetch_models, args=(*token, key), daemon=True).start()

    def _fetch_models(self, provider_id: str, endpoint: str, key: str) -> None:
        try:
            models = list(self.config.model_fetcher(key, endpoint))
        except Exception:
            models = []
        try:
            self.models_ready.emit(provider_id, endpoint, models)
        except RuntimeError:
            pass  # 窗口在网络请求完成前已销毁。

    def _apply_models(self, provider_id: str, endpoint: str, models: list) -> None:
        self._fetching.discard((provider_id, endpoint))
        if any(p.id == provider_id and p.endpoint == endpoint for _, p in self._providers()):
            self.config.set_models(provider_id, models)

    def _sync_hint(self) -> None:
        empty = not self.controller.session.entries and not self._live_assistant_text
        if not empty:
            self.hint.hide()
            return
        if not self.config.has_model_service():
            self.hint.setText(_HINTS["profile_unavailable"] if self.config.unavailable else
                              "还没有配置模型服务。\n"
                              "点右上角的设置，在「Agent → 模型服务」里添加提供商和密钥。")
            self.hint.show()
        else:
            self.hint.clear()
            self.hint.hide()

    def _project_groups_store(self) -> ProjectGroupStore:
        store = getattr(self.runtime, "project_groups", None)
        if store is not None:
            return store
        if self._fallback_project_groups is None:
            data_dir = Path(getattr(self.runtime, "data_dir", Path.cwd() / ".local" / "agent-data"))
            self._fallback_project_groups = ProjectGroupStore(data_dir / "project_groups.json")
        return self._fallback_project_groups

    def _project_sessions_map(self) -> Tuple[Dict[str, str], Dict[str, int]]:
        latest: Dict[str, str] = {}
        counts: Dict[str, int] = {}
        try:
            summaries = list(self.runtime.list_sessions_summary() or [])
        except Exception:
            summaries = []
        for item in summaries:
            pid = str(item.get("project_id") or "").strip()
            sid = str(item.get("session_id") or "").strip()
            if not pid or not sid:
                continue
            counts[pid] = counts.get(pid, 0) + 1
            if pid not in latest:
                latest[pid] = sid
        return latest, counts

    def _sync_projects(self, *, force: bool = False) -> None:
        session = self.controller.session
        bound = session.project_id
        self.recent_panel.setVisible(True)
        try:
            projects = list(self.runtime.projects.list_projects()["projects"])
        except Exception:
            projects = []
        rows = [
            dict(
                item,
                project_id=str(item.get("project_id") or item.get("id") or ""),
                modified=item.get("modified_at", item.get("modified", 0)),
            )
            for item in projects
            if str(item.get("project_id") or item.get("id") or "").strip()
        ]
        rows.sort(key=lambda item: item["modified"] or 0, reverse=True)
        try:
            installed = self.runtime.installed_project_versions(
                item["project_id"] for item in rows
            )
        except Exception:
            installed = {}
        for item in rows:
            item.setdefault("installed_version", installed.get(item["project_id"], ""))
        _, counts = self._project_sessions_map()
        store = self._project_groups_store()
        rows_sig = tuple(
            (
                item["project_id"],
                str(item.get("name") or ""),
                str(item.get("version") or ""),
                str(item.get("description") or ""),
                float(item.get("modified") or 0),
                str(item.get("installed_version") or ""),
                bool(item.get("complete", True)),
                str(item.get("error") or ""),
                counts.get(item["project_id"], 0),
            )
            for item in rows
        )
        signature = (session.id, bound, store.signature(), rows_sig)
        if not force and self._recent_signature == signature:
            return
        self._recent_signature = signature
        self._recent_projects_cache = rows
        self._project_session_counts = counts
        self._render_recent_panel()

        self.project_chip.hide()
        if not bound:
            return
        project = next(
            (item for item in rows if item["project_id"] == bound),
            {"project_id": bound, "missing": True},
        )
        pid = str(project.get("project_id") or "")
        name = str(project.get("name") or "").strip()
        version = str(project.get("version") or "").strip()
        if project.get("missing"):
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

    def _clear_project(self) -> None:
        self.controller.set_project(None)
        self._sync_projects(force=True)

    def _continue_project(self, project_id: str) -> bool:
        ok = self.controller.set_project(project_id)
        if not ok:
            self._show_send_hint("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
        self._sync_projects(force=True)
        return ok

    def _find_recent_session_for_project(self, project_id: str) -> Optional[str]:
        pid = str(project_id or "").strip()
        if not pid:
            return None
        latest, _ = self._project_sessions_map()
        return latest.get(pid)

    def _ensure_authoring_mode(self) -> bool:
        current = str(getattr(self.controller.session, "work_mode", "analysis") or "analysis")
        if current == "authoring":
            self._sync_work_mode()
            return True
        if self._work_mode_locked():
            self._show_send_hint(_WORK_MODE_LOCK_MESSAGE, "busy")
            self._sync_work_mode()
            return False
        result = self.set_mode("authoring")
        return bool(result.get("ok"))

    def _project_display_name(self, project_id: str) -> str:
        pid = str(project_id or "").strip()
        item = next((row for row in self._recent_projects_cache if row.get("project_id") == pid), None)
        if item is not None:
            name = str(item.get("name") or "").strip()
            if name:
                return name
        return pid or "未命名插件"

    def _open_project_recent_session(self, project_id: str) -> bool:
        pid = str(project_id or "").strip()
        if not pid or not self.runtime.projects.exists(pid):
            self._show_send_hint("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
            return False
        recent_sid = self._find_recent_session_for_project(pid)
        if not recent_sid:
            return self._open_project_new_session(pid)
        if recent_sid != self._session_id():
            if not self._select_session(recent_sid):
                return self._open_project_new_session(pid)
        if str(getattr(self.controller.session, "project_id", "") or "") != pid:
            self.controller.set_project(pid)
        self._ensure_authoring_mode()
        self._sync_projects(force=True)
        self.input.setFocus()
        return True

    def _open_project_new_session(self, project_id: str) -> bool:
        pid = str(project_id or "").strip()
        if not pid or not self.runtime.projects.exists(pid):
            self._show_send_hint("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
            return False
        name = self._project_display_name(pid)
        title = f"制作 {name}"[:30]
        self.new_session(title=title, work_mode="authoring", persist=True)
        ok = self.controller.set_project(pid)
        if not ok:
            self._show_send_hint("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
            return False
        self._sync_work_mode()
        self.refresh_sessions()
        self._sync_projects(force=True)
        self.input.setFocus()
        return True

    def _open_projects_directory(self) -> None:
        folder = self.runtime.projects.root
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
                return
        except OSError:
            pass
        self._show_send_hint("无法打开制作目录。")

    def _open_project_directory(self, project_id: str) -> None:
        folder = self.runtime.projects.project_dir(project_id)
        if not folder.is_dir():
            self._open_projects_directory()
            return
        try:
            if QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
                return
        except OSError:
            pass
        self._show_send_hint("无法打开插件工程目录。")

    def _create_project_group_dialog(self, *, assign_project_id: str = "") -> Optional[Dict[str, str]]:
        text, ok = QtWidgets.QInputDialog.getText(self, "创建分组", "分组名称")
        if not ok or not str(text or "").strip():
            return None
        store = self._project_groups_store()
        group = store.create_group(str(text).strip())
        if group is None:
            return None
        if assign_project_id:
            store.assign_project(assign_project_id, group["id"])
        self._sync_projects(force=True)
        return group

    def _rename_project_group_dialog(self, group_id: str) -> bool:
        store = self._project_groups_store()
        current = next((g for g in store.groups() if g["id"] == group_id), None)
        if current is None:
            return False
        text, ok = QtWidgets.QInputDialog.getText(
            self, "重命名分组", "分组名称", text=current["name"]
        )
        if not ok or not str(text or "").strip():
            return False
        changed = store.rename_group(group_id, str(text).strip())
        if changed:
            self._sync_projects(force=True)
        return changed

    def _delete_project_group(self, group_id: str) -> bool:
        store = self._project_groups_store()
        changed = store.delete_group(group_id)
        if changed:
            self._sync_projects(force=True)
        return changed

    def _move_project_to_group(self, project_id: str, group_id: str) -> bool:
        store = self._project_groups_store()
        ok = store.assign_project(project_id, group_id or None)
        if ok:
            if group_id:
                store.set_expanded(group_id, True)
            self._sync_projects(force=True)
        return ok

    def _on_project_group_expanded(self, item: Any, expanded: bool) -> None:
        if self._updating_project_tree or item is None:
            return
        if item.data(0, _PROJECT_KIND_ROLE) != "group":
            return
        gid = str(item.data(0, _PROJECT_ID_ROLE) or "").strip()
        if gid:
            self._project_groups_store().set_expanded(gid, expanded)

    def _on_project_double_clicked(self, item: Any, _column: int = 0) -> None:
        if item is None:
            return
        if item.data(0, _PROJECT_KIND_ROLE) != "project":
            return
        pid = str(item.data(0, _PROJECT_ID_ROLE) or "").strip()
        if pid:
            self._open_project_recent_session(pid)

    def _project_menu_for(self, pos: Any) -> Optional[QtWidgets.QMenu]:
        item = self.project_tree.itemAt(pos)
        store = self._project_groups_store()
        menu = QtWidgets.QMenu(self)
        if item is not None and item.data(0, _PROJECT_KIND_ROLE) == "project":
            pid = str(item.data(0, _PROJECT_ID_ROLE) or "").strip()
            open_recent = menu.addAction("回到最近会话")
            open_recent.triggered.connect(
                lambda _checked=False, p=pid: self._open_project_recent_session(p)
            )
            new_sess = menu.addAction("新建会话")
            new_sess.triggered.connect(
                lambda _checked=False, p=pid: self._open_project_new_session(p)
            )
            menu.addSeparator()
            move_menu = menu.addMenu("移到分组")
            current_gid = store.group_of(pid)
            groups = store.groups()
            for grp in groups:
                gid = grp["id"]
                act = move_menu.addAction(grp["name"])
                act.setCheckable(True)
                act.setChecked(gid == current_gid)
                act.triggered.connect(
                    lambda _checked=False, p=pid, g=gid: self._move_project_to_group(p, g)
                )
            if groups:
                move_menu.addSeparator()
            ungrouped = move_menu.addAction("未分组")
            ungrouped.setCheckable(True)
            ungrouped.setChecked(not current_gid)
            ungrouped.triggered.connect(
                lambda _checked=False, p=pid: self._move_project_to_group(p, "")
            )
            move_menu.addSeparator()
            create_and_move = move_menu.addAction("创建分组…")
            create_and_move.triggered.connect(
                lambda _checked=False, p=pid: self._create_project_group_dialog(assign_project_id=p)
            )
            menu.addSeparator()
            open_dir = menu.addAction("打开工程目录")
            open_dir.triggered.connect(
                lambda _checked=False, p=pid: self._open_project_directory(p)
            )
            return menu
        if item is not None and item.data(0, _PROJECT_KIND_ROLE) == "group":
            gid = str(item.data(0, _PROJECT_ID_ROLE) or "").strip()
            create_act = menu.addAction("创建分组")
            create_act.triggered.connect(lambda _checked=False: self._create_project_group_dialog())
            rename_act = menu.addAction("重命名分组")
            rename_act.triggered.connect(
                lambda _checked=False, g=gid: self._rename_project_group_dialog(g)
            )
            delete_act = menu.addAction("删除分组（保留插件）")
            delete_act.triggered.connect(
                lambda _checked=False, g=gid: self._delete_project_group(g)
            )
            return menu
        create_act = menu.addAction("创建分组")
        create_act.triggered.connect(lambda _checked=False: self._create_project_group_dialog())
        open_dir = menu.addAction("打开制作目录")
        open_dir.triggered.connect(self._open_projects_directory)
        refresh_act = menu.addAction("刷新")
        refresh_act.triggered.connect(lambda _checked=False: self._sync_projects(force=True))
        return menu

    def _project_menu(self, pos: Any) -> None:
        menu = self._project_menu_for(pos)
        if menu is None:
            return
        menu.exec_(self.project_tree.viewport().mapToGlobal(pos))
        menu.deleteLater()

    @staticmethod
    def _project_tooltip(item: Mapping[str, Any], *, bound: bool, session_count: int) -> str:
        pid = str(item.get("project_id") or "")
        name = str(item.get("name") or pid or "未命名插件").strip()
        version = str(item.get("version") or "").strip()
        desc = str(item.get("description") or "").strip()
        installed = str(item.get("installed_version") or "").strip()
        error = str(item.get("error") or "").strip()
        complete = item.get("complete")
        modified = item.get("modified")

        header = f"{name} (v{version})" if version else name
        lines = [header]
        if pid:
            lines.append(f"ID：{pid}")
        if desc:
            lines.append(f"简介：{desc}")
        status_parts = []
        if installed:
            status_parts.append(f"已安装 v{installed}")
        else:
            status_parts.append("未安装")
        if complete is False:
            status_parts.append("工程不完整")
        if error:
            status_parts.append(f"错误：{error}")
        lines.append("状态：" + " · ".join(status_parts))
        if isinstance(modified, (int, float)) and not isinstance(modified, bool) and modified > 0:
            lines.append("更新时间：" + time.strftime("%Y-%m-%d %H:%M", time.localtime(modified)))
        lines.append(f"关联会话：{session_count} 个")
        if bound:
            lines.append("当前会话已绑定")
        lines.append("双击回到最近会话，右键查看更多操作")
        return "\n".join(lines)

    def _build_project_tree_item(
        self, item: Mapping[str, Any], *, bound_id: str
    ) -> QtWidgets.QTreeWidgetItem:
        pid = str(item.get("project_id") or "")
        name = str(item.get("name") or pid or "未命名插件").strip()
        bound = bool(pid and pid == bound_id)
        installed = str(item.get("installed_version") or "").strip()
        error = str(item.get("error") or "").strip()
        incomplete = item.get("complete") is False or bool(error)
        session_count = int(self._project_session_counts.get(pid, 0))

        if bound:
            label = f"● {name}"
            icon_color = theme.ACCENT
            text_color = theme.TEXT_1
        elif incomplete:
            label = f"! {name}"
            icon_color = theme.WARNING
            text_color = theme.WARNING
        elif installed:
            label = name
            icon_color = theme.TEXT_1
            text_color = theme.TEXT_1
        else:
            label = name
            icon_color = theme.TEXT_3
            text_color = theme.TEXT_2

        node = QtWidgets.QTreeWidgetItem([label])
        node.setData(0, _PROJECT_KIND_ROLE, "project")
        node.setData(0, _PROJECT_ID_ROLE, pid)
        node.setIcon(0, theme.fluent_icon("ic_fluent_puzzle_piece_regular", 15, icon_color))
        node.setForeground(0, QtGui.QColor(text_color))
        node.setFlags(
            QtCore.Qt.ItemIsEnabled
            | QtCore.Qt.ItemIsSelectable
            | QtCore.Qt.ItemIsDragEnabled
        )
        font = node.font(0)
        font.setBold(bound)
        node.setFont(0, font)
        node.setToolTip(0, self._project_tooltip(item, bound=bound, session_count=session_count))
        return node

    def _render_recent_panel(self) -> None:
        tree = self.project_tree
        selected_key = None
        current = tree.currentItem()
        if current is not None:
            selected_key = (
                current.data(0, _PROJECT_KIND_ROLE),
                str(current.data(0, _PROJECT_ID_ROLE) or ""),
            )
        bar = tree.verticalScrollBar()
        old_scroll = bar.value()
        store = self._project_groups_store()
        groups = store.groups()
        items = list(self._recent_projects_cache)
        bound_id = str(getattr(self.controller.session, "project_id", "") or "")

        self._updating_project_tree = True
        try:
            tree.blockSignals(True)
            tree.clear()
            self._recent_rows = []
            grouped: Dict[str, List[Mapping[str, Any]]] = {g["id"]: [] for g in groups}
            ungrouped: List[Mapping[str, Any]] = []
            for item in items:
                pid = str(item.get("project_id") or "")
                gid = store.group_of(pid)
                if gid in grouped:
                    grouped[gid].append(item)
                else:
                    ungrouped.append(item)

            restore_item = None
            for grp in groups:
                gid = grp["id"]
                gname = grp["name"]
                members = grouped[gid]
                gnode = QtWidgets.QTreeWidgetItem([f"{gname} ({len(members)})"])
                gnode.setData(0, _PROJECT_KIND_ROLE, "group")
                gnode.setData(0, _PROJECT_ID_ROLE, gid)
                gnode.setIcon(0, theme.fluent_icon("ic_fluent_folder_regular", 15, theme.TEXT_2))
                gnode.setForeground(0, QtGui.QColor(theme.TEXT_2))
                gfont = gnode.font(0)
                gfont.setBold(True)
                gnode.setFont(0, gfont)
                gnode.setFlags(
                    QtCore.Qt.ItemIsEnabled
                    | QtCore.Qt.ItemIsSelectable
                    | QtCore.Qt.ItemIsDropEnabled
                )
                gnode.setToolTip(0, f"分组：{gname}\n包含 {len(members)} 个插件")
                tree.addTopLevelItem(gnode)
                for member in members:
                    node = self._build_project_tree_item(member, bound_id=bound_id)
                    gnode.addChild(node)
                    self._recent_rows.append({"project": dict(member), "item": node})
                    if selected_key == ("project", str(member.get("project_id") or "")):
                        restore_item = node
                gnode.setExpanded(store.is_expanded(gid, default=True))
                if selected_key == ("group", gid):
                    restore_item = gnode

            for member in ungrouped:
                node = self._build_project_tree_item(member, bound_id=bound_id)
                tree.addTopLevelItem(node)
                self._recent_rows.append({"project": dict(member), "item": node})
                if selected_key == ("project", str(member.get("project_id") or "")):
                    restore_item = node

            if restore_item is not None:
                tree.setCurrentItem(restore_item)
            tree.blockSignals(False)
        finally:
            self._updating_project_tree = False

        self.projects_empty_label.setVisible(not items)
        target_scroll = min(old_scroll, bar.maximum())
        if bar.value() != target_scroll:
            bar.blockSignals(True)
            bar.setValue(target_scroll)
            bar.blockSignals(False)

    # ------------------------------------------------------------------ 会话列表
    def _on_search_changed(self, _text: str) -> None:
        self.refresh_sessions()

    def _session_matches(self, session_id: str, title: str, needle: str) -> bool:
        if not needle:
            return True
        if needle in str(title or "").lower():
            return True
        session = None
        try:
            session = self.runtime.load_session(session_id)
        except Exception:
            session = None
        if session is None:
            return False
        for entry in session.entries:
            if not isinstance(entry, Mapping):
                continue
            haystack = str(entry.get("text") or "") + " " + str(entry.get("name") or "")
            if needle in haystack.lower():
                return True
        return False

    @staticmethod
    def _session_row_text(title: str, unfinished: bool, unread: bool) -> str:
        label = ("● " if unread or unfinished else "") + title
        if unfinished:
            label += "（未完成）"
        return label

    @staticmethod
    def _session_tooltip(item: Mapping[str, Any]) -> str:
        updated = item.get("updated")
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(updated))) if isinstance(updated, (int, float)) else ""
        tokens_text = format_tokens(item.get("tokens", 0)) + " tokens"
        base = (stamp + " · " if stamp else "") + tokens_text
        tips: List[str] = []
        if item.get("has_task"):
            state = str(item.get("state") or "")
            detail = _STATE_LABELS.get(state, state)
            tips.append("未完成任务" + (f" · 当前状态：{detail}" if detail else ""))
        if item.get("unread"):
            tips.append("有新消息")
        mode = str(item.get("work_mode") or "analysis")
        tips.append("模式：" + _MODE_LABELS.get(mode, mode))
        if item.get("active"):
            tips.append("当前会话")
        return (" · ".join(tips) + " · " + base) if tips else base

    def refresh_sessions(self) -> None:
        self._updating_sessions = True
        try:
            session_list = self.session_list
            bar = session_list.verticalScrollBar()
            old_scroll = bar.value()
            active_id = self._session_id()
            needle = self.search.text().strip().lower()
            items = list(self.runtime.list_sessions_summary() or [])
            filtered = [item for item in items
                        if self._session_matches(str(item.get("session_id") or ""),
                                                 str(item.get("title") or ""), needle)]
            specs: List[Tuple[str, str, str, bool]] = []
            for item in filtered:
                session_id = str(item.get("session_id") or "")
                title = str(item.get("title") or "新对话")
                unread = bool(item.get("unread"))
                unfinished = bool(item.get("has_task"))
                label = self._session_row_text(title, unfinished, unread)
                tip = self._session_tooltip(item)
                specs.append((session_id, label, tip, unread))
            existing_ids = [str(session_list.item(row).data(QtCore.Qt.UserRole) or "")
                            for row in range(session_list.count())]
            new_ids = [spec[0] for spec in specs]
            current_row = -1
            if existing_ids == new_ids:
                # 增量更新现有行：不重建控件，保留滚动位置与当前行高亮。
                for row, (session_id, label, tip, unread) in enumerate(specs):
                    item = session_list.item(row)
                    if item.text() != label:
                        item.setText(label)
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
                    item.setData(QtCore.Qt.UserRole, session_id)
                    item.setData(QtCore.Qt.UserRole + 1, unread)
                    if session_id == active_id:
                        current_row = row
            else:
                session_list.blockSignals(True)
                session_list.clear()
                for row, (session_id, label, tip, unread) in enumerate(specs):
                    item = QtWidgets.QListWidgetItem(label)
                    item.setSizeHint(QtCore.QSize(session_list.viewport().width(), 32))
                    item.setData(QtCore.Qt.UserRole, session_id)
                    item.setData(QtCore.Qt.UserRole + 1, unread)
                    item.setToolTip(tip)
                    session_list.addItem(item)
                    if session_id == active_id:
                        current_row = row
                session_list.blockSignals(False)
            if current_row >= 0:
                item = session_list.item(current_row)
                session_list.blockSignals(True)
                session_list.setCurrentItem(item)
                session_list.blockSignals(False)
            # 恢复滚动位置（不因刷新或切换高亮跳到顶部/当前项）。
            target_scroll = min(old_scroll, bar.maximum())
            if bar.value() != target_scroll:
                bar.blockSignals(True)
                bar.setValue(target_scroll)
                bar.blockSignals(False)
        finally:
            self._updating_sessions = False

    def _reload_sessions(self) -> None:
        self.refresh_sessions()

    def _render_sessions(self) -> None:
        self.refresh_sessions()

    def _session_selected(self, current: Any, _previous: Any) -> None:
        if self._updating_sessions or current is None:
            return
        session_id = str(current.data(QtCore.Qt.UserRole) or "")
        if not session_id or session_id == self._session_id():
            return
        previous_id = self._session_id()
        previous_session = None
        try:
            previous_session = self.runtime.load_session(previous_id)
        except Exception:
            previous_session = None
        self._save_draft()
        result = self.runtime.switch_session(session_id)
        if not result.get("ok"):
            return
        try:
            self.runtime.set_viewed_session(session_id)
            self.runtime.clear_unread(session_id)
        except Exception:
            pass
        self._bind_controller(self.runtime.controller(session_id))
        # 未落盘的空白新会话在离开时丢弃，避免空记录堆积。
        if previous_session is not None and not getattr(previous_session, "saved", False) \
                and not previous_session.entries and previous_id != session_id:
            try:
                self.runtime.close_session(previous_id)
            except Exception:
                pass
        self.refresh_sessions()
        self.refresh_restore()

    def _select_session(self, session_id: str) -> bool:
        for row in range(self.session_list.count()):
            item = self.session_list.item(row)
            if str(item.data(QtCore.Qt.UserRole) or "") == str(session_id):
                if self.session_list.currentItem() is item:
                    return True
                self.session_list.setCurrentItem(item)
                return True
        result = self.runtime.switch_session(str(session_id)) if session_id else {"ok": False}
        if result.get("ok"):
            self._bind_controller(self.runtime.controller(session_id))
            self.refresh_sessions()
            return True
        return False

    def _session_at(self, item: Any) -> str:
        return str(item.data(QtCore.Qt.UserRole) or "") if item is not None else ""

    def _session_by_id(self, session_id: str) -> Optional[Any]:
        try:
            return self.runtime.load_session(session_id)
        except Exception:
            return None

    def new_session(self, *, title: str = "新对话", work_mode: Optional[str] = None,
                    persist: Optional[bool] = None) -> Any:
        self._save_draft()
        explicit = str(title or "") not in ("", "新对话") or work_mode is not None
        if persist is None:
            persist = explicit
        if not persist and not self._task_active():
            current = self.controller.session if self.controller is not None else None
            if current is not None and not current.entries and not getattr(current, "saved", False):
                self.input.setFocus()
                return current
        mode = work_mode or (self.controller.session.work_mode if self.controller is not None else "analysis")
        session = self.runtime.create_session(title, work_mode=mode, activate=True, persist=bool(persist))
        try:
            self.runtime.set_viewed_session(session.id)
        except Exception:
            pass
        self._bind_controller(self.runtime.controller(session.id))
        self.refresh_sessions()
        if not persist:
            self.input.setFocus()
        return session

    def rename_session(self, session_id: str, title: str) -> bool:
        session = self._session_by_id(session_id)
        if session is None or not str(title or "").strip():
            return False
        session.title = str(title).strip()[:60]
        try:
            self.runtime.sessions_store.save(session)
        except Exception:
            pass
        self.refresh_sessions()
        return True

    def _rename_session_dialog(self, session_id: str) -> bool:
        session = self._session_by_id(session_id)
        if session is None:
            return False
        text, ok = QtWidgets.QInputDialog.getText(self, "重命名会话", "名称",
                                                  text=getattr(session, "title", ""))
        if not ok or not str(text or "").strip():
            return False
        if str(text).strip() == session.title:
            return True
        return self.rename_session(session_id, str(text).strip())

    def _confirm(self, text: str) -> bool:
        answer = QtWidgets.QMessageBox.question(
            self, "BandScope Agent", str(text),
            QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No,
            QtWidgets.QMessageBox.No,
        )
        return answer == QtWidgets.QMessageBox.Yes

    def request_delete_session(self, session_id: str) -> bool:
        session = self._session_by_id(session_id)
        if session is None:
            return False
        if not self._confirm(f"删除会话「{session.title}」？此操作无法撤销。"):
            return False
        return self.delete_session(session_id)

    def delete_session(self, session_id: str) -> bool:
        if not session_id:
            return False
        exists = self._session_by_id(session_id) is not None
        self.runtime.close_session(session_id)
        try:
            self.runtime.sessions_store.delete(session_id)
        except Exception:
            pass
        active = self.runtime.active_session()
        if self.controller is None or self._session_id() != active.id or getattr(self.controller, "_closed", False):
            self._bind_controller(self.runtime.controller(active.id))
        self.refresh_sessions()
        return bool(exists)

    def _mark_selected_session(self, mark: Callable[[str], Any]) -> None:
        item = self.sessions.currentItem()
        if item is not None:
            mark(self._session_at(item))
            self.refresh_sessions()

    def _session_menu_for(self, pos: Any) -> Optional[QtWidgets.QMenu]:
        """右键仅作用于指针所在的有效会话行；空白区/未保存新会话不弹菜单。"""
        item = self.session_list.itemAt(pos)
        if item is None:
            return None
        session_id = self._session_at(item)
        if not session_id:
            return None
        session = self._session_by_id(session_id)
        if session is None:
            return None
        if not getattr(session, "saved", False) and not session.entries:
            return None
        menu = QtWidgets.QMenu(self)
        rename_action = menu.addAction("重命名")
        rename_action.triggered.connect(lambda _checked=False, sid=session_id: self._rename_session_dialog(sid))
        export_action = menu.addAction("导出…")
        export_action.triggered.connect(lambda _checked=False, sid=session_id: self._request_export(sid))
        delete_action = menu.addAction("删除")
        delete_action.triggered.connect(lambda _checked=False, sid=session_id: self.request_delete_session(sid))
        return menu

    def _session_menu(self, pos: Any) -> None:
        menu = self._session_menu_for(pos)
        if menu is None:
            return None
        menu.exec_(self.session_list.viewport().mapToGlobal(pos))
        return None

    def _request_export(self, session_id: Optional[str] = None) -> None:
        try:
            self.open_export_dialog(session_id)
        except Exception as exc:
            self._show_send_hint(f"无法生成会话导出预览：{str(exc)[:200]}", "export_failed")

    def open_export_dialog(self, session_id: Optional[str] = None) -> ExportDialog:
        live = self._session_by_id(session_id) if session_id else self.runtime.active_session()
        if live is None:
            raise ValueError("会话已不存在。")
        # 快照失败时不要改用正在写入的会话，也不能导出其他会话。
        session = copy.deepcopy(live)
        secrets = self._collect_secrets()
        dialog = ExportDialog(session, secrets=secrets, context={"qt": QtCore.qVersion()}, parent=self)
        dialog.setWindowModality(QtCore.Qt.WindowModal)
        dialog.show()
        return dialog

    def _collect_secrets(self) -> List[str]:
        secrets: List[str] = []
        config = getattr(self.runtime, "config", None)
        if config is None:
            return secrets
        for provider in [*config.providers, config.unsaved]:
            key = getattr(provider, "key", "")
            if isinstance(key, str) and len(key) >= 8:
                secrets.append(key)
        for key in (getattr(config, "temp_keys", {}) or {}).values():
            if isinstance(key, str) and len(key) >= 8:
                secrets.append(key)
        return secrets

    # ------------------------------------------------------------------ 草稿
    def _draft_changed(self) -> None:
        if self._restoring_draft or self.controller is None:
            return
        try:
            self.runtime.set_draft(self._session_id(), self.input.toPlainText())
        except Exception:
            pass

    def _restore_draft(self, session_id: str) -> None:
        if not session_id:
            return
        try:
            text = self.runtime.draft_for(session_id) or ""
        except Exception:
            text = ""
        self._restoring_draft = True
        try:
            if self.input.toPlainText() != text:
                self.input.setPlainText(text)
        finally:
            self._restoring_draft = False

    def current_draft(self) -> str:
        return self.input.toPlainText()

    # ------------------------------------------------------------------ 数据源气泡与目录
    @staticmethod
    def _source_label(source: Any) -> str:
        for key in ("alias", "display_name", "label", "name", "title"):
            value = getattr(source, key, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        source_id = str(getattr(source, "source_id", "") or "")
        return source_id[:8] if source_id else "数据源"

    def _refresh_sources(self) -> None:
        self._source_target = self.controller.session.target
        sources = []
        workspace = getattr(self.runtime, "workspace", None)
        if workspace is not None:
            try:
                sources = list(workspace.list_sources() or ())
            except Exception:
                sources = []
        ids = [str(getattr(item, "source_id", "") or "") for item in sources]
        try:
            selected = set(self.runtime.selected_sources(self._session_id(), available=ids))
        except Exception:
            selected = set()
        self._selected_sources = set(selected) & set(ids)
        self._source_objects = {str(getattr(item, "source_id", "") or ""): item for item in sources}
        self._source_order = ids
        signature = (tuple((sid, self._source_label(self._source_objects[sid])) for sid in ids),
                     tuple(sorted(self._selected_sources)))
        if signature == self._source_signature:
            return
        self._source_signature = signature
        count = len(self._selected_sources)
        self.source_bubble.setText(f"数据源 · {count} ▾")
        names = [self._source_label(self._source_objects[item]) for item in ids if item in self._selected_sources]
        self._source_tooltip = "已选数据源：" + "、".join(names) if names else "选择 Agent 可以访问的数据源"
        self.refresh_target()

    def _source_menu(self) -> QtWidgets.QMenu:
        self._refresh_sources()
        menu = QtWidgets.QMenu(self)
        if hasattr(self, "_source_order"):
            order = list(self._source_order)
        else:
            order = list(getattr(self, "_source_objects", {}).keys())
        objects = getattr(self, "_source_objects", {})
        for source_id in order:
            label = self._source_label(objects.get(source_id, {}))
            action = menu.addAction(f"{label}  ·  {source_id[:8]}")
            action.setCheckable(True)
            action.setChecked(source_id in self._selected_sources)
            action.setData(source_id)
            action.toggled.connect(lambda on, sid=source_id: self.toggle_source(sid, on))
        menu.addSeparator()
        refresh = menu.addAction("刷新列表")
        refresh.setData("refresh")
        refresh.triggered.connect(lambda _checked=False: self._refresh_sources())
        return menu

    def _open_source_menu(self) -> None:
        self._source_menu().exec_(self.source_bubble.mapToGlobal(QtCore.QPoint(0, self.source_bubble.height())))

    def toggle_source(self, source_id: str, on: bool) -> None:
        source_id = str(source_id or "")
        if not source_id:
            return
        if on:
            self._selected_sources.add(source_id)
        else:
            self._selected_sources.discard(source_id)
        try:
            self.controller.toggle_source(source_id, bool(on))
        except Exception:
            pass
        self._source_signature = None
        self._refresh_sources()

    def selected_sources(self) -> List[str]:
        return sorted(self._selected_sources)

    def _choose_directory(self) -> None:
        current = getattr(getattr(self.runtime, "config", None), "directory", None) or getattr(self.runtime, "export_dir", None) or ""
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "选择导出目录", str(current or ""))
        if path:
            self.set_directory(path)

    def set_directory(self, path: Any) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        try:
            result = self.controller.set_directory(path) if self.controller is not None else {}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error_code": "invalid_directory", "message": str(exc)[:200]}
        self.refresh_target()
        return dict(result or {})

    # ------------------------------------------------------------------ 外部 MCP 面板
    def _toggle_mcp_section(self, checked: Optional[bool] = None) -> None:
        visible = bool(checked) if checked is not None else not self.mcp_row.isVisible()
        self.mcp_row.setVisible(visible)
        if visible:
            self.refresh_mcp_status()

    def refresh_mcp_status(self) -> None:
        getter = getattr(self.runtime, "mcp_status", None)
        status: Dict[str, Any] = {}
        if callable(getter):
            try:
                status = dict(getter() or {})
            except Exception:
                status = {}
        enabled = bool(status.get("enabled"))
        target = str(status.get("target") or "")
        clients = list(status.get("clients") or ())
        self._mcp_config = str(status.get("config") or "")
        if enabled:
            text = "外部 MCP：已启用（" + (target or "本机桥接") + "）"
            if clients:
                text += " · 已配对 " + str(len(clients)) + " 个客户端"
            else:
                text += " · 等待本机客户端连接"
            self.mcp_toggle_button.setText("停用外部 MCP")
        else:
            text = "外部 MCP：未启用"
            self.mcp_toggle_button.setText("启用外部 MCP")
        self._mcp_text = text
        self.mcp_status_label.setText(text)
        self.mcp_copy_button.setEnabled(bool(self._mcp_config))
        self.mcp_status_label.setToolTip(self._mcp_config or "启用后复制本机临时配置给外部客户端")

    def external_state(self) -> Tuple[str, str]:
        return self._mcp_text, self._mcp_config

    def _enable_mcp(self) -> Dict[str, Any]:
        started = self.runtime.start_mcp() if hasattr(self.runtime, "start_mcp") else {"ok": False}
        if started.get("ok"):
            self.runtime.confirm_mcp_image = self._confirm
            try:
                self.runtime._publish("builtin.agent.mcp_state", {"enabled": True, "target": started.get("target")})
            except Exception:
                pass
        self.refresh_mcp_status()
        return dict(started or {})

    def _disable_mcp(self) -> Dict[str, Any]:
        if hasattr(self.runtime, "stop_mcp"):
            self.runtime.stop_mcp()
        self.refresh_mcp_status()
        return {"ok": True}

    def toggle_mcp(self) -> Dict[str, Any]:
        status = self.runtime.mcp_status() if hasattr(self.runtime, "mcp_status") else {}
        if status.get("enabled"):
            return self._disable_mcp()
        return self._enable_mcp()

    def copy_mcp_config(self) -> bool:
        self.refresh_mcp_status()
        if not self._mcp_config:
            return False
        try:
            QtWidgets.QApplication.clipboard().setText(self._mcp_config)
        except Exception:
            return False
        self.mcp_status_label.setText(self._mcp_text + " · 已复制配置")
        return True

    # ------------------------------------------------------------------ 对话流（增量 + 跟随）
    def _clear_feed(self) -> None:
        while self.feed_layout.indexOf(self.hint) > 0:
            item = self.feed_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._live_reasoning_fold = None
        self._live_reasoning_view = None
        self._live_assistant_view = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""
        self._feed_cards = {}
        self._feed_card_sigs = {}
        self._feed_rendered_entries = 0
        self._feed_entry_sigs = []

    def _feed_insert(self, widget: QtWidgets.QWidget) -> None:
        index = self.feed_layout.indexOf(self.hint)
        self.hint.hide()
        self.feed_layout.insertWidget(index, widget)

    def _skill_name(self, skill_id: str) -> str:
        return next((item.name for item in self._skill_items() if item.id == skill_id), skill_id)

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

    def _entry_widget(self, entry: Mapping[str, Any]) -> QtWidgets.QWidget:
        kind = entry.get("kind")
        if kind == "user":
            text = str(entry.get("text") or "")
            holder = _bubble(("待处理 · " if entry.get("pending") else "") + text)
            caption = self._skill_caption(entry)
            if caption:
                wrap = QtWidgets.QWidget()
                layout = QtWidgets.QVBoxLayout(wrap)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(2)
                layout.addWidget(holder)
                label = QtWidgets.QLabel(caption)
                label.setAlignment(QtCore.Qt.AlignRight)
                label.setTextFormat(QtCore.Qt.PlainText)
                label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
                layout.addWidget(label)
                return wrap
            return holder
        if kind == "assistant":
            view = MarkdownView(self.feed)
            view.setObjectName("agent_message_assistant")
            view.set_text(entry.get("text", ""))
            return view
        if kind == "reasoning":
            body = MarkdownView(self.feed)
            body.setObjectName("agent_message_reasoning_body")
            body.set_text(str(entry.get("text") or ""))
            fold = FoldWidget("思考过程", body, self.feed, opened=False)
            fold.setObjectName("agent_message_reasoning")
            return fold
        if kind == "notice":
            wrap = QtWidgets.QWidget(self.feed)
            wrap_layout = QtWidgets.QVBoxLayout(wrap)
            wrap_layout.setContentsMargins(0, 0, 0, 0)
            label = _line(str(entry.get("text") or ""))
            label.setObjectName("agent_notice")
            label.setWordWrap(True)
            wrap_layout.addWidget(label)
            detail = entry.get("detail")
            if isinstance(detail, str) and detail.strip():
                detail_label = QtWidgets.QLabel(detail, wrap)
                detail_label.setWordWrap(True)
                detail_label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
                wrap_layout.addWidget(FoldWidget("记录", detail_label, wrap, opened=False))
            result_page_id = entry.get("result_page_id")
            if isinstance(result_page_id, str) and result_page_id.strip():
                button = QtWidgets.QPushButton("查看结果", wrap)
                button.setObjectName("agent_result_button")
                button.clicked.connect(lambda _checked=False, pid=result_page_id.strip(): self._open_result(pid))
                wrap_layout.addWidget(button)
            return wrap
        if kind == "approval":
            label = _line(f"已{'允许' if entry.get('approved') else '拒绝'} {entry.get('name', '')}")
            label.setObjectName("agent_approval_line")
            return label
        if kind == "tool":
            summary = entry.get("summary") or ("成功" if (entry.get("result") or {}).get("ok") else "失败")
            button = QtWidgets.QPushButton(f"{entry.get('name', '')}  ·  {summary}", self.feed)
            button.setObjectName("agent_feed_tool")
            button.setCursor(QtCore.Qt.PointingHandCursor)
            button.setToolTip("在右侧工具调用历史中查看参数与返回")
            button.setAutoDefault(False)
            button.setDefault(False)
            button.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_3};"
                " font-size: 12px; padding: 2px 4px; text-align: left; }"
                f"QPushButton:hover {{ color: {theme.TEXT_1}; }}")
            button.clicked.connect(lambda _checked=False, e=entry: self._reveal_tool_entry(e))
            return button
        return QtWidgets.QLabel(str(entry.get("text") or kind or ""), self.feed)

    def _card_sig(self, card: Mapping[str, Any]) -> str:
        try:
            return json.dumps(card, sort_keys=True, ensure_ascii=False, default=str)
        except Exception:
            return str(card)

    def _sync_card_widgets(self, force: bool = False) -> None:
        # 控制器将卡片的每次更新追加到历史。首次出现决定位置，带 reanchor 标记的更新移到最新处，最后一次决定内容。
        cards = {}
        order: List[str] = []
        for entry in self.controller.session.entries:
            if entry.get("kind") not in _CARD_KINDS:
                order.append("__non_card__")
                continue
            card_id = entry.get("card_id") or entry.get("id")
            if not card_id:
                continue
            if card_id not in cards:
                order.append(card_id)
            elif entry.get("reanchor"):
                if card_id in order:
                    order.remove(card_id)
                order.append(card_id)
            cards[card_id] = entry
        positions = {cid: idx for idx, cid in enumerate(order) if cid != "__non_card__"}
        cards.update(self.controller.cards)
        latest = next((key for key in reversed(cards) if cards[key].get("kind") == "plan"), None)
        for key, card in cards.items():
            live = key in self.controller.cards
            active = card.get("kind") != "plan" or key == latest
            target_pos = positions.get(key, self.feed_layout.indexOf(self.hint))
            widget = self._feed_cards.get(key)
            current_pos = self.feed_layout.indexOf(widget) if widget is not None else -1
            needs_move = widget is not None and current_pos >= 0 and current_pos != target_pos
            signature = (self._card_sig(card), active, live, target_pos)
            if not force and not needs_move and self._feed_card_sigs.get(key) == signature:
                continue
            hint_pos = self.feed_layout.indexOf(self.hint)
            if widget is None:
                widget = make_card(card, self._dispatch, active=active, parent=self.feed)
                self.feed_layout.insertWidget(min(target_pos, hint_pos), widget)
                self._feed_cards[key] = widget
            else:
                if card.get("kind") == "plan":
                    widget.active = active
                widget.update_card(card)
                if needs_move:
                    self.feed_layout.removeWidget(widget)
                    hint_pos = self.feed_layout.indexOf(self.hint)
                    self.feed_layout.insertWidget(min(target_pos, hint_pos), widget)
            # 重启后旧记录只供回看，不能用过期的许可调用新会话的工具。
            if not live and card.get("status") == "open":
                widget.setEnabled(False)
            self._feed_card_sigs[key] = signature

    @staticmethod
    def _feed_entry_sig(entry: Mapping[str, Any]) -> Any:
        return (
            entry.get("kind"), entry.get("pending"), entry.get("text"),
            entry.get("summary"), entry.get("approved"),
            id(entry) if entry.get("kind") == "tool" else None,
            entry.get("result_page_id"),
        )

    def _rebuild_feed(self) -> None:
        self._clear_feed()
        if self.controller is None:
            return
        session = self.controller.session
        sigs: List[Any] = []
        for entry in session.entries:
            sigs.append(self._feed_entry_sig(entry))
            if entry.get("kind") in _CARD_KINDS:
                continue
            widget = self._entry_widget(entry)
            self._feed_insert(widget)
        self._sync_card_widgets(force=True)
        self._feed_rendered_entries = len(session.entries)
        self._feed_entry_sigs = sigs
        self._feed_session_id = session.id
        self._follow = True
        if self._task_active():
            snapshot = self.controller.describe_state()
            for field, kind in (("streaming_reasoning", "reasoning_content"), ("streaming_text", "content")):
                if snapshot.get(field):
                    self._apply_delta({"kind": kind, "text": snapshot[field]})

    def _clear_live_widgets(self) -> None:
        for widget in (self._live_assistant_view, self._live_reasoning_fold):
            if widget is not None:
                self.feed_layout.removeWidget(widget)
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        self._live_reasoning_fold = self._live_reasoning_view = self._live_assistant_view = None
        self._live_reasoning_text = self._live_assistant_text = ""

    def _ensure_live_widgets(self) -> None:
        if self._live_reasoning_fold is None:
            self._live_reasoning_view = MarkdownView(self.feed)
            self._live_reasoning_view.setObjectName("agent_streaming_reasoning")
            self._live_reasoning_fold = FoldWidget("思考过程", self._live_reasoning_view, self.feed, opened=True)
            self._live_reasoning_fold.setObjectName("agent_live_reasoning_fold")
            self._live_reasoning_fold.setVisible(False)
            self._feed_insert(self._live_reasoning_fold)
        if self._live_assistant_view is None:
            self._live_assistant_view = MarkdownView(self.feed)
            self._live_assistant_view.setObjectName("agent_streaming_assistant")
            self._feed_insert(self._live_assistant_view)

    def _selecting(self) -> bool:
        for view in self.feed.findChildren(MarkdownView):
            if view is None:
                continue
            try:
                if view.textCursor().hasSelection():
                    return True
            except RuntimeError:
                continue
        return False

    def _safe_to_end(self) -> None:
        try:
            if not (self._follow and not self._selecting()):
                return
            bar = self.feed_scroll.verticalScrollBar()
            bar.setValue(bar.maximum())
        except RuntimeError:
            pass

    def _follow_range(self, _minimum: int, maximum: int) -> None:
        if self._follow and not self._selecting():
            try:
                self.feed_scroll.verticalScrollBar().setValue(maximum)
            except Exception:
                pass

    def _follow_value(self, value: int) -> None:
        try:
            maximum = self.feed_scroll.verticalScrollBar().maximum()
        except Exception:
            return
        self._follow = value >= maximum - 24

    def _apply_delta(self, payload: Mapping[str, Any]) -> None:
        if not isinstance(payload, Mapping):
            return
        kind = str(payload.get("kind") or "content")
        text = str(payload.get("text") or "")
        if not text:
            return
        self._ensure_live_widgets()
        if kind == "reasoning_content":
            self._live_reasoning_text += text
            if self._live_reasoning_view is not None:
                self._live_reasoning_view.set_text(self._live_reasoning_text)
            if self._live_reasoning_fold is not None:
                self._live_reasoning_fold.setVisible(True)
        else:
            if self._live_assistant_view is not None:
                self._live_assistant_view.set_text(self._live_assistant_text + text)
            self._live_assistant_text += text
        if self._follow and not self._selecting():
            QtCore.QTimer.singleShot(0, self._safe_to_end)

    def refresh_feed(self) -> None:
        if self.controller is None:
            return
        session = self.controller.session
        entries = list(session.entries)
        if self._feed_session_id != session.id or len(entries) < self._feed_rendered_entries:
            self._rebuild_feed()
            QtCore.QTimer.singleShot(0, self._safe_to_end)
            return
        # 已有条目被修改（如排队指令转为正式消息/审批更新）时才整体重建。
        prefix_sigs = [self._feed_entry_sig(entry) for entry in entries[:self._feed_rendered_entries]]
        if prefix_sigs != list(self._feed_entry_sigs[:self._feed_rendered_entries]):
            self._rebuild_feed()
            QtCore.QTimer.singleShot(0, self._safe_to_end)
            return
        if self._live_assistant_view is not None and any(
                entry.get("kind") in ("assistant", "tool", "notice", "reasoning")
                for entry in entries[self._feed_rendered_entries:]):
            self._clear_live_widgets()
        for index in range(self._feed_rendered_entries, len(entries)):
            entry = entries[index]
            self._feed_entry_sigs.append(self._feed_entry_sig(entry))
            if entry.get("kind") in _CARD_KINDS:
                continue
            self._feed_insert(self._entry_widget(entry))
        self._feed_rendered_entries = len(entries)
        self._sync_card_widgets()
        if self._follow and not self._selecting():
            QtCore.QTimer.singleShot(0, self._safe_to_end)

    def _open_result(self, page_id: str) -> Any:
        if self.controller is not None and hasattr(self.controller, "open_result"):
            return self.controller.open_result(page_id)
        workspace = getattr(self.runtime, "workspace", None)
        if workspace is not None:
            try:
                return workspace.activate_page(page_id)
            except Exception:
                return None
        return None

    def _locate_artifact(self, artifact: Mapping[str, Any]) -> Any:
        ref = str(artifact.get("ref") or "")
        kind = artifact.get("kind")
        if kind in ("result", "page", "result_page"):
            return self._open_result(ref)
        if kind == "plugin":
            folder = self._project_folder(ref.removeprefix("plugin:"))
        else:
            path = Path(ref)
            root = self.config.directory or self.runtime.export_dir
            if not path.is_absolute() and root:
                path = Path(root) / path
            folder = path.parent if path.is_file() else None
        if folder is None or not QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder))):
            return {"ok": False, "message": "找不到该产物。"}
        return {"ok": True}

    def _project_folder(self, project_id: str) -> Optional[Path]:
        root = self.runtime.projects.root.resolve()
        path = (root / project_id).resolve()
        if path.parent == root and path.is_dir():
            return path
        return None

    def _preview_project(self, pid: str, *, diff: bool) -> dict:
        projects = self.runtime.projects
        store = projects.store
        info = store.get(pid)
        if diff:
            result = projects.diff(pid)
            if not result.get("ok"):
                return result
            title = "与上次成功修订的差异"
            text = result.get("diff") or "没有差异。"
        else:
            title = "源码"
            remaining = 200_000
            blocks = []
            for relative in store.list_files(pid):
                data = store.read_file(pid, relative)
                if b"\x00" in data:
                    continue
                try:
                    source = data.decode("utf-8")
                except UnicodeDecodeError:
                    continue
                block = f"===== {relative} =====\n{source}"
                blocks.append(block[:remaining])
                remaining -= len(block)
                if remaining < 0:
                    blocks.append("\n…（内容已截断）")
                    break
            text = "\n".join(blocks)

        preview = QtWidgets.QDialog(self)
        preview.setWindowTitle(f"{info.name} {info.version} · {title}")
        preview.resize(900, 640)
        layout = QtWidgets.QVBoxLayout(preview)
        viewer = QtWidgets.QPlainTextEdit(preview)
        viewer.setReadOnly(True)
        viewer.setPlainText(text)
        layout.addWidget(viewer)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Close, parent=preview)
        buttons.rejected.connect(preview.reject)
        layout.addWidget(buttons)
        preview.exec_()
        preview.deleteLater()
        return {"ok": True}

    def _plugin_action(self, card_id: str, action: str) -> Any:
        card = self.controller.cards.get(card_id, {})
        pid = card.get("project_id", "")
        if card.get("kind") != "plugin" or not pid:
            return {"ok": False, "message": "插件卡已过期。"}
        if action in ("source", "diff", "open_dir", "export", "end_trial"):
            folder = self._project_folder(pid)
            if folder is None:
                return {"ok": False, "message": "工程已不存在。"}
            if action == "export":
                from bandscope.kernel.packaging import build_package
                target, _ = QtWidgets.QFileDialog.getSaveFileName(
                    self, "导出插件", pid + ".bsplugin", "BandScope 插件 (*.bsplugin)")
                if target:
                    build_package(folder, target)
                return {"ok": True}
            if action == "end_trial":
                result = self.runtime.projects.end_project(pid)
                if result.get("ok"):
                    self.controller.record_project_result(card_id)
                return result
            if action in ("source", "diff"):
                return self._preview_project(pid, diff=action == "diff")
            return {"ok": QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder)))}
        if action in ("install", "open"):
            shell = self.runtime.shell
            if shell is None:
                return {"ok": False, "message": "当前窗口没有插件管理器。"}
            if action == "open":
                if not self.runtime.auth.gate_for(pid).loaded:
                    return {"ok": False, "message": "该工程当前没有运行的试用实例，无法打开插件面板。"}
                receipt = shell.execute_command("builtin.shell:open_plugin_panel", plugin_id=pid)
                if receipt.ok and receipt.result:
                    return {"ok": True}
                return {"ok": False, "message": receipt.message or "未找到当前视图中可见的插件面板。"}
            receipt = shell.execute_command("builtin.shell:review_project_install", project_id=pid)
            if not receipt.ok or not isinstance(receipt.result, Mapping):
                return {"ok": False, "message": receipt.message or "当前窗口无法安装插件。"}
            if receipt.result.get("ok"):
                self.controller.record_project_result(card_id, installed_version=receipt.result["version"])
            return receipt.result
        if action == "restore_previous":
            action = "rollback"
        if action == "reload" and not self.runtime.auth.gate_for(pid).loaded:
            action = "load"
        return self.controller.plugin_action(card_id, action)

    def _dispatch(self, action: str, *args: Any, **kwargs: Any) -> Any:
        controller = self.controller
        if controller is None:
            return None
        result: Any = None
        try:
            if action in ("approve", "permission_approve"):
                result = controller.approve_permission(args[0])
            elif action in ("decline", "permission_decline"):
                result = controller.decline_permission(args[0])
            elif action in ("answer", "question_answer"):
                result = controller.answer_question(args[0], args[1])
            elif action in ("cancel_card", "question_cancel"):
                card = controller.cards.get(args[0], {})
                if card.get("kind") == "choice":
                    decision = "decline" if card.get("family") == "conflict" else "end"
                    result = controller.choice_action(args[0], decision)
                else:
                    result = controller.decline_question(args[0])
            elif action == "locate_artifact":
                result = self._locate_artifact(args[0])
            elif action == "plan_action":
                card_id, version, plan_action = args[0], args[1], args[2]
                edits = kwargs.get("edits")
                result = controller.plan_action(card_id, version, plan_action, edits=edits)
            elif action == "plugin_action":
                result = self._plugin_action(args[0], args[1])
            elif action == "skill_action":
                result = controller.skill_action(args[0], args[1], **kwargs)
            elif action == "choice_action":
                choice: Any = args[1] if len(args) > 1 else kwargs.get("choice")
                result = controller.choice_action(args[0], choice)
            else:
                result = {"ok": False, "error_code": "unknown_action", "action": action}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
        if isinstance(result, Mapping) and result.get("ok") is False:
            code = result.get("error_code", "")
            if code not in ("declined", "plan_declined"):
                self._show_send_hint(result.get("message") or "操作未完成。", code)
        self._rendered_signature = None
        self.refresh_all()
        return result

    # ------------------------------------------------------------------ 芯片 / 内置模式 / Skill 菜单
    def _skill_items(self) -> List[Any]:
        store = getattr(self.controller, "skill_store", None) if self.controller is not None else None
        if store is None:
            store = getattr(self.runtime, "skill_store", None)
        if store is None:
            return []
        try:
            return [item for item in store.list() if getattr(item, "name", "") not in _BUILTIN_LABELS]
        except Exception:
            return []

    def _sync_chips(self) -> None:
        controller = self.controller
        if controller is None:
            return
        builtin = getattr(controller, "builtin", None)
        skills = list(getattr(controller, "skills", []) or [])
        skill_names = {}
        for skill in self._skill_items() if skills else ():
            skill_names[str(getattr(skill, "id", ""))] = str(getattr(skill, "name", ""))
        specs: List[Tuple[Tuple[str, str], str, str, bool, str, str]] = []
        running = self._running_actively()
        if builtin in _BUILTIN_LABELS:
            label = _BUILTIN_LABELS[builtin]
            closable = not running
            tip = (f"请先暂停或结束任务，再关闭「{label}」" if not closable else f"关闭{label}")
            specs.append((("builtin", builtin), label, label, closable, tip, builtin))
        for skill_id in skills:
            name = skill_names.get(skill_id, skill_id)
            specs.append((("skill", skill_id), name, name, True, f"移除 {name}", skill_id))
        signature = tuple((spec[0], spec[1], spec[3], spec[4]) for spec in specs)
        if signature == self._chip_signature:
            return
        self._chip_signature = signature
        self.chips_row.clear()
        self._chip_widgets = {}
        for key, label, full, closable, tip, value in specs:
            if key[0] == "builtin":
                callback: Callable[[], Any] = (lambda name=value: self._close_builtin_chip(name))
            else:
                callback = (lambda sid=value: self._close_skill_chip(sid))
            chip = ChipWidget(key, full, callback, closable=closable, close_tip=tip, parent=self.chips_row)
            chip.setProperty("chipKind", key[0])
            chip.setProperty("chipValue", value)
            chip.setProperty("chipClosable", bool(closable))
            self.chips_row.add_chip(chip)
            self._chip_widgets[key] = chip
        box = self.composer.layout()
        if specs:
            if box.indexOf(self.chips_row) == -1:
                box.insertWidget(1, self.chips_row)
            self.chips_row.show()
            self.chips_row._sync_height()
            QtCore.QTimer.singleShot(0, self._safe_chip_height)
        else:
            if box.indexOf(self.chips_row) != -1:
                box.removeWidget(self.chips_row)
            self.chips_row.hide()
            self.chips_row.setFixedHeight(0)

    def _safe_chip_height(self) -> None:
        try:
            self.chips_row._sync_height()
        except RuntimeError:
            pass

    def _close_builtin_chip(self, value: str) -> bool:
        if self.controller is None:
            return False
        if self._running_actively():
            self._show_send_hint("任务运行中，请先暂停或结束任务再关闭内置模式。", "busy")
            return False
        if getattr(self.controller, "builtin", None) != value:
            return False
        self.controller.set_builtin(None)
        self._sync_chips()
        self.refresh_status()
        return True

    def _close_skill_chip(self, skill_id: str) -> None:
        if self.controller is not None:
            ids = [item for item in (self.controller.skills or []) if item != skill_id]
            self.controller.set_skills(ids)
            self._sync_chips()

    def _choose_builtin(self, name: Optional[str]) -> bool:
        if self.controller is None or name not in _BUILTIN_LABELS:
            return False
        if getattr(self.controller, "builtin", None) == name:
            return True
        self.controller.set_builtin(name)
        self._sync_chips()
        self.refresh_status()
        return True

    def _toggle_skill(self, skill_id: str) -> bool:
        if self.controller is None:
            return False
        ids = list(self.controller.skills or [])
        if skill_id in ids:
            ids = [item for item in ids if item != skill_id]
        else:
            ids.append(skill_id)
        self.controller.set_skills(ids)
        self._sync_chips()
        return True

    def _skill_menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        builtin = getattr(self.controller, "builtin", None) if self.controller is not None else None
        group = QtWidgets.QActionGroup(menu)
        group.setExclusive(True)
        for value, label in (("plan", "计划模式"), ("goal", "目标模式")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(builtin == value)
            action.setData(("builtin", value))
            action.setToolTip(_BUILTIN_SUMMARIES[value])
            group.addAction(action)
            action.triggered.connect(lambda _checked=False, v=value: self._choose_builtin(v))
        selected = set(getattr(self.controller, "skills", []) or [])
        for item in self._skill_items():
            action = menu.addAction(str(getattr(item, "name", "")))
            action.setCheckable(True)
            action.setChecked(item.id in selected)
            action.setData(("skill", item.id))
            if getattr(item, "summary", ""):
                action.setToolTip(item.summary)
            action.triggered.connect(lambda _checked=False, sid=item.id: self._toggle_skill(sid))
        return menu

    def _open_skill_menu(self) -> None:
        self._skill_menu().exec_(self.plus.mapToGlobal(QtCore.QPoint(0, -self.plus.height() * 2)))

    # ------------------------------------------------------------------ 斜杠候选
    def _prompt_key(self, event: Any) -> bool:
        if self._suggest_open():
            key = event.key()
            if key in (QtCore.Qt.Key_Up, QtCore.Qt.Key_Down):
                self._suggest_move(-1 if key == QtCore.Qt.Key_Up else 1)
                return True
            if key in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and not (
                event.modifiers() & QtCore.Qt.ShiftModifier
            ):
                self._choose_suggest(self.suggest.currentRow())
                return True
            if key == QtCore.Qt.Key_Escape:
                self._close_suggest()
                return True
        return False

    def _suggest_open(self) -> bool:
        return not self.suggest.isHidden() and self.suggest.count() > 0

    def _command_fragment(self) -> Optional[Tuple[int, int, str]]:
        cursor = self.input.textCursor()
        if cursor.hasSelection():
            return None
        text = self.input.toPlainText()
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

    def _candidate_items(self, query: str) -> List[Tuple[str, str, str, str]]:
        needle = str(query or "").casefold()
        items: List[Tuple[str, str, str, str]] = []
        for value, label in (("plan", "计划模式"), ("goal", "目标模式")):
            if needle in label.casefold() or needle in value.casefold():
                items.append(("builtin", value, label, _BUILTIN_SUMMARIES[value]))
        for skill in self._skill_items():
            name = str(getattr(skill, "name", "") or "")
            if needle in name.casefold():
                items.append(("skill", str(getattr(skill, "id", "")), name,
                              str(getattr(skill, "summary", "") or "")))
        return items

    def _update_suggest(self) -> None:
        if self._suppress_suggest or self.input.is_composing():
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
            entry = QtWidgets.QListWidgetItem(name)
            entry.setData(QtCore.Qt.UserRole, (kind, value))
            if summary:
                entry.setToolTip(summary)
            self.suggest.addItem(entry)
        self.suggest.setCurrentRow(0)
        width = min(420, max(220, self.input.width()))
        height = min(200, max(28, len(items) * 26 + 6))
        self.suggest.setFixedSize(width, height)
        anchor = self.input.mapTo(self, QtCore.QPoint(0, 0))
        self.suggest.move(anchor.x(), max(0, anchor.y() - height))
        self.suggest.show()
        self.suggest.raise_()

    def _close_suggest(self) -> None:
        self.suggest.hide()
        self.suggest.clear()
        self._suggest_items = []
        self._suggest_span = None

    def _suggest_move(self, delta: int) -> None:
        count = self.suggest.count()
        if count <= 0:
            return
        row = (self.suggest.currentRow() + delta) % count
        self.suggest.setCurrentRow(row)

    def _suggest_clicked(self, item: Any) -> None:
        self._choose_suggest(self.suggest.row(item))

    def _choose_suggest(self, index: int) -> bool:
        if index < 0 or index >= len(self._suggest_items) or self.controller is None:
            self._close_suggest()
            return False
        kind, value, name, _summary = self._suggest_items[index]
        span = self._suggest_span
        if span is not None:
            start, end = span
            self._suppress_suggest = True
            try:
                cursor = self.input.textCursor()
                cursor.setPosition(start)
                cursor.setPosition(end, QtGui.QTextCursor.KeepAnchor)
                cursor.insertText("/" + name)
                self.input.setTextCursor(cursor)
            finally:
                self._suppress_suggest = False
        self._close_suggest()
        if kind == "builtin":
            if getattr(self.controller, "builtin", None) != value:
                self.controller.set_builtin(value)
        elif kind == "skill":
            ids = list(self.controller.skills or [])
            if value not in ids:
                self.controller.set_skills(ids + [value])
        self._sync_chips()
        self.refresh_status()
        self.input.setFocus()
        return True

    # ------------------------------------------------------------------ 工具历史
    def refresh_tool_history(self) -> None:
        """每次调用单独折叠。只追加新行，保留已展开详情和用户选区。"""
        session = self.controller.session
        entries = [entry for entry in session.entries if entry.get("kind") == "tool"]
        keys = [id(entry) for entry in entries]
        if self._tool_session_id != session.id or list(self._tool_items) != keys[:len(self._tool_items)]:
            for widget in self._tool_items.values():
                self.tool_layout.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
            self._tool_items.clear()
            self._tool_session_id = session.id
        for entry in entries[len(self._tool_items):]:
            when = entry.get("time")
            stamp = time.strftime("%H:%M:%S", time.localtime(when)) if when else ""
            origin = "外部 MCP" if entry.get("origin") == "mcp" else "Agent"
            title = f"{stamp} · {origin} · {entry.get('name', '')}  ·  {entry.get('summary', '')}"
            body = _mono("")
            fold = FoldWidget(title, body)
            # 详情很大时只在第一次展开时格式化，关闭或增量刷新不重复生成。
            fold.toggle.toggled.connect(
                lambda opened, e=entry, w=body: self._populate_tool_details(e, w) if opened else None)
            duration = entry.get("duration")
            if isinstance(duration, (int, float)):
                fold.toggle.setToolTip(f"{title} · {duration:.2f}s")
            self._tool_items[id(entry)] = fold
            self.tool_layout.insertWidget(self.tool_layout.count() - 1, fold)
        self.tools_toggle.setText(f"工具调用 ({len(entries)})" if entries else "工具调用")
        self.tool_empty.setVisible(not entries)

    @staticmethod
    def _populate_tool_details(entry: Mapping[str, Any], body: QtWidgets.QPlainTextEdit) -> None:
        if body.document().isEmpty():
            detail = {"arguments": entry.get("args", {}), "result": entry.get("result")}
            body.setPlainText(json.dumps(detail, ensure_ascii=False, indent=2, default=str))

    def _reveal_tool_entry(self, entry: Mapping[str, Any]) -> bool:
        fold = self._tool_items.get(id(entry))
        if fold is None:
            return False
        self._set_tools_visible(True)
        fold.set_open(True)
        self.tool_scroll.ensureWidgetVisible(fold)
        return True

    def _toggle_tools(self) -> None:
        self._set_tools_visible(not self.tool_panel.isVisible())

    def _set_tools_visible(self, visible: bool) -> None:
        self.tool_panel.setVisible(bool(visible))

    # ------------------------------------------------------------------ 发送 / 停止
    def send_message(self, text: Optional[str] = None) -> Dict[str, Any]:
        if self.controller is None:
            return {"ok": False, "error_code": "input_unavailable"}
        content = text if text is not None else self.input.toPlainText()
        if not str(content or "").strip():
            return {"ok": False, "error_code": "invalid_arguments", "message": "消息不能为空。"}
        self._close_suggest()
        try:
            result = self.controller.send(str(content))
        except Exception as exc:  # noqa: BLE001
            code = str(getattr(exc, "code", "") or "operation_failed")
            hint = _HINTS.get(code, str(exc) or _HINTS["operation_failed"])
            self._show_send_hint(hint, code)
            if code not in ("write_unknown", "result_missing"):
                self._open_settings()
            self._rendered_signature = None
            self.refresh_all()
            return {"ok": False, "error_code": code, "message": hint}
        result = dict(result or {}) if isinstance(result, Mapping) else {"ok": bool(result)}
        if result.get("ok"):
            if text is None:
                self.input.clear()
            self._clear_send_hint()
            if not result.get("queued"):
                try:
                    if list(getattr(self.controller, "skills", []) or []):
                        self.controller.set_skills([])
                except Exception:
                    pass
                self._sync_chips()
        else:
            code = str(result.get("error_code") or result.get("code") or result.get("error") or "")
            fallback = str(result.get("message") or code or "发送失败。")
            hint = _HINTS.get(code, fallback)
            self._show_send_hint(hint, code)
            if code in _OPEN_SETTINGS_CODES:
                self._open_settings()
        self.refresh_sessions()
        self._rendered_signature = None
        self.refresh_all()
        return result

    def stop_current(self) -> Dict[str, Any]:
        if self.controller is None:
            return {"ok": False}
        result = self.controller.stop()
        self._rendered_signature = None
        self.refresh_all()
        return result


def create_agent_panel(runtime: Any, *, parent: Optional[QtWidgets.QWidget] = None) -> AgentDialog:
    return AgentDialog(runtime, parent=parent)


__all__ = ["AgentDialog", "create_agent_panel", "AGENT_DIALOG_OBJECT", "POLICY_WARNING"]
