# -*- coding: utf-8 -*-
"""BandScope Agent 对话窗口（2.0 富界面）。

等价覆盖旧 `ui/agent_dialog.py` 的维护者已确认交互口径：
- 发送框上方提供「处理分析 / 插件制作」模式切换，切换即写回会话并持久化；
- 左栏会话列表（新建/切换/重命名/删除/导出），右栏工具历史（可查看回执详情）；
- 中间对话流与交互卡片（提问/计划/目标/权限/插件/Skill/路径选择）；
- 顶栏多提供商与模型选择、思考强度、并发会话切换；
- 作者模式产出插件后经插件卡/工具链 load_project / reload_project 热加载；
- 统一三档授权（不提供单动作开关）；界面名称为「Agent」。

所有动作只经 ChatController 公开方法与 core.* 服务；不访问宿主私有字段。
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Mapping, Optional

from PyQt5 import QtCore, QtWidgets

from . import export as export_module
from .cards import make_card
from .export_dialog import ExportDialog
from .deepseek import ENDPOINT, MODEL

AGENT_DIALOG_OBJECT = "bandscope_agent_panel"

_STATE_LABELS = {
    "idle": "空闲",
    "running": "思考/执行中",
    "waiting_permission": "等待操作许可",
    "waiting_question": "等待回答",
    "waiting_plan": "等待计划确认",
    "paused": "已暂停",
    "error": "需要检查",
}
_MODE_LABELS = {"analysis": "处理分析", "authoring": "插件制作"}


class AgentDialog(QtWidgets.QDialog):
    def __init__(self, runtime: Any, *, controller: Any = None,
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.runtime = runtime
        self.controller = controller if controller is not None else runtime.controller()
        self._updating_sessions = False
        self._updating_modes = False
        self._updating_providers = False
        self._rendered_signature: Any = None
        self._event_queue: List[Any] = []
        self._secrets: List[str] = []
        self.setObjectName(AGENT_DIALOG_OBJECT)
        self.setProperty("bandscopeAgentSurface", "dialog")
        self.setWindowTitle("BandScope Agent")
        self.resize(1080, 700)
        self._build_ui()
        if hasattr(self.controller, "add_listener"):
            self.controller.add_listener(self._on_controller_event)
        self._timer = QtCore.QTimer(self)
        self._timer.setInterval(40)
        self._timer.timeout.connect(self._tick)
        self.refresh_sessions()
        self._bind_controller(self.controller)
        self._timer.start()

    # ------------------------------------------------------------------ 界面构建
    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        # 顶栏：标题、提供商、模型、思考强度、新会话、导出。
        top = QtWidgets.QHBoxLayout()
        title = QtWidgets.QLabel("BandScope Agent", self)
        title.setObjectName("agent_window_title")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        top.addWidget(title)
        top.addSpacing(12)
        top.addWidget(QtWidgets.QLabel("模型服务", self))
        self.provider_combo = QtWidgets.QComboBox(self)
        self.provider_combo.setObjectName("agent_provider_combo")
        self.provider_combo.setMinimumWidth(130)
        self.provider_combo.currentIndexChanged.connect(self._provider_changed)
        top.addWidget(self.provider_combo)
        self.refresh_providers_button = QtWidgets.QPushButton("刷新服务", self)
        self.refresh_providers_button.setObjectName("agent_refresh_providers_button")
        self.refresh_providers_button.clicked.connect(self.refresh_providers)
        top.addWidget(self.refresh_providers_button)
        self.model_combo = QtWidgets.QComboBox(self)
        self.model_combo.setObjectName("agent_model_combo")
        self.model_combo.setEditable(True)
        self.model_combo.setMinimumWidth(150)
        self.model_combo.lineEdit().editingFinished.connect(self._model_changed)
        top.addWidget(self.model_combo)
        top.addWidget(QtWidgets.QLabel("思考强度", self))
        self.effort_combo = QtWidgets.QComboBox(self)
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
        self.target_label = QtWidgets.QLabel("处理对象：未固定（默认当前焦点页）", center)
        self.target_label.setObjectName("agent_target_label")
        self.target_label.setWordWrap(True)
        center_layout.addWidget(self.target_label)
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

        # 发送框上方：工作模式切换（处理分析 / 插件制作）与内置模式/目标。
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
        self.builtin_combo = QtWidgets.QComboBox(self)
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

        # 输入与发送/停止。
        input_row = QtWidgets.QHBoxLayout()
        self.input = QtWidgets.QPlainTextEdit(self)
        self.input.setObjectName("agent_input")
        self.input.setPlaceholderText("输入消息。Enter 发送，Shift+Enter 换行。")
        self.input.setMaximumHeight(92)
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

    # ------------------------------------------------------------------ 事件与轮询
    def eventFilter(self, watched: Any, event: Any) -> bool:  # noqa: N802 - Qt API
        if watched is self.input and event.type() == QtCore.QEvent.KeyPress:
            if event.key() in (QtCore.Qt.Key_Return, QtCore.Qt.Key_Enter) and not (
                event.modifiers() & QtCore.Qt.ShiftModifier
            ):
                self.send_message()
                return True
        return super().eventFilter(watched, event)

    def _on_controller_event(self, topic: str, payload: Mapping[str, Any]) -> None:
        self._event_queue.append((topic, dict(payload)))

    def _tick(self) -> None:
        controller = self.controller
        if controller is None:
            return
        try:
            controller.tick()
        except Exception:
            pass
        while self._event_queue:
            self._event_queue.pop(0)
        signature = self._signature()
        if signature != self._rendered_signature:
            self.refresh_all()

    def _signature(self) -> Any:
        try:
            session = self.controller.session
            cards = tuple((card_id, self.controller.cards.get(card_id, {}).get("status"))
                          for card_id in self.controller._card_order)
            return (len(session.entries), self.controller.state, cards,
                    session.work_mode, session.title, len(self.tool_list))
        except Exception:
            return None

    def closeEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        try:
            self._timer.stop()
        except Exception:
            pass
        if self.controller is not None and hasattr(self.controller, "remove_listener"):
            try:
                self.controller.remove_listener(self._on_controller_event)
            except Exception:
                pass
        event.accept()

    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if not self._timer.isActive():
            self._timer.start()

    # ------------------------------------------------------------------ 控制器绑定
    def _session_id(self) -> str:
        return getattr(self.controller, "session_id", "") if self.controller is not None else ""

    def _bind_controller(self, controller: Any) -> None:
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
        self._rendered_signature = None
        self.refresh_all()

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
        self.send_button.setEnabled(not busy and not controller.paused)
        self._rendered_signature = self._signature()

    def refresh_target(self) -> None:
        if self.controller is None:
            return
        target = self.controller.session.target
        if isinstance(target, Mapping) and (target.get("alias") or target.get("sample_alias") or target.get("page_title")):
            alias = target.get("alias") or target.get("sample_alias") or ""
            page_title = target.get("page_title") or target.get("page_id") or ""
            self.target_label.setText(f"处理对象：{alias} / {page_title}")
        else:
            self.target_label.setText("处理对象：未固定（默认当前焦点页）")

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

    def refresh_sessions(self) -> None:
        self._updating_sessions = True
        self.session_list.clear()
        active_id = self._session_id()
        for item in self.runtime.list_sessions_summary():
            session_id = str(item.get("session_id") or "")
            title = str(item.get("title") or "新对话")
            mode = _MODE_LABELS.get(str(item.get("work_mode") or "analysis"), "")
            suffix = "（当前）" if session_id == active_id else ""
            row = QtWidgets.QListWidgetItem(f"{title} · {mode}{suffix}")
            row.setData(QtCore.Qt.UserRole, session_id)
            row.setToolTip(f"会话 {session_id}")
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
        result = self.runtime.switch_session(session_id)
        if not result.get("ok"):
            return
        self._bind_controller(self.runtime.controller(session_id))
        self.refresh_sessions()

    def _session_at(self, item: Any) -> str:
        return str(item.data(QtCore.Qt.UserRole) or "") if item is not None else ""

    def _session_by_id(self, session_id: str) -> Optional[Any]:
        try:
            return self.runtime.load_session(session_id)
        except Exception:
            return None

    def new_session(self, *, title: str = "新对话", work_mode: Optional[str] = None) -> Any:
        mode = work_mode or (self.controller.session.work_mode if self.controller is not None else "analysis")
        session = self.runtime.create_session(title, work_mode=mode, activate=True)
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
        menu = QtWidgets.QMenu(self)
        new_action = menu.addAction("新建会话")
        rename_action = menu.addAction("重命名…")
        delete_action = menu.addAction("删除会话")
        export_action = menu.addAction("导出会话…")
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

    # ------------------------------------------------------------------ 对话流
    def _clear_feed(self) -> None:
        while self.feed_layout.count():
            item = self.feed_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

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
                label = QtWidgets.QLabel("Agent：" + str(entry.get("text") or ""), self.feed)
                label.setObjectName("agent_message_assistant")
                label.setWordWrap(True)
                label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
                label.setStyleSheet("padding: 6px;")
                self.feed_layout.addWidget(label)
            elif kind == "notice":
                label = QtWidgets.QLabel(str(entry.get("text") or ""), self.feed)
                label.setObjectName("agent_notice")
                label.setWordWrap(True)
                self.feed_layout.addWidget(label)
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
            else:
                result = {"ok": False, "error_code": "unknown_action", "action": action}
        except Exception as exc:  # noqa: BLE001
            result = {"ok": False, "error_code": "action_failed", "message": str(exc)[:300]}
        self._rendered_signature = None
        self.refresh_all()
        return result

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
        result = self.controller.send(str(content))
        if result.get("ok") and text is None:
            self.input.clear()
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
