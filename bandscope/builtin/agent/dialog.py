# -*- coding: utf-8 -*-
"""BandScope Agent 会话窗口。沿用 1.28 的控件和布局，由当前会话控制器提供数据。"""
from __future__ import annotations

import copy
import ctypes
import json
import sys
import threading
from collections import Counter, OrderedDict, deque
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from PyQt5 import QtCore, QtGui, QtWidgets

from bandscope.ui import theme
from bandscope.ui.floating_layer import NON_BLOCKING_WINDOW_PROP

from .cards import ENTRY_CARD_KINDS, PLUGIN_SCOPE_LABELS, make_card
from .deepseek import ENDPOINT
from .export_dialog import ExportDialog
from .language import ui
from .model_capabilities import is_local_endpoint, is_official_deepseek, normalize_endpoint, resolve_capabilities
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
    ReasoningView,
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
    "waiting_answer": "等待回答",
    "waiting_plan": "等待计划确认",
    "waiting_background": "等待后台计算",
    "recovering": "正在恢复",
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
_SIDEBAR_COLLAPSED_KEY = "agent/sidebar_collapsed"
_POLICY_WARNING_DISMISSED_KEY = "agent/hide_authoring_always_warning"
_CHIP_PUNCTUATION = "，。；：、（(【[「『"
_CARD_KINDS = frozenset(ENTRY_CARD_KINDS)
_DOCK_CARD_KINDS = frozenset({"question", "choice", "permission", "plan", "skill_preview", "plugin"})
_DOCK_CARD_PRIORITY = {
    "permission": 0,
    "question": 1,
    "choice": 2,
    "plan": 3,
    "skill_preview": 4,
    "plugin": 5,
}
_DOCK_CARD_LABELS = {
    "permission": "等待操作许可",
    "question": "需要你回答",
    "choice": "等待你的选择",
    "plan": "等待计划确认",
    "skill_preview": "待保存 Skill",
    "plugin": "待安装插件",
}
_DEFAULT_PROMPT_PLACEHOLDER = "描述你想进行的分析…"


class _SessionFeed(QtWidgets.QScrollArea):
    """A single session's rendered transcript and card widgets, never its controller."""

    def __init__(self, session_id: str, parent: QtWidgets.QWidget):
        super().__init__(parent)
        self.session_id = session_id
        self.entry_sigs = []
        self.cards = {}
        self.card_sigs = {}
        self.follow = True
        self.hint = _note("")
        self.hint.setAlignment(QtCore.Qt.AlignCenter)
        self.hint.setFixedWidth(440)
        self.busy = _line("正在思考…")
        self.busy.hide()
        content = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(content)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(10)
        layout.addWidget(self.hint, 0, QtCore.Qt.AlignHCenter)
        layout.addStretch(1)
        layout.addWidget(self.busy)
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setWidget(content)
        self.dock = QtWidgets.QWidget(self)
        self.dock.setObjectName("cardDockContent")
        self.dock.setStyleSheet("QWidget#cardDockContent { background: transparent; }")
        dock_layout = QtWidgets.QVBoxLayout(self.dock)
        dock_layout.setContentsMargins(0, 0, 0, 0)
        dock_layout.setSpacing(0)


class _DockScrollArea(QtWidgets.QScrollArea):
    """Scroll container that hugs short docked cards and caps/scrolls tall ones."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._max_dock_height = 320
        self.setWidgetResizable(True)
        self.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(QtCore.Qt.ScrollBarAsNeeded)
        self.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Maximum)
        self.setMaximumHeight(self._max_dock_height)

    def set_max_dock_height(self, height: int) -> None:
        cap = max(140, int(height))
        if cap != self._max_dock_height:
            self._max_dock_height = cap
            self.setMaximumHeight(cap)
        self.updateGeometry()

    def _desired_height(self) -> int:
        widget = self.widget()
        if widget is None:
            return 0
        # Ensure wrapped labels compute height against current viewport width when available.
        vw = self.viewport().width()
        if vw > 40 and widget.hasHeightForWidth():
            content_h = widget.heightForWidth(vw)
        else:
            content_h = widget.sizeHint().height()
        return max(0, min(int(content_h) + 2, self._max_dock_height))

    def sizeHint(self) -> QtCore.QSize:  # noqa: N802 - Qt API
        base = super().sizeHint()
        return QtCore.QSize(base.width(), self._desired_height())

    def minimumSizeHint(self) -> QtCore.QSize:  # noqa: N802 - Qt API
        return QtCore.QSize(0, min(60, self._desired_height()))
_CREDENTIAL_CODES = {
    "missing_credentials", "missing_key", "no_provider", "profile_changed",
    "profile_unavailable", "invalid_key", "invalid_provider", "invalid_service",
    "invalid_endpoint", "auth_error", "unauthorized", "profile_too_large",
}
_OPEN_SETTINGS_CODES = _CREDENTIAL_CODES | {
    "invalid_limits", "context_exceeded", "invalid_capabilities", "tools_unavailable",
    "HTTP 400", "HTTP 422",
}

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
    "view_limit": "当前资源不足，未打开新视图。若页面已生成，可稍后直接打开该页。",
    "view_not_open": "此页面当前没有打开的视图。",
    "view_not_found": "找不到指定视图，请核对目标页当前绑定的视图。",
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
    "not_authorized": "本次操作未获授权，请核对当前会话的来源、作品或导出目录权限。",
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
    "HTTP 400": "服务拒绝了请求参数，请检查模型名与「模型能力」设置（如输出字段、流式用量或推理参数）。",
    "HTTP 422": "服务无法处理请求参数，请检查模型名与「模型能力」设置。",
    "tools_unavailable": "当前模型未启用工具调用，请在「设置 → Agent → 模型服务」中启用工具调用或切换模型。",
    "invalid_capabilities": "模型能力配置无效或已损坏，请在「设置 → Agent → 模型服务 → 模型能力」中修正或恢复默认值。",
    "read_timeout": "等待服务响应超时，未自动重发，请确认服务状态后再重试。",
    "tls_error": "TLS/证书校验失败，未自动重发，请检查服务地址和证书。",
    "recipient_switched": "已切换模型服务接收方，新服务从新消息开始。",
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
        if index.data(_CAPTION):
            font = QtGui.QFont(option.font)
            font.setPixelSize(11)
            width = QtGui.QFontMetrics(font).horizontalAdvance(index.data()) + 22
            return QtCore.QSize(width, 32)
        return QtCore.QSize(super().sizeHint(option, index).width(), 26)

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


class _ModelComboBox(WheelLockedComboBox):
    """输入栏只为当前模型留宽，弹出时再按全部服务和模型测量。"""

    _POPUP_MIN_WIDTH = 260

    def __init__(self):
        super().__init__()
        self.setObjectName("agent_model_combo")
        self.setModel(QtGui.QStandardItemModel(self))
        self.setItemDelegate(_ModelPopup(self))
        self.setEditable(True)
        self.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.setCompleter(None)
        self.setMaxVisibleItems(14)
        # 避免换肤后 Qt 把整个模型列表的最长名称缓存为最小宽度。
        self.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.setMinimumWidth(90)
        self.view().setMinimumWidth(self._POPUP_MIN_WIDTH)
        self.lineEdit().setStyleSheet(
            f"QLineEdit {{ background: transparent; border: none; padding: 0; color: {theme.TEXT_1}; }}")
        # 刷新服务列表会暂时屏蔽组合框的信号，编辑器仍会报告最新文本。
        self.lineEdit().textChanged.connect(self._text_changed)
        self.editing_model_id = False
        self.lineEdit().textEdited.connect(self._editing_id)
        self.setToolTip("模型")

    def _editing_id(self):
        self.editing_model_id = True

    def _text_changed(self, text):
        self.setToolTip(text or "模型")
        self.updateGeometry()

    def sizeHint(self):
        editor = self.lineEdit()
        metrics = editor.fontMetrics()
        contents = QtCore.QSize(metrics.horizontalAdvance(editor.text()) + 8, metrics.height())
        option = QtWidgets.QStyleOptionComboBox()
        self.initStyleOption(option)
        return self.style().sizeFromContents(QtWidgets.QStyle.CT_ComboBox, option, contents, self)

    def _fit_popup(self, view, content_width, scrollable):
        width = content_width + 2 * view.frameWidth()
        if scrollable:
            width += view.verticalScrollBar().sizeHint().width()
        limit = self.screen().availableGeometry().width()
        view.setMinimumWidth(min(limit, max(self._POPUP_MIN_WIDTH, width)))

    def set_model_suggestions(self, names):
        super().set_model_suggestions(names)
        if names:
            # 手输补全使用独立列表，刷新时可能仍在按上一次的输入过滤。
            completer = self.lineEdit().completer()
            popup = completer.popup()
            popup.ensurePolished()
            metrics = popup.fontMetrics()
            width = max(metrics.horizontalAdvance(name) for name in names) + 12
            self._fit_popup(popup, width, len(names) > completer.maxVisibleItems())

    def showPopup(self):
        self.editing_model_id = False
        view = self.view()
        self._fit_popup(view, view.sizeHintForColumn(0), self.count() > self.maxVisibleItems())
        super().showPopup()


class _SessionDelegate(QtWidgets.QStyledItemDelegate):
    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        if option.rect.isValid() and index.data(QtCore.Qt.UserRole + 1):
            # Reserve the right gutter while keeping the full selection background.
            option.text = option.fontMetrics.elidedText(
                option.text, QtCore.Qt.ElideRight, max(0, option.rect.width() - 36))

    def paint(self, painter, option, index):
        super().paint(painter, option, index)
        if not index.data(QtCore.Qt.UserRole + 1):
            return
        painter.save()
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(theme.ACCENT))
        painter.drawEllipse(QtCore.QPoint(option.rect.right() - 9, option.rect.center().y()), 4, 4)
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

    def apply_theme(self) -> None:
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


class _SidebarToggleButton(QtWidgets.QPushButton):
    """侧边栏折叠/展开图标按钮，折叠态下支持右上角未读/待处理提醒圆点。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._has_badge = False

    def has_badge(self) -> bool:
        return self._has_badge

    def set_badge(self, active: bool) -> None:
        flag = bool(active)
        if flag != self._has_badge:
            self._has_badge = flag
            self.update()

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().paintEvent(event)
        if not self._has_badge:
            return
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(QtGui.QColor(theme.ACCENT))
        painter.drawEllipse(QtCore.QPointF(self.width() - 5.5, 5.5), 3.0, 3.0)


class AgentDialog(QtWidgets.QDialog):
    models_ready = QtCore.pyqtSignal(str, str, list, str, int)
    config_changed = QtCore.pyqtSignal()

    def __init__(self, runtime: Any, *, controller: Any = None,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.controller = controller if controller is not None else runtime.controller()
        self._updating_sessions = False
        self.config = runtime.config
        self._shown = None
        self._shown_model = ""
        self._model_signature = None
        self._fetching = set()
        self._recent_signature = None
        self._highlighted_project = ""
        self._projects_dirty = True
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
        self._live_reasoning_view: Optional[ReasoningView] = None
        self._live_assistant_view: Optional[MarkdownView] = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""
        self._recent_feeds = OrderedDict()
        self._feed_session_id: Optional[str] = None
        self._dock_card_id = ""
        self._dock_card_ids: List[str] = []
        self._dock_selected_id = ""
        self._dock_collapsed = False
        self._dock_seen_held = ""
        self._policy_warning_closed = False
        self._follow = True
        self._selected_sources: set = set()
        self._source_signature: Any = None
        self._mcp_config = ""
        self._mcp_text = "外部 MCP：未启用"
        self._collapsing = False
        self._force_closing = False
        self._sidebar_collapsed = False
        self._other_session_attention = False
        self._last_normal_geometry: Optional[QtCore.QRect] = None
        self._last_collapse_pixmap: Optional[QtGui.QPixmap] = None
        self.setObjectName(AGENT_DIALOG_OBJECT)
        self.setProperty("bandscopeAgentSurface", "dialog")
        self.setProperty(NON_BLOCKING_WINDOW_PROP, True)
        self.setWindowTitle("BandScope Agent")
        self.setWindowFlag(QtCore.Qt.WindowMinMaxButtonsHint, True)
        self._build_ui()
        self._restore_sidebar_state()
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
        self.apply_theme()

    def apply_theme(self) -> None:
        self.setStyleSheet(
            f"QDialog#{AGENT_DIALOG_OBJECT} {{ background: {theme.BG_0}; }}"
            + theme.scrollbar_qss()
            + "QScrollBar:vertical { width: 16px; margin: 0; }"
            "QScrollBar::handle:vertical { min-height: 40px; border-radius: 7px;"
            f" background: {theme.TEXT_3}; }}"
            f"QScrollBar::handle:vertical:hover {{ background: {theme.TEXT_2}; }}"
            f"QScrollBar::handle:vertical:pressed {{ background: {theme.ACCENT}; }}"
        )
        side = getattr(self, "_sidebar_frame", None)
        if side is not None:
            side.setStyleSheet(
                f"QFrame#agentSidebar {{ background: {theme.BG_2};"
                f" border-right: 1px solid {theme.BORDER_HEX}; }}"
            )
        if hasattr(self, "sidebar_toggle"):
            self._sync_sidebar_toggle()
        if hasattr(self, "search"):
            self.search.setStyleSheet(theme.value_input_qss())
        if hasattr(self, "sessions"):
            self.sessions.setStyleSheet(
                "QListWidget { background: transparent; border: none; }"
                f"QListWidget::item {{ padding: 6px 8px; border-radius: {theme.R_M}px; color: {theme.TEXT_1}; }}"
                f"QListWidget::item:hover {{ background: {theme.BG_3}; }}"
                f"QListWidget::item:selected {{ background: {theme.ACCENT_SOFT}; color: {theme.TEXT_1}; }}"
            )
        if hasattr(self, "projects_title"):
            self.projects_title.setStyleSheet(
                f"color: {theme.TEXT_2}; font-size: 12px; font-weight: 600;"
            )
        if hasattr(self, "projects_empty_label"):
            self.projects_empty_label.setStyleSheet(
                f"color: {theme.TEXT_3}; font-size: 11px; padding: 2px 0;"
            )
        if hasattr(self, "sidebar_splitter"):
            self.sidebar_splitter.setStyleSheet(
                f"QSplitter#agent_sidebar_splitter::handle {{ background: transparent; border-top: 1px solid {theme.BORDER_HEX}; margin: 2px 0; }}"
            )
        if hasattr(self, "card_dock"):
            self.card_dock.setStyleSheet(
                f"QFrame#cardDock {{ background: {theme.BG_1}; border: 1px solid {theme.ACCENT};"
                f" border-radius: {theme.R_M}px; }}"
            )
        if hasattr(self, "card_dock_title"):
            self.card_dock_title.setStyleSheet(
                f"color: {theme.ACCENT}; font-size: 12px; font-weight: 600; background: transparent;"
            )
        if hasattr(self, "card_dock_count"):
            self.card_dock_count.setStyleSheet(
                f"color: {theme.TEXT_2}; font-size: 11px; background: transparent;"
            )
        if hasattr(self, "card_dock_dismiss"):
            self.card_dock_dismiss.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
                " font-size: 14px; padding: 0; min-width: 22px; }"
                f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
            )
        if hasattr(self, "restore_bar"):
            self.restore_bar.setStyleSheet(
                f"QFrame#restoreBar {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
                f" border-radius: {theme.R_M}px; }}"
            )
        if hasattr(self, "policy_warning_bar"):
            self.policy_warning_bar.setStyleSheet(
                f"QFrame#policyWarningBar {{ background: {theme.BG_2};"
                f" border: 1px solid {theme.WARNING}; border-radius: {theme.R_M}px; }}"
            )
        if hasattr(self, "policy_warning"):
            self.policy_warning.setStyleSheet(
                f"color: {theme.WARNING}; font-size: 12px; background: transparent; border: none;"
            )
        for btn_name in ("policy_warning_dismiss_button", "policy_warning_close_button"):
            btn = getattr(self, btn_name, None)
            if btn is not None:
                theme.style_push_button(btn, "quiet")
        bubble_qss = _bubble_qss()
        for btn_name in ("work_bubble", "source_bubble"):
            btn = getattr(self, btn_name, None)
            if btn is not None:
                btn.setStyleSheet(bubble_qss)
        if hasattr(self, "project_chip"):
            self.project_chip.setStyleSheet(
                f"QFrame#projectChip {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
                f" border-radius: {theme.R_L}px; }}"
            )
        if hasattr(self, "project_label"):
            self.project_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        if hasattr(self, "project_clear_button"):
            self.project_clear_button.setStyleSheet(
                f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
                " font-size: 13px; padding: 0; min-width: 18px; }"
                f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
            )
        if hasattr(self, "project_tree") and hasattr(self, "controller") and self._recent_projects_cache is not None:
            try:
                self._render_recent_panel()
            except Exception:
                pass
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
        self._sidebar_frame = side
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
        self.archive_filter = QtWidgets.QPushButton("已归档")
        self.archive_filter.setCheckable(True)
        self.archive_filter.setToolTip("切换会话历史与已归档会话。右键会话可归档或恢复。")
        theme.style_push_button(self.archive_filter, "quiet")
        self.archive_filter.toggled.connect(self._toggle_archive)
        self.sessions = _SessionList()
        self.sessions.setItemDelegate(_SessionDelegate(self.sessions))
        self.sessions.setObjectName("agent_session_list")
        self.sessions.setFrameShape(QtWidgets.QFrame.NoFrame)
        self.sessions.setHorizontalScrollBarPolicy(QtCore.Qt.ScrollBarAlwaysOff)
        self.sessions.setAccessibleName("会话历史")
        # 手动标记已读和未读。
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
        self.new_project_group_button.setProperty("buttonKind", "secondary")
        theme.set_button_icon(self.new_project_group_button, "ic_fluent_folder_add_regular", 18)
        self.new_project_group_button.setIconSize(QtCore.QSize(18, 18))
        self.new_project_group_button.setStyleSheet(theme.tool_button_qss("secondary", raised=True))
        self.new_project_group_button.setToolTip("创建分组")
        self.new_project_group_button.setAccessibleName("创建分组")
        self.new_project_group_button.setCursor(QtCore.Qt.PointingHandCursor)
        self.new_project_group_button.setFixedSize(24, 24)
        self.new_project_group_button.clicked.connect(lambda: self._create_project_group_dialog())
        self.open_projects_dir_button = QtWidgets.QToolButton()
        self.open_projects_dir_button.setObjectName("agent_open_projects_dir_button")
        self.open_projects_dir_button.setProperty("raisedButton", True)
        self.open_projects_dir_button.setProperty("buttonKind", "secondary")
        theme.set_button_icon(self.open_projects_dir_button, "ic_fluent_folder_open_regular", 18)
        self.open_projects_dir_button.setIconSize(QtCore.QSize(18, 18))
        self.open_projects_dir_button.setStyleSheet(theme.tool_button_qss("secondary", raised=True))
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
        filters = QtWidgets.QHBoxLayout()
        filters.addWidget(self.search, 1)
        filters.addWidget(self.archive_filter)
        layout.addLayout(filters)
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
        self.sidebar_toggle = _SidebarToggleButton(page)
        self.sidebar_toggle.setObjectName("agent_sidebar_toggle")
        self.sidebar_toggle.setProperty("compactIconButton", True)
        self.sidebar_toggle.setAutoDefault(False)
        self.sidebar_toggle.setDefault(False)
        self.sidebar_toggle.setFocusPolicy(QtCore.Qt.NoFocus)
        self.sidebar_toggle.setCursor(QtCore.Qt.PointingHandCursor)
        theme.style_push_button(self.sidebar_toggle, "quiet")
        self.sidebar_toggle.setIconSize(QtCore.QSize(16, 16))
        self.sidebar_toggle.clicked.connect(self.toggle_sidebar)
        self._sync_sidebar_toggle()
        self._sidebar_shortcut = QtWidgets.QShortcut(
            QtGui.QKeySequence("Ctrl+B"),
            self,
            context=QtCore.Qt.WindowShortcut,
        )
        self._sidebar_shortcut.activated.connect(self.toggle_sidebar)
        head.addWidget(self.sidebar_toggle)
        head.addStretch(1)
        self.tools_toggle = _button("工具调用", self._toggle_tools, "quiet")
        self.gear = _icon_button("ic_fluent_settings_regular", "Agent 设置", self._open_settings)
        self.gear.setObjectName("agent_settings_button")
        self.tools_toggle.setObjectName("agent_tools_toggle")
        head.addWidget(self.tools_toggle)
        head.addWidget(self.gear)
        layout.addLayout(head)

        self._chat_layout = layout
        self.scroll = None

        self.card_dock = QtWidgets.QFrame()
        self.card_dock.setObjectName("cardDock")
        self.card_dock.setStyleSheet(
            f"QFrame#cardDock {{ background: {theme.BG_1}; border: 1px solid {theme.ACCENT};"
            f" border-radius: {theme.R_M}px; }}"
        )
        dock_outer = QtWidgets.QVBoxLayout(self.card_dock)
        dock_outer.setContentsMargins(6, 4, 6, 6)
        dock_outer.setSpacing(4)
        dock_header = QtWidgets.QHBoxLayout()
        dock_header.setContentsMargins(2, 0, 2, 0)
        dock_header.setSpacing(6)
        self.card_dock_title = QtWidgets.QLabel("待处理")
        self.card_dock_title.setObjectName("cardDockTitle")
        self.card_dock_title.setStyleSheet(
            f"color: {theme.ACCENT}; font-size: 12px; font-weight: 600; background: transparent;"
        )
        dock_header.addWidget(self.card_dock_title)
        self.card_dock_count = QtWidgets.QLabel("")
        self.card_dock_count.setObjectName("cardDockCount")
        self.card_dock_count.setStyleSheet(
            f"color: {theme.TEXT_2}; font-size: 11px; background: transparent;"
        )
        self.card_dock_count.hide()
        dock_header.addWidget(self.card_dock_count)
        dock_header.addStretch(1)
        self.card_dock_prev = _button("‹", lambda: self._step_dock_card(-1), "quiet")
        self.card_dock_prev.setObjectName("cardDockPrev")
        self.card_dock_prev.setFixedSize(22, 20)
        self.card_dock_prev.setToolTip("上一张待处理卡片")
        self.card_dock_prev.hide()
        self.card_dock_next = _button("›", lambda: self._step_dock_card(1), "quiet")
        self.card_dock_next.setObjectName("cardDockNext")
        self.card_dock_next.setFixedSize(22, 20)
        self.card_dock_next.setToolTip("下一张待处理卡片")
        self.card_dock_next.hide()
        self.card_dock_toggle = _button("收起", self._toggle_dock_collapsed, "quiet")
        self.card_dock_toggle.setObjectName("cardDockToggle")
        self.card_dock_toggle.setToolTip("收起或展开待处理卡片")
        self.card_dock_dismiss = QtWidgets.QPushButton("×")
        self.card_dock_dismiss.setObjectName("cardDockDismiss")
        self.card_dock_dismiss.setFixedSize(22, 20)
        self.card_dock_dismiss.setCursor(QtCore.Qt.PointingHandCursor)
        self.card_dock_dismiss.setAutoDefault(False)
        self.card_dock_dismiss.setDefault(False)
        self.card_dock_dismiss.setToolTip("暂不安装（内容更新后或再次请求时会重新提示）")
        self.card_dock_dismiss.setAccessibleName("暂不安装")
        self.card_dock_dismiss.setStyleSheet(
            f"QPushButton {{ background: transparent; border: none; color: {theme.TEXT_2};"
            " font-size: 14px; padding: 0; min-width: 22px; }"
            f"QPushButton:hover {{ color: {theme.TEXT_1}; }}"
        )
        self.card_dock_dismiss.clicked.connect(self._dismiss_dock_card)
        self.card_dock_dismiss.hide()
        dock_header.addWidget(self.card_dock_prev)
        dock_header.addWidget(self.card_dock_next)
        dock_header.addWidget(self.card_dock_toggle)
        dock_header.addWidget(self.card_dock_dismiss)
        dock_outer.addLayout(dock_header)
        self.card_dock_scroll = _DockScrollArea(self.card_dock)
        self.card_dock_scroll.setObjectName("cardDockScroll")
        self.card_dock_scroll.setStyleSheet("QScrollArea#cardDockScroll { background: transparent; }")
        self._select_feed(self._session_id())
        dock_outer.addWidget(self.card_dock_scroll)
        self.card_dock.hide()
        layout.addWidget(self.card_dock)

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

        self.policy_warning_bar = QtWidgets.QFrame()
        self.policy_warning_bar.setObjectName("policyWarningBar")
        self.policy_warning_bar.setStyleSheet(
            f"QFrame#policyWarningBar {{ background: {theme.BG_2};"
            f" border: 1px solid {theme.WARNING}; border-radius: {theme.R_M}px; }}"
        )
        policy_warning_row = QtWidgets.QHBoxLayout(self.policy_warning_bar)
        policy_warning_row.setContentsMargins(8, 4, 6, 4)
        policy_warning_row.setSpacing(6)
        self.policy_warning = QtWidgets.QLabel(POLICY_WARNING)
        self.policy_warning.setWordWrap(True)
        self.policy_warning.setTextFormat(QtCore.Qt.PlainText)
        self.policy_warning.setStyleSheet(
            f"color: {theme.WARNING}; font-size: 12px; background: transparent; border: none;"
        )
        policy_warning_row.addWidget(self.policy_warning, 1)
        self.policy_warning_dismiss_button = _button(
            "不再提示", self._suppress_policy_warning, "quiet"
        )
        self.policy_warning_dismiss_button.setObjectName("policyWarningNeverShowButton")
        self.policy_warning_dismiss_button.setToolTip("关闭并永久不再显示此提示")
        self.policy_warning_dismiss_button.setSizePolicy(
            QtWidgets.QSizePolicy.Fixed, QtWidgets.QSizePolicy.Fixed
        )
        self.policy_warning_close_button = _button(
            "关闭", self._close_policy_warning, "quiet"
        )
        self.policy_warning_close_button.setObjectName("policyWarningCloseButton")
        self.policy_warning_close_button.setToolTip("本次关闭此提示")
        self.policy_warning_close_button.setSizePolicy(
            QtWidgets.QSizePolicy.Fixed, QtWidgets.QSizePolicy.Fixed
        )
        policy_warning_row.addWidget(self.policy_warning_dismiss_button, 0, QtCore.Qt.AlignVCenter)
        policy_warning_row.addWidget(self.policy_warning_close_button, 0, QtCore.Qt.AlignVCenter)
        self.policy_warning_bar.hide()
        layout.addWidget(self.policy_warning_bar)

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
        self.project_label.setProperty("i18nSkip", True)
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
        self.model = _ModelComboBox()
        self.model.setProperty("i18nSkip", True)
        self.effort = WheelLockedComboBox()
        self.effort.setObjectName("agent_effort_combo")
        for title, value in (("关闭", "off"), ("low", "low"), ("medium", "medium"),
                             ("high", "high"), ("xhigh", "xhigh"), ("max", "max")):
            self.effort.addItem(title, value)
        self.effort.setCurrentIndex(5)
        self.mode = WheelLockedComboBox()
        self.mode.setObjectName("agent_policy_combo")
        for value, title in _POLICY_LABELS.items():
            self.mode.addItem(title, value)
            self.mode.setItemData(self.mode.count() - 1, ui(_POLICY_TIPS[value]), QtCore.Qt.ToolTipRole)
        self.mode.setCurrentIndex(1)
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
        save_row = QtWidgets.QHBoxLayout()
        self.save_warning = _note("")
        self.save_warning.setObjectName("agent_session_save_warning")
        self.save_warning.setStyleSheet(f"color: {theme.WARNING}; font-size: 12px;")
        self.save_warning.hide()
        self.save_retry_button = _button("重试保存", self._retry_session_save)
        self.save_retry_button.setObjectName("agent_session_save_retry")
        self.save_retry_button.setToolTip("只保存当前会话，不会重新发送消息或执行操作。")
        self.save_retry_button.hide()
        self.save_folder_button = _button("另选目录…", lambda: self._retry_session_save(choose_folder=True))
        self.save_folder_button.setObjectName("agent_session_save_folder")
        self.save_folder_button.setToolTip(
            "仅本次运行有效。当前会话和后续新会话将保存在所选目录下的 "
            "BandScope-Recovery/plugin-data/builtin.agent/sessions。已保存的会话不会移动。")
        self.save_folder_button.hide()
        save_row.addWidget(self.save_warning, 1)
        save_row.addWidget(self.save_retry_button)
        save_row.addWidget(self.save_folder_button)
        layout.addLayout(save_row)
        self.storage_notice = _note("")
        self.storage_notice.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self.storage_notice.setObjectName("agent_session_storage_notice")
        self.storage_notice.hide()
        layout.addWidget(self.storage_notice)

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

    # ------------------------------------------------------------------ 侧边栏折叠
    def is_sidebar_collapsed(self) -> bool:
        return bool(getattr(self, "_sidebar_collapsed", False))

    def toggle_sidebar(self) -> None:
        self.set_sidebar_collapsed(not self.is_sidebar_collapsed())

    def set_sidebar_collapsed(self, collapsed: bool, *, persist: bool = True) -> None:
        flag = bool(collapsed)
        self._sidebar_collapsed = flag
        side = getattr(self, "_sidebar_frame", None)
        if side is not None:
            if flag:
                focus = QtWidgets.QApplication.focusWidget()
                if focus is not None and (focus is side or side.isAncestorOf(focus)):
                    target = getattr(self, "input", None)
                    if target is not None:
                        target.setFocus()
            side.setVisible(not flag)
        layout = self.layout()
        if layout is not None:
            layout.invalidate()
            layout.activate()
        self._sync_sidebar_toggle()
        if persist:
            store = getattr(self.runtime, "settings", None)
            _setting_set(store, _SIDEBAR_COLLAPSED_KEY, flag)
        if hasattr(self, "suggest") and self._suggest_open():
            QtCore.QTimer.singleShot(0, self._reposition_suggest)

    def _restore_sidebar_state(self) -> None:
        store = getattr(self.runtime, "settings", None)
        raw = _setting_get(store, _SIDEBAR_COLLAPSED_KEY, False)
        if isinstance(raw, bool):
            collapsed = raw
        else:
            collapsed = str(raw).strip().lower() in ("true", "1", "yes")
        self.set_sidebar_collapsed(collapsed, persist=False)

    def _sync_sidebar_toggle(self) -> None:
        button = getattr(self, "sidebar_toggle", None)
        if button is None:
            return
        collapsed = bool(getattr(self, "_sidebar_collapsed", False))
        badge = collapsed and bool(getattr(self, "_other_session_attention", False))
        icon_name = (
            "ic_fluent_panel_left_expand_regular"
            if collapsed
            else "ic_fluent_panel_left_contract_regular"
        )
        tip = "展开侧边栏 (Ctrl+B)" if collapsed else "收起侧边栏 (Ctrl+B)"
        name = "展开侧边栏" if collapsed else "收起侧边栏"
        if badge:
            tip += " · 其他会话有未读消息或未完成任务"
            name += "（其他会话有未读消息或未完成任务）"
        theme.set_button_icon(button, icon_name, 16)
        button.setToolTip(tip)
        button.setAccessibleName(name)
        button.set_badge(badge)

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
        if self.isMinimized():
            return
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
        if isinstance(payload, Mapping):
            card = payload.get("card") or {}
            entry = payload.get("entry") or {}
            if (topic == "builtin.agent.project_changed"
                    or (isinstance(card, Mapping) and card.get("kind") == "plugin")
                    or (isinstance(entry, Mapping) and entry.get("name") in (
                        "write_project_file", "edit_project_file", "delete_project_file"))):
                self._projects_dirty = True

    def _tick(self) -> None:
        if self._scheduler is None:
            self.controller.tick()
        dirty = self._runtime_dirty
        self._runtime_dirty = False
        current_id = self._session_id()
        chunks = {}
        while self._event_queue:
            topic, payload = self._event_queue.popleft()
            if payload.get("session_id") and payload.get("session_id") != current_id:
                continue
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
            if self._projects_dirty:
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
                           self.controller.cards.get(card_id, {}).get("updated"),
                           bool(self.controller.cards.get(card_id, {}).get("revise_requested")),
                           bool(self.controller.cards.get(card_id, {}).get("install_requested")),
                           bool(self.controller.cards.get(card_id, {}).get("install_dismissed")))
                          for card_id in self.controller._card_order)
            pending_plugin = (
                self.controller.pending_install_card()
                if hasattr(self.controller, "pending_install_card") else None
            )
            pending_plugin_id = str(pending_plugin.get("card_id") or "") if isinstance(pending_plugin, Mapping) else ""
            held = getattr(self.controller, "_held_call", None)
            held_card_id = str(held.get("card_id") or "") if isinstance(held, Mapping) else ""
            auth_level = ""
            auth = getattr(self.runtime, "auth", None)
            if auth is not None and hasattr(auth, "level_value"):
                auth_level = auth.level_value()
            return (session.id, len(session.entries), self.controller.state, cards, held_card_id,
                    pending_plugin_id, self._session_storage_state(),
                    session.work_mode, session.title, session.project_id, id(session.target),
                    bool(getattr(self.controller, "_restorable_pending", False)),
                    auth_level, getattr(self.controller, "builtin", None),
                    tuple(getattr(self.controller, "skills", []) or ()),
                    getattr(self.controller, "effort", None),
                    self._plugin_actions_locked())
        except Exception:
            return None

    def _record_normal_geometry(self) -> None:
        try:
            if not self.isMinimized():
                rect = self.frameGeometry()
                if rect.isValid() and rect.width() >= 200 and rect.height() >= 150:
                    self._last_normal_geometry = QtCore.QRect(rect)
        except Exception:
            pass

    def restore_target_rect(self) -> QtCore.QRect:
        """返回展开动画的目标窗口矩形（全局坐标）。"""
        if self._last_normal_geometry is not None and self._last_normal_geometry.isValid():
            return QtCore.QRect(self._last_normal_geometry)
        rect = self.frameGeometry()
        if rect.isValid() and rect.width() >= 200 and rect.height() >= 150:
            return QtCore.QRect(rect)
        return QtCore.QRect(self.geometry())

    def moveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().moveEvent(event)
        if self.isVisible() and not self.isMinimized():
            self._record_normal_geometry()

    def resizeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        self._update_dock_max_height()
        if hasattr(self, "suggest") and self._suggest_open():
            self._reposition_suggest()
        if self.isVisible() and not self.isMinimized():
            self._record_normal_geometry()

    def nativeEvent(self, event_type: Any, message: Any):  # noqa: N802 - Qt API
        if sys.platform == "win32" and event_type in (b"windows_generic_MSG", "windows_generic_MSG"):
            try:
                from ctypes import wintypes

                msg = wintypes.MSG.from_address(int(message))
                # 拦截标题栏最小化系统命令（WM_SYSCOMMAND + SC_MINIMIZE），避免原生飞向任务栏动画，
                # 直接从当前位置平滑收缩为浮标。
                if msg.message == 0x0112 and (msg.wParam & 0xFFF0) == 0xF020:
                    if not self._collapsing:
                        QtCore.QTimer.singleShot(0, lambda: self.collapse_to_buoy(animate=True))
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(event_type, message)

    def changeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().changeEvent(event)
        if event.type() == QtCore.QEvent.WindowStateChange and self.isMinimized() and not self._collapsing:
            QtCore.QTimer.singleShot(0, self._collapse_if_minimized)

    def _collapse_if_minimized(self) -> None:
        if self._collapsing or not self.isMinimized():
            return
        self.collapse_to_buoy(animate=True)

    def collapse_to_buoy(self, *, animate: bool = True) -> Any:
        """将 Agent 窗口收缩为悬浮浮标（附带平滑缩放形变动画）。"""
        if self._collapsing:
            return getattr(self.runtime, "buoy", None)
        self._collapsing = True
        try:
            self._save_draft()
            self._save_geometry()
            start_rect = self.restore_target_rect()
            if self.isVisible() and not self.isMinimized():
                rect = self.frameGeometry()
                if rect.isValid() and rect.width() >= 200 and rect.height() >= 150:
                    start_rect = QtCore.QRect(rect)
                    self._last_normal_geometry = QtCore.QRect(rect)
            pixmap = None
            try:
                from .pet import _is_offscreen_platform

                if self.isVisible() and not _is_offscreen_platform():
                    grabbed = self.grab()
                    if grabbed is not None and not grabbed.isNull():
                        pixmap = grabbed
                        self._last_collapse_pixmap = grabbed
            except Exception:
                pixmap = None
            if self.isMinimized():
                self.setWindowState(self.windowState() & ~QtCore.Qt.WindowMinimized)
            self.hide()
        finally:
            self._collapsing = False
        show_buoy = getattr(self.runtime, "show_buoy_from_collapse", None)
        if callable(show_buoy):
            return show_buoy(
                start_rect,
                pixmap=pixmap,
                animate=animate,
                parent=self.parentWidget(),
            )
        return None

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        should_collapse = False
        if not self._force_closing and not self._collapsing and not getattr(self.runtime, "_closed", False):
            try:
                checker = getattr(self.runtime, "has_active_or_waiting_work", None)
                should_collapse = bool(callable(checker) and checker())
            except Exception:
                should_collapse = False
        if should_collapse:
            self.collapse_to_buoy(animate=True)
            event.ignore()
            return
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
        self._record_normal_geometry()
        hide_buoy = getattr(self.runtime, "hide_buoy", None)
        if callable(hide_buoy):
            try:
                hide_buoy()
            except Exception:
                pass
        if not self._timer.isActive():
            self.config.add_listener(self._on_config_changed)
            self.controller.add_listener(self._on_controller_event)
            self.runtime.add_listener(self._on_runtime_event)
            self._config_changed()
            self._sync_projects()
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

    def _select_feed(self, session_id: str) -> None:
        old = self.scroll
        if old is not None and old.session_id == session_id:
            return
        view = self._recent_feeds.pop(session_id, None)
        if old is not None:
            old.follow = self._follow
            old.hide()
            self._chat_layout.removeWidget(old)
            self.card_dock_scroll.takeWidget()
            old.dock.hide()
            old.dock.setParent(old)
            if old.entry_sigs and not getattr(self.controller, "_closed", False):
                self._recent_feeds[old.session_id] = old
                # Keep at most two inactive views. Tasks and history live in the runtime.
                if len(self._recent_feeds) > 2:
                    self._recent_feeds.popitem(last=False)[1].deleteLater()
            else:
                old.deleteLater()
        if view is None:
            view = _SessionFeed(session_id, self._chat_layout.parentWidget())
            bar = view.verticalScrollBar()
            bar.rangeChanged.connect(self._follow_range)
            bar.valueChanged.connect(self._follow_value)
            bar.sliderReleased.connect(self._finish_feed_drag)
        self.scroll = self.feed_scroll = view
        self.feed = view.widget()
        self.feed_layout = self.feed.layout()
        self.hint, self.busy = view.hint, view.busy
        self._feed_cards, self._feed_card_sigs = view.cards, view.card_sigs
        self._feed_entry_sigs = view.entry_sigs
        self._feed_rendered_entries = len(view.entry_sigs)
        self._feed_session_id = session_id if view.entry_sigs else None
        self._follow = view.follow
        self._dock_card_id = self._dock_selected_id = self._dock_seen_held = ""
        self._dock_card_ids = []
        self._dock_collapsed = False
        self.card_dock_content = view.dock
        self.card_dock_layout = view.dock.layout()
        self.card_dock_scroll.setWidget(view.dock)
        self._chat_layout.insertWidget(1, view, 1)
        view.show()

    def _bind_controller(self, controller: Any) -> None:
        previous = self.controller
        if previous is not None and previous is not controller and hasattr(previous, "remove_listener"):
            try:
                previous.remove_listener(self._on_controller_event)
            except Exception:
                pass
        if previous is not controller:
            self._event_queue.clear()
            self._clear_live_widgets()
            self._select_feed(controller.session_id)
        self.controller = controller
        if hasattr(controller, "add_listener"):
            controller.add_listener(self._on_controller_event)
        effort = getattr(self.config, "effort", None)
        if effort and effort != controller.effort:
            controller.set_effort(effort)
        self._restore_draft(self._session_id())
        self._refresh_sources()
        self._rendered_signature = None
        self.refresh_all()
        if previous is not controller and self._live_assistant_view is None:
            self._restore_stream()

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

    def _plugin_actions_locked(self) -> bool:
        controller = self.controller
        if controller is None:
            return False
        return controller.plugin_actions_locked or (
            controller.session.work_mode == "authoring"
            and bool(self._live_assistant_text or self._live_reasoning_text))

    def _sync_plugin_output_state(self) -> None:
        busy = self._plugin_actions_locked()
        self.card_dock_dismiss.setEnabled(not busy)
        for widget in self._feed_cards.values():
            setter = getattr(widget, "set_model_outputting", None)
            if callable(setter):
                setter(busy)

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
        label = ui(_MODE_LABELS.get(mode, "处理分析"))
        locked = self._work_mode_locked()
        self.work_bubble.setText(label + " ▾")
        self.work_bubble.setAccessibleName(ui("工作模式：{name}", name=label))
        self.work_bubble.setToolTip(
            ui(_WORK_MODE_LOCK_MESSAGE if locked else "切换工作模式")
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
        model = str(getattr(provider, "model", "") or "")
        caps = None
        cap_fn = getattr(config, "capabilities", None)
        if callable(cap_fn):
            try:
                caps = cap_fn(provider, model)
            except Exception:
                caps = None
        if caps is None:
            try:
                caps = resolve_capabilities("", endpoint, model)
            except Exception:
                caps = None
        pref = str(getattr(config, "effort", None) or getattr(self.controller, "effort", "max") or "max")
        supported = list(caps.effort_levels) if caps is not None and caps.supports_effort() else []
        enabled = bool(supported)
        labels = {"off": "关闭", "low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"}
        combo = self.effort_combo
        with QtCore.QSignalBlocker(combo):
            combo.clear()
            if enabled:
                show_default = pref not in supported
                if show_default:
                    combo.addItem("服务默认", "")
                for idx, level in enumerate(supported):
                    combo.addItem(labels.get(level, level), level)
                    if caps is not None and caps.reasoning_format == "deepseek" and level in ("medium", "xhigh"):
                        combo.setItemData(combo.count() - 1, f"{level}（在 DeepSeek 官方接口映射为 high）", QtCore.Qt.ToolTipRole)
                target_data = "" if show_default else pref
                found = combo.findData(target_data)
                if found >= 0:
                    combo.setCurrentIndex(found)
            else:
                for level in ("off", "low", "medium", "high", "xhigh", "max"):
                    combo.addItem(labels[level], level)
                found = combo.findData(pref)
                if found >= 0:
                    combo.setCurrentIndex(found)
        combo.setEnabled(enabled)
        if enabled:
            if pref not in supported:
                combo.setToolTip("当前模型不支持原偏好档位，已回退为「服务默认」（省略参数）")
            else:
                combo.setToolTip("思考强度")
        else:
            combo.setToolTip("思考强度仅适用于 DeepSeek 官方服务（或已在「模型能力」中启用推理参数的模型）")

    def _effort_changed(self, _index: int) -> None:
        raw = self.effort_combo.currentData()
        if raw in (None, ""):
            # "服务默认" omits the parameter without overwriting the saved preference.
            return
        effort = str(raw)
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
        # QComboBox emits activated(first matching row) before editingFinished.
        # A typed ID or completion must never select a different account with the same ID.
        if index is None or self.model.editing_model_id:
            provider_id, model = self.config.active_id, self.model.currentText().strip()
            self.model.editing_model_id = False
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
            self._model_signature = None
            self._shown = None
            self.refresh_providers()
            return
        self.model.setCurrentText(model)
        self._sync_effort()

    # ------------------------------------------------------------------ 刷新
    def retranslate_ui(self) -> None:
        """Refresh computed captions without rebuilding drafts, cards or active turns."""
        if self.controller is None or not hasattr(self, "mode"):
            return
        with QtCore.QSignalBlocker(self.mode):
            for index in range(self.mode.count()):
                value = self.mode.itemData(index)
                if value in _POLICY_LABELS:
                    self.mode.setItemText(index, ui(_POLICY_LABELS[value]))
                    self.mode.setItemData(index, ui(_POLICY_TIPS[value]), QtCore.Qt.ToolTipRole)
        self._sync_prompt_placeholder()
        self._sync_work_mode()
        self._sync_controls()
        self._sync_usage()
        self._source_caption()
        self.refresh_sessions()
        self.refresh_tool_history()
        if self.mcp_row.isVisible():
            self.refresh_mcp_status()

    def refresh_all(self) -> None:
        if (getattr(self, "_source_target", None) is not self.controller.session.target
                or getattr(self, "_source_recipient", "") != self.controller.session.recipient_key):
            self._refresh_sources()
        self.refresh_status()
        self.refresh_feed()
        self.refresh_tool_history()
        self._sync_hint()
        self._sync_chips()
        self.refresh_restore()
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
        if pending and not controller.restored_question:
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

    def _review_handoff(self, result):
        if not isinstance(result, Mapping) or result.get("error_code") != "handoff_required":
            return result
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle("继续任务 · " + result.get("service", ""))
        layout = QtWidgets.QVBoxLayout(dialog)
        info = QtWidgets.QLabel("请检查将发给当前模型服务的内容。旧对话、工具记录和授权不会随摘要发送。")
        info.setWordWrap(True)
        layout.addWidget(info)
        editor = QtWidgets.QPlainTextEdit(dialog)
        editor.setPlainText(result["draft"])
        layout.addWidget(editor)
        buttons = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.Cancel, parent=dialog)
        submit = buttons.addButton("发送摘要", QtWidgets.QDialogButtonBox.AcceptRole)
        editor.textChanged.connect(lambda: submit.setEnabled(bool(editor.toPlainText().strip())))
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(480, 320)
        if dialog.exec_() != QtWidgets.QDialog.Accepted:
            dialog.deleteLater()
            return {"ok": False, "error_code": "cancelled", "message": "已取消交接，原任务仍保留。"}
        text = editor.toPlainText()
        dialog.deleteLater()
        return self.controller.send_handoff(text, result["recipient"], result["session_id"])

    def _restore_continue(self) -> Any:
        if self.controller is None:
            return None
        result = self._review_handoff(self.controller.restore_continue())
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

    def _dismiss_dock_card(self) -> None:
        card_id = self._dock_card_id
        if not card_id or self.controller is None:
            return
        card = self.controller.cards.get(card_id) or {}
        if ENTRY_CARD_KINDS.get(card.get("kind"), card.get("kind")) != "plugin":
            return
        if hasattr(self.controller, "dismiss_plugin_install"):
            self.controller.dismiss_plugin_install(card_id)
        self._rendered_signature = None
        self.refresh_all()

    # ------------------------------------------------------------------ 控制与占用
    def _style_go(self, stop: bool) -> None:
        state = "stop" if stop else "send"
        if self.go.property("goState") == state:
            return
        self.go.setProperty("goState", state)
        self.go.setToolTip(ui("停止" if stop else "发送 (Enter)"))
        self.go.setAccessibleName(self.go.toolTip())
        theme.style_push_button(self.go, "secondary" if stop else "primary")
        # A round, borderless action button beside the context ring.
        self.go.setStyleSheet(self.go.styleSheet() + "QPushButton { border-radius: 13px;"
                              " border-color: transparent; }"
                              "QPushButton:hover { border-color: transparent; }")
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
        self.pause_button.setVisible((active or paused) and not controller.restored_question)
        self.pause_button.setText(ui("继续" if paused else "暂停"))
        self.pause_button.setToolTip(ui("继续任务" if paused else "暂停任务"))
        self.pause_button.setEnabled(active or paused)
        # 会话导航在任务运行或等待期间始终保持可用；仅锁定当前任务的工作模式切换。
        for widget in (self.sessions, self.fresh, self.search):
            widget.setEnabled(True)
        task = getattr(controller, "task", None)
        recovering = state == "recovering" or (
            state in ("running", "waiting_background")
            and str(getattr(task, "phase", "") or "") == "recovering"
        )
        if state == "waiting_background":
            busy_text = "正在后台计算…"
        elif recovering:
            busy_text = "正在恢复…"
        else:
            busy_text = "正在思考…"
        self.busy.setText(ui(busy_text))
        self.busy.setVisible(active and not paused and state not in (
            "waiting_question", "waiting_plan", "waiting_permission"))

    def _policy_warning_permanently_hidden(self) -> bool:
        store = getattr(self.runtime, "settings", None)
        raw = _setting_get(store, _POLICY_WARNING_DISMISSED_KEY, False)
        if isinstance(raw, bool):
            return raw
        return str(raw).strip().lower() in ("true", "1", "yes")

    def _close_policy_warning(self) -> None:
        self._policy_warning_closed = True
        self._sync_policy()

    def _suppress_policy_warning(self) -> None:
        store = getattr(self.runtime, "settings", None)
        _setting_set(store, _POLICY_WARNING_DISMISSED_KEY, True)
        self._policy_warning_closed = True
        self._sync_policy()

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
        should_show = (
            level == "always"
            and work_mode == "authoring"
            and not self._policy_warning_closed
            and not self._policy_warning_permanently_hidden()
        )
        self.policy_warning_bar.setVisible(should_show)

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
        eff_fn = getattr(config, "effective_context", None)
        if callable(eff_fn):
            try:
                window = int(eff_fn() or window)
            except Exception:
                pass
        if window <= 0:
            window = 1_000_000
        return used, tokens, window

    def context_usage(self) -> Tuple[int, int]:
        used, _tokens, window = self._usage_values()
        return used, window

    def _sync_usage(self) -> None:
        used, tokens, window = self._usage_values()
        self.usage_ring.set_usage(used, window)
        text = ui("上下文 {used} / {window}", used=format_tokens(used), window=format_tokens(window))
        config = getattr(self.runtime, "config", None)
        limit = int(getattr(config, "session_tokens", 0) or 0) if config is not None else 0
        if limit:
            text += ui(" · 本会话 {tokens} / {limit}", tokens=format_tokens(tokens), limit=format_tokens(limit))
        elif tokens:
            text += ui(" · 本会话累计 {tokens} tokens", tokens=format_tokens(tokens))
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
        if self._projects_dirty:
            self._sync_projects()
        elif session.project_id != self._highlighted_project:
            self._render_project_binding(session.project_id)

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
            tooltip += "\n" + ui("处理对象：{alias} / {title}", alias=alias, title=title)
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
        model = provider.model if provider else ""
        signature = (shown, tuple((name, p.id, p.endpoint, getattr(p, "api", ""), p.model,
                                   tuple(self.config.models.get(p.id, ())))
                                  for name, p in self._providers()))
        if signature != self._model_signature:
            self._model_signature = signature
            typed = self.model.currentText().strip() if (shown, model) == (self._shown, self._shown_model) else ""
            self._shown, self._shown_model = shown, model
            with QtCore.QSignalBlocker(self.model):
                self._fill_models()
                # Typing a model ID always targets the current service. The grouped
                # menu is the explicit way to switch accounts, even for identical IDs.
                self.model.set_model_suggestions(list(self.config.models.get(shown, ())))
                for row in range(self.model.count()):
                    if self.model.itemData(row) == (shown, model):
                        self.model.setCurrentIndex(row)
                        break
                self.model.setCurrentText(typed or model)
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
            caption.setToolTip(name)
            caption.setFlags(QtCore.Qt.ItemIsEnabled)
            caption.setData(True, _CAPTION)
            items.appendRow(caption)
            names = list(self.config.models.get(provider.id, []))
            if provider.model and provider.model not in names:
                names.insert(0, provider.model)
            for model in names:
                row = QtGui.QStandardItem(model)
                row.setToolTip(model)
                row.setData((provider.id, model), QtCore.Qt.UserRole)
                items.appendRow(row)

    def _load_models(self) -> None:
        """异步补齐每个服务的可选模型，列表不可用时仍可手输。"""
        for _, provider in self._providers():
            try:
                canon = normalize_endpoint(provider.endpoint)
            except Rejected:
                continue
            api = getattr(provider, "api", "openai-completions")
            generation = self.config.provider_credential_generation(provider.id)
            token = (provider.id, canon, api, generation)
            if provider.id in self.config.models or token in self._fetching:
                continue
            self._fetching.add(token)
            key = provider.key or self.config.temp_keys.get(provider.id, "")
            if not key and not is_local_endpoint(provider.endpoint):
                self._fetching.discard(token)
                continue
            threading.Thread(target=self._fetch_models, args=(provider.id, provider.endpoint, canon, key, api, generation),
                             daemon=True).start()

    def _fetch_models(self, provider_id: str, endpoint: str, canon: str, key: str, api: str, generation: int) -> None:
        try:
            fetch = self.config.model_fetcher
            models = list(fetch(key, endpoint) if api == "openai-completions" else fetch(key, endpoint, api=api))
        except Exception:
            models = []
        try:
            self.models_ready.emit(provider_id, canon, models, api, generation)
        except RuntimeError:
            pass  # 窗口在网络请求完成前已销毁。

    def _apply_models(self, provider_id: str, endpoint: str, models: list,
                      api: str = "openai-completions", generation: Optional[int] = None) -> None:
        try:
            canon = normalize_endpoint(endpoint)
        except Rejected:
            canon = endpoint
        self._fetching.discard((provider_id, canon, api, generation))
        if generation is not None and generation != self.config.provider_credential_generation(provider_id):
            return
        for _, p in self._providers():
            if p.id != provider_id or getattr(p, "api", "openai-completions") != api:
                continue
            try:
                p_canon = normalize_endpoint(p.endpoint)
            except Rejected:
                p_canon = p.endpoint
            if p_canon == canon:
                self.config.set_models(provider_id, models)
                break

    def _session_storage_state(self) -> Tuple[str, bool, str]:
        session = self.controller.session
        unsaved = not getattr(session, "saved", True)
        warning = getattr(session, "save_warning", "")
        if unsaved and not warning:
            warning = getattr(getattr(self.runtime, "sessions_store", None), "startup_warning", "")
        return warning, bool(warning and unsaved), getattr(session, "storage_notice", "")

    def _retry_session_save(self, *, choose_folder: bool = False) -> None:
        controller = self.controller
        session = controller.session
        warning, can_choose, _ = self._session_storage_state()
        if not warning or (choose_folder and not can_choose):
            return
        if choose_folder:
            folder = QtWidgets.QFileDialog.getExistingDirectory(self, "请选择个人可写目录以保存当前及后续新会话")
            if not folder:
                return
            # The folder chooser can run a nested event loop.
            if (self.controller is not controller or controller.session is not session
                    or not self._session_storage_state()[1]):
                self._sync_hint()
                return
        try:
            if choose_folder:
                self.runtime.sessions_store.save_in_recovery_folder(session, folder)
            else:
                self.runtime.sessions_store.save(session)
        except Exception:
            # The store supplies the current warning. Never replay the failed action.
            pass
        self._sync_hint()
        self.refresh_sessions()

    def _sync_hint(self) -> None:
        session = self.controller.session
        warning, can_choose, notice = self._session_storage_state()
        self.save_warning.setText(warning)
        self.save_warning.setVisible(bool(warning))
        self.save_retry_button.setVisible(bool(warning))
        self.save_folder_button.setVisible(can_choose)
        self.storage_notice.setText(notice)
        self.storage_notice.setVisible(bool(notice))
        empty = not session.entries and not self._live_assistant_text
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
            pid = str(item.get("project_id") or item.get("inferred_project_id") or "").strip()
            sid = str(item.get("session_id") or "").strip()
            if not pid or not sid:
                continue
            counts[pid] = counts.get(pid, 0) + 1
            if pid not in latest:
                latest[pid] = sid
        return latest, counts

    def _sync_projects(self, *, force: bool = False) -> None:
        self._projects_dirty = False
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
        names = Counter(str(item.get("name") or "").strip().casefold() for item in rows)
        try:
            installed = self.runtime.installed_project_versions(
                item["project_id"] for item in rows
            )
        except Exception:
            installed = {}
        for item in rows:
            item.setdefault("installed_version", installed.get(item["project_id"], ""))
            name = str(item.get("name") or "").strip().casefold()
            item["same_name"] = bool(name and names[name] > 1)
        _, counts = self._project_sessions_map()
        store = self._project_groups_store()
        rows_sig = tuple(
            (
                item["project_id"],
                str(item.get("name") or ""),
                str(item.get("version") or ""),
                str(item.get("digest") or ""),
                str(item.get("source_label") or ""),
                str(item.get("preview") or ""),
                str(item.get("description") or ""),
                float(item.get("modified") or 0),
                str(item.get("installed_version") or ""),
                bool(item.get("complete", True)),
                str(item.get("error") or ""),
                counts.get(item["project_id"], 0),
            )
            for item in rows
        )
        signature = (store.signature(), rows_sig)
        if not force and self._recent_signature == signature and bound == self._highlighted_project:
            return
        self._recent_signature = signature
        self._recent_projects_cache = rows
        self._project_session_counts = counts
        self._render_project_binding(bound)

    def _render_project_binding(self, bound: str) -> None:
        # Switching chats changes the highlight, not the contents of every project.
        self._highlighted_project = bound
        self._render_recent_panel()

        self.project_chip.hide()
        if not bound:
            return
        project = next(
            (item for item in self._recent_projects_cache if item["project_id"] == bound),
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
        tooltip = "\n".join(str(project.get(k) or "") for k in ("source_label", "preview", "project_id")
                            if project.get(k))
        self.project_label.setToolTip(tooltip)
        self.project_chip.setToolTip(tooltip)
        self.project_chip.show()

    def _clear_project(self) -> None:
        self.controller.set_project(None)
        self._sync_projects(force=True)

    def _continue_project(self, project_id: str) -> bool:
        if not self._check_project_selection(project_id):
            return False
        ok = self.controller.set_project(project_id)
        if not ok:
            self._show_send_hint("找不到已绑定的插件工程，请核对工程是否仍在制作目录中。", "project_missing")
        self._sync_projects(force=True)
        return ok

    def _check_project_selection(
        self, pid: str, snapshot: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        # 菜单打开期间列表可能已刷新，仍须核对用户看到的那份作品。
        if snapshot is None:
            snapshot = next((p for p in self._recent_projects_cache if p["project_id"] == pid), None)
        current = self.runtime.projects.summary(pid) if pid else {}
        if not current or current.get("missing"):
            self._show_send_hint("找不到这份作品，请从更新后的列表重新选择。", "project_missing")
        elif self._same_project_revision(snapshot, current):
            return True
        else:
            self._show_send_hint("作品的来源或内容已变化，或无法核实。请查看最新预览后重新选择。", "project_changed")
        self._sync_projects(force=True)
        return False

    @staticmethod
    def _same_project_revision(snapshot: Optional[Mapping[str, Any]], current: Mapping[str, Any]) -> bool:
        return bool(snapshot and snapshot.get("digest") and all(
            snapshot.get(k) == current.get(k) for k in ("project_id", "version", "digest", "source_label")
        ))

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

    def _open_project_recent_session(
        self, project_id: str, snapshot: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        pid = str(project_id or "").strip()
        recent_sid = self._find_recent_session_for_project(pid)
        if not recent_sid:
            return self._open_project_new_session(pid, snapshot)
        if not self._check_project_selection(pid, snapshot):
            return False
        if recent_sid != self._session_id():
            if not self._select_session(recent_sid):
                return self._open_project_new_session(pid, snapshot)
        if str(getattr(self.controller.session, "project_id", "") or "") != pid:
            if not self.controller.set_project(pid):
                self._show_send_hint("这份作品已不可用，请重新选择。", "project_missing")
                return False
        self._ensure_authoring_mode()
        self._sync_projects(force=True)
        self.input.setFocus()
        return True

    def _open_project_new_session(
        self, project_id: str, snapshot: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        pid = str(project_id or "").strip()
        if not self._check_project_selection(pid, snapshot):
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
            snapshot = next((p for p in self._recent_projects_cache if p["project_id"] == pid), {})
            open_recent = menu.addAction("回到最近会话")
            open_recent.triggered.connect(
                lambda _checked=False: self._open_project_recent_session(pid, snapshot)
            )
            new_sess = menu.addAction("新建会话")
            new_sess.triggered.connect(
                lambda _checked=False: self._open_project_new_session(pid, snapshot)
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
            menu.addSeparator()
            delete_project = menu.addAction("删除工程…")
            delete_project.triggered.connect(
                lambda _checked=False, p=pid: self._request_delete_project(p)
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

    def _confirm_delete_project(
        self,
        project_id: str,
        name: str,
        *,
        installed_info: Mapping[str, Any],
    ) -> Tuple[bool, bool]:
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Warning)
        box.setWindowTitle("删除插件工程")
        box.setText(
            f"确定删除插件工程「{name}」（{project_id}）？\n"
            "将删除工程目录和修订历史，此操作无法撤销。\n"
            "关联的会话记录会保留。"
        )
        checkbox: Optional[QtWidgets.QCheckBox] = None
        is_installed = bool(installed_info.get("installed"))
        version = str(installed_info.get("version") or "").strip()
        if is_installed:
            ver_text = f" v{version}" if version else ""
            checkbox = QtWidgets.QCheckBox(
                f"同时卸载已安装的插件{ver_text}（会停用插件并清理其运行数据与设置）",
                box,
            )
            checkbox.setChecked(False)
            allow_uninstall = bool(installed_info.get("allow_project_uninstall"))
            if not allow_uninstall:
                checkbox.setEnabled(False)
                origin = str(installed_info.get("origin") or "").strip()
                source_label = str(installed_info.get("source_label") or "").strip() or origin
                if source_label:
                    reason = f"已安装版本来源为「{source_label}」或受保护，不能随制作工程一并卸载。"
                else:
                    reason = "无法确认已安装版本为本地未验证插件，请在插件管理页单独卸载。"
                box.setInformativeText(reason)
            box.setCheckBox(checkbox)
        cancel_btn = box.addButton("取消", QtWidgets.QMessageBox.RejectRole)
        delete_btn = box.addButton("删除", QtWidgets.QMessageBox.DestructiveRole)
        box.setDefaultButton(cancel_btn)
        box.exec_()
        confirmed = box.clickedButton() is delete_btn
        uninstall = bool(confirmed and checkbox is not None and checkbox.isEnabled() and checkbox.isChecked())
        return confirmed, uninstall

    def _request_delete_project(self, project_id: str) -> bool:
        pid = str(project_id or "").strip()
        if not pid:
            return False
        name = self._project_display_name(pid)
        installed_info: Dict[str, Any] = {}
        try:
            installed_info = dict(self.runtime.installed_project_info(pid))
        except Exception:
            installed_info = {}
        if not installed_info.get("installed"):
            cached = next(
                (row for row in self._recent_projects_cache if row.get("project_id") == pid),
                None,
            )
            cached_ver = str((cached or {}).get("installed_version") or "").strip()
            if cached_ver:
                installed_info = {
                    "installed": True,
                    "plugin_id": pid,
                    "version": cached_ver,
                    "origin": "",
                    "source_label": "",
                    "removable": False,
                    "allow_project_uninstall": False,
                }
        confirmed, uninstall_requested = self._confirm_delete_project(
            pid, name, installed_info=installed_info
        )
        if not confirmed:
            return False

        uninstalled = False
        if uninstall_requested:
            self.runtime.projects.end_trial_if_active(pid)
            receipt = self.runtime.review_project_uninstall(pid)
            if not receipt.get("ok"):
                err_code = str(receipt.get("error_code") or "")
                message = str(receipt.get("message") or "卸载已安装插件失败。")
                if err_code == "declined":
                    self._show_send_hint("已取消卸载，未删除插件工程。", "project_delete_cancelled")
                else:
                    QtWidgets.QMessageBox.warning(
                        self,
                        "删除插件工程",
                        f"卸载已安装插件失败，工程目录未删除：\n{message}",
                    )
                    self._show_send_hint(message, "project_uninstall_failed")
                return False
            uninstalled = True

        removed = self.runtime.projects.remove_project(pid)
        if not removed.get("ok"):
            message = str(removed.get("message") or "删除插件工程目录失败。")
            prefix = "已安装插件已卸载，但删除工程目录失败：" if uninstalled else "删除插件工程失败："
            QtWidgets.QMessageBox.warning(self, "删除插件工程", f"{prefix}\n{message}")
            self._show_send_hint(f"{prefix}{message}", "project_delete_failed")
            self._sync_projects(force=True)
            return False

        self._project_groups_store().assign_project(pid, None)
        if str(getattr(self.controller.session, "project_id", "") or "") == pid:
            self.controller.set_project(None)
        self._sync_projects(force=True)
        if uninstalled:
            self._show_send_hint(f"已删除插件工程「{name}」并卸载已安装插件。", "project_deleted")
        else:
            self._show_send_hint(f"已删除插件工程「{name}」。", "project_deleted")
        return True

    @staticmethod
    def _project_modified_text(item: Mapping[str, Any]) -> str:
        stamp = item.get("modified_at") or item.get("modified")
        if isinstance(stamp, (int, float)) and stamp > 0:
            try:
                return time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp))
            except (ValueError, OSError, OverflowError):
                pass
        return "时间未知"

    @staticmethod
    def _project_tooltip(item: Mapping[str, Any], *, bound: bool, session_count: int) -> str:
        pid = str(item.get("project_id") or "")
        name = str(item.get("name") or pid or "未命名插件").strip()
        version = str(item.get("version") or "").strip()
        desc = str(item.get("description") or "").strip()
        installed = str(item.get("installed_version") or "").strip()
        error = str(item.get("error") or "").strip()
        complete = item.get("complete")
        header = f"{name} (v{version})" if version else name
        lines = [header]
        if item.get("source_label"):
            lines.append(f"来源：{item['source_label']}")
        if item.get("preview"):
            lines.append(f"预览：{item['preview']}")
        if desc and desc != item.get("preview"):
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
        lines.append("更新时间：" + AgentDialog._project_modified_text(item))
        lines.append(f"关联会话：{session_count} 个")
        if bound:
            lines.append("当前会话已绑定")
        lines.append("双击回到最近会话，右键查看更多操作")
        if pid:
            lines.append(f"ID：{pid}")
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

        if item.get("same_name"):
            source = item.get("source_label") or "来源未知"
            preview = item.get("preview") or item.get("description") or "暂无预览"
            label += f"\n{source} · {self._project_modified_text(item)}\n{' '.join(str(preview).split())}"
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
        tree.setUniformRowHeights(not any(p.get("same_name") for p in items))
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
    def _session_tooltip(item: Mapping[str, Any]) -> str:
        updated = item.get("updated")
        stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(updated))) if isinstance(updated, (int, float)) else ""
        tokens_text = format_tokens(item.get("tokens", 0)) + " tokens"
        base = (stamp + " · " if stamp else "") + tokens_text
        tips: List[str] = []
        if item.get("has_task"):
            state = str(item.get("state") or "")
            detail = ui(_STATE_LABELS.get(state, state))
            tips.append(ui("未完成任务") + (ui(" · 当前状态：{v1}", v1=detail) if detail else ""))
        if item.get("unread"):
            tips.append(ui("有新消息"))
        mode = str(item.get("work_mode") or "analysis")
        tips.append(ui("模式：") + ui(_MODE_LABELS.get(mode, mode)))
        if item.get("active"):
            tips.append(ui("当前会话"))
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
            other_attention = any(
                not bool(item.get("archived"))
                and str(item.get("session_id") or "") != active_id
                and (bool(item.get("unread")) or bool(item.get("has_task")))
                for item in items
            )
            if other_attention != getattr(self, "_other_session_attention", False):
                self._other_session_attention = other_attention
                self._sync_sidebar_toggle()
            filtered = [item for item in items
                        if bool(item.get("archived")) == self.archive_filter.isChecked()
                        and self._session_matches(str(item.get("session_id") or ""),
                                                 str(item.get("title") or ""), needle)]
            specs: List[Tuple[str, str, str, bool]] = []
            for item in filtered:
                session_id = str(item.get("session_id") or "")
                title = str(item.get("title") or "新对话")
                if title == "新对话" and not item.get("has_task"):
                    title = ui("新对话")
                unread = bool(item.get("unread"))
                unfinished = bool(item.get("has_task"))
                label = title + ui("（未完成）") if unfinished else title
                tip = self._session_tooltip(item)
                specs.append((session_id, label, tip, unread or unfinished))
            existing_ids = [str(session_list.item(row).data(QtCore.Qt.UserRole) or "")
                            for row in range(session_list.count())]
            new_ids = [spec[0] for spec in specs]
            current_row = -1
            if existing_ids == new_ids:
                # 增量更新现有行：不重建控件，保留滚动位置与当前行高亮。
                for row, (session_id, label, tip, marked) in enumerate(specs):
                    item = session_list.item(row)
                    if item.text() != label:
                        item.setText(label)
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
                    item.setData(QtCore.Qt.UserRole, session_id)
                    item.setData(QtCore.Qt.UserRole + 1, marked)
                    if session_id == active_id:
                        current_row = row
            else:
                session_list.blockSignals(True)
                session_list.clear()
                for row, (session_id, label, tip, marked) in enumerate(specs):
                    item = QtWidgets.QListWidgetItem(label)
                    item.setSizeHint(QtCore.QSize(session_list.viewport().width(), 32))
                    item.setData(QtCore.Qt.UserRole, session_id)
                    item.setData(QtCore.Qt.UserRole + 1, marked)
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

    def focus_attention(self, target: Mapping[str, Any]) -> bool:
        """Navigate to the highest-priority pending session/card/message without executing actions."""
        if not isinstance(target, Mapping):
            return False
        target_id = str(target.get("session_id") or "")
        if not target_id:
            return False
        # Clear search filter only when the target session would be hidden by it.
        if self.search.text().strip():
            self.search.clear()
        if not self._activate_session(target_id):
            return False
        self.refresh_all()
        card_id = str(target.get("card_id") or "")
        if card_id:
            # Scroll chat feed to bottom where open cards or latest notice live.
            scroll = getattr(self, "scroll", None)
            if scroll is not None and hasattr(scroll, "verticalScrollBar"):
                bar = scroll.verticalScrollBar()
                bar.setValue(bar.maximum())
        return True

    def _activate_session(self, session_id: str) -> bool:
        target_id = str(session_id or "")
        if not target_id:
            return False
        if target_id == self._session_id():
            return True
        previous_id = self._session_id()
        previous_session = None
        try:
            previous_session = self.runtime.load_session(previous_id)
        except Exception:
            previous_session = None
        self._save_draft()
        result = self.runtime.switch_session(target_id)
        if not result.get("ok"):
            return False
        try:
            self.runtime.set_viewed_session(target_id)
        except Exception:
            pass
        self._bind_controller(self.runtime.controller(target_id))
        # 未落盘的空白新会话在离开时丢弃，避免空记录堆积。
        if previous_session is not None and not getattr(previous_session, "saved", False) \
                and not previous_session.entries and previous_id != target_id:
            try:
                self.runtime.close_session(previous_id)
            except Exception:
                pass
        self.refresh_sessions()
        return True

    def _session_selected(self, current: Any, _previous: Any) -> None:
        if self._updating_sessions or current is None:
            return
        self._activate_session(str(current.data(QtCore.Qt.UserRole) or ""))

    def _select_session(self, session_id: str) -> bool:
        target_id = str(session_id or "")
        if not target_id:
            return False
        target = self._session_by_id(target_id)
        if target is not None:
            self.archive_filter.setChecked(target.archived)
        for row in range(self.session_list.count()):
            item = self.session_list.item(row)
            if str(item.data(QtCore.Qt.UserRole) or "") == target_id:
                if self.session_list.currentItem() is item:
                    return self._activate_session(target_id)
                self.session_list.setCurrentItem(item)
                return self._session_id() == target_id
        return self._activate_session(target_id)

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
        self.archive_filter.setChecked(False)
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

    def _toggle_archive(self, checked: bool) -> None:
        self.archive_filter.setText("返回历史" if checked else "已归档")
        self.search.setPlaceholderText("搜索归档" if checked else "搜索会话")
        self.refresh_sessions()

    def set_session_archived(self, session_id: str, archived: bool) -> bool:
        session = self._session_by_id(session_id)
        if session is None:
            return False
        previous = session.archived
        session.archived = archived
        try:
            self.runtime.sessions_store.save(session)
        except Exception:
            session.archived = previous
            self._show_send_hint("无法保存会话归档状态，请重试。")
            return False
        if session_id == self._session_id():
            if archived:
                self.new_session()
            else:
                self.archive_filter.setChecked(False)
        self.refresh_sessions()
        return True

    def rename_session(self, session_id: str, title: str) -> bool:
        session = self._session_by_id(session_id)
        if session is None or not str(title or "").strip():
            return False
        previous = session.title
        session.title = str(title).strip()[:60]
        try:
            self.runtime.sessions_store.save(session)
        except Exception:
            session.title = previous
            self._show_send_hint("无法保存会话名称，已保留原名称。")
            return False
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
        cached = self._recent_feeds.pop(session_id, None)
        if cached is not None:
            cached.deleteLater()
        try:
            self.runtime.sessions_store.delete(session_id)
        except Exception:
            pass
        active = self.runtime.active_session()
        if self.controller is None or self._session_id() != active.id or getattr(self.controller, "_closed", False):
            self._bind_controller(self.runtime.controller(active.id))
        self.refresh_sessions()
        self._sync_projects(force=True)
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
        archive = not session.archived
        menu.addAction("归档" if archive else "取消归档").triggered.connect(
            lambda _checked=False: self.set_session_archived(session_id, archive))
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
        self._source_recipient = self.controller.session.recipient_key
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
        self._source_caption()

    def _source_caption(self):
        ids = getattr(self, "_source_order", ())
        count = len(self._selected_sources)
        self.source_bubble.setText(ui("数据源 · {count} ▾", count=count))
        names = [self._source_label(self._source_objects[item]) for item in ids if item in self._selected_sources]
        self._source_tooltip = (ui("已选数据源：{names}", names="、".join(names)) if names
                                else ui("选择 Agent 可以访问的数据源"))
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
            action.setProperty("i18nSkip", True)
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
        menu = self._source_menu()
        try:
            menu.exec_(self.source_bubble.mapToGlobal(QtCore.QPoint(0, self.source_bubble.height())))
        finally:
            menu.deleteLater()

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
            text = ui("外部 MCP：已启用（{target}）", target=target or ui("本机桥接"))
            if clients:
                text += ui(" · 已配对 {count} 个客户端", count=len(clients))
            else:
                text += ui(" · 等待本机客户端连接")
            self.mcp_toggle_button.setText(ui("停用外部 MCP"))
        else:
            text = ui("外部 MCP：未启用")
            self.mcp_toggle_button.setText(ui("启用外部 MCP"))
        self._mcp_text = text
        self.mcp_status_label.setText(text)
        self.mcp_copy_button.setEnabled(bool(self._mcp_config))
        self.mcp_status_label.setToolTip(self._mcp_config or "启用后复制本机临时配置给外部客户端")

    def external_state(self) -> Tuple[str, str]:
        return self._mcp_text, self._mcp_config

    def _enable_mcp(self) -> Dict[str, Any]:
        from .settings import start_mcp_with_confirmation

        started = start_mcp_with_confirmation(self.runtime) if hasattr(self.runtime, "start_mcp") else {"ok": False}
        if started.get("ok"):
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
    def _update_dock_max_height(self) -> None:
        if not hasattr(self, "card_dock_scroll"):
            return
        max_h = max(180, min(380, int(self.height() * 0.45)))
        self.card_dock_scroll.set_max_dock_height(max_h)

    def _toggle_dock_collapsed(self) -> None:
        self._dock_collapsed = not self._dock_collapsed
        self.card_dock_scroll.setVisible(bool(self._dock_card_id) and not self._dock_collapsed)
        self.card_dock_toggle.setText("展开" if self._dock_collapsed else "收起")

    def _step_dock_card(self, delta: int) -> None:
        if len(self._dock_card_ids) <= 1:
            return
        try:
            idx = self._dock_card_ids.index(self._dock_card_id)
        except ValueError:
            idx = 0
        self._dock_selected_id = self._dock_card_ids[(idx + delta) % len(self._dock_card_ids)]
        self._dock_collapsed = False
        self._sync_card_widgets()

    def _sync_prompt_placeholder(self) -> None:
        if not hasattr(self, "prompt"):
            return
        controller = self.controller
        placeholder = _DEFAULT_PROMPT_PLACEHOLDER
        if controller is not None and self._dock_card_id:
            card = controller.cards.get(self._dock_card_id) or {}
            kind = ENTRY_CARD_KINDS.get(card.get("kind"), card.get("kind"))
            if kind == "question":
                placeholder = "或在此直接输入回答 / 补充说明…"
            elif kind == "plan" and card.get("revise_requested"):
                placeholder = "描述需要修改计划的内容…"
            elif kind == "choice":
                placeholder = "或在此直接输入你的选择…"
        self.prompt.setPlaceholderText(ui(placeholder))

    def _clear_feed(self) -> None:
        while self.feed_layout.indexOf(self.hint) > 0:
            item = self.feed_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        if hasattr(self, "card_dock_layout"):
            while self.card_dock_layout.count():
                item = self.card_dock_layout.takeAt(0)
                widget = item.widget()
                if widget is not None:
                    widget.hide()
                    widget.setParent(None)
                    widget.deleteLater()
        for widget in list(self._feed_cards.values()):
            if widget is not None and widget.parent() is getattr(self, "card_dock_content", None):
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
        if hasattr(self, "card_dock"):
            self.card_dock.hide()
        self._dock_card_id = ""
        self._dock_card_ids = []
        self._dock_selected_id = ""
        self._dock_collapsed = False
        self._dock_seen_held = ""
        self._sync_prompt_placeholder()
        self._live_reasoning_fold = None
        self._live_reasoning_view = None
        self._live_assistant_view = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""
        self._feed_cards.clear()
        self._feed_card_sigs.clear()
        self._feed_rendered_entries = 0
        self._feed_entry_sigs.clear()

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
            view.setProperty("i18nSkip", True)
            view.setObjectName("agent_message_assistant")
            view.set_text(entry.get("text", ""))
            return view
        if kind == "reasoning":
            def reasoning_body():
                body = ReasoningView(self.feed, "agent_message_reasoning_body")
                body.set_text(str(entry.get("text") or ""))
                return body

            fold = FoldWidget("思考过程", reasoning_body, self.feed)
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
                detail_label.setProperty("i18nSkip", True)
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
            if entry.get("name") == "measure" and (entry.get("result") or {}).get("drift_table"):
                summary = "查看峰位漂移表"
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

    def _make_session_card(self, card, active, parent):
        owner = self._session_id()

        def dispatch(action, *args, **kwargs):
            if owner != self._session_id():
                return {"ok": False, "error_code": "stale_instance"}
            return self._dispatch(action, *args, **kwargs)

        return make_card(card, dispatch, active=active, parent=parent)

    def _sync_card_widgets(self, force: bool = False) -> None:
        # 控制器将卡片的每次更新追加到历史。首次出现决定位置，带 reanchor 标记的更新移到最新处，最后一次决定内容。
        # 待决交互卡（permission/question/choice/plan/skill_preview/待安装 plugin）停靠在输入框上方，避免被后续输出淹没；
        # 解决、取消、被替代、已安装/暂缓或非本会话实时卡落回消息流作为记录。
        cards: Dict[str, Mapping[str, Any]] = {}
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
        latest = next((key for key in reversed(cards)
                       if ENTRY_CARD_KINDS.get(cards[key].get("kind"), cards[key].get("kind")) == "plan"), None)
        held = getattr(self.controller, "_held_call", None)
        held_card_id = str(held.get("card_id") or "") if isinstance(held, Mapping) else ""
        pending_plugin = (
            self.controller.pending_install_card()
            if hasattr(self.controller, "pending_install_card") else None
        )
        pending_plugin_id = str(pending_plugin.get("card_id") or "") if isinstance(pending_plugin, Mapping) else ""
        dock_candidates: List[str] = []
        card_meta: Dict[str, Tuple[str, bool, bool, bool]] = {}
        for key, card in cards.items():
            kind = str(ENTRY_CARD_KINDS.get(card.get("kind"), card.get("kind")) or "")
            live = key in self.controller.cards
            active = kind != "plan" or key == latest
            raw_status = str(card.get("status") or "open").strip().lower()
            if kind == "plugin":
                should_dock = live and bool(pending_plugin_id) and key == pending_plugin_id
            else:
                should_dock = live and kind in _DOCK_CARD_KINDS and raw_status == "open" and active
            card_meta[key] = (kind, live, active, should_dock)
            if should_dock:
                dock_candidates.append(key)
        dock_candidates.sort(key=lambda key: (
            0 if key == held_card_id else 1,
            _DOCK_CARD_PRIORITY.get(card_meta[key][0], 9),
            -positions.get(key, 0),
        ))
        previous_dock_id = self._dock_card_id
        self._dock_card_ids = dock_candidates
        if held_card_id and held_card_id in dock_candidates and held_card_id != self._dock_seen_held:
            self._dock_selected_id = held_card_id
            self._dock_seen_held = held_card_id
            self._dock_collapsed = False
        elif not held_card_id:
            self._dock_seen_held = ""
        if self._dock_selected_id in dock_candidates:
            active_dock_id = self._dock_selected_id
        elif dock_candidates:
            active_dock_id = dock_candidates[0]
            self._dock_selected_id = active_dock_id
        else:
            active_dock_id = ""
            self._dock_selected_id = ""
        if active_dock_id and active_dock_id != previous_dock_id:
            self._dock_collapsed = False
        self._dock_card_id = active_dock_id

        docked_set = set(dock_candidates)
        # 计算非停靠条目在 feed_layout 中的准确位置，避免被抽走的停靠卡导致索引偏移。
        feed_positions: Dict[str, int] = {}
        feed_cursor = 0
        for item in order:
            if item == "__non_card__":
                feed_cursor += 1
            elif item not in docked_set:
                feed_positions[item] = feed_cursor
                feed_cursor += 1

        for key, card in cards.items():
            kind, live, active, should_dock = card_meta[key]
            widget = self._feed_cards.get(key)
            target_pos = feed_positions.get(key, self.feed_layout.indexOf(self.hint))
            if should_dock:
                is_selected = key == active_dock_id
                in_dock = widget is not None and self.card_dock_layout.indexOf(widget) >= 0
                needs_move = widget is None or (is_selected and not in_dock) or (not is_selected and in_dock)
                prev_sig = self._feed_card_sigs.get(key)
                content_sig = (self._card_sig(card), active, live)
                signature = (*content_sig, -1 if is_selected else -2, True)
                if not force and not needs_move and prev_sig == signature:
                    continue
                if widget is None:
                    widget = self._make_session_card(card, active, self.card_dock_content)
                    self._feed_cards[key] = widget
                else:
                    if self.feed_layout.indexOf(widget) >= 0:
                        self.feed_layout.removeWidget(widget)
                    if widget.parent() is not self.card_dock_content:
                        widget.setParent(self.card_dock_content)
                    if kind == "plan":
                        widget.active = active
                    if force or prev_sig is None or prev_sig[:3] != content_sig:
                        widget.update_card(card)
                if is_selected:
                    if self.card_dock_layout.indexOf(widget) < 0:
                        self.card_dock_layout.addWidget(widget)
                    widget.show()
                else:
                    if self.card_dock_layout.indexOf(widget) >= 0:
                        self.card_dock_layout.removeWidget(widget)
                    widget.hide()
                self._feed_card_sigs[key] = signature
            else:
                was_docked = widget is not None and widget.parent() is self.card_dock_content
                current_pos = self.feed_layout.indexOf(widget) if widget is not None else -1
                needs_move = widget is not None and (was_docked or current_pos < 0 or current_pos != target_pos)
                signature = (self._card_sig(card), active, live, target_pos, False)
                if not force and not needs_move and self._feed_card_sigs.get(key) == signature:
                    continue
                hint_pos = self.feed_layout.indexOf(self.hint)
                if widget is None:
                    widget = self._make_session_card(card, active, self.feed)
                    self.feed_layout.insertWidget(min(target_pos, hint_pos), widget)
                    self._feed_cards[key] = widget
                else:
                    if self.card_dock_layout.indexOf(widget) >= 0:
                        self.card_dock_layout.removeWidget(widget)
                    if widget.parent() is not self.feed:
                        widget.setParent(self.feed)
                    if kind == "plan":
                        widget.active = active
                    widget.update_card(card)
                    if needs_move:
                        self.feed_layout.removeWidget(widget)
                        hint_pos = self.feed_layout.indexOf(self.hint)
                        self.feed_layout.insertWidget(min(target_pos, hint_pos), widget)
                    widget.show()
                # 重启后旧记录只供回看，不能用过期的许可调用新会话的工具。
                if not live and card.get("status") == "open":
                    widget.setEnabled(False)
                self._feed_card_sigs[key] = signature

        if active_dock_id:
            active_kind = card_meta[active_dock_id][0]
            if active_kind == "plugin":
                active_card = cards.get(active_dock_id) or {}
                info = (
                    self.controller._plugin_install_info(active_card)
                    if hasattr(self.controller, "_plugin_install_info") else {}
                )
                if active_card.get("install_requested"):
                    title = "待确认安装插件"
                elif info.get("can_update") or active_card.get("can_update"):
                    title = "插件可更新安装"
                else:
                    title = _DOCK_CARD_LABELS["plugin"]
            else:
                title = _DOCK_CARD_LABELS.get(active_kind, "待处理")
            self.card_dock_title.setText(title)
            multi = len(dock_candidates) > 1
            if multi:
                idx = dock_candidates.index(active_dock_id)
                self.card_dock_count.setText(f"{idx + 1}/{len(dock_candidates)}")
            self.card_dock_count.setVisible(multi)
            self.card_dock_prev.setVisible(multi)
            self.card_dock_next.setVisible(multi)
            self.card_dock_toggle.setText("展开" if self._dock_collapsed else "收起")
            self.card_dock_dismiss.setVisible(active_kind == "plugin")
            self.card_dock_scroll.setVisible(not self._dock_collapsed)
            self.card_dock.show()
            self._update_dock_max_height()
        else:
            self.card_dock_dismiss.hide()
            self.card_dock.hide()
        self._sync_prompt_placeholder()
        self._sync_plugin_output_state()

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
        self._feed_entry_sigs[:] = sigs
        self._feed_session_id = session.id
        self._follow = True
        self._restore_stream()

    def _restore_stream(self) -> None:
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
        self._sync_plugin_output_state()

    def _ensure_live_widgets(self) -> None:
        if self._live_reasoning_fold is None:
            self._live_reasoning_view = ReasoningView(self.feed, "agent_streaming_reasoning")
            self._live_reasoning_fold = FoldWidget("思考过程", self._live_reasoning_view, self.feed, opened=True)
            self._live_reasoning_fold.toggle.toggled.connect(self._render_live_reasoning)
            self._live_reasoning_fold.setObjectName("agent_live_reasoning_fold")
            self._live_reasoning_fold.setVisible(False)
            self._feed_insert(self._live_reasoning_fold)
        if self._live_assistant_view is None:
            self._live_assistant_view = MarkdownView(self.feed)
            self._live_assistant_view.setObjectName("agent_streaming_assistant")
            self._feed_insert(self._live_assistant_view)

    def _render_live_reasoning(self, opened: bool) -> None:
        if opened and self._live_reasoning_view is not None:
            self._live_reasoning_view.set_text(self._live_reasoning_text)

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
            bar = self.feed_scroll.verticalScrollBar()
            if self._follow and not bar.isSliderDown() and not self._selecting():
                bar.setValue(bar.maximum())
        except RuntimeError:
            pass

    def _follow_range(self, _minimum: int, _maximum: int) -> None:
        if self.sender() is self.feed_scroll.verticalScrollBar():
            self._safe_to_end()

    def _finish_feed_drag(self) -> None:
        bar = self.feed_scroll.verticalScrollBar()
        if self.sender() is bar:
            self._follow_value(bar.value())

    def _follow_value(self, value: int) -> None:
        try:
            bar = self.feed_scroll.verticalScrollBar()
            if self.sender() is not bar:
                return
            maximum = bar.maximum()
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
            if self._live_reasoning_fold is not None:
                self._render_live_reasoning(self._live_reasoning_fold.is_open())
                self._live_reasoning_fold.setVisible(True)
        else:
            if self._live_assistant_view is not None:
                self._live_assistant_view.set_text(self._live_assistant_text + text)
            self._live_assistant_text += text
        self._sync_plugin_output_state()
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

    def _plugin_scope(self, card_id: str, action_id: str, scope: str) -> Dict[str, Any]:
        if self._plugin_actions_locked():
            return {"ok": False, "error_code": "busy", "message": "插件制作任务尚未结束，请稍后再操作。"}
        controller = self.controller
        owner = self._session_id()
        card = controller.cards.get(card_id, {})
        project = card.get("project") or {}
        pid = card.get("project_id")
        baseline = project.get("digest")
        actions = project.get("action_scopes") or {}
        row = actions.get(action_id) or {}
        if (card.get("kind") != "plugin" or not pid or project.get("project_id") != pid
                or not baseline or not row.get("editable") or scope not in PLUGIN_SCOPE_LABELS):
            return {"ok": False, "error_code": "stale_instance", "message": "请在最新的作品卡片上调整这项功能。"}
        ctx = self.runtime.ctx
        access = ctx.get_service("kernel.action_access", required=False) if ctx is not None else None
        if access is None or access.channel() != "manual":
            return {"ok": False, "error_code": "not_authorized", "message": "请在本机的插件卡片上亲自调整使用范围。"}

        title = row.get("title")
        if not title or title == action_id:
            title = f"功能 {list(actions).index(action_id) + 1}"
        name = project.get("name") or "当前作品"
        source = f"（{project['source_label']}）" if project.get("source_label") else ""
        box = QtWidgets.QMessageBox(self)
        box.setWindowTitle("调整功能使用范围")
        box.setTextFormat(QtCore.Qt.PlainText)
        box.setText(f"将「{name}」{source}的「{title}」改为“{PLUGIN_SCOPE_LABELS[scope]}”？")
        box.setInformativeText(
            "收窄范围会先限制后续调用。扩大范围需要重新检查并试用成功，仍受本机授权限制。"
            "本次选择不会自动连接外部助手、发送图片或安装插件。"
        )
        box.setStandardButtons(QtWidgets.QMessageBox.Yes | QtWidgets.QMessageBox.No)
        box.setDefaultButton(QtWidgets.QMessageBox.No)
        signature = self._card_sig(card)
        approved = box.exec_() == QtWidgets.QMessageBox.Yes
        box.deleteLater()
        if not approved:
            return {"ok": False, "error_code": "declined", "message": "已取消调整。"}
        # 确认框的事件循环中可能已切换会话、更新卡片或开始新的任务。
        if (controller is not self.controller or owner != self._session_id() or self._plugin_actions_locked()
                or signature != self._card_sig(controller.cards.get(card_id, {}))):
            return {"ok": False, "error_code": "stale_instance", "message": "会话或作品状态已经改变，请重新确认。"}
        try:
            if not self._same_project_revision(project, self.runtime.projects.summary(pid)):
                return {"ok": False, "error_code": "project_changed", "message": "作品已变化，请核对最新卡片再调整。"}
            result = self.runtime.projects.set_action_scope(
                pid, action_id, scope, baseline=baseline, access=access,
            )
        finally:
            # 写入失败也可能已经收紧了运行中的权限，必须回读实际状态。
            controller.refresh_plugin_card(card_id)
            self._sync_projects(force=True)
        if result.get("ok"):
            self._show_send_hint(result.get("message") or "已保存选择，请重新检查并试用。", "plugin_scope")
        return result

    def _plugin_action(self, card_id: str, action: str) -> Any:
        if self._plugin_actions_locked():
            return {"ok": False, "error_code": "busy", "message": "插件制作任务尚未结束，请稍后再操作。"}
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
                else:
                    self.controller.refresh_plugin_card(card_id)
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
                self.controller.refresh_plugin_card(card_id)
                return {"ok": False, "message": receipt.message or "当前窗口无法安装插件。"}
            if receipt.result.get("ok"):
                self.controller.record_project_result(card_id, installed_version=receipt.result["version"])
            else:
                self.controller.refresh_plugin_card(card_id)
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
                result = self._review_handoff(controller.answer_question(args[0], args[1]))
            elif action in ("cancel_card", "question_cancel"):
                card = controller.cards.get(args[0], {})
                if card.get("kind") == "choice":
                    if card.get("family") == "precondition":
                        result = controller.resolve_precondition(args[0], "skip")
                    else:
                        decision = "decline" if card.get("family") == "conflict" else "end"
                        result = controller.choice_action(args[0], decision)
                else:
                    result = self._review_handoff(controller.decline_question(args[0]))
            elif action == "locate_artifact":
                result = self._locate_artifact(args[0])
            elif action == "plan_action":
                card_id, version, plan_action = args[0], args[1], args[2]
                edits = kwargs.get("edits")
                result = controller.plan_action(card_id, version, plan_action, edits=edits)
            elif action == "plugin_action":
                result = self._plugin_action(args[0], args[1])
            elif action == "plugin_scope":
                result = self._plugin_scope(args[0], args[1], args[2])
            elif action == "skill_action":
                result = controller.skill_action(args[0], args[1], **kwargs)
            elif action == "choice_action":
                choice: Any = args[1] if len(args) > 1 else kwargs.get("choice")
                option = choice.get("option") if isinstance(choice, Mapping) else choice
                if option == "verify_exports":
                    generation = self.runtime.export_generation
                    folder = QtWidgets.QFileDialog.getExistingDirectory(
                        self, "只读核对原导出目录（不会更改当前保存位置）", "")
                    if controller is not self.controller or generation != self.runtime.export_generation:
                        return {"ok":False, "error_code":"revoked", "executed":False}
                    extra = choice.get("text", "") if isinstance(choice, Mapping) else ""
                    result = controller.verify_previous_exports(args[0], folder, extra)
                else:
                    result = controller.choice_action(args[0], choice)
            elif action == "precondition_select":
                card_id = args[0]
                current = getattr(getattr(self.runtime, "config", None), "directory", None) or getattr(self.runtime, "export_dir", None) or ""
                chosen = QtWidgets.QFileDialog.getExistingDirectory(self, "选择导出目录", str(current or ""))
                if chosen:
                    result = controller.resolve_precondition(card_id, "select", path=chosen)
                else:
                    result = controller.resolve_precondition(card_id, "cancel")
                self.refresh_target()
            elif action == "precondition_skip":
                result = controller.resolve_precondition(args[0], "skip")
                self.refresh_target()
            else:
                result = {"ok": False, "error_code": "unknown_action", "action": action}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
        if isinstance(result, Mapping) and result.get("ok") is False:
            code = result.get("error_code", "")
            # The controller opened a chooser and has not settled the tool.
            # Don't leave a stale denial under the composer after a successful save.
            choosing = (code == "not_authorized" and result.get("reason") == "directory_not_selected"
                        and getattr(controller, "_precondition_hold", None))
            if not choosing and code not in ("declined", "plan_declined", "skipped"):
                self._show_send_hint(result.get("message") or "操作未完成。", code)
        elif action in ("precondition_select", "precondition_skip") and getattr(
                self, "_last_hint_code", "") == "invalid_directory":
            self._clear_send_hint()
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
            action.setProperty("i18nSkip", True)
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
        self._reposition_suggest()
        self.suggest.show()
        self.suggest.raise_()

    def _reposition_suggest(self) -> None:
        if not hasattr(self, "suggest") or not hasattr(self, "input"):
            return
        count = self.suggest.count()
        if count <= 0:
            return
        width = min(420, max(220, self.input.width()))
        height = min(200, max(28, count * 26 + 6))
        self.suggest.setFixedSize(width, height)
        anchor = self.input.mapTo(self, QtCore.QPoint(0, 0))
        self.suggest.move(anchor.x(), max(0, anchor.y() - height))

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
        self.tools_toggle.setText(ui("工具调用 ({count})", count=len(entries)) if entries else ui("工具调用"))
        self.tool_empty.setVisible(not entries)
        keys = [id(entry) for entry in entries]
        if self._tool_session_id != session.id or list(self._tool_items) != keys[:len(self._tool_items)]:
            for widget in self._tool_items.values():
                self.tool_layout.removeWidget(widget)
                widget.hide()
                widget.deleteLater()
            self._tool_items.clear()
            self._tool_session_id = session.id
        if self.tool_panel.isHidden():
            return
        for entry in entries[len(self._tool_items):]:
            when = entry.get("time")
            stamp = time.strftime("%H:%M:%S", time.localtime(when)) if when else ""
            origin = "外部 MCP" if entry.get("origin") == "mcp" else "Agent"
            title = f"{stamp} · {origin} · {entry.get('name', '')}  ·  {entry.get('summary', '')}"
            fold = FoldWidget(title, lambda e=entry: self._tool_details(e))
            duration = entry.get("duration")
            if isinstance(duration, (int, float)):
                fold.toggle.setToolTip(f"{title} · {duration:.2f}s")
            self._tool_items[id(entry)] = fold
            self.tool_layout.insertWidget(self.tool_layout.count() - 1, fold)

    @staticmethod
    def _tool_details(entry: Mapping[str, Any]) -> QtWidgets.QWidget:
        detail = {"arguments": entry.get("args", {}), "result": entry.get("result")}
        raw = _mono(json.dumps(detail, ensure_ascii=False, indent=2, default=str))
        result = detail["result"]
        if entry.get("name") != "measure" or not isinstance(result, Mapping) or not result.get("ok"):
            return raw
        drift = result.get("drift_table")
        if not isinstance(drift, Mapping) or drift.get("columns") != [
                "region", "time", "peak", "change", "valid", "sampled"]:
            return raw
        rows = drift.get("rows")
        if (not isinstance(rows, list) or not 1 <= len(rows) <= 32
                or any(not isinstance(row, list) or len(row) != 6 for row in rows)):
            return raw
        panel = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        regions = {str(row[0]) for row in rows}
        title = str(drift.get("title") or result.get("page_id") or "")
        if len(regions) == 1:
            title += f" · {rows[0][0]}"
        caption = QtWidgets.QLabel(panel)
        caption.setTextFormat(QtCore.Qt.PlainText)
        caption.setText(f"{title} · 峰位漂移")
        caption.setWordWrap(True)
        layout.addWidget(caption)
        table = QtWidgets.QTableWidget(len(rows), 5, panel)
        table.setObjectName("agent_drift_table")
        table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        unit = "索引" if drift.get("unit") == "index" else drift.get("unit", "")
        table.setHorizontalHeaderLabels([
            "区域", f"延迟\n{drift.get('time_unit', '')}", f"峰位\n{unit}", f"漂移\n{unit}", "有效帧\n/采集帧"])
        table.setColumnHidden(0, len(regions) == 1)
        for i, row in enumerate(rows):
            for j, value in enumerate([*row[:4], f"{row[4]}/{row[5]}"]):
                text = "—" if value is None else str(value)
                item = QtWidgets.QTableWidgetItem(text)
                item.setToolTip(text)
                if j:
                    item.setTextAlignment(QtCore.Qt.AlignRight | QtCore.Qt.AlignVCenter)
                table.setItem(i, j, item)
        table.resizeColumnsToContents()
        table.resizeRowsToContents()
        table.horizontalHeader().setStretchLastSection(True)
        height = table.horizontalHeader().sizeHint().height() + table.verticalHeader().length()
        table.setFixedHeight(min(268, height + table.horizontalScrollBar().sizeHint().height() + 4))
        layout.addWidget(table)
        help_text = QtWidgets.QLabel("只列实际采样的延迟。— 表示没有有效峰位或缺少有效基准。", panel)
        help_text.setWordWrap(True)
        layout.addWidget(help_text)
        layout.addWidget(raw)
        return panel

    def _reveal_tool_entry(self, entry: Mapping[str, Any]) -> bool:
        self._set_tools_visible(True)
        fold = self._tool_items.get(id(entry))
        if fold is None:
            return False
        fold.set_open(True)
        self.tool_scroll.ensureWidgetVisible(fold)
        return True

    def _toggle_tools(self) -> None:
        self._set_tools_visible(not self.tool_panel.isVisible())

    def _set_tools_visible(self, visible: bool) -> None:
        self.tool_panel.setVisible(bool(visible))
        if visible:
            self.refresh_tool_history()

    # ------------------------------------------------------------------ 发送 / 停止
    def send_message(self, text: Optional[str] = None) -> Dict[str, Any]:
        if self.controller is None:
            return {"ok": False, "error_code": "input_unavailable"}
        content = text if text is not None else self.input.toPlainText()
        if not str(content or "").strip():
            return {"ok": False, "error_code": "invalid_arguments", "message": "消息不能为空。"}
        self._close_suggest()
        try:
            result = self._review_handoff(self.controller.send(str(content)))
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
