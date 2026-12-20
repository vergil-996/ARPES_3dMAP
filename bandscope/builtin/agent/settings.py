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
from .model_capabilities import (
    CapabilityError,
    EFFORT_LEVELS,
    IMAGE_ROLES,
    MAX_OUTPUT_TOKENS,
    MIN_OUTPUT_TOKENS,
    OUTPUT_FIELDS,
    PRESETS,
    PRESET_LABELS,
    REASONING_FORMATS,
    RESPONSE_MODES,
    RETRY_COUNTS,
    is_local_endpoint,
    normalize_endpoint,
    resolve_capabilities,
    validate_endpoint,
)
from .registry import runtime_for_context
from .skills import SkillStore
from .widgets import WheelLockedComboBox, WheelLockedSpinBox

_MODEL_HINTS = {
    "missing_key": "请先填写密钥或保存配置，再读取模型列表。",
    "invalid_service": "接口地址无效（远程服务须使用 HTTPS，不含查询参数或终端路径）。",
}
_EFFORT_ITEM_LABELS = {
    "off": "关闭（off）",
    "low": "low",
    "medium": "medium（DeepSeek 映射为 high）",
    "high": "high",
    "xhigh": "xhigh（DeepSeek 映射为 high）",
    "max": "max",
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
    models_ready_scoped = QtCore.pyqtSignal(int, str, str, list)
    models_failed_scoped = QtCore.pyqtSignal(int, str, str, str)

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(AGENT_SETTINGS_OBJECT)
        self.runtime = runtime
        self.fetcher = list_models
        self._fetching: set = set()
        self._fetch_seq = 0
        self._active_fetch_seqs: Dict[str, int] = {}
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.models_ready_scoped.connect(self._apply_models_scoped)
        self.models_failed_scoped.connect(self._models_failed_scoped)
        self.config = runtime.config if runtime is not None else AgentConfig()
        self.skill_store: Optional[SkillStore] = getattr(runtime, "skill_store", None) if runtime is not None else None
        self._loaded_once = False
        self._providers: List[Any] = []
        self._skills: List[Any] = []
        self._fetched_models: List[str] = []
        self._fetched_endpoint: str = ""
        self._selected_canon_endpoint: str = ""
        self._loading_caps = False
        self._cap_dirty = False
        self._new_id: Optional[str] = None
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
        self.endpoint_edit.textChanged.connect(self._on_endpoint_edited)
        self.model_edit.textChanged.connect(self._on_model_edited)
        self._build_capabilities_section(layout, page)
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

    # ------------------------------------------------------------------ 模型能力（折叠区）
    def _build_capabilities_section(self, parent_layout: QtWidgets.QVBoxLayout, page: QtWidgets.QWidget) -> None:
        self.cap_toggle = QtWidgets.QToolButton(page)
        self.cap_toggle.setObjectName("bandscope_agent_cap_toggle")
        self.cap_toggle.setProperty("buttonKind", "quiet")
        self.cap_toggle.setText("模型能力（点击展开）")
        self.cap_toggle.setCheckable(True)
        self.cap_toggle.setChecked(False)
        self.cap_toggle.setArrowType(QtCore.Qt.RightArrow)
        self.cap_toggle.setToolButtonStyle(QtCore.Qt.ToolButtonTextBesideIcon)
        try:
            from bandscope.ui import theme

            self.cap_toggle.setStyleSheet(theme.tool_button_qss("quiet"))
        except Exception:
            pass
        self.cap_toggle.toggled.connect(self._toggle_capabilities_panel)
        parent_layout.addWidget(self.cap_toggle)

        self.cap_panel = QtWidgets.QWidget(page)
        self.cap_panel.setObjectName("bandscope_agent_cap_panel")
        self.cap_panel.setVisible(False)
        panel_layout = QtWidgets.QVBoxLayout(self.cap_panel)
        panel_layout.setContentsMargins(12, 6, 6, 6)

        self.cap_summary_label = QtWidgets.QLabel("自动预设（未实测）", self.cap_panel)
        self.cap_summary_label.setObjectName("bandscope_agent_cap_summary")
        self.cap_summary_label.setWordWrap(True)
        panel_layout.addWidget(self.cap_summary_label)

        form = QtWidgets.QFormLayout()
        self.cap_preset_combo = WheelLockedComboBox(self.cap_panel)
        self.cap_preset_combo.setObjectName("bandscope_agent_cap_preset")
        for pid in PRESETS:
            self.cap_preset_combo.addItem(PRESET_LABELS[pid], pid)
        form.addRow("协议预设", self.cap_preset_combo)

        self.cap_tool_calling = QtWidgets.QCheckBox("启用工具调用（tool_calling）", self.cap_panel)
        self.cap_tool_calling.setObjectName("bandscope_agent_cap_tool_calling")
        form.addRow("工具调用", self.cap_tool_calling)

        vision_row = QtWidgets.QHBoxLayout()
        self.cap_vision = QtWidgets.QCheckBox("启用视觉（vision）", self.cap_panel)
        self.cap_vision.setObjectName("bandscope_agent_cap_vision")
        self.cap_image_role = WheelLockedComboBox(self.cap_panel)
        self.cap_image_role.setObjectName("bandscope_agent_cap_image_role")
        self.cap_image_role.addItem("工具消息内（tool，DeepSeek）", "tool")
        self.cap_image_role.addItem("临时用户消息（user，OpenAI）", "user")
        vision_row.addWidget(self.cap_vision)
        vision_row.addWidget(self.cap_image_role, 1)
        form.addRow("图片格式", vision_row)

        self.cap_reasoning_format = WheelLockedComboBox(self.cap_panel)
        self.cap_reasoning_format.setObjectName("bandscope_agent_cap_reasoning_format")
        self.cap_reasoning_format.addItem("不发送（omit）", "omit")
        self.cap_reasoning_format.addItem("标准档位（reasoning_effort）", "effort")
        self.cap_reasoning_format.addItem("DeepSeek 格式（thinking + effort）", "deepseek")
        form.addRow("推理参数格式", self.cap_reasoning_format)

        eff_widget = QtWidgets.QWidget(self.cap_panel)
        eff_layout = QtWidgets.QHBoxLayout(eff_widget)
        eff_layout.setContentsMargins(0, 0, 0, 0)
        self.cap_effort_checks: Dict[str, QtWidgets.QCheckBox] = {}
        for level in EFFORT_LEVELS:
            cb = QtWidgets.QCheckBox(level if level != "off" else "off", eff_widget)
            cb.setObjectName(f"bandscope_agent_cap_effort_{level}")
            cb.setToolTip(_EFFORT_ITEM_LABELS[level])
            eff_layout.addWidget(cb)
            self.cap_effort_checks[level] = cb
        form.addRow("支持思考档位", eff_widget)

        effort_note = QtWidgets.QLabel(
            "说明：DeepSeek 格式保留六档入口；在官方接口中 medium 和 xhigh 映射为 high。仅选中项会实际发送。",
            self.cap_panel,
        )
        effort_note.setWordWrap(True)
        panel_layout.addLayout(form)
        panel_layout.addWidget(effort_note)

        form2 = QtWidgets.QFormLayout()
        resp_row = QtWidgets.QHBoxLayout()
        self.cap_response_mode = WheelLockedComboBox(self.cap_panel)
        self.cap_response_mode.setObjectName("bandscope_agent_cap_response_mode")
        self.cap_response_mode.addItem("流式 SSE（sse）", "sse")
        self.cap_response_mode.addItem("普通 JSON（json）", "json")
        self.cap_stream_usage = QtWidgets.QCheckBox("请求流式用量（stream_options）", self.cap_panel)
        self.cap_stream_usage.setObjectName("bandscope_agent_cap_stream_usage")
        resp_row.addWidget(self.cap_response_mode)
        resp_row.addWidget(self.cap_stream_usage)
        form2.addRow("响应格式", resp_row)

        self.cap_output_field = WheelLockedComboBox(self.cap_panel)
        self.cap_output_field.setObjectName("bandscope_agent_cap_output_field")
        for field_name in OUTPUT_FIELDS:
            self.cap_output_field.addItem(field_name, field_name)
        form2.addRow("输出上限字段", self.cap_output_field)

        self.cap_context_window = WheelLockedSpinBox(self.cap_panel)
        self.cap_context_window.setObjectName("bandscope_agent_cap_context_window")
        self.cap_context_window.setRange(0, MAX_CONTEXT)
        self.cap_context_window.setSpecialValueText("继承全局设置")
        self.cap_context_window.setSingleStep(1000)
        form2.addRow("模型上下文上限", self.cap_context_window)

        self.cap_max_output = WheelLockedSpinBox(self.cap_panel)
        self.cap_max_output.setObjectName("bandscope_agent_cap_max_output")
        self.cap_max_output.setRange(0, MAX_OUTPUT_TOKENS)
        self.cap_max_output.setSpecialValueText("继承默认（8,192）")
        self.cap_max_output.setSingleStep(256)
        form2.addRow("单次输出上限", self.cap_max_output)

        self.cap_max_retries = WheelLockedComboBox(self.cap_panel)
        self.cap_max_retries.setObjectName("bandscope_agent_cap_max_retries")
        for count in RETRY_COUNTS:
            self.cap_max_retries.addItem(f"{count} 次（共 {1 + count} 次尝试）", count)
        form2.addRow("额外重试次数", self.cap_max_retries)
        panel_layout.addLayout(form2)

        self.cap_status = QtWidgets.QLabel("", self.cap_panel)
        self.cap_status.setObjectName("bandscope_agent_cap_status")
        self.cap_status.setWordWrap(True)
        panel_layout.addWidget(self.cap_status)

        btn_row = QtWidgets.QHBoxLayout()
        self.cap_save_button = QtWidgets.QPushButton("保存能力配置", self.cap_panel)
        self.cap_save_button.setObjectName("bandscope_agent_cap_save")
        self.cap_save_button.clicked.connect(self.save_capability)
        self.cap_reset_button = QtWidgets.QPushButton("恢复当前模型默认值", self.cap_panel)
        self.cap_reset_button.setObjectName("bandscope_agent_cap_reset")
        self.cap_reset_button.clicked.connect(self.reset_capability)
        btn_row.addWidget(self.cap_save_button)
        btn_row.addWidget(self.cap_reset_button)
        btn_row.addStretch(1)
        panel_layout.addLayout(btn_row)
        parent_layout.addWidget(self.cap_panel)

        self.cap_preset_combo.currentIndexChanged.connect(self._on_cap_preset_changed)
        for widget in (
            self.cap_tool_calling, self.cap_vision, self.cap_stream_usage,
        ):
            widget.toggled.connect(self._mark_cap_dirty)
        for widget in (
            self.cap_image_role, self.cap_reasoning_format,
            self.cap_response_mode, self.cap_output_field, self.cap_max_retries,
        ):
            widget.currentIndexChanged.connect(self._mark_cap_dirty)
        for cb in self.cap_effort_checks.values():
            cb.toggled.connect(self._mark_cap_dirty)
        self.cap_context_window.valueChanged.connect(self._mark_cap_dirty)
        self.cap_max_output.valueChanged.connect(self._mark_cap_dirty)

    def _toggle_capabilities_panel(self, expanded: bool) -> None:
        self.cap_panel.setVisible(bool(expanded))
        self.cap_toggle.setArrowType(QtCore.Qt.DownArrow if expanded else QtCore.Qt.RightArrow)
        self.cap_toggle.setText("模型能力（点击收起）" if expanded else "模型能力（点击展开）")

    def _mark_cap_dirty(self, *_args: Any) -> None:
        if self._loading_caps:
            return
        self._cap_dirty = True

    def _on_cap_preset_changed(self, _index: int) -> None:
        if self._loading_caps:
            return
        preset = str(self.cap_preset_combo.currentData() or "auto")
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        model = self.model_edit.text().strip() or MODEL
        try:
            caps = resolve_capabilities("", endpoint, model, {"preset": preset, "fields": {}})
        except Rejected:
            self._cap_dirty = True
            return
        self._apply_caps_to_widgets(caps)
        self._cap_dirty = True
        self.cap_status.setText("已切换预设草稿，点击「保存能力配置」生效（未实测）。")

    def _current_cap_target(self):
        provider = self._selected_provider()
        pid = getattr(provider, "id", None) or getattr(self, "_new_id", None) or ""
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        model = self.model_edit.text().strip() or MODEL
        return str(pid), endpoint, model

    def _apply_caps_to_widgets(self, caps: Any) -> None:
        self._loading_caps = True
        try:
            idx = self.cap_preset_combo.findData(caps.requested_preset)
            if idx >= 0:
                self.cap_preset_combo.setCurrentIndex(idx)
            self.cap_tool_calling.setChecked(bool(caps.tool_calling))
            self.cap_vision.setChecked(bool(caps.vision))
            idx = self.cap_image_role.findData(caps.image_role)
            if idx >= 0:
                self.cap_image_role.setCurrentIndex(idx)
            idx = self.cap_reasoning_format.findData(caps.reasoning_format)
            if idx >= 0:
                self.cap_reasoning_format.setCurrentIndex(idx)
            for level, cb in self.cap_effort_checks.items():
                cb.setChecked(level in caps.effort_levels)
            idx = self.cap_response_mode.findData(caps.response_mode)
            if idx >= 0:
                self.cap_response_mode.setCurrentIndex(idx)
            self.cap_stream_usage.setChecked(bool(caps.stream_usage))
            idx = self.cap_output_field.findData(caps.output_field)
            if idx >= 0:
                self.cap_output_field.setCurrentIndex(idx)
            self.cap_context_window.setValue(int(caps.context_window or 0))
            self.cap_max_output.setValue(int(caps.max_output_tokens or 0))
            idx = self.cap_max_retries.findData(int(caps.max_retries))
            if idx >= 0:
                self.cap_max_retries.setCurrentIndex(idx)
            diff_text = "、".join(sorted(caps.overridden_fields)) if caps.overridden_fields else "无"
            self.cap_summary_label.setText(
                f"{caps.describe_source()} · 手动覆盖字段：{diff_text}"
            )
        finally:
            self._loading_caps = False

    def _load_capabilities_for_current(self) -> None:
        if not hasattr(self, "cap_panel"):
            return
        pid, endpoint, model = self._current_cap_target()
        self._cap_dirty = False
        try:
            normalize_endpoint(endpoint)
        except Rejected as exc:
            details = getattr(exc, "details", None) or {}
            self.cap_summary_label.setText("接口地址无效，无法解析模型能力。")
            self.cap_status.setText(str(details.get("message") or exc.code))
            return
        try:
            caps = self.config.capability_store.resolve(
                pid, endpoint, model, user_context=self.config.context_tokens,
            )
        except CapabilityError as exc:
            self.cap_summary_label.setText("能力配置损坏或冲突（未实测）。")
            self.cap_status.setText(f"字段 {exc.field}：{exc.message}")
            return
        except Rejected as exc:
            self.cap_status.setText(str(exc.code))
            return
        self._apply_caps_to_widgets(caps)
        self.cap_status.setText("")

    def _read_cap_draft(self):
        preset = str(self.cap_preset_combo.currentData() or "auto")
        effort_levels = [lvl for lvl in EFFORT_LEVELS if self.cap_effort_checks[lvl].isChecked()]
        ctx_val = self.cap_context_window.value()
        out_val = self.cap_max_output.value()
        fields = {
            "tool_calling": self.cap_tool_calling.isChecked(),
            "vision": self.cap_vision.isChecked(),
            "image_role": str(self.cap_image_role.currentData() or "tool"),
            "reasoning_format": str(self.cap_reasoning_format.currentData() or "omit"),
            "effort_levels": effort_levels,
            "response_mode": str(self.cap_response_mode.currentData() or "sse"),
            "stream_usage": self.cap_stream_usage.isChecked(),
            "output_field": str(self.cap_output_field.currentData() or "max_tokens"),
            "context_window": ctx_val if ctx_val > 0 else None,
            "max_output_tokens": out_val if out_val > 0 else None,
            "max_retries": int(self.cap_max_retries.currentData() if self.cap_max_retries.currentData() is not None else 2),
        }
        return preset, fields

    def save_capability(self) -> bool:
        pid, endpoint, model = self._current_cap_target()
        preset, fields = self._read_cap_draft()
        try:
            caps = self.config.save_capability(pid, endpoint, model, preset, fields)
        except CapabilityError as exc:
            self.cap_status.setText(f"保存失败（{exc.field}）：{exc.message}")
            return False
        except Rejected as exc:
            details = getattr(exc, "details", None) or {}
            self.cap_status.setText("保存失败：" + str(details.get("message") or exc.code))
            return False
        self._cap_dirty = False
        self._apply_caps_to_widgets(caps)
        persisted = self.config._is_saved_provider(pid)
        self.cap_status.setText(
            "已保存该模型能力配置（未实测）。" if persisted else "已暂存到内存（保存服务后持久化，未实测）。"
        )
        return True

    def reset_capability(self) -> None:
        pid, endpoint, model = self._current_cap_target()
        try:
            store_err = self.config.capability_store.load_error()
            if store_err is not None:
                self.config.reset_corrupted_capabilities()
            else:
                self.config.reset_capability(pid, endpoint, model)
        except Exception as exc:  # noqa: BLE001
            self.cap_status.setText("恢复失败：" + str(exc)[:120])
            return
        self._load_capabilities_for_current()
        self.cap_status.setText("已恢复当前模型默认能力配置（未实测）。")

    @staticmethod
    def _canon_endpoint(endpoint: str) -> str:
        try:
            return normalize_endpoint(endpoint)
        except Rejected:
            return ""

    def _on_endpoint_edited(self, text: str) -> None:
        new_canon = self._canon_endpoint(text.strip() or ENDPOINT)
        if self._selected_canon_endpoint and new_canon != self._selected_canon_endpoint:
            # Endpoint changed: clear staged key, fetched models, and reload capabilities for new scope.
            self.key_edit.clear()
            self._fetched_models = []
            self._fetched_endpoint = ""
            self._populate_model_choices([], text=self.model_edit.text().strip())
        self._load_capabilities_for_current()

    def _on_model_edited(self, _text: str) -> None:
        # Switching model discards previous model's unsaved capability draft (never writes it to the new model).
        self._load_capabilities_for_current()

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
        validate_endpoint(endpoint)
        canon = normalize_endpoint(endpoint)
        provider = self._selected_provider()
        key = self.key_edit.text().strip()
        if not key and provider is not None:
            try:
                fresh = self.config.store.get(provider.id)
            except Exception:
                fresh = None
            fresh_canon = self._canon_endpoint(getattr(fresh, "endpoint", "")) if fresh is not None else ""
            # Only reuse stored key when provider id AND canonical endpoint match exactly.
            if fresh is not None and fresh_canon and fresh_canon == canon:
                key = getattr(fresh, "key", "") or ""
        return (provider.id if provider is not None else ""), key, endpoint, canon

    def _load_models(self) -> None:
        try:
            target, key, endpoint, canon = self._resolve_fetch_target()
        except Rejected as exc:
            details = getattr(exc, "details", None) or {}
            self.provider_status.setText(str(details.get("message") or _MODEL_HINTS.get("invalid_service", "接口地址无效。")))
            return
        if not key and not is_local_endpoint(endpoint):
            self.provider_status.setText(_MODEL_HINTS.get("missing_key", "请先填写密钥。"))
            return
        marker = f"{target}|{canon}"
        if marker in self._fetching:
            return
        self._fetch_seq += 1
        seq = self._fetch_seq
        self._fetching.add(marker)
        self._active_fetch_seqs[marker] = seq
        self.provider_status.setText("正在读取模型列表…")
        thread = threading.Thread(target=self._fetch_models, args=(seq, target, key, endpoint, canon), daemon=True)
        thread.start()

    def _fetch_models(self, seq: int, target: str, key: str, endpoint: str, canon: str = "") -> None:
        try:
            fetcher = self.fetcher if callable(self.fetcher) else list_models
            ids = list(fetcher(key, endpoint))
        except Exception as exc:  # noqa: BLE001
            message = _MODEL_HINTS.get(str(getattr(exc, "code", "")), "读取失败，可手动输入模型名。")
            try:
                self.models_failed_scoped.emit(int(seq), str(target or ""), str(canon), message)
            except Exception:
                pass
        else:
            clean = [item for item in ids if isinstance(item, str) and item.strip()]
            try:
                self.models_ready_scoped.emit(int(seq), str(target or ""), str(canon), clean)
            except Exception:
                pass

    def _apply_models_scoped(self, seq: int, target: str, canon: str, ids: list) -> None:
        marker = f"{target}|{canon}"
        self._fetching.discard(marker)
        if self._active_fetch_seqs.get(marker) != seq:
            return
        cur_provider = self._selected_provider()
        cur_target = str(cur_provider.id) if cur_provider is not None else ""
        cur_canon = self._canon_endpoint(self.endpoint_edit.text().strip() or ENDPOINT)
        if target != cur_target or canon != cur_canon:
            # Late response for a different provider or endpoint: ignore safely.
            return
        self._apply_models(target, ids)

    def _models_failed_scoped(self, seq: int, target: str, canon: str, text: str) -> None:
        marker = f"{target}|{canon}"
        self._fetching.discard(marker)
        if self._active_fetch_seqs.get(marker) != seq:
            return
        cur_provider = self._selected_provider()
        cur_target = str(cur_provider.id) if cur_provider is not None else ""
        cur_canon = self._canon_endpoint(self.endpoint_edit.text().strip() or ENDPOINT)
        if target != cur_target or canon != cur_canon:
            return
        self._models_failed(target, text)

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
        self._selected_canon_endpoint = self._canon_endpoint(provider.endpoint)
        with QtCore.QSignalBlocker(self.endpoint_edit):
            self.endpoint_edit.setText(provider.endpoint)
        self.name_edit.setText(provider.name)
        with QtCore.QSignalBlocker(self.model_edit):
            self._populate_model_choices(list(self.config.models.get(provider.id, [])), text=provider.model)
        self.key_edit.clear()
        self._load_capabilities_for_current()

    def add_provider(self) -> None:
        provider_id = ProviderStore.new_id()
        self._new_id = provider_id
        self._selected_canon_endpoint = ""
        self._fetched_models = []
        self._fetched_endpoint = ""
        with QtCore.QSignalBlocker(self.provider_list):
            self.provider_list.setCurrentRow(-1)
            self.provider_list.clearSelection()
        self.name_edit.setText("")
        with QtCore.QSignalBlocker(self.endpoint_edit):
            self.endpoint_edit.setText(ENDPOINT)
        with QtCore.QSignalBlocker(self.model_edit):
            self._populate_model_choices([], text=MODEL)
        self.key_edit.clear()
        self._load_capabilities_for_current()
        self.provider_status.setText("填写新服务后点击保存。")

    def save_provider(self) -> None:
        provider = self._selected_provider()
        provider_id = getattr(provider, "id", None) or getattr(self, "_new_id", None) or ProviderStore.new_id()
        endpoint = self.endpoint_edit.text().strip() or ENDPOINT
        try:
            validate_endpoint(endpoint)
            new_canon = normalize_endpoint(endpoint)
        except Rejected as exc:
            details = getattr(exc, "details", None) or {}
            self.provider_status.setText("保存失败：" + str(details.get("message") or exc.code)[:120])
            return
        name = self.name_edit.text().strip() or default_name(endpoint)
        model = self.model_edit.text().strip() or MODEL
        key = self.key_edit.text().strip()
        if provider is not None and not key:
            try:
                fresh = self.config.store.get(provider.id)
            except Exception:
                fresh = None
            fresh_canon = self._canon_endpoint(getattr(fresh, "endpoint", "")) if fresh is not None else ""
            # Never copy an old credential to a different canonical endpoint!
            if fresh is not None and fresh_canon and fresh_canon == new_canon:
                key = getattr(fresh, "key", "") or ""
            elif fresh is None and self._canon_endpoint(provider.endpoint) == new_canon:
                key = provider.key
        if not key and not is_local_endpoint(endpoint):
            self.provider_status.setText("保存失败：更换远程地址后须重新填写 API 密钥。")
            return
        candidate = Provider(provider_id, name, endpoint, model, key)
        draft_models = (
            list(self._fetched_models)
            if provider is None and self._fetched_models and self._canon_endpoint(self._fetched_endpoint) == new_canon
            else []
        )
        try:
            self.config.save(candidate, active=provider_id if self.config.active_id is None else None)
        except Exception as exc:  # noqa: BLE001
            details = getattr(exc, "details", None) or {}
            self.provider_status.setText("保存失败：" + str(details.get("message") or getattr(exc, "code", exc))[:120])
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
