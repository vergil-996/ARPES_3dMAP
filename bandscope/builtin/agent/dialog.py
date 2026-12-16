# -*- coding: utf-8 -*-
"""BandScope Agent 对话窗口（2.0 富界面）。

等价覆盖旧 `ui/agent_dialog.py` 的维护者已确认交互口径：
- 发送框上方提供「处理分析 / 插件制作」模式切换，切换即写回会话并持久化；
- 左栏会话列表（新建/切换/重命名/删除/导出/未读标记），右栏工具历史（回执详情）；
- 中间对话流：流式 Markdown 回复、可折叠推理过程、交互卡片（提问/计划/目标/权限/插件/Skill/冲突/恢复）；
- 输入区：Skill 斜杠候选、内置模式芯片、草稿按会话保存与切换恢复；
- 数据源气泡与导出目录选择、外部 MCP 状态面板、窗口/浮标位置记忆与折叠恢复；
- 顶栏多提供商与模型选择、思考强度、并发会话切换；
- 作者模式产出插件后经插件卡/工具链 load_project / reload_project 热加载；
- 统一三档授权（不提供单动作开关）；界面名称为「Agent」。

所有动作只经 ChatController 公开方法与 core.* 服务；不访问宿主私有字段。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

from PyQt5 import QtCore, QtGui, QtWidgets

from . import export as export_module
from .cards import make_card
from .export_dialog import ExportDialog
from .deepseek import ENDPOINT, MODEL
from .widgets import (
    FlowLayout,
    FoldWidget,
    MarkdownLabel,
    MarkdownView,
    PromptEdit,
    WheelLockedComboBox,
    WheelLockedSpinBox,
    fit_text_width,
)

AGENT_DIALOG_OBJECT = "bandscope_agent_panel"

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
    "plan": "先提交可编辑计划卡，批准后再执行。",
    "goal": "记录验收条件并逐项核对证据。",
}
_POLICY_LABELS = {"ask": "每次询问", "auto": "自动授权", "always": "始终允许"}
_GEOMETRY_KEY = "agent/window_geometry"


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


class AgentDialog(QtWidgets.QDialog):
    def __init__(self, runtime: Any, *, controller: Any = None,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.controller = controller if controller is not None else runtime.controller()
        self._updating_sessions = False
        self._updating_modes = False
        self._updating_providers = False
        self._restoring_draft = False
        self._restoring_geometry = False
        self._rendered_signature: Any = None
        self._event_queue: List[Any] = []
        self._runtime_queue: List[Tuple[str, Any]] = []
        self._runtime_dirty = False
        self._secrets: List[str] = []
        self._surface = "window"
        self._collapsing = False
        self._restore_pending_shown = False
        self._suggest_items: List[Tuple[str, str, str, str]] = []
        self._suggest_span: Optional[Tuple[int, int]] = None
        self._chip_widgets: Dict[Tuple[str, str], QtWidgets.QWidget] = {}
        self._chip_signature: Any = None
        self._live_reasoning_fold: Optional[FoldWidget] = None
        self._live_reasoning_view: Optional[MarkdownView] = None
        self._live_assistant_view: Optional[MarkdownView] = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""
        self._selected_sources: set = set()
        self._sources_initialized = False
        self._source_signature: Any = None
        self._mcp_config = ""
        self._mcp_text = "外部 MCP：未启用"
        self._refresh_state = "idle"
        self.setObjectName(AGENT_DIALOG_OBJECT)
        self.setProperty("bandscopeAgentSurface", "dialog")
        self.setWindowTitle("BandScope Agent")
        self.setWindowFlag(QtCore.Qt.WindowMinMaxButtonsHint, True)
        self.resize(1080, 700)
        self._build_ui()
        self._restore_geometry()
        if hasattr(self.controller, "add_listener"):
            self.controller.add_listener(self._on_controller_event)
        if hasattr(self.runtime, "add_listener"):
            try:
                self.runtime.add_listener(self._on_runtime_event)
            except Exception:
                pass
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self._timer.start()
        self.refresh_sessions()
        self._bind_controller(self.controller)
        try:
            self.runtime.set_viewed_session(self._session_id())
        except Exception:
            pass
        self._refresh_sources()
        self.refresh_mcp_status()
        self.refresh_restore()

    # ------------------------------------------------------------------ 界面构建
    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # 顶栏：标题、提供商、模型、思考强度、新会话、导出、外部 MCP。
        top = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("BandScope Agent", self)
        title.setObjectName("agent_window_title")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        top.addWidget(title)
        top.addSpacing(12)
        top.addWidget(QtWidgets.QLabel("模型服务", self))
        self.provider_combo = WheelLockedComboBox(self)
        self.provider_combo.setObjectName("agent_provider_combo")
        self.provider_combo.setMinimumWidth(130)
        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        top.addWidget(self.provider_combo)
        self.refresh_providers_button = QtWidgets.QPushButton("刷新服务", self)
        self.refresh_providers_button.setObjectName("agent_refresh_providers_button")
        self.refresh_providers_button.clicked.connect(self.refresh_providers)
        top.addWidget(self.refresh_providers_button)
        self.model_combo = WheelLockedComboBox(self)
        self.model_combo.setObjectName("agent_model_combo")
        self.model_combo.setEditable(True)
        self.model_combo.setMinimumWidth(150)
        self.model_combo.lineEdit().editingFinished.connect(self._model_changed)
        top.addWidget(self.model_combo)
        top.addWidget(QtWidgets.QLabel("思考强度", self))
        self.effort_combo = WheelLockedComboBox(self)
        self.effort_combo.setObjectName("agent_effort_combo")
        for value in ("off", "low", "medium", "high", "max"):
            self.effort_combo.addItem(value, value)
        self.effort_combo.currentIndexChanged.connect(self._effort_changed)
        top.addWidget(self.effort_combo)
        top.addStretch(1)
        self.new_session_button = QtWidgets.QPushButton("新建会话", self)
        self.new_session_button.setObjectName("agent_new_session_button")
        self.new_session_button.clicked.connect(lambda _checked=False: self.new_session())
        top.addWidget(self.new_session_button)
        self.export_button = QtWidgets.QPushButton("导出会话…", self)
        self.export_button.setObjectName("agent_export_button")
        self.export_button.clicked.connect(lambda _checked=False: self.open_export_dialog(self._session_id()))
        top.addWidget(self.export_button)
        root.addLayout(top)

        # 外部 MCP 状态面板：启用/停用、复制配置、状态与已配对客户端数。
        mcp_row = QtWidgets.QHBoxLayout()
        mcp_label = QtWidgets.QLabel("外部 MCP", self)
        mcp_row.addWidget(mcp_label)
        self.mcp_status_label = QtWidgets.QLabel(self._mcp_text, self)
        self.mcp_status_label.setObjectName("agent_external_mcp_status")
        self.mcp_status_label.setWordWrap(True)
        mcp_row.addWidget(self.mcp_status_label, 1)
        self.mcp_toggle_button = QtWidgets.QPushButton("启用外部 MCP", self)
        self.mcp_toggle_button.setObjectName("agent_external_mcp_toggle")
        self.mcp_toggle_button.clicked.connect(lambda _checked=False: self.toggle_mcp())
        mcp_row.addWidget(self.mcp_toggle_button)
        self.mcp_copy_button = QtWidgets.QPushButton("复制配置", self)
        self.mcp_copy_button.setObjectName("agent_external_mcp_copy")
        self.mcp_copy_button.clicked.connect(lambda _checked=False: self.copy_mcp_config())
        mcp_row.addWidget(self.mcp_copy_button)
        root.addLayout(mcp_row)

        # 主体：左会话列表 / 中对话流 / 右工具历史。
        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, self)
        splitter.setObjectName("agent_main_splitter")

        left = QtWidgets.QWidget(splitter)
        left_layout = QtWidgets.QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_title = QtWidgets.QLabel("会话列表", left)
        left_title.setObjectName("agent_sessions_title")
        left_layout.addWidget(left_title)
        self.session_list = QtWidgets.QListWidget(left)
        self.session_list.setObjectName("agent_session_list")
        self.session_list.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
        self.session_list.customContextMenuRequested.connect(self._session_menu)
        self.session_list.currentItemChanged.connect(self._session_selected)
        left_layout.addWidget(self.session_list, 1)
        left_row = QtWidgets.QHBoxLayout()
        add_button = QtWidgets.QPushButton("＋ 新建", left)
        add_button.setObjectName("agent_session_new")
        add_button.clicked.connect(lambda _checked=False: self.new_session())
        delete_button = QtWidgets.QPushButton("删除", left)
        delete_button.setObjectName("agent_session_delete")
        delete_button.clicked.connect(lambda _checked=False: self.delete_session(self._session_id()))
        left_row.addWidget(add_button)
        left_row.addWidget(delete_button)
        left_layout.addLayout(left_row)

        center = QtWidgets.QWidget(splitter)
        center_layout = QtWidgets.QVBoxLayout(center)
        center_layout.setContentsMargins(0, 0, 0, 0)
        target_row = QtWidgets.QHBoxLayout()
        self.target_label = QtWidgets.QLabel("处理对象：未固定（默认当前焦点页）", center)
        self.target_label.setObjectName("agent_target_label")
        self.target_label.setWordWrap(True)
        target_row.addWidget(self.target_label, 1)
        self.source_bubble = QtWidgets.QPushButton("数据源 · 0 ▾", center)
        self.source_bubble.setObjectName("agent_source_bubble")
        self.source_bubble.clicked.connect(lambda _checked=False: self._open_source_menu())
        target_row.addWidget(self.source_bubble)
        self.directory_button = QtWidgets.QPushButton("导出目录…", center)
        self.directory_button.setObjectName("agent_directory_button")
        self.directory_button.clicked.connect(lambda _checked=False: self._choose_directory())
        target_row.addWidget(self.directory_button)
        center_layout.addLayout(target_row)
        self.restore_bar = QtWidgets.QWidget(center)
        self.restore_bar.setObjectName("agent_restore_bar")
        restore_layout = QtWidgets.QHBoxLayout(self.restore_bar)
        restore_layout.setContentsMargins(0, 0, 0, 0)
        self.restore_label = QtWidgets.QLabel("上次任务尚未完成。", self.restore_bar)
        self.restore_label.setWordWrap(True)
        restore_layout.addWidget(self.restore_label, 1)
        self.restore_continue_button = QtWidgets.QPushButton("继续任务", self.restore_bar)
        self.restore_continue_button.setObjectName("agent_restore_continue")
        self.restore_continue_button.clicked.connect(lambda _checked=False: self._restore_continue())
        restore_layout.addWidget(self.restore_continue_button)
        self.restore_end_button = QtWidgets.QPushButton("结束任务", self.restore_bar)
        self.restore_end_button.setObjectName("agent_restore_end")
        self.restore_end_button.clicked.connect(lambda _checked=False: self._restore_end())
        restore_layout.addWidget(self.restore_end_button)
        self.restore_bar.setVisible(False)
        center_layout.addWidget(self.restore_bar)

        self.feed_scroll = QtWidgets.QScrollArea(center)
        self.feed_scroll.setObjectName("agent_feed_scroll")
        self.feed_scroll.setWidgetResizable(True)
        self.feed = QtWidgets.QWidget()
        self.feed.setObjectName("agent_feed")
        self.feed_layout = QtWidgets.QVBoxLayout(self.feed)
        self.feed_layout.setAlignment(QtCore.Qt.AlignTop)
        self.feed_scroll.setWidget(self.feed)
        center_layout.addWidget(self.feed_scroll, 1)

        right = QtWidgets.QWidget(splitter)
        right_layout = QtWidgets.QVBoxLayout(right)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_title = QtWidgets.QLabel("工具历史", right)
        right_title.setObjectName("agent_tools_title")
        right_layout.addWidget(right_title)
        self.tool_list = QtWidgets.QListWidget(right)
        self.tool_list.setObjectName("agent_tool_history")
        self.tool_list.currentRowChanged.connect(self._tool_selected)
        right_layout.addWidget(self.tool_list, 1)
        self.tool_detail = QtWidgets.QPlainTextEdit(right)
        self.tool_detail.setObjectName("agent_tool_detail")
        self.tool_detail.setReadOnly(True)
        self.tool_detail.setMaximumHeight(180)
        right_layout.addWidget(self.tool_detail)
        splitter.addWidget(left)
        splitter.addWidget(center)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([220, 620, 240])
        root.addWidget(splitter, 1)

        # 发送框上方：工作模式切换（处理分析 / 插件制作）与内置模式/状态。
        mode_row = QtWidgets.QHBoxLayout()
        mode_label = QtWidgets.QLabel("模式", self)
        mode_row.addWidget(mode_label)
        self.mode_group = QtWidgets.QButtonGroup(self)
        self.mode_group.setExclusive(True)
        self.mode_analysis_button = QtWidgets.QPushButton("处理分析", self)
        self.mode_analysis_button.setObjectName("agent_mode_analysis")
        self.mode_analysis_button.setCheckable(True)
        self.mode_authoring_button = QtWidgets.QPushButton("插件制作", self)
        self.mode_authoring_button.setObjectName("agent_mode_authoring")
        self.mode_authoring_button.setCheckable(True)
        self.mode_group.addButton(self.mode_analysis_button)
        self.mode_group.addButton(self.mode_authoring_button)
        self.mode_analysis_button.clicked.connect(lambda _checked=False: self.set_mode("analysis"))
        self.mode_authoring_button.clicked.connect(lambda _checked=False: self.set_mode("authoring"))
        mode_row.addWidget(self.mode_analysis_button)
        mode_row.addWidget(self.mode_authoring_button)
        mode_row.addSpacing(12)
        mode_row.addWidget(QtWidgets.QLabel("内置", self))
        self.builtin_combo = WheelLockedComboBox(self)
        self.builtin_combo.setObjectName("agent_builtin_combo")
        self.builtin_combo.addItem("无", None)
        self.builtin_combo.addItem("计划模式", "plan")
        self.builtin_combo.addItem("目标模式", "goal")
        self.builtin_combo.currentIndexChanged.connect(self._builtin_changed)
        mode_row.addWidget(self.builtin_combo)
        mode_row.addStretch(1)
        self.status_label = QtWidgets.QLabel("", self)
        self.status_label.setObjectName("agent_status_label")
        mode_row.addWidget(self.status_label)
        root.addLayout(mode_row)

        # 内置模式/Skill 芯片行（位于输入框上方）。
        self.chips_row = QtWidgets.QWidget(self)
        self.chips_row.setObjectName("agent_chips_row")
        self.chips_layout = FlowLayout(self.chips_row, margin=0, h_spacing=6, v_spacing=4)
        self.chips_row.setVisible(False)
        root.addWidget(self.chips_row)

        # 输入与发送/停止。
        input_row = QtWidgets.QHBoxLayout()
        self.input = PromptEdit(self)
        self.input.setObjectName("agent_input")
        self.input.setPlaceholderText("输入消息。Enter 发送，Shift+Enter 换行；输入 / 选择 Skill 或内置模式。")
        self.input.setMaximumHeight(92)
        self.input.submitted.connect(self.send_message)
        self.input.textChanged.connect(self._draft_changed)
        self.input.cursorPositionChanged.connect(self._update_suggest)
        self.input.compositionChanged.connect(lambda _c: self._update_suggest())
        self.input.key_handler = self._prompt_key
        self.input.installEventFilter(self)
        input_row.addWidget(self.input, 1)
        buttons = QtWidgets.QVBoxLayout()
        self.send_button = QtWidgets.QPushButton("发送", self)
        self.send_button.setObjectName("agent_send_button")
        self.send_button.clicked.connect(lambda _checked=False: self.send_message())
        self.stop_button = QtWidgets.QPushButton("停止", self)
        self.stop_button.setObjectName("agent_stop_button")
        self.stop_button.clicked.connect(lambda _checked=False: self.stop_current())
        buttons.addWidget(self.send_button)
        buttons.addWidget(self.stop_button)
        input_row.addLayout(buttons)
        root.addLayout(input_row)

        # Skill 斜杠候选浮层。
        self.suggest = QtWidgets.QListWidget(self)
        self.suggest.setObjectName("agent_slash_suggest")
        self.suggest.setVisible(False)
        self.suggest.itemClicked.connect(self._suggest_clicked)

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
                self.resize(min(1080, max(820, available - 80)), 700)
            except Exception:
                self.resize(1080, 700)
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
            if event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and not (
                event.modifiers() & QtCore.Qt.ShiftModifier
            ):
                if self._suggest_open():
                    return False
                self.send_message()
                return True
        return super().eventFilter(watched, event)

    def _on_controller_event(self, topic: str, payload: Mapping[str, Any]) -> None:
        self._event_queue.append((str(topic), dict(payload or {})))

    def _on_runtime_event(self, topic: str, payload: Any) -> None:
        self._runtime_queue.append((str(topic), dict(payload) if isinstance(payload, Mapping) else payload))
        self._runtime_dirty = True

    def _tick(self) -> None:
        controller = self.controller
        if controller is None:
            return
        try:
            controller.tick()
        except Exception:
            pass
        dirty = False
        while self._event_queue:
            topic, payload = self._event_queue.pop(0)
            if topic.endswith(".delta") or topic == "delta":
                self._apply_delta(payload)
                continue
            dirty = True
        while self._runtime_queue:
            topic, payload = self._runtime_queue.pop(0)
            if topic in ("builtin.agent.unread", "builtin.agent.state",
                         "builtin.agent.entry", "builtin.agent.turn_finished"):
                dirty = True
        if dirty or self._runtime_dirty:
            self._runtime_dirty = False
            self.refresh_sessions()
            self.refresh_restore()
        signature = self._signature()
        if signature != self._rendered_signature:
            self.refresh_all()

    def _signature(self) -> Any:
        try:
            session = self.controller.session
            cards = tuple((card_id, self.controller.cards.get(card_id, {}).get("status"))
                          for card_id in self.controller._card_order)
            return (len(session.entries), self.controller.state, cards,
                    session.work_mode, session.title, len(self.tool_list),
                    bool(getattr(self.controller, "_restorable_pending", False)))
        except Exception:
            return None

    def changeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        try:
            super().changeEvent(event)
        except Exception:
            pass
        if event.type() == QtCore.QEvent.WindowStateChange and self.isMinimized() and not self._collapsing:
            QtCore.QTimer.singleShot(0, self._collapse_if_minimized)

    def _collapse_if_minimized(self) -> None:
        if self.isMinimized():
            self.collapse()

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._save_draft()
        self._save_geometry()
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
        if self._surface != "window":
            self._surface = "window"
            self._sync_pet_wanted(False)
        if not self._timer.isActive():
            self._timer.start()
        try:
            self.runtime.set_viewed_session(self._session_id())
            self.runtime.clear_unread(self._session_id())
        except Exception:
            pass
        self.refresh_sessions()
        self.refresh_restore()

    # ------------------------------------------------------------------ 折叠/表面状态
    def surface(self) -> str:
        return self._surface

    def _sync_pet_wanted(self, wanted: bool) -> None:
        for label in list(getattr(self.runtime, "_pet_labels", []) or []):
            setter = getattr(label, "set_wanted", None)
            if callable(setter):
                try:
                    setter(bool(wanted))
                except Exception:
                    pass

    def activity(self) -> Tuple[str, str]:
        controller = self.controller
        if controller is None:
            return "idle", "空闲"
        state = str(getattr(controller, "state", "idle") or "idle")
        detail = _STATE_LABELS.get(state, state)
        if state in ("waiting_permission", "waiting_question", "waiting_plan"):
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

    def collapse(self) -> None:
        if self._collapsing:
            return
        self._collapsing = True
        try:
            self._save_draft()
            self.hide()
            self.setWindowState(QtCore.Qt.WindowNoState)
        finally:
            self._collapsing = False
        self._surface = "pet"
        self._sync_pet_wanted(True)

    def expand(self, *, locate: bool = True) -> None:
        self._surface = "window"
        self._sync_pet_wanted(False)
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
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.refresh_sessions()
        self.refresh_restore()
        self.refresh_all()
        try:
            self.runtime.set_viewed_session(self._session_id())
        except Exception:
            pass

    def hide_pet(self) -> None:
        self._surface = "hidden"
        self._sync_pet_wanted(False)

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
        if self._restoring_draft:
            pass
        if self.controller is not None and self.controller is not controller and hasattr(self.controller, "remove_listener"):
            try:
                self.controller.remove_listener(self._on_controller_event)
            except Exception:
                pass
        self.controller = controller
        if hasattr(controller, "add_listener"):
            controller.add_listener(self._on_controller_event)
        session = controller.session
        self._updating_modes = True
        if session.work_mode == "authoring":
            self.mode_authoring_button.setChecked(True)
        else:
            self.mode_analysis_button.setChecked(True)
        self._updating_modes = False
        index = self.builtin_combo.findData(getattr(controller, "builtin", None))
        if index >= 0:
            self.builtin_combo.blockSignals(True)
            self.builtin_combo.setCurrentIndex(index)
            self.builtin_combo.blockSignals(False)
        effort_index = self.effort_combo.findData(getattr(controller, "effort", "max"))
        if effort_index >= 0:
            self.effort_combo.blockSignals(True)
            self.effort_combo.setCurrentIndex(effort_index)
            self.effort_combo.blockSignals(False)
        self._restore_draft(self._session_id())
        self._sync_chips()
        self._rendered_signature = None
        self.refresh_all()
        self.refresh_restore()

    def set_mode(self, mode: str) -> Dict[str, Any]:
        if self._updating_modes or self.controller is None:
            return {"ok": False}
        result = self.controller.set_work_mode(mode)
        if result.get("ok"):
            self._updating_modes = True
            if mode == "authoring":
                self.mode_authoring_button.setChecked(True)
            else:
                self.mode_analysis_button.setChecked(True)
            self._updating_modes = False
            self.refresh_sessions()
            self.refresh_status()
        return result

    def _builtin_changed(self, _index: int) -> None:
        if self.controller is not None:
            self.controller.set_builtin(self.builtin_combo.currentData())
            self._sync_chips()
            self.refresh_status()

    def _effort_changed(self, _index: int) -> None:
        if self.controller is not None:
            self.controller.set_effort(self.effort_combo.currentData())

    def _provider_changed(self, _index: int) -> None:
        if self._updating_providers:
            return
        provider_id = self.provider_combo.currentData()
        if not provider_id:
            return
        config = getattr(self.runtime, "config", None)
        if config is None:
            return
        try:
            config.set_active(str(provider_id))
        except Exception:
            pass
        self._populate_models()

    def _model_changed(self) -> None:
        model = self.model_combo.currentText().strip()
        config = getattr(self.runtime, "config", None)
        if config is not None and model:
            try:
                config.set_model(model)
            except Exception:
                pass

    # ------------------------------------------------------------------ 刷新
    def refresh_all(self) -> None:
        self.refresh_status()
        self.refresh_feed()
        self.refresh_tool_history()
        self.refresh_target()
        self._sync_chips()
        self.refresh_restore()

    def refresh_restore(self) -> None:
        controller = self.controller
        pending = bool(getattr(controller, "_restorable_pending", False)) if controller is not None else False
        if pending:
            diffs = list(getattr(controller, "_restore_differences", []) or [])
            task = getattr(controller, "task", None)
            goal = str(getattr(task, "goal", "") or "") if task is not None else ""
            text = "上次任务尚未完成"
            if goal:
                text += "：" + goal[:80]
            if diffs:
                text += "（需核对差异：" + "；".join(diffs[:4]) + "）"
            self.restore_label.setText(text)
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

    def refresh_status(self) -> None:
        controller = self.controller
        if controller is None:
            return
        session = controller.session
        state = _STATE_LABELS.get(controller.state, controller.state)
        mode = _MODE_LABELS.get(session.work_mode, session.work_mode)
        level = self.runtime.auth.level_value() if hasattr(self.runtime, "auth") else ""
        self.status_label.setText(f"{mode} · {state} · 授权 {level}")
        busy = controller.state != "idle"
        self.stop_button.setEnabled(busy)
        self.send_button.setEnabled(not busy or controller.state in ("error",))
        self._refresh_state = str(controller.state or "idle")
        self.refresh_target()

    def refresh_target(self) -> None:
        controller = self.controller
        if controller is None:
            return
        target = getattr(controller.session, "target", None)
        if isinstance(target, Mapping):
            alias = target.get("sample_alias") or target.get("source_alias") or target.get("source_id") or ""
            title = target.get("page_title") or target.get("page_id") or ""
            self.target_label.setText(f"处理对象：{alias} / {title}")
        else:
            self.target_label.setText("处理对象：未固定（默认当前焦点页）")
        directory = getattr(getattr(self.runtime, "config", None), "directory", None) or getattr(self.runtime, "export_dir", None)
        if directory:
            self.directory_button.setToolTip("当前导出目录：" + str(directory))
            self.directory_button.setText("导出目录：" + fit_text_width(str(directory), 160))
        else:
            self.directory_button.setToolTip("尚未授权导出目录")
            self.directory_button.setText("导出目录…")

    def refresh_providers(self) -> None:
        config = getattr(self.runtime, "config", None)
        if config is None:
            return
        try:
            config.reload(emit=False)
        except Exception:
            pass
        providers = list(getattr(config, "providers", []) or [])
        self._updating_providers = True
        self.provider_combo.clear()
        for provider in providers:
            active = "（当前）" if provider.id == config.active_id else ""
            self.provider_combo.addItem(f"{provider.name}{active}", provider.id)
        if getattr(config, "unavailable", False):
            self.provider_combo.addItem("凭据管理器不可用", None)
        elif not providers:
            self.provider_combo.addItem("未配置模型服务（请在设置中配置）", None)
        active_index = self.provider_combo.findData(config.active_id)
        if active_index >= 0:
            self.provider_combo.setCurrentIndex(active_index)
        self._updating_providers = False
        self._populate_models()

    def _populate_models(self) -> None:
        config = getattr(self.runtime, "config", None)
        if config is None:
            return
        provider = config.active() if hasattr(config, "active") else None
        current = getattr(provider, "model", "") if provider is not None else ""
        known = list((getattr(config, "models", {}) or {}).get(getattr(provider, "id", ""), []) or [])
        if current and current not in known:
            known.insert(0, current)
        if not known:
            known = [MODEL]
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for model in known:
            self.model_combo.addItem(model)
        self.model_combo.setCurrentText(current or known[0])
        self.model_combo.blockSignals(False)

    # ------------------------------------------------------------------ 会话列表
    def refresh_sessions(self) -> None:
        self._updating_sessions = True
        self.session_list.clear()
        active_id = self._session_id()
        items = list(self.runtime.list_sessions_summary() or [])
        for item in items:
            session_id = str(item.get("session_id") or "")
            title = str(item.get("title") or "新对话")
            mode = _MODE_LABELS.get(str(item.get("work_mode") or "analysis"), "")
            unread = bool(item.get("unread"))
            state = str(item.get("state") or "")
            unfinished = bool(item.get("has_task"))
            label = ("● " if unread else "") + title
            if unfinished:
                label += "（未完成）"
            label += f" · {mode}"
            if session_id == active_id:
                label += "（当前）"
            row = QtWidgets.QListWidgetItem(label)
            row.setData(QtCore.Qt.UserRole, session_id)
            row.setData(QtCore.Qt.UserRole + 1, unread)
            updated = item.get("updated")
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(float(updated))) if isinstance(updated, (int, float)) else ""
            tip = [stamp] if stamp else []
            if state:
                tip.append("状态：" + _STATE_LABELS.get(state, state))
            if unread:
                tip.append("有新消息")
            if unfinished:
                tip.append("未完成任务")
            row.setToolTip(" · ".join(tip) if tip else f"会话 {session_id}")
            self.session_list.addItem(row)
            if session_id == active_id:
                self.session_list.setCurrentItem(row)
        self._updating_sessions = False

    def _session_selected(self, current: Any, _previous: Any) -> None:
        if self._updating_sessions or current is None:
            return
        session_id = str(current.data(QtCore.Qt.UserRole) or "")
        if not session_id or session_id == self._session_id():
            return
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
        self.refresh_sessions()
        self.refresh_restore()

    def _select_session(self, session_id: str) -> bool:
        for row in range(self.session_list.count()):
            item = self.session_list.item(row)
            if str(item.data(QtCore.Qt.UserRole) or "") == str(session_id):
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

    def new_session(self, *, title: str = "新对话", work_mode: Optional[str] = None) -> Any:
        self._save_draft()
        mode = work_mode or (self.controller.session.work_mode if self.controller is not None else "analysis")
        session = self.runtime.create_session(title, work_mode=mode, activate=True)
        try:
            self.runtime.set_viewed_session(session.id)
        except Exception:
            pass
        self._bind_controller(self.runtime.controller(session.id))
        self.refresh_sessions()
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
        if self.controller is None or self._session_id() != active.id:
            self._bind_controller(self.runtime.controller(active.id))
        self.refresh_sessions()
        return bool(exists)

    def _session_menu(self, pos: Any) -> None:
        item = self.session_list.itemAt(pos)
        session_id = self._session_at(item) or self._session_id()
        if not session_id:
            return
        menu = QtWidgets.QMenu(self)
        new_action = menu.addAction("新建会话")
        rename_action = menu.addAction("重命名…")
        export_action = menu.addAction("导出会话…")
        summary = self.runtime.session_summary(session_id) or {}
        unread = bool(summary.get("unread"))
        mark_unread_action = menu.addAction("标记未读")
        mark_unread_action.setEnabled(not unread)
        mark_read_action = menu.addAction("标记已读")
        mark_read_action.setEnabled(bool(unread))
        menu.addSeparator()
        delete_action = menu.addAction("删除会话")
        chosen = menu.exec_(self.session_list.mapToGlobal(pos))
        if chosen is new_action:
            self.new_session()
        elif chosen is rename_action:
            session = self._session_by_id(session_id)
            text, ok = QtWidgets.QInputDialog.getText(self, "重命名会话", "标题", text=getattr(session, "title", ""))
            if ok:
                self.rename_session(session_id, text)
        elif chosen is delete_action:
            self.delete_session(session_id)
        elif chosen is export_action:
            self.open_export_dialog(session_id)
        elif chosen is mark_unread_action:
            self.runtime.mark_unread(session_id)
            self.refresh_sessions()
        elif chosen is mark_read_action:
            self.runtime.clear_unread(session_id)
            self.refresh_sessions()

    def open_export_dialog(self, session_id: Optional[str] = None) -> ExportDialog:
        session = self._session_by_id(session_id or self._session_id()) or self.runtime.active_session()
        secrets = self._collect_secrets()
        dialog = ExportDialog(session, secrets=secrets, parent=self)
        dialog.show()
        return dialog

    def _collect_secrets(self) -> List[str]:
        secrets: List[str] = []
        config = getattr(self.runtime, "config", None)
        if config is None:
            return secrets
        for provider in list(getattr(config, "providers", []) or []):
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
        for key in ("alias", "label", "name", "title"):
            value = getattr(source, key, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        source_id = str(getattr(source, "source_id", "") or "")
        return source_id[:8] if source_id else "数据源"

    def _refresh_sources(self) -> None:
        sources = []
        workspace = getattr(self.runtime, "workspace", None)
        if workspace is not None:
            try:
                sources = list(workspace.list_sources() or ())
            except Exception:
                sources = []
        ids = [str(getattr(item, "source_id", "") or "") for item in sources]
        try:
            selected = set(self.runtime.selected_sources(self._session_id()) or ())
        except Exception:
            selected = set(ids)
        if not self._sources_initialized:
            self._selected_sources = set(selected) or set(ids)
            self._sources_initialized = True
        else:
            self._selected_sources = {item for item in self._selected_sources if item in ids} | (set(selected) & set(ids))
        self._source_objects = {str(getattr(item, "source_id", "") or ""): item for item in sources}
        self._source_order = ids
        signature = (tuple(ids), tuple(sorted(self._selected_sources)))
        if signature == self._source_signature:
            return
        self._source_signature = signature
        count = len(self._selected_sources) if self._selected_sources else len(ids)
        self.source_bubble.setText(f"数据源 · {count} ▾")
        names = [self._source_label(self._source_objects[item]) for item in ids if item in self._selected_sources]
        if names:
            self.source_bubble.setToolTip("已选数据源：" + "、".join(names))
        elif count:
            self.source_bubble.setToolTip(f"数据源（已选 {count} 个）")
        else:
            self.source_bubble.setToolTip("选择 Agent 可以访问的数据源")

    def _source_menu(self) -> QtWidgets.QMenu:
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
            action.toggled.connect(lambda on, sid=source_id: self.toggle_source(sid, on))
        menu.addSeparator()
        refresh = menu.addAction("刷新列表")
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

    # ------------------------------------------------------------------ 对话流
    def _clear_feed(self) -> None:
        while self.feed_layout.count():
            item = self.feed_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._live_reasoning_fold = None
        self._live_reasoning_view = None
        self._live_assistant_view = None
        self._live_reasoning_text = ""
        self._live_assistant_text = ""

    def _ensure_live_widgets(self) -> None:
        if self._live_reasoning_fold is None:
            self._live_reasoning_view = MarkdownView(self.feed)
            self._live_reasoning_view.setObjectName("agent_streaming_reasoning")
            self._live_reasoning_fold = FoldWidget("思考过程", self._live_reasoning_view, self.feed, opened=True)
            self._live_reasoning_fold.setObjectName("agent_live_reasoning_fold")
            self._live_reasoning_fold.setVisible(False)
            self.feed_layout.addWidget(self._live_reasoning_fold)
        if self._live_assistant_view is None:
            self._live_assistant_view = MarkdownView(self.feed)
            self._live_assistant_view.setObjectName("agent_streaming_assistant")
            self.feed_layout.addWidget(self._live_assistant_view)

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
        bar = self.feed_scroll.verticalScrollBar()
        try:
            bar.setValue(bar.maximum())
        except Exception:
            pass

    def refresh_feed(self) -> None:
        if self.controller is None:
            return
        self._clear_feed()
        session = self.controller.session
        card_kinds = {"question", "plan", "goal", "plugin", "skill", "choice", "permission"}
        for entry in session.entries:
            kind = entry.get("kind")
            if kind in card_kinds:
                continue
            if kind == "user":
                label = QtWidgets.QLabel("你：" + str(entry.get("text") or ""), self.feed)
                label.setObjectName("agent_message_user")
                label.setWordWrap(True)
                label.setStyleSheet("background: palette(highlight); color: palette(highlightedText); padding: 6px; border-radius: 6px;")
                self.feed_layout.addWidget(label)
            elif kind == "assistant":
                label = MarkdownLabel(self.feed)
                label.setObjectName("agent_message_assistant")
                label.set_text(str(entry.get("text") or ""))
                label.setStyleSheet("padding: 6px;")
                self.feed_layout.addWidget(label)
            elif kind == "reasoning":
                body = MarkdownView(self.feed)
                body.setObjectName("agent_message_reasoning_body")
                body.set_text(str(entry.get("text") or ""))
                fold = FoldWidget("思考过程", body, self.feed, opened=False)
                fold.setObjectName("agent_message_reasoning")
                self.feed_layout.addWidget(fold)
            elif kind == "notice":
                wrap = QtWidgets.QWidget(self.feed)
                wrap_layout = QtWidgets.QVBoxLayout(wrap)
                wrap_layout.setContentsMargins(0, 0, 0, 0)
                label = QtWidgets.QLabel(str(entry.get("text") or ""), wrap)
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
                self.feed_layout.addWidget(wrap)
            elif kind == "approval":
                status = "已批准" if entry.get("approved") else "已拒绝"
                label = QtWidgets.QLabel(f"[{status}] {entry.get('name', '')}", self.feed)
                label.setObjectName("agent_approval_line")
                self.feed_layout.addWidget(label)
            elif kind == "tool":
                label = QtWidgets.QLabel(
                    f"[工具] {entry.get('name', '')} · {entry.get('summary') or ('成功' if (entry.get('result') or {}).get('ok') else '失败')}",
                    self.feed,
                )
                label.setObjectName("agent_feed_tool")
                label.setWordWrap(True)
                self.feed_layout.addWidget(label)
        for card_id in self.controller._card_order:
            card = self.controller.cards.get(card_id)
            if card is None:
                continue
            widget = make_card(card, self._dispatch, parent=self.feed)
            self.feed_layout.addWidget(widget)
        self.feed_layout.addStretch(1)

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

    def _dispatch(self, action: str, *args: Any, **kwargs: Any) -> Any:
        controller = self.controller
        if controller is None:
            return None
        result: Any = None
        try:
            if action == "permission_approve":
                result = controller.approve_permission(args[0])
            elif action == "permission_decline":
                result = controller.decline_permission(args[0])
            elif action == "question_answer":
                result = controller.answer_question(args[0], args[1])
            elif action == "question_cancel":
                result = controller.decline_question(args[0])
            elif action == "plan_action":
                card_id, version, plan_action = args[0], args[1], args[2]
                edits = kwargs.get("edits")
                result = controller.plan_action(card_id, version, plan_action, edits=edits)
            elif action == "plugin_action":
                result = controller.plugin_action(args[0], args[1])
            elif action == "skill_action":
                result = controller.skill_action(args[0], args[1], **kwargs)
            elif action == "choice_action":
                choice: Any = args[1] if len(args) > 1 else kwargs.get("choice")
                result = controller.choice_action(args[0], choice)
            else:
                result = {"ok": False, "error_code": "unknown_action", "action": action}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
        self._rendered_signature = None
        self.refresh_all()
        return result

    # ------------------------------------------------------------------ 进度条：芯片与斜杠候选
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
        for skill in self._skill_items():
            skill_names[str(getattr(skill, "id", ""))] = str(getattr(skill, "name", ""))
        specs: List[Tuple[Tuple[str, str], str, str]] = []
        if builtin in _BUILTIN_LABELS:
            specs.append((("builtin", builtin), _BUILTIN_LABELS[builtin], builtin))
        for skill_id in skills:
            name = skill_names.get(skill_id, skill_id)
            specs.append((("skill", skill_id), name, skill_id))
        signature = tuple(specs)
        if signature == self._chip_signature:
            return
        self._chip_signature = signature
        while self.chips_layout.count():
            item = self.chips_layout.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self._chip_widgets = {}
        for key, label, value in specs:
            chip = QtWidgets.QPushButton(label + "  ×", self.chips_row)
            chip.setObjectName("agent_chip_" + key[0])
            chip.setProperty("chipKind", key[0])
            chip.setProperty("chipValue", value)
            chip.setFlat(True)
            if key[0] == "builtin":
                chip.clicked.connect(lambda _checked=False, v=value: self._close_builtin_chip(v))
            else:
                chip.clicked.connect(lambda _checked=False, v=value: self._close_skill_chip(v))
            self.chips_layout.addWidget(chip)
            self._chip_widgets[key] = chip
        self.chips_row.setVisible(bool(specs))
        height = self.chips_layout.heightForWidth(max(200, self.width())) if specs else 0
        self.chips_row.setFixedHeight(max(28, height) if specs else 0)

    def _close_builtin_chip(self, value: str) -> None:
        if self.controller is not None:
            self.controller.set_builtin(None)
            index = self.builtin_combo.findData(None)
            if index >= 0:
                self.builtin_combo.blockSignals(True)
                self.builtin_combo.setCurrentIndex(index)
                self.builtin_combo.blockSignals(False)
            self._sync_chips()
            self.refresh_status()

    def _close_skill_chip(self, skill_id: str) -> None:
        if self.controller is not None:
            ids = [item for item in (self.controller.skills or []) if item != skill_id]
            self.controller.set_skills(ids)
            self._sync_chips()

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
            if not (previous.isspace() or ord(previous) > 127):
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
        if self.input.is_composing():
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
        kind, value, _name, _summary = self._suggest_items[index]
        span = self._suggest_span
        if span is not None:
            cursor = self.input.textCursor()
            cursor.setPosition(span[0])
            cursor.setPosition(span[1], QtGui.QTextCursor.KeepAnchor)
            cursor.removeSelectedText()
            self.input.setTextCursor(cursor)
        self._close_suggest()
        if kind == "builtin":
            self.controller.set_builtin(value)
            self.builtin_combo.blockSignals(True)
            idx = self.builtin_combo.findData(value)
            if idx >= 0:
                self.builtin_combo.setCurrentIndex(idx)
            self.builtin_combo.blockSignals(False)
        elif kind == "skill":
            ids = list(self.controller.skills or [])
            if value in ids:
                ids = [item for item in ids if item != value]
            else:
                ids.append(value)
            self.controller.set_skills(ids)
        self._sync_chips()
        self.refresh_status()
        return True

    # ------------------------------------------------------------------ 工具历史
    def refresh_tool_history(self) -> None:
        if self.controller is None:
            return
        self.tool_list.blockSignals(True)
        self.tool_list.clear()
        self._tool_entries: List[Dict[str, Any]] = []
        for entry in self.controller.session.entries:
            if entry.get("kind") != "tool":
                continue
            result = entry.get("result") or {}
            ok = bool(result.get("ok"))
            stamp = entry.get("time")
            if isinstance(stamp, (int, float)):
                stamp_text = time.strftime("%H:%M:%S", time.localtime(stamp))
            else:
                stamp_text = "--:--:--"
            summary = str(entry.get("summary") or "")
            row = QtWidgets.QListWidgetItem(f"{stamp_text} {'✓' if ok else '✗'} {entry.get('name', '')} {summary}"[:200])
            row.setData(QtCore.Qt.UserRole, len(self._tool_entries))
            self.tool_list.addItem(row)
            self._tool_entries.append(dict(entry))
        self.tool_list.blockSignals(False)
        if self._tool_entries:
            self.tool_list.setCurrentRow(len(self._tool_entries) - 1)
        else:
            self.tool_detail.clear()

    def _tool_selected(self, row: int) -> None:
        entries = getattr(self, "_tool_entries", [])
        if not 0 <= row < len(entries):
            return
        entry = entries[row]
        try:
            detail = json.dumps(
                {"name": entry.get("name"), "args": entry.get("args"), "result": entry.get("result"),
                 "summary": entry.get("summary"), "call_id": entry.get("call_id")},
                ensure_ascii=False, indent=2,
            )
        except Exception:
            detail = str(entry)
        self.tool_detail.setPlainText(detail[:8000])

    # ------------------------------------------------------------------ 发送/停止
    def send_message(self, text: Optional[str] = None) -> Dict[str, Any]:
        if self.controller is None:
            return {"ok": False, "error_code": "input_unavailable"}
        content = text if text is not None else self.input.toPlainText()
        if not str(content or "").strip():
            return {"ok": False, "error_code": "invalid_arguments", "message": "消息不能为空。"}
        self._close_suggest()
        result = self.controller.send(str(content))
        if result.get("ok") and text is None:
            self.input.clear()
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


def create_agent_panel(runtime: Any) -> AgentDialog:
    return AgentDialog(runtime)


__all__ = ["AgentDialog", "create_agent_panel", "AGENT_DIALOG_OBJECT"]
