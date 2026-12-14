"""Agent settings page inside the application settings window."""
from __future__ import annotations

import threading
from urllib.parse import urlsplit

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QLineEdit, QListWidget,
    QListWidgetItem, QMessageBox, QPlainTextEdit, QSpinBox, QVBoxLayout, QWidget,
)

from bandscope.agent.credentials import Provider, ProviderStore, default_name
from bandscope.agent.deepseek import ENDPOINT, MAX_CONTEXT, MIN_CONTEXT, MODEL, list_models
from bandscope.agent.tools import Rejected
from bandscope.ui import theme
from bandscope.ui.agent_common import _HINTS, _button, _card, _note, _style_form
from bandscope.ui.agent_config import MAX_SESSION_TOKENS, MAX_STEPS
from bandscope.ui.ui_controls import ChevronComboBox

PRESETS = (("DeepSeek", ENDPOINT), ("OpenAI", "https://api.openai.com/v1"),
           ("OpenRouter", "https://openrouter.ai/api/v1"),
           ("本机 Ollama", "http://localhost:11434/v1"), ("自定义", ""))
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class AgentSettingsPanel(QWidget):
    """Providers and their keys, limits for this window, and the local MCP connection."""

    models_ready = pyqtSignal(str, list)
    models_failed = pyqtSignal(str, str)

    def __init__(self, config, dialog_provider=None, parent=None):
        super().__init__(parent)
        self.config = config
        self.dialog_provider = dialog_provider or (lambda: None)
        self.current_id = None
        self.draft = False
        self._loading = False
        self._connected = None
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)
        layout.addWidget(self._service_card())
        layout.addWidget(self._limits_card())
        layout.addWidget(self._mcp_card())
        layout.addStretch(1)
        self.models_ready.connect(self._apply_models)
        self.models_failed.connect(self._models_failed)
        self.config.changed.connect(self._reload)
        self._reload()

    # ------------------------------------------------------------------ service

    def _service_card(self):
        card, box = _card("模型服务")
        row = QHBoxLayout()
        row.setSpacing(12)
        self.list = QListWidget()
        self.list.setAccessibleName("已保存的提供商")
        self.list.setMinimumHeight(120)
        self.list.setMaximumHeight(170)
        column = QVBoxLayout()
        column.setSpacing(6)
        self.add = _button("添加", self._add)
        self.use = _button("设为当前", self._use)
        self.remove = _button("删除", self._delete, "quiet")
        column.addWidget(self.add)
        column.addWidget(self.use)
        column.addWidget(self.remove)
        column.addStretch(1)
        row.addWidget(self.list, 1)
        row.addLayout(column)
        box.addLayout(row)

        form = QFormLayout()
        form.setSpacing(8)
        self.preset = ChevronComboBox()
        for label, _endpoint in PRESETS:
            self.preset.addItem(label)
        self.name = QLineEdit()
        self.endpoint = QLineEdit()
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        self.model = ChevronComboBox()
        self.model.setEditable(True)
        self.model.setInsertPolicy(QComboBox.NoInsert)
        self.model.lineEdit().setPlaceholderText("从服务读取，或手动输入模型名")
        for field in (self.name, self.endpoint, self.key):
            field.setStyleSheet(theme.value_input_qss())
        form.addRow("常用服务", self.preset)
        form.addRow("名称", self.name)
        form.addRow("API 根地址", self.endpoint)
        form.addRow("密钥", self.key)
        form.addRow("模型", self.model)
        _style_form(form)
        box.addLayout(form)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.save_api = _button("保存配置", self._save, "primary")
        self.fetch = _button("获取模型列表", self._load_models, "quiet")
        row.addWidget(self.save_api)
        row.addWidget(self.fetch)
        row.addStretch(1)
        box.addLayout(row)
        self.notice = _note("")
        box.addWidget(self.notice)
        box.addWidget(_note("每个提供商各自保存地址、模型和密钥到本机 Windows 凭据管理器，"
                            "不会写入普通应用设置。对话框左下角可随时切换当前提供商。"))
        self.list.currentItemChanged.connect(self._selected)
        self.preset.currentIndexChanged.connect(self._preset_chosen)
        return card

    def _current(self):
        if self.current_id is None:
            return None
        return next((p for p in self.config.providers if p.id == self.current_id), None)

    def _stored(self):
        provider = self._current()
        if provider is None:
            return None
        try:
            return self.config.store.get(provider.id)
        except (OSError, ValueError):
            return None

    def _fill_form(self, provider):
        self.name.setText(provider.name if provider else default_name(ENDPOINT))
        self.endpoint.setText(provider.endpoint if provider else ENDPOINT)
        self.model.clear()
        ids = self.config.models.get(provider.id, []) if provider else []
        self.model.addItems(ids)
        self.model.setCurrentText(provider.model if provider else MODEL)
        self.key.clear()
        self.key.setPlaceholderText("已保存 · 留空沿用，输入新密钥后保存可更换" if provider
                                    else "输入后点击保存")
        self.preset.setEnabled(provider is None)
        self.remove.setEnabled(provider is not None)
        self.use.setEnabled(provider is not None and provider.id != self.config.active_id)

    def _selected(self, current, _previous):
        if self._loading or current is None:
            return
        self.draft = False
        self.current_id = current.data(Qt.UserRole)
        self._fill_form(self._current())
        self.notice.clear()

    def _preset_chosen(self):
        if self._loading or not self.draft:
            return
        endpoint = PRESETS[self.preset.currentIndex()][1]
        self.endpoint.setText(endpoint)
        self.name.setText(default_name(endpoint) if endpoint else "")
        self.model.setCurrentText(MODEL if endpoint == ENDPOINT else "")

    def _add(self):
        self.draft = True
        self.current_id = None
        self._loading = True
        self.list.clearSelection()
        self._loading = False
        self.preset.setCurrentIndex(0)
        self._fill_form(None)
        self.notice.setText("填写名称、地址和密钥后点「保存配置」。")
        self.name.setFocus()

    def _confirm(self, text):
        dialog = QMessageBox(self)
        dialog.setWindowTitle("BandScope Agent")
        dialog.setTextFormat(Qt.PlainText)
        dialog.setText(text)
        dialog.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        dialog.setDefaultButton(QMessageBox.No)
        return dialog.exec_() == QMessageBox.Yes

    def _save(self):
        endpoint = self.endpoint.text().strip()
        model = self.model.currentText().strip()
        key = self.key.text().strip()
        existing = self._current()
        stored = self._stored()
        # A saved key never follows its provider to a different address.
        if not key and stored is not None and stored.endpoint == endpoint:
            key = stored.key
        provider = Provider(existing.id if existing else ProviderStore.new_id(),
                            self.name.text().strip(), endpoint, model, key)
        try:
            self.config.save(provider)
        except Rejected as exc:
            self.notice.setText(_HINTS.get(exc.code, "请检查名称、地址、模型和密钥。"))
            return
        except (OSError, ValueError):
            self.config.set_unsaved(provider)
            self.notice.setText("保存失败，未写入 Windows 凭据管理器。本次会话可继续使用该服务。")
            return
        self.draft = False
        self.current_id = provider.id
        self._reload()
        self.notice.setText("已保存到本机 Windows 凭据管理器，下次自动使用。")
        self._load_models()

    def _use(self):
        if self.current_id is not None:
            self.config.set_active(self.current_id)
            self.notice.setText("已设为当前提供商。")

    def _delete(self):
        provider = self._current()
        if provider is None or not self._confirm(f"从本机删除提供商「{provider.name}」及其密钥？"):
            return
        self.config.delete(provider.id)
        self.current_id = None
        self.draft = False
        self._reload()
        self.notice.setText("已删除。")

    def _load_models(self):
        endpoint = self.endpoint.text().strip()
        key = self.key.text().strip()
        provider = self._current()
        stored = self._stored()
        if not key and stored is not None and stored.endpoint == endpoint:
            key = stored.key
        if not key and urlsplit(endpoint).hostname not in _LOCAL_HOSTS:
            self.notice.setText("请先填写密钥或保存配置，再读取模型列表。")
            return
        self.notice.setText("正在读取模型列表…")
        threading.Thread(target=self._fetch_models,
                         args=(provider.id if provider else "", key, endpoint), daemon=True).start()

    def _fetch_models(self, target, key, endpoint):
        try:
            ids = list_models(key, endpoint)
        except Exception as exc:
            self.models_failed.emit(target, _HINTS.get(getattr(exc, "code", ""), "读取失败，可手动输入模型名。"))
        else:
            self.models_ready.emit(target, ids)

    def _apply_models(self, target, ids):
        if target:
            self.config.set_models(target, ids)
            self.notice.setText(f"已读取 {len(ids)} 个模型。" if ids else "服务未返回模型，可手动输入模型名。")
            return
        self.model.clear()
        self.model.addItems(ids)
        self.notice.setText(f"已读取 {len(ids)} 个模型。" if ids else "服务未返回模型，可手动输入模型名。")

    def _models_failed(self, _target, text):
        self.notice.setText(text)

    # ------------------------------------------------------------------- limits

    def _limits_card(self):
        card, box = _card("授权与限制")
        form = QFormLayout()
        form.setSpacing(8)
        self.folder = _note("未授权导出")
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(self.folder, 1)
        row.addWidget(_button("选择目录", self._folder))
        row.addWidget(_button("撤销", lambda: self.config.set_directory(None), "quiet"))
        self.context = QSpinBox()
        self.context.setRange(MIN_CONTEXT, MAX_CONTEXT)
        self.context.setSingleStep(10_000)
        self.context.setGroupSeparatorShown(True)
        self.context.setSuffix(" tokens")
        self.steps = QSpinBox()
        self.steps.setRange(0, MAX_STEPS)
        self.steps.setSpecialValueText("不限")
        self.session_tokens = QSpinBox()
        self.session_tokens.setRange(0, MAX_SESSION_TOKENS)
        self.session_tokens.setSingleStep(100_000)
        self.session_tokens.setGroupSeparatorShown(True)
        self.session_tokens.setSpecialValueText("不限")
        self.chat_only = QCheckBox("仅问答，不发送工作区或工具")
        for field in (self.context, self.steps, self.session_tokens):
            field.setStyleSheet(theme.value_input_qss())
        form.addRow("导出目录", row)
        form.addRow("上下文长度", self.context)
        form.addRow("单轮请求上限", self.steps)
        form.addRow("单会话最大 token", self.session_tokens)
        form.addRow(self.chat_only)
        _style_form(form)
        box.addLayout(form)
        box.addWidget(_note("上下文长度默认 1,000,000 tokens，接近上限时自动压缩较早的对话。"
                            "单轮请求上限和单会话最大 token 默认为不限，与主流 coding agent 相同。"
                            "「始终授权」会直接向模型或已配对的 MCP 客户端发送授权数据源的图片，"
                            "并将导出文件写入所选目录。登记科研结果仍需确认。"))
        self.context.valueChanged.connect(self._limits_changed)
        self.steps.valueChanged.connect(self._limits_changed)
        self.session_tokens.valueChanged.connect(self._limits_changed)
        self.chat_only.toggled.connect(self._limits_changed)
        return card

    def _limits_changed(self, *_args):
        if not self._loading:
            self.config.set_limits(context_tokens=self.context.value(), steps=self.steps.value(),
                                   session_tokens=self.session_tokens.value(),
                                   chat_only=self.chat_only.isChecked())

    def _folder(self):
        path = QFileDialog.getExistingDirectory(self, "授权新建 CSV 和 PDF")
        if path:
            self.config.set_directory(path)

    # ---------------------------------------------------------------------- MCP

    def _mcp_card(self):
        card, box = _card("外部 MCP")
        self.external = _note("未启用")
        box.addWidget(self.external)
        self.config_text = QPlainTextEdit()
        self.config_text.setReadOnly(True)
        self.config_text.setMaximumHeight(120)
        self.config_text.setPlaceholderText("连接已关闭")
        self.config_text.hide()
        box.addWidget(self.config_text)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.enable = _button("启用连接", self._enable)
        self.copy = _button("复制配置", self._copy, "quiet")
        self.revoke = _button("撤销连接", self._revoke, "quiet")
        row.addWidget(self.enable)
        row.addWidget(self.copy)
        row.addWidget(self.revoke)
        row.addStretch(1)
        box.addLayout(row)
        box.addWidget(_note("外部客户端使用同一套数据源、目录和权限。首次连接须在 Agent 窗口确认，"
                            "工具调用记录显示在 Agent 窗口右侧。"))
        return card

    def _enable(self):
        dialog = self.dialog_provider()
        if dialog is not None:
            dialog._enable()
            self._sync_external()

    def _copy(self):
        dialog = self.dialog_provider()
        if dialog is not None:
            dialog._copy_config()

    def _revoke(self):
        dialog = self.dialog_provider()
        if dialog is not None:
            dialog._disconnect()
            self._sync_external()

    def _sync_external(self):
        dialog = self.dialog_provider()
        if dialog is not self._connected:
            if self._connected is not None:
                self._connected.external_changed.disconnect(self._sync_external)
            self._connected = dialog
            if dialog is not None:
                dialog.external_changed.connect(self._sync_external)
        if dialog is None:
            self.external.setText("请先打开 Agent 窗口（顶部「Agent」按钮），再启用连接。")
            self.config_text.clear()
            self.config_text.hide()
            for button in (self.enable, self.copy, self.revoke):
                button.setEnabled(False)
            return
        text, config = dialog.external_state()
        self.external.setText(text)
        self.config_text.setPlainText(config)
        self.config_text.setVisible(bool(config))
        for button in (self.enable, self.copy, self.revoke):
            button.setEnabled(True)

    # ------------------------------------------------------------------- shared

    def _reload(self):
        self._loading = True
        try:
            self.list.clear()
            for provider in self.config.providers:
                item = QListWidgetItem(("● " if provider.id == self.config.active_id else "") + provider.name)
                item.setData(Qt.UserRole, provider.id)
                item.setToolTip(f"{provider.endpoint} · {provider.model}")
                self.list.addItem(item)
                if provider.id == self.current_id:
                    self.list.setCurrentItem(item)
            if not self.draft and self._current() is None and self.config.providers:
                current = self.config.active() or self.config.providers[0]
                self.current_id = current.id
                self.list.setCurrentRow(self.config.providers.index(current))
            self._fill_form(self._current())
            self.context.setValue(self.config.context_tokens)
            self.steps.setValue(self.config.steps)
            self.session_tokens.setValue(self.config.session_tokens)
            self.chat_only.setChecked(self.config.chat_only)
            self.folder.setText(self.config.directory or "未授权导出")
            self._sync_external()
        finally:
            self._loading = False

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_external()
