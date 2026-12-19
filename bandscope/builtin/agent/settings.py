# -*- coding: utf-8 -*-
"""Agent 设置页（经 `ext.settings_pages` 并入总设置窗口，anchor:settings.agent）。

等价覆盖旧 `ui/agent_settings.py`：
- 模型服务（多提供商）新增/编辑/删除/设为当前/读取本机凭据；
- 上下文窗口、步数、会话 Token 上限与仅问答开关（默认值按旧实现保留：
  上下文 1,000,000、步数 0 无限制、会话 Token 0 无限制）；
- 统一三档授权（ask / auto / always）与插件试用风险条、一键回滚；
- 用户 Skill 列表查看/编辑/保存/重命名/删除；
- 本地 MCP 桥接启用/复制目标/状态。
不提供任何按单个动作的授权开关。构造时不主动读取 Windows 凭据管理器；首次
显示（showEvent）或显式刷新时才读取，测试可注入隔离的 ProviderStore。
"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit

from PyQt5 import QtCore, QtWidgets

from .config import AgentConfig, MAX_SESSION_TOKENS, MAX_STEPS
from .credentials import Provider, ProviderStore, default_name
from .deepseek import DEFAULT_CONTEXT, ENDPOINT, MAX_CONTEXT, MIN_CONTEXT, MODEL, list_models
from .registry import runtime_for_context
from .skills import SkillStore
from .widgets import WheelLockedComboBox, WheelLockedSpinBox

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_MODEL_HINTS = {
    "missing_key": "请先填写密钥或保存配置，再读取模型列表。",
    "invalid_service": "接口地址无效。",
}


def urlparse_hostname(endpoint: Any) -> str:
    try:
        return str(urlsplit(str(endpoint or "")).hostname or "")
    except Exception:
        return ""

AGENT_SETTINGS_OBJECT = "bandscope_agent_settings_page"
AGENT_LEVEL_COMBO_OBJECT = "bandscope_agent_authorization_level"
AGENT_ROLLBACK_BUTTON_OBJECT = "bandscope_agent_rollback_button"
AGENT_RISK_BANNER_OBJECT = "bandscope_agent_risk_banner"

_LEVEL_LABELS = (
    ("ask", "每次询问（ask）"),
    ("auto", "自动授权（auto，首次加载/重载仍需离屏自测）"),
    ("always", "始终允许（always，首次加载/重载仍需离屏自测）"),
)


class AgentSettingsPage(QtWidgets.QWidget):
    models_ready = QtCore.pyqtSignal(str, list)
    models_failed = QtCore.pyqtSignal(str, str)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(AGENT_SETTINGS_OBJECT)
        self.runtime = runtime
        self.fetcher = list_models
        self._fetching: set = set()
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config = runtime.config if runtime is not None else AgentConfig()
        self.skill_store: Optional[SkillStore] = getattr(runtime, "skill_store", None) if runtime is not None else None
        self._loaded_once = False
        self._providers: List[Any] = []
        self._skills: List[Any] = []
        self._fetched_models: List[str] = []
        self._fetched_endpoint: str = ""
        layout = QtWidgets.QVBoxLayout(self)
        title = QtWidgets.QLabel("Agent 设置", self)
        title.setObjectName("bandscope_agent_settings_title")
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        self.tabs = QtWidgets.QTabWidget(self)
        self.tabs.setObjectName("bandscope_agent_settings_tabs")
        self.tabs.addTab(self._build_providers_tab(), "模型服务")
        self.tabs.addTab(self._build_limits_tab(), "限额与行为")
        self.tabs.addTab(self._build_authorization_tab(), "授权与试用")
        self.tabs.addTab(self._build_skills_tab(), "Skill")
        self.tabs.addTab(self._build_mcp_tab(), "MCP")
        layout.addWidget(self.tabs, 1)
        self.fetch_models_button = self.findChild(QtWidgets.QPushButton, "bandscope_agent_provider_fetch_models")

    # ------------------------------------------------------------------ 模型服务
    def _build_providers_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        hint = QtWidgets.QLabel(
            "保存多个模型服务（名称、地址、模型与各自密钥）。密钥只存于当前用户的 Windows 凭据管理器；"
            "界面不回显已保存密钥。", page,
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.provider_list = QtWidgets.QListWidget(page)
        self.provider_list.setObjectName("bandscope_agent_provider_list")
        self.provider_list.currentRowChanged.connect(self._provider_selected)
        layout.addWidget(self.provider_list)
        form = QtWidgets.QFormLayout()
        self.name_edit = QtWidgets.QLineEdit(page)
        self.name_edit.setObjectName("bandscope_agent_provider_name")
        self.endpoint_edit = QtWidgets.QLineEdit(page)
        self.endpoint_edit.setObjectName("bandscope_agent_provider_endpoint")
        self.endpoint_edit.setPlaceholderText(ENDPOINT)
        self.model_combo = WheelLockedComboBox(page)
        self.model_combo.setObjectName("bandscope_agent_provider_model_combo")
        self.model_combo.setEditable(True)
        self.model_combo.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.model_combo.setMaxVisibleItems(16)
        self.model_combo.setSizePolicy(QtWidgets.QSizePolicy.Expanding, QtWidgets.QSizePolicy.Fixed)
        self.model_edit = self.model_combo.lineEdit()
        self.model_edit.setObjectName("bandscope_agent_provider_model")
        self.model_edit.setPlaceholderText(MODEL + "（可获取列表后下拉选择，或手动输入）")
        self.model_edit.setStyleSheet("QLineEdit { background: transparent; border: none; padding: 0; }")
        self.model_edit.setCompleter(None)
        self.key_edit = QtWidgets.QLineEdit(page)
        self.key_edit.setObjectName("bandscope_agent_provider_key")
        self.key_edit.setEchoMode(QtWidgets.QLineEdit.Password)
        self.key_edit.setPlaceholderText("已保存密钥留空表示不修改")
        form.addRow("显示名称", self.name_edit)
        form.addRow("接口地址", self.endpoint_edit)
        form.addRow("模型", self.model_combo)
        form.addRow("API 密钥", self.key_edit)
        layout.addLayout(form)
        self.provider_status = QtWidgets.QLabel("", page)
        self.provider_status.setObjectName("bandscope_agent_provider_status")
        self.provider_status.setWordWrap(True)
        layout.addWidget(self.provider_status)
        row = QtWidgets.QHBoxLayout()
        for text, name, callback in (
            ("新增", "bandscope_agent_provider_add", self.add_provider),
            ("保存", "bandscope_agent_provider_save", self.save_provider),
            ("设为当前", "bandscope_agent_provider_use", self.use_provider),
            ("删除", "bandscope_agent_provider_delete", self.delete_provider),
            ("读取本机凭据", "bandscope_agent_provider_refresh", self.refresh_providers),
            ("获取模型列表", "bandscope_agent_provider_fetch_models", self._load_models),
        ):
            button = QtWidgets.QPushButton(text, page)
            button.setObjectName(name)
            button.clicked.connect(lambda _checked=False, cb=callback: cb())
            row.addWidget(button)
        layout.addLayout(row)
        return page

    def refresh_providers(self, select_id: Optional[str] = None) -> None:
        try:
            self.config.reload(emit=False)
        except Exception as exc:  # noqa: BLE001
            self.provider_status.setText(f"读取凭据失败：{exc}")
        self._providers = list(self.config.providers)
        self.provider_list.blockSignals(True)
        self.provider_list.clear()
        target_row = 0
        for index, provider in enumerate(self._providers):
            active = "（当前）" if provider.id == self.config.active_id else ""
            item = QtWidgets.QListWidgetItem(f"{provider.name} · {provider.model}{active}")
            item.setToolTip(provider.endpoint)
            item.setData(QtCore.Qt.UserRole, provider.id)
            self.provider_list.addItem(item)
            if select_id is not None and provider.id == select_id:
                target_row = index
        self.provider_list.blockSignals(False)
        if self._providers:
            self.provider_list.setCurrentRow(target_row)
            self._provider_selected(target_row)
        else:
            self._populate_model_choices([])
        if getattr(self.config, "unavailable", False):
            self.provider_status.setText("当前环境无法读取 Windows 凭据管理器。")
        else:
            self.provider_status.setText(
                f"共 {len(self._providers)} 个模型服务，当前："
                + (getattr(self.config.active(), 'name', '') or "未选择")
            )
        self._loaded_once = True

    def _populate_model_choices(self, ids: List[str], *, text: Optional[str] = None) -> None:
        items = [str(item) for item in (ids or ()) if str(item).strip()]
        keep = self.model_edit.text() if text is None else str(text)
        with QtCore.QSignalBlocker(self.model_combo):
            self.model_combo.clear()
            if items:
                self.model_combo.addItems(items)
            self.model_combo.setEditText(keep)
        if items:
            completer = QtWidgets.QCompleter(items, self)
            completer.setCaseSensitivity(QtCore.Qt.CaseInsensitive)
            self.model_edit.setCompleter(completer)
        else:
            self.model_edit.setCompleter(None)

    def _resolve_fetch_target(self):
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        provider = self._selected_provider()
        key = self.key_edit.text().strip()
        if not key and provider is not None:
            try:
                fresh = self.config.store.get(provider.id)
            except Exception:
                fresh = None
            if fresh is not None and getattr(fresh, "endpoint", "") == endpoint:
                key = getattr(fresh, "key", "") or ""
        return (provider.id if provider is not None else ""), key, endpoint

    def _load_models(self) -> None:
        target, key, endpoint = self._resolve_fetch_target()
        if not key and urlparse_hostname(endpoint) not in _LOCAL_HOSTS:
            self.provider_status.setText(_MODEL_HINTS.get("missing_key", "请先填写密钥。"))
            return
        marker = target or ("draft:" + endpoint)
        if marker in self._fetching:
            return
        self._fetching.add(marker)
        self.provider_status.setText("正在读取模型列表…")
        thread = threading.Thread(target=self._fetch_models, args=(target, key, endpoint), daemon=True)
        thread.start()

    def _fetch_models(self, target: str, key: str, endpoint: str) -> None:
        try:
            fetcher = self.fetcher if callable(self.fetcher) else list_models
            ids = list(fetcher(key, endpoint))
        except Exception as exc:  # noqa: BLE001
            message = _MODEL_HINTS.get(str(getattr(exc, "code", "")), "读取失败，可手动输入模型名。")
            try:
                self.models_failed.emit(str(target or ""), message)
            except Exception:
                pass
        else:
            clean = [item for item in ids if isinstance(item, str) and item.strip()]
            try:
                self.models_ready.emit(str(target or ""), clean)
            except Exception:
                pass

    def _apply_models(self, target: str, ids: list) -> None:
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        self._fetching.discard(str(target or ""))
        self._fetching.discard("draft:" + endpoint)
        clean = [str(item) for item in ids if isinstance(item, str) and item.strip()]
        if target:
            self.config.set_models(target, list(clean))
            self._fetched_models = []
            self._fetched_endpoint = ""
        else:
            self._fetched_models = list(clean)
            self._fetched_endpoint = endpoint
        if clean:
            current = self.model_edit.text().strip()
            self._populate_model_choices(clean, text=current or clean[0])
            self.provider_status.setText(f"已读取 {len(clean)} 个模型，可在「模型」下拉列表中选择（保存后生效）。")
            window = self.window()
            if (self.isVisible() and window is not None and window.isActiveWindow()
                    and self.tabs.currentIndex() == 0):
                self.model_combo.showPopup()
        else:
            self._populate_model_choices([])
            self.provider_status.setText("服务未返回模型，可手动输入模型名。")

    def _models_failed(self, target: str, text: str) -> None:
        self._fetching.discard(str(target or ""))
        marker = "draft:" + (self.endpoint_edit.text().strip() or ENDPOINT)
        self._fetching.discard(marker)
        self.provider_status.setText(str(text or "读取失败，可手动输入模型名。"))

    def _selected_provider(self) -> Optional[Any]:
        row = self.provider_list.currentRow()
        if 0 <= row < len(self._providers):
            return self._providers[row]
        return None

    def _provider_selected(self, _row: int) -> None:
        provider = self._selected_provider()
        if provider is None:
            return
        self.name_edit.setText(provider.name)
        self.endpoint_edit.setText(provider.endpoint)
        self._populate_model_choices(list(self.config.models.get(provider.id, [])), text=provider.model)
        self.key_edit.clear()

    def add_provider(self) -> None:
        provider_id = ProviderStore.new_id()
        self._new_id = provider_id
        self._fetched_models = []
        self._fetched_endpoint = ""
        with QtCore.QSignalBlocker(self.provider_list):
            self.provider_list.setCurrentRow(-1)
            self.provider_list.clearSelection()
        self.name_edit.setText("")
        self.endpoint_edit.setText(ENDPOINT)
        self._populate_model_choices([], text=MODEL)
        self.key_edit.clear()
        self.provider_status.setText("填写新服务后点击保存。")

    def save_provider(self) -> None:
        provider = self._selected_provider()
        provider_id = getattr(provider, "id", None) or getattr(self, "_new_id", None) or ProviderStore.new_id()
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        name = self.name_edit.text().strip() or default_name(endpoint)
        model = self.model_edit.text().strip() or MODEL
        key = self.key_edit.text().strip()
        if provider is not None and not key:
            try:
                fresh = self.config.store.get(provider.id)
            except Exception:
                fresh = None
            key = getattr(fresh, "key", "") if fresh is not None else provider.key
        candidate = Provider(provider_id, name, endpoint, model, key)
        draft_models = (
            list(self._fetched_models)
            if provider is None and self._fetched_models and self._fetched_endpoint == endpoint
            else []
        )
        try:
            self.config.save(candidate, active=provider_id if self.config.active_id is None else None)
        except Exception as exc:  # noqa: BLE001
            self.provider_status.setText("保存失败：" + str(getattr(exc, "code", exc))[:120])
            return
        if draft_models:
            self.config.set_models(provider_id, draft_models)
            self._fetched_models = []
            self._fetched_endpoint = ""
        self._new_id = None
        self.refresh_providers(select_id=provider_id)
        self.provider_status.setText("已保存模型服务。")

    def use_provider(self) -> None:
        provider = self._selected_provider()
        if provider is None:
            return
        try:
            self.config.set_active(provider.id)
        except Exception as exc:  # noqa: BLE001
            self.provider_status.setText("切换失败：" + str(exc)[:120])
            return
        model = self.model_edit.text().strip()
        if model and model != provider.model:
            try:
                self.config.set_model(model)
            except Exception:
                pass
        self.refresh_providers()
        self.provider_status.setText("已设为当前模型服务。")

    def delete_provider(self) -> None:
        provider = self._selected_provider()
        if provider is None:
            return
        try:
            self.config.delete(provider.id)
        except Exception as exc:  # noqa: BLE001
            self.provider_status.setText("删除失败：" + str(exc)[:120])
            return
        self.refresh_providers()
        self.provider_status.setText("已删除模型服务。")

    # ------------------------------------------------------------------ 限额
    def _build_limits_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QFormLayout(page)
        self.context_spin = WheelLockedSpinBox(page)
        self.context_spin.setObjectName("bandscope_agent_context_tokens")
        self.context_spin.setRange(MIN_CONTEXT, MAX_CONTEXT)
        self.context_spin.setSingleStep(1000)
        self.context_spin.setValue(int(self.config.context_tokens))
        self.steps_spin = WheelLockedSpinBox(page)
        self.steps_spin.setObjectName("bandscope_agent_steps")
        self.steps_spin.setRange(0, MAX_STEPS)
        self.steps_spin.setSpecialValueText("不限制")
        self.steps_spin.setValue(int(self.config.steps))
        self.session_tokens_spin = WheelLockedSpinBox(page)
        self.session_tokens_spin.setObjectName("bandscope_agent_session_tokens")
        self.session_tokens_spin.setRange(0, MAX_SESSION_TOKENS)
        self.session_tokens_spin.setSingleStep(100000)
        self.session_tokens_spin.setSpecialValueText("不限制")
        self.session_tokens_spin.setValue(int(self.config.session_tokens))
        self.chat_only_check = QtWidgets.QCheckBox("仅问答模式（不读取或修改工作区、工程与文件）", page)
        self.chat_only_check.setObjectName("bandscope_agent_chat_only")
        self.chat_only_check.setChecked(bool(self.config.chat_only))
        layout.addRow("上下文窗口（tokens）", self.context_spin)
        layout.addRow("单回合最大步数", self.steps_spin)
        layout.addRow("会话 Token 上限", self.session_tokens_spin)
        layout.addRow("", self.chat_only_check)
        note = QtWidgets.QLabel(
            "默认值沿用旧实现：上下文窗口 1,000,000 tokens，单次回复输出上限 8192 tokens（deepseek.py），"
            "步数与会话 Token 默认不限制。", page,
        )
        note.setWordWrap(True)
        layout.addRow(note)
        self.context_spin.valueChanged.connect(self._limits_changed)
        self.steps_spin.valueChanged.connect(self._limits_changed)
        self.session_tokens_spin.valueChanged.connect(self._limits_changed)
        self.chat_only_check.toggled.connect(self._limits_changed)
        return page

    def _limits_changed(self, *_args: Any) -> None:
        self.config.set_limits(
            context_tokens=self.context_spin.value(),
            steps=self.steps_spin.value(),
            session_tokens=self.session_tokens_spin.value(),
            chat_only=self.chat_only_check.isChecked(),
        )

    # ------------------------------------------------------------------ 授权与试用
    def _build_authorization_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        title = QtWidgets.QLabel("Agent 授权与插件试用", page)
        title.setObjectName("bandscope_agent_authorization_title")
        layout.addWidget(title)
        hint = QtWidgets.QLabel(
            "统一三档授权：ask 每次询问；auto / always 下首次加载与热重载仍须先通过静态检查与离屏自测，"
            "并绑定当前工程内容摘要；安装插件与切换核心服务提供者永远需要你在界面上确认。"
            "不提供按单个动作的授权开关。", page,
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        combo = WheelLockedComboBox(page)
        combo.setObjectName(AGENT_LEVEL_COMBO_OBJECT)
        for value, text in _LEVEL_LABELS:
            combo.addItem(text, value)
        layout.addWidget(combo)
        banner = QtWidgets.QLabel("", page)
        banner.setObjectName(AGENT_RISK_BANNER_OBJECT)
        banner.setWordWrap(True)
        layout.addWidget(banner)
        rollback = QtWidgets.QPushButton("一键回滚到上一份成功版本", page)
        rollback.setObjectName(AGENT_ROLLBACK_BUTTON_OBJECT)
        layout.addWidget(rollback)
        layout.addStretch(1)
        runtime = self.runtime
        if runtime is not None:
            current = runtime.auth.level_value()
            index = combo.findData(current)
            if index >= 0:
                combo.setCurrentIndex(index)

            def _level_changed(_index: int) -> None:
                runtime.set_authorization_level(combo.currentData())

            def _rollback_clicked(_checked: bool = False) -> None:
                runtime.rollback_last_trial()

            def _refresh() -> None:
                info = runtime.risk_banner()
                if info.get("visible"):
                    banner.setText(str(info.get("message") or ""))
                    rollback.setEnabled(bool(info.get("rollback_available")))
                else:
                    banner.setText("当前没有进程内试用插件。")
                    rollback.setEnabled(False)

            combo.currentIndexChanged.connect(_level_changed)
            rollback.clicked.connect(_rollback_clicked)
            banner._bandscope_refresh = _refresh  # type: ignore[attr-defined]
            _refresh()
        return page

    # ------------------------------------------------------------------ Skill
    def _build_skills_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        hint = QtWidgets.QLabel("只列出你保存的 Skill；模型只能提议预览，由你点击保存。", page)
        hint.setWordWrap(True)
        layout.addWidget(hint)
        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, page)
        self.skill_list = QtWidgets.QListWidget(splitter)
        self.skill_list.setObjectName("bandscope_agent_skill_list")
        self.skill_list.currentRowChanged.connect(self._skill_selected)
        editor = QtWidgets.QWidget(splitter)
        form = QtWidgets.QFormLayout(editor)
        self.skill_name_edit = QtWidgets.QLineEdit(editor)
        self.skill_name_edit.setObjectName("bandscope_agent_skill_name")
        self.skill_summary_edit = QtWidgets.QLineEdit(editor)
        self.skill_summary_edit.setObjectName("bandscope_agent_skill_summary")
        self.skill_body_edit = QtWidgets.QPlainTextEdit(editor)
        self.skill_body_edit.setObjectName("bandscope_agent_skill_body")
        form.addRow("名称", self.skill_name_edit)
        form.addRow("简介", self.skill_summary_edit)
        form.addRow("正文", self.skill_body_edit)
        layout.addWidget(splitter, 1)
        row = QtWidgets.QHBoxLayout()
        for text, name, callback in (
            ("刷新", "bandscope_agent_skill_refresh", self.refresh_skills),
            ("新建", "bandscope_agent_skill_new", self._skill_new),
            ("保存", "bandscope_agent_skill_save", self._skill_save),
            ("重命名", "bandscope_agent_skill_rename", self._skill_rename),
            ("删除", "bandscope_agent_skill_delete", self._skill_delete),
        ):
            button = QtWidgets.QPushButton(text, page)
            button.setObjectName(name)
            button.clicked.connect(lambda _checked=False, cb=callback: cb())
            row.addWidget(button)
        layout.addLayout(row)
        self.skill_status = QtWidgets.QLabel("未加载。", page)
        self.skill_status.setObjectName("bandscope_agent_skill_status")
        layout.addWidget(self.skill_status)
        return page

    def _skills_store(self) -> SkillStore:
        if self.skill_store is None:
            if self.runtime is not None and getattr(self.runtime, "skill_store", None) is not None:
                self.skill_store = self.runtime.skill_store
            else:
                self.skill_store = SkillStore()
        return self.skill_store

    def refresh_skills(self) -> None:
        try:
            self._skills = list(self._skills_store().list())
        except Exception as exc:  # noqa: BLE001
            self._skills = []
            self.skill_status.setText("读取 Skill 失败：" + str(exc)[:120])
        self.skill_list.blockSignals(True)
        self.skill_list.clear()
        for skill in self._skills:
            item = QtWidgets.QListWidgetItem(f"{skill.name}")
            item.setToolTip(skill.summary)
            item.setData(QtCore.Qt.UserRole, skill.id)
            self.skill_list.addItem(item)
        self.skill_list.blockSignals(False)
        if self._skills:
            self.skill_list.setCurrentRow(0)
            self._skill_selected(0)
        else:
            self.skill_name_edit.clear()
            self.skill_summary_edit.clear()
            self.skill_body_edit.clear()
        self.skill_status.setText(f"共 {len(self._skills)} 个 Skill。")

    def _selected_skill(self) -> Optional[Any]:
        row = self.skill_list.currentRow()
        if 0 <= row < len(self._skills):
            return self._skills[row]
        return None

    def _skill_selected(self, _row: int) -> None:
        skill = self._selected_skill()
        if skill is None:
            return
        self.skill_name_edit.setText(skill.name)
        self.skill_summary_edit.setText(skill.summary)
        self.skill_body_edit.setPlainText(skill.body)

    def _skill_new(self) -> None:
        self.skill_list.setCurrentRow(-1)
        self.skill_name_edit.clear()
        self.skill_summary_edit.clear()
        self.skill_body_edit.clear()
        self.skill_status.setText("填写新 Skill 后保存。")

    def _skill_save(self) -> None:
        try:
            saved = self._skills_store().save(
                self.skill_name_edit.text(), self.skill_summary_edit.text(),
                self.skill_body_edit.toPlainText(),
            )
        except Exception as exc:  # noqa: BLE001
            self.skill_status.setText("保存失败：" + str(getattr(exc, "message", exc))[:120])
            return
        self.refresh_skills()
        self.skill_status.setText("已保存： " + str(getattr(saved, "id", "")))

    def _skill_rename(self) -> None:
        skill = self._selected_skill()
        if skill is None:
            return
        try:
            self._skills_store().rename(skill.id, self.skill_name_edit.text())
        except Exception as exc:  # noqa: BLE001
            self.skill_status.setText("重命名失败：" + str(getattr(exc, "message", exc))[:120])
            return
        self.refresh_skills()

    def _skill_delete(self) -> None:
        skill = self._selected_skill()
        if skill is None:
            return
        try:
            self._skills_store().delete(skill.id)
        except Exception as exc:  # noqa: BLE001
            self.skill_status.setText("删除失败：" + str(getattr(exc, "message", exc))[:120])
            return
        self.refresh_skills()

    # ------------------------------------------------------------------ MCP
    def _build_mcp_tab(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget(self)
        layout = QtWidgets.QVBoxLayout(page)
        hint = QtWidgets.QLabel(
            "本地 stdio MCP 桥接：外部客户端以 \"start.py --agent-mcp <目标名>\" 连接当前窗口的 Agent。"
            "启用后仅监听本机，不开放网络端口。", page,
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        row = QtWidgets.QHBoxLayout()
        self.mcp_enable_button = QtWidgets.QPushButton("启用本地桥接", page)
        self.mcp_enable_button.setObjectName("bandscope_agent_mcp_enable")
        self.mcp_stop_button = QtWidgets.QPushButton("停用本地桥接", page)
        self.mcp_stop_button.setObjectName("bandscope_agent_mcp_stop")
        self.mcp_copy_button = QtWidgets.QPushButton("复制启动命令", page)
        self.mcp_copy_button.setObjectName("bandscope_agent_mcp_copy")
        row.addWidget(self.mcp_enable_button)
        row.addWidget(self.mcp_stop_button)
        row.addWidget(self.mcp_copy_button)
        layout.addLayout(row)
        self.mcp_target_label = QtWidgets.QLineEdit(page)
        self.mcp_target_label.setObjectName("bandscope_agent_mcp_target")
        self.mcp_target_label.setReadOnly(True)
        layout.addWidget(self.mcp_target_label)
        self.mcp_status = QtWidgets.QLabel("本地桥接未启用。", page)
        self.mcp_status.setObjectName("bandscope_agent_mcp_status")
        self.mcp_status.setWordWrap(True)
        layout.addWidget(self.mcp_status)
        layout.addStretch(1)
        self.mcp_enable_button.clicked.connect(lambda _checked=False: self._mcp_enable())
        self.mcp_stop_button.clicked.connect(lambda _checked=False: self._mcp_stop())
        self.mcp_copy_button.clicked.connect(lambda _checked=False: self._mcp_copy())
        return page

    def _mcp_enable(self) -> None:
        if self.runtime is None:
            self.mcp_status.setText("运行时不可用。")
            return
        started = self.runtime.start_mcp()
        if started.get("ok"):
            self.mcp_target_label.setText(str(started.get("target") or ""))
            self.mcp_status.setText("已启用：start.py --agent-mcp " + str(started.get("target") or ""))
        else:
            self.mcp_status.setText("启用失败：" + str(started.get("message") or started.get("error_code") or ""))

    def _mcp_stop(self) -> None:
        if self.runtime is not None:
            self.runtime.stop_mcp()
        self.mcp_target_label.clear()
        self.mcp_status.setText("本地桥接已停用。")

    def _mcp_copy(self) -> None:
        target = self.mcp_target_label.text().strip()
        if not target:
            return
        command = "start.py --agent-mcp " + target
        try:
            QtWidgets.QApplication.clipboard().setText(command)
        except Exception:
            pass
        self.mcp_status.setText("已复制启动命令。")

    # ------------------------------------------------------------------ 惰性加载
    def showEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        if not self._loaded_once:
            self.refresh_providers()
            self._loaded_once = True


def create_agent_settings_page(parent: Any, ctx: Any) -> QtWidgets.QWidget:
    runtime = runtime_for_context(ctx)
    parent_widget = parent if isinstance(parent, QtWidgets.QWidget) else None
    return AgentSettingsPage(parent_widget, runtime)


__all__ = [
    "AgentSettingsPage", "create_agent_settings_page",
    "AGENT_SETTINGS_OBJECT", "AGENT_LEVEL_COMBO_OBJECT",
    "AGENT_ROLLBACK_BUTTON_OBJECT", "AGENT_RISK_BANNER_OBJECT",
]
