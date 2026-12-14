"""Host-generated panels for personal flows: review a draft, then run a saved flow.

Reviewing a draft never executes anything: the checks are static and publishing only
records the result of that check. A run goes through the same ``AgentSession`` the model
uses, so the grant, the page revision checks and the write records apply to every step.
A trial creates no page and writes no file.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QScrollArea, QSpinBox, QTableWidget, QTableWidgetItem,
    QVBoxLayout, QWidget,
)

from bandscope.agent.flows import FlowError, check_flow, parameter_values
from bandscope.agent.personal import LibraryError
from bandscope.app.agent_flows import isolated_runner, resolve_action, run_flow
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.ui import theme
from bandscope.ui.agent_common import _HINTS, _button, _note
from bandscope.ui.file_dialogs import RememberingFileDialog as QFileDialog

#: The identifier rule the library enforces; the dialog states it before saving.
PLUGIN_ID = re.compile(r"[a-z][a-z0-9_-]{1,47}")

PARAMETER_LABELS = {
    "text": "文本", "filename": "文件名", "integer": "整数", "number": "数值",
    "boolean": "是否", "selection_ids": "选区编号", "quantity": "带单位的数值",
}
INPUT_LABELS = {"source": "数据源", "page": "页面", "directory": "输出目录"}
WRITE_LABELS = {"page": "新建结果页", "directory": "写入输出目录"}
STATUS_LABELS = {"succeeded": "成功", "failed": "失败", "skipped": "已跳过", "verified": "已核对",
                  "not_run": "未运行"}

#: One line per static problem the host refuses to publish.
PROBLEM_TEXT = {
    "not_a_flow": "声明不是流程（schema 或 kind 不符）",
    "invalid_name": "名称需为 1–80 个字符",
    "invalid_description": "描述不能超过 500 个字符",
    "invalid_parameters": "参数表不合法",
    "invalid_parameter": "参数项不合法",
    "invalid_parameter_name": "参数名需小写字母开头，最多 32 个字符，且不能与输入或 run 重名",
    "invalid_parameter_type": "参数类型不在支持范围内",
    "invalid_unit": "单位需为字符串",
    "missing_unit": "带单位的参数必须写明单位",
    "invalid_default": "默认值与参数类型不符",
    "invalid_choices": "可选值列表不合法",
    "invalid_inputs": "输入声明不合法",
    "invalid_writes": "写入声明不合法",
    "invalid_steps": "步骤数量需为 1–16",
    "invalid_step": "步骤不是对象",
    "invalid_step_id": "步骤编号不合法或重复",
    "invalid_args": "步骤参数需为对象",
    "unknown_action": "步骤引用了不可用的动作",
    "unbound_action": "绑定的算法缺少版本号",
    "content_mismatch": "绑定的算法内容与库里记录不符",
    "circular_reference": "步骤引用了自己的输出",
    "invalid_reference": "引用写法不合法",
    "undeclared_input": "引用了未声明的输入",
    "unknown_reference": "引用了未知的步骤、输入或参数",
    "missing_input": "缺少必需的输入声明",
    "undeclared_write": "会写入但没有声明写入",
    "literal_target": "步骤里写了固定的来源、页面或修订号",
    "missing_request_id": "步骤缺少 $run.* 形式的请求编号",
}

#: Refusals of the library, in the words the user needs to act on.
LIBRARY_TEXT = {
    "invalid_plugin_id": "标识不合法",
    "invalid_kind": "类型不合法",
    "invalid_payload": "声明无法序列化",
    "payload_too_large": "草稿超过 256 KiB",
    "kind_conflict": "同一标识已属于另一种类型",
    "version_conflict": "该版本号已存在",
    "invalid_version": "版本号不连续",
    "write_failed": "写入个人库失败",
    "library_unreadable": "个人库清单无法读取",
    "revision_unreadable": "修订文件无法读取",
    "content_mismatch": "修订内容与记录的摘要不符",
    "revision_missing": "修订不存在",
    "entry_missing": "条目不存在",
    "revision_not_usable": "只有可用且启用的修订才能设为默认版本",
    "revision_referenced": "仍被流程引用",
    "revision_default": "这是默认版本",
    "last_usable": "删除后就没有可用版本了",
}


def library_reason(exc) -> str:
    """One line for a refused library call, with the versions or flows it names."""
    code = str(getattr(exc, "code", "") or "")
    text = LIBRARY_TEXT.get(code, code or str(exc))
    details = dict(getattr(exc, "details", None) or {})
    if details.get("version") is not None:
        text += f"（v{details['version']}）"
    flows = details.get("flows") or ()
    if flows:
        text += "：" + "、".join(f"{item.get('plugin_id')} v{item.get('version')}" for item in flows)
    return text


def flow_problem_text(problem) -> str:
    """One static problem as a line: where it is, what it is and what it names."""
    code = str(problem.get("code", ""))
    where = str(problem.get("field", "") or "")
    named = [str(problem[key]) for key in ("action", "reference", "input", "write") if problem.get(key)]
    text = PROBLEM_TEXT.get(code, code)
    if named:
        text += "（" + "，".join(named) + "）"
    return (where + " · " + text) if where else text


def flow_error_text(exc) -> str:
    """A refused binding or parameter, in one line."""
    code = str(getattr(exc, "code", "") or "")
    texts = {
        "missing_parameter": "还有参数没有填写",
        "invalid_parameter": "参数值不符合声明",
        "unknown_parameter": "出现了声明之外的参数",
        "dependency_unavailable": "没有可用且启用的默认版本，无法升级",
        "not_bound": "这条流程没有绑定该算法",
        "unknown_page": "流程里有步骤引用了未在本次生成的页面",
        "undescribed_page": "流程缺少对目标页的 describe_page 步骤",
        "mixed_sources": "这些调用跨了多个数据源，无法组成一条流程",
        "no_calls": "没有可保存的成功工具调用",
    }
    text = texts.get(code, code or str(exc))
    details = dict(getattr(exc, "details", None) or {})
    if details.get("parameter"):
        text += f"（{details['parameter']}）"
    return text


class FlowDraftDialog(QDialog):
    """Review one flow declaration, save it as a draft, publish it after a static pass."""

    def __init__(self, declaration, library, parent=None, *, plugin_id="", on_result=None):
        super().__init__(parent)
        self.setWindowTitle("审阅流程草稿")
        self.declaration = dict(declaration or {})
        self.library = library
        self.on_result = on_result
        self.outcome = None
        self.saved_version = None
        self.problems = []
        self._build()
        self.name.setText(str(self.declaration.get("name") or ""))
        self.plugin_id.setText(str(plugin_id or self._suggest_id()))
        self._refresh_checks()

    # ------------------------------------------------------------------ 布局

    def _build(self):
        self.resize(760, 640)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        layout.addWidget(_note("审阅不会执行任何步骤。发布只表示这份声明通过了静态检查，"
                               "之后仍要在运行面板里按参数重新确认。"))

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.name = QLineEdit(self)
        self.name.setMaxLength(80)
        self.name.setPlaceholderText("给这条流程起一个名字")
        form.addRow("名称", self.name)
        self.plugin_id = QLineEdit(self)
        self.plugin_id.setMaxLength(48)
        self.plugin_id.setPlaceholderText("例如 dual-edc")
        self.plugin_id.setToolTip("小写字母开头，只能含小写字母、数字、下划线和连字符，共 2–48 个字符")
        form.addRow("标识", self.plugin_id)
        self.description = QLabel(str(self.declaration.get("description") or "（没有描述）"), self)
        self.description.setWordWrap(True)
        self.description.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.description.setStyleSheet(f"color: {theme.TEXT_2};")
        form.addRow("描述", self.description)
        root = getattr(self.library, "root", None)
        location = QLabel(f"个人插件库：{root}" if root else "此窗口没有个人插件库，只能审阅。", self)
        location.setWordWrap(True)
        location.setTextInteractionFlags(Qt.TextSelectableByMouse)
        location.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        form.addRow("保存到", location)
        layout.addLayout(form)

        layout.addWidget(self._section("步骤"))
        self.steps = self._table(("编号", "动作", "参数绑定"), (120, 170, 380))
        layout.addWidget(self.steps, 2)

        layout.addWidget(self._section("参数"))
        self.parameters = self._table(("名称", "类型", "单位", "默认值", "必填"), (150, 110, 80, 220, 60))
        layout.addWidget(self.parameters, 1)

        self.binding = QLabel("", self)
        self.binding.setWordWrap(True)
        self.binding.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.binding.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.binding)

        layout.addWidget(self._section("静态检查"))
        self.problems_view = QLabel("", self)
        self.problems_view.setWordWrap(True)
        self.problems_view.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.problems_view)

        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.status)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.save_button = _button("保存草稿", self.save_draft, "secondary")
        self.publish_button = _button("校验并发布", self.publish, "primary")
        self.cancel_button = _button("取消", self.reject, "quiet")
        row.addWidget(self.save_button)
        row.addWidget(self.publish_button)
        row.addStretch(1)
        row.addWidget(self.cancel_button)
        layout.addLayout(row)

        self.name.textChanged.connect(self._refresh_checks)
        self.plugin_id.textChanged.connect(self._refresh_checks)
        self._fill_steps()
        self._fill_parameters()
        self._fill_binding()

    @staticmethod
    def _section(text):
        label = QLabel(text)
        label.setStyleSheet(theme.card_title_qss())
        return label

    def _table(self, titles, widths):
        table = QTableWidget(0, len(titles), self)
        table.setHorizontalHeaderLabels(list(titles))
        table.verticalHeader().setVisible(False)
        table.setShowGrid(False)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setWordWrap(False)
        header = table.horizontalHeader()
        for index, width in enumerate(widths):
            table.setColumnWidth(index, width)
        header.setStretchLastSection(True)
        return table

    def _fill_steps(self):
        steps = [step for step in self.declaration.get("steps") or () if isinstance(step, dict)]
        self.steps.setRowCount(len(steps))
        for row, step in enumerate(steps):
            args = step.get("args") if isinstance(step.get("args"), dict) else {}
            if step.get("digest"):
                args = dict(args, 绑定摘要=str(step["digest"])[:12])
            self.steps.setItem(row, 0, QTableWidgetItem(str(step.get("id", ""))))
            self.steps.setItem(row, 1, QTableWidgetItem(str(step.get("action", ""))))
            item = QTableWidgetItem(json.dumps(args, ensure_ascii=False, sort_keys=True))
            item.setToolTip(json.dumps(step, ensure_ascii=False, indent=2))
            self.steps.setItem(row, 2, item)

    def _fill_parameters(self):
        params = [item for item in self.declaration.get("parameters") or () if isinstance(item, dict)]
        self.parameters.setRowCount(len(params))
        for row, item in enumerate(params):
            shown = "—" if "default" not in item else json.dumps(item.get("default"), ensure_ascii=False)
            cells = (str(item.get("name", "")),
                     PARAMETER_LABELS.get(str(item.get("type", "")), str(item.get("type", ""))),
                     str(item.get("unit", "") or "—"), shown,
                     "是" if item.get("required", True) else "否")
            for column, text in enumerate(cells):
                self.parameters.setItem(row, column, QTableWidgetItem(text))

    def _fill_binding(self):
        inputs = [INPUT_LABELS.get(str(item), str(item)) for item in self.declaration.get("inputs") or ()]
        writes = [WRITE_LABELS.get(str(item), str(item)) for item in self.declaration.get("writes") or ()]
        outputs = []
        for item in self.declaration.get("outputs") or ():
            if not isinstance(item, dict):
                continue
            kind = {"page": "结果页", "file": "文件"}.get(str(item.get("kind")), str(item.get("kind", "")))
            step = item.get("step")
            outputs.append(f"第 {step} 步 · {kind}" if step else kind)
        lines = [f"输入：{'、'.join(inputs) or '无'}",
                 f"输出：{'、'.join(outputs) or '无'}",
                 f"会写入：{'、'.join(writes) or '不会写入'}"]
        self.binding.setText("\n".join(lines))

    # ------------------------------------------------------------------ 校验

    def payload(self):
        """The declaration as it would be stored: the edited name and the flow kind."""
        payload = dict(self.declaration)
        payload["kind"] = "flow"
        payload["name"] = self.name.text().strip()
        return payload

    def _problems(self):
        messages = []
        if self.library is None:
            messages.append("此窗口没有个人插件库，无法保存或发布。")
        if PLUGIN_ID.fullmatch(self.plugin_id.text().strip()) is None:
            messages.append("标识 · 需以小写字母开头，只能含小写字母、数字、下划线和连字符，共 2–48 个字符")
        for problem in check_flow(self.payload(), resolve=lambda reference: resolve_action(self.library, reference)):
            messages.append(flow_problem_text(problem))
        return messages

    def _refresh_checks(self):
        self.problems = self._problems()
        if self.problems:
            self.problems_view.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
            shown = "\n".join(f"• {text}" for text in self.problems[:12])
            if len(self.problems) > 12:
                shown += f"\n… 另有 {len(self.problems) - 12} 项"
            self.problems_view.setText(shown)
        else:
            self.problems_view.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 12px;")
            self.problems_view.setText("静态检查通过，可以发布。")
        self.publish_button.setEnabled(not self.problems)
        self.save_button.setEnabled(self.library is not None)

    def _suggest_id(self):
        words = re.findall(r"[a-z0-9]+", str(self.declaration.get("name", "")).lower())
        base = re.sub(r"[-_]{2,}", "-", "-".join(words)).strip("-")[:44]
        if PLUGIN_ID.fullmatch(base) is None:
            base = "flow"
        candidate, index = base, 1
        while self.library is not None and self.library.entry(candidate) is not None:
            index += 1
            candidate = f"{base}-{index}"
        return candidate

    # ------------------------------------------------------------------ 保存

    def _store(self):
        if self.library is None:
            self._fail("此窗口没有个人插件库，无法保存。")
            return None
        plugin_id = self.plugin_id.text().strip()
        if PLUGIN_ID.fullmatch(plugin_id) is None:
            self._refresh_checks()
            self._fail("标识不合法，请先按提示修改。")
            return None
        payload = self.payload()
        try:
            revision = self.library.save_draft(
                plugin_id, "flow", payload, name=payload["name"],
                description=str(payload.get("description") or ""))
        except LibraryError as exc:
            self._fail("保存失败：" + library_reason(exc))
            return None
        self.saved_version = revision.version
        return revision

    def save_draft(self):
        """Store the declaration as a draft; nothing is published or executed."""
        revision = self._store()
        if revision is None:
            return None
        self.outcome = {"plugin_id": self.plugin_id.text().strip(), "version": revision.version,
                        "state": revision.state, "published": False}
        self._status(f"已保存草稿 v{revision.version}（草案，不可调用）。发布前请确认静态检查通过。")
        self._emit()
        return dict(self.outcome)

    def publish(self):
        """Save, check and publish; a static problem keeps the revision a draft."""
        self._refresh_checks()
        if self.problems:
            self._fail("声明还有静态问题，不能发布。")
            return None
        revision = self._store()
        if revision is None:
            return None
        plugin_id = self.plugin_id.text().strip()
        try:
            published = self.library.mark_usable(plugin_id, revision.version,
                                                 {"checked": "static", "problems": 0})
        except LibraryError as exc:
            self._fail("发布失败：" + library_reason(exc))
            return None
        self.outcome = {"plugin_id": plugin_id, "version": published.version,
                        "state": published.state, "published": True}
        self._status(f"已发布 v{published.version}，默认版本已指向它。运行前仍要选择数据源、页面和目录。")
        self._emit()
        return dict(self.outcome)

    def _emit(self):
        if callable(self.on_result) and self.outcome is not None:
            self.on_result(dict(self.outcome))

    def _status(self, text):
        self.status.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        self.status.setText(text)

    def _fail(self, text):
        self.status.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
        self.status.setText(text)


class FlowRunDialog(QDialog):
    """Run one saved flow on a chosen source page; a trial creates nothing."""

    def __init__(self, window, library, parent=None, *, action_id=None):
        super().__init__(parent)
        self.setWindowTitle("运行流程")
        self.host = window
        self.library = library
        self.last_result = None
        self.confirm = None
        self.param_widgets = {}
        self._items = []
        self._payload = {}
        self._session = None
        self._session_key = None
        self._failed = None
        self._build()
        self.reload(action_id)

    # ------------------------------------------------------------------ 布局

    def _build(self):
        self.resize(720, 660)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 12)
        layout.setSpacing(10)

        head = QHBoxLayout()
        head.setSpacing(8)
        head.addWidget(QLabel("流程"))
        self.action = QComboBox(self)
        self.action.setMinimumWidth(320)
        self.action.currentIndexChanged.connect(self._load)
        head.addWidget(self.action, 1)
        layout.addLayout(head)

        self.note = _note("")
        layout.addWidget(self.note)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.source = QComboBox(self)
        self.source.currentIndexChanged.connect(self._source_changed)
        form.addRow("数据源", self.source)
        self.page = QComboBox(self)
        self.page.currentIndexChanged.connect(self._changed)
        form.addRow("页面", self.page)
        row = QHBoxLayout()
        row.setSpacing(8)
        self.directory_edit = QLineEdit(self)
        self.directory_edit.setPlaceholderText("流程会写入文件时需要")
        self.directory_edit.textChanged.connect(self._changed)
        self.pick_directory = _button("选择目录…", self.choose_directory, "secondary")
        row.addWidget(self.directory_edit, 1)
        row.addWidget(self.pick_directory)
        holder = QWidget(self)
        holder.setLayout(row)
        form.addRow("输出目录", holder)
        layout.addLayout(form)

        layout.addWidget(QLabel("参数"))
        self.param_scroll = QScrollArea(self)
        self.param_scroll.setWidgetResizable(True)
        self.param_scroll.setFrameShape(QScrollArea.NoFrame)
        self.param_scroll.setMaximumHeight(190)
        self.param_scroll.setWidget(QWidget(self))
        layout.addWidget(self.param_scroll)

        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        self.trial_button = _button("试算", self.trial, "secondary")
        self.trial_button.setToolTip("按参数试算：不新建结果页，也不写文件")
        self.run_button = _button("运行", self.run, "primary")
        self.retry_button = _button("只补做失败步骤", self.retry, "secondary")
        self.retry_button.setEnabled(False)
        self.retry_button.setToolTip("先运行一次；失败后可以只补做失败的步骤")
        self.close_button = _button("关闭", self.reject, "quiet")
        buttons.addWidget(self.trial_button)
        buttons.addWidget(self.run_button)
        buttons.addWidget(self.retry_button)
        buttons.addStretch(1)
        buttons.addWidget(self.close_button)
        layout.addLayout(buttons)

        self.status = QLabel("", self)
        self.status.setWordWrap(True)
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.status)

        self.table = QTableWidget(0, 6, self)
        self.table.setHorizontalHeaderLabels(["步骤", "动作", "状态", "错误码", "结果页", "文件名"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        header = self.table.horizontalHeader()
        for index, width in enumerate((110, 150, 70, 120, 100, 160)):
            self.table.setColumnWidth(index, width)
        header.setStretchLastSection(True)
        layout.addWidget(self.table, 1)

        self.summary = _note("")
        layout.addWidget(self.summary)
        self._fill_sources()

    # ------------------------------------------------------------------ 数据

    def actions(self):
        """Published entries of the library; an algorithm is listed but cannot be run here."""
        if self.library is None:
            return []
        try:
            return list(self.library.actions())
        except LibraryError:
            return []

    def current_action(self):
        index = self.action.currentIndex()
        if index < 0:
            return None
        action_id = self.action.itemData(index)
        return next((item for item in self._items if item["action_id"] == action_id), None)

    def reload(self, action_id=None):
        """List the library's flows again and select one; nothing is read from disk twice."""
        self._items = self.actions()
        self.action.blockSignals(True)
        self.action.clear()
        for item in self._items:
            label = f"{item['name']} · {item['plugin_id']} v{item['version']}"
            self.action.addItem(label + ("" if item.get("kind") == "flow" else "（算法）"),
                                item["action_id"])
        self.action.blockSignals(False)
        if not self._items:
            self.action.setEnabled(False)
            self.trial_button.setEnabled(False)
            self.run_button.setEnabled(False)
            self.note.setText("个人库里没有可以运行的流程。先在 Agent 对话里保存并发布一条流程。")
            self.param_widgets = {}
            self._set_parameters(QWidget(self))
            self.page.clear()
            return
        self.action.setEnabled(True)
        index = next((row for row, item in enumerate(self._items) if item["action_id"] == action_id), 0)
        self.action.setCurrentIndex(index)
        self._load()

    def _load(self, *_args):
        self._failed = None
        self._prepared_signature = None
        self.last_result = None
        self.table.setRowCount(0)
        self.summary.clear()
        action = self.current_action()
        if action is None:
            self._payload = {}
            self.param_widgets = {}
            self._set_parameters(QWidget(self))
            return
        try:
            payload = self.library.payload(action["plugin_id"], action["version"])
        except LibraryError as exc:
            self._payload = {}
            self.note.setText("无法读取这条流程：" + library_reason(exc))
            self.trial_button.setEnabled(False)
            self.run_button.setEnabled(False)
            self.param_widgets = {}
            self._set_parameters(QWidget(self))
            return
        self._payload = payload
        self._set_parameters(self._parameters(payload))
        self.note.setText(self._describe(action, payload))
        runnable = action.get("kind") == "flow"
        self.trial_button.setEnabled(runnable)
        self.run_button.setEnabled(runnable)
        self._sync_retry()

    def _describe(self, action, payload) -> str:
        inputs = [INPUT_LABELS.get(str(item), str(item)) for item in payload.get("inputs") or ()]
        writes = [WRITE_LABELS.get(str(item), str(item)) for item in payload.get("writes") or ()]
        lines = [str(payload.get("description") or "（没有描述）"),
                 f"版本 v{action['version']} · 输入 {'、'.join(inputs) or '无'} · "
                 f"{'会' if writes else '不会'}写入（{'、'.join(writes) or '无'}）"]
        if action.get("kind") != "flow":
            outputs = "、".join(f"{item.get('name')}（{item.get('kind')}，{item.get('unit') or '无单位'}）"
                               for item in payload.get("outputs") or () if isinstance(item, dict))
            lines = [lines[0], f"算法 · 版本 v{action['version']} · 输入 {'、'.join(inputs) or '无'} · "
                               f"输出 {outputs or '无'}",
                     "算法不能单独运行：把它绑定进流程，宿主在确认后执行。这里只展示标准参数面板。"]
            if isolated_runner() is None:
                lines.append("当前环境未通过运行隔离，生成代码的执行未开放；"
                             "草稿、静态检查和差异审阅不受影响。")
        return "\n".join(lines)

    def _parameters(self, payload) -> QWidget:
        holder = QWidget(self)
        form = QFormLayout(holder)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(6)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.param_widgets = {}
        params = [item for item in payload.get("parameters") or () if isinstance(item, dict)]
        for item in params:
            name = str(item.get("name", ""))
            kind = str(item.get("type", ""))
            label = str(item.get("label") or name)
            unit = str(item.get("unit", "") or "")
            if unit:
                label += f"（{unit}）"
            if not item.get("required", True):
                label += "（可选）"
            widget = self._control(item)
            form.addRow(label, widget)
            self.param_widgets[name] = (kind, widget)
        if not params:
            form.addRow(_note("没有参数。"))
        return holder

    def _set_parameters(self, holder):
        self.param_scroll.setWidget(holder)

    def _control(self, item):
        kind = str(item.get("type", ""))
        default = item.get("default", None)
        if kind == "boolean":
            widget = QCheckBox("启用", self)
            widget.setChecked(bool(default))
            widget.toggled.connect(self._changed)
            return widget
        if kind == "integer":
            widget = QSpinBox(self)
            widget.setRange(0, 10 ** 9)
            widget.setValue(int(default) if isinstance(default, int) and not isinstance(default, bool) else 0)
            widget.valueChanged.connect(self._changed)
            return widget
        if kind in ("number", "quantity"):
            widget = QDoubleSpinBox(self)
            widget.setDecimals(6)
            widget.setRange(-1e9, 1e9)
            widget.setValue(float(default) if isinstance(default, (int, float)) and not isinstance(default, bool) else 0.0)
            widget.valueChanged.connect(self._changed)
            return widget
        widget = QLineEdit(self)
        widget.setMaxLength(128)
        if kind == "selection_ids":
            widget.setPlaceholderText("用逗号分隔，例如 1, 2")
            if isinstance(default, list):
                widget.setText(", ".join(str(value) for value in default))
        elif kind == "filename":
            widget.setPlaceholderText("例如 result.csv")
            widget.setText(str(default) if default else "")
        else:
            widget.setText(str(default) if default else "")
        widget.textChanged.connect(self._changed)
        return widget

    def _fill_sources(self):
        self.source.blockSignals(True)
        self.source.clear()
        for source in self._sources():
            self.source.addItem(f"{source.alias} · {source.session_id[:8]}", source.session_id)
        self.source.blockSignals(False)
        self._fill_pages()

    def _sources(self):
        manager = getattr(self.host, "source_manager", None)
        if manager is None:
            return []
        try:
            return list(manager)
        except TypeError:
            return []

    def _source_object(self, session_id):
        manager = getattr(self.host, "source_manager", None)
        getter = getattr(manager, "get", None)
        return getter(session_id) if callable(getter) else None

    def _source_changed(self, *_args):
        self._fill_pages()
        self._changed()

    def _fill_pages(self):
        source = self._source_object(self.source.currentData())
        self.page.blockSignals(True)
        self.page.clear()
        for page_id in getattr(source, "page_ids", ()) or ():
            self.page.addItem(self._page_label(self.source.currentData(), page_id), page_id)
        self.page.blockSignals(False)
        self._changed()

    def _page_label(self, session_id, page_id) -> str:
        try:
            from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
            spec = resolve_target(self.host, EdcAnalysisRequest(str(session_id), str(page_id))).spec
            return f"{spec.title} · {page_id}"
        except Exception:
            return str(page_id)

    def choose_directory(self):
        start = self.directory_edit.text().strip() or str(Path.home())
        folder = QFileDialog.getExistingDirectory(self, "选择输出目录", start)
        if folder:
            self.directory_edit.setText(folder)

    # ------------------------------------------------------------------ 参数

    def param_values(self) -> dict:
        values = {}
        for name, (kind, widget) in self.param_widgets.items():
            if kind == "boolean":
                values[name] = bool(widget.isChecked())
                continue
            if kind == "integer":
                values[name] = int(widget.value())
                continue
            if kind in ("number", "quantity"):
                values[name] = float(widget.value())
                continue
            text = widget.text().strip()
            if kind == "selection_ids":
                parts = [part.strip() for part in re.split(r"[,，、\s]+", text) if part.strip()]
                if parts:
                    values[name] = parts
                continue
            if text:
                values[name] = text
        return values

    def _prepare(self, quiet=False):
        action = self.current_action()
        if action is None or self.library is None:
            if not quiet:
                self._notify("个人库里没有可以运行的流程。", error=True)
            return None
        if action.get("kind") != "flow":
            if not quiet:
                self._notify("算法条目不能单独运行：生成代码的执行未开放。" if isolated_runner() is None
                             else "算法条目不能单独运行：把它绑定进流程，宿主在确认后执行。", error=True)
            return None
        try:
            payload = self.library.payload(action["plugin_id"], action["version"])
        except LibraryError as exc:
            if not quiet:
                self._notify("无法读取这条流程：" + library_reason(exc), error=True)
            return None
        source_id = self.source.currentData()
        page_id = self.page.currentData()
        if not source_id or not page_id:
            if not quiet:
                self._notify("请先选择数据源和页面。", error=True)
            return None
        try:
            params = parameter_values(payload, self.param_values())
        except FlowError as exc:
            if not quiet:
                self._notify(flow_error_text(exc), error=True)
            return None
        directory = self.directory_edit.text().strip()
        if "directory" in (payload.get("writes") or ()) and not directory:
            if not quiet:
                self._notify("这条流程会写入文件，请先选择输出目录。", error=True)
            return None
        if directory and not Path(directory).is_dir():
            if not quiet:
                self._notify("输出目录不存在，请重新选择。", error=True)
            return None
        return {"action": action, "payload": payload,
                "action_id": f"library:{action['plugin_id']}@{action['version']}",
                "source_id": str(source_id), "page_id": str(page_id),
                "directory": directory, "params": params}

    @staticmethod
    def _signature(prepared):
        return (prepared["action_id"], prepared["source_id"], prepared["page_id"],
                prepared["directory"],
                json.dumps(prepared["params"], sort_keys=True, ensure_ascii=False))

    # ------------------------------------------------------------------ 运行

    def trial(self):
        """Run every step that can run without a page or a file; nothing is registered."""
        prepared = self._prepare()
        if prepared is None:
            return None
        return self._invoke(prepared, trial=True)

    def run(self):
        """Run the flow after confirming what it will create and write."""
        prepared = self._prepare()
        if prepared is None:
            return None
        if prepared["payload"].get("writes") and not self._ask(self._outline(prepared)):
            self._notify("已取消运行，没有执行任何步骤。")
            return None
        return self._invoke(prepared, trial=False)

    def retry(self):
        """Redo only the steps of the last failed run; the earlier results are kept."""
        if not self._failed or not self.retry_button.isEnabled():
            self._notify("先运行一次整条流程；失败后才能只补做失败的步骤。", error=True)
            return None
        prepared = self._prepare()
        if prepared is None:
            return None
        if self._signature(prepared) != self._failed["signature"]:
            self._notify("输入已改变，不能只补做失败步骤；请重新运行整条流程。", error=True)
            self._sync_retry()
            return None
        return self._invoke(prepared, trial=False, only=list(self._failed["steps"]),
                            run_id=self._failed["run_id"], resume=True)

    def _session_for(self, prepared, resume):
        key = (prepared["source_id"],
               str(Path(prepared["directory"]).resolve()) if prepared["directory"] else "")
        if resume and self._session is not None and self._session_key == key:
            return self._session
        self._release_session()
        try:
            self._session = AgentSession(self.host, [prepared["source_id"]],
                                         prepared["directory"] or None,
                                         mode="always", memory=TaskMemory(),
                                         confirm=self._confirm_algorithm)
        except OSError:
            self._notify("输出目录不可用，请重新选择。", error=True)
            return None
        self._session_key = key
        return self._session

    def _release_session(self):
        session, self._session = self._session, None
        self._session_key = None
        if session is not None:
            session.revoke(end_turn=True)

    def _invoke(self, prepared, *, trial, only=None, run_id=None, resume=False):
        session = self._session_for(prepared, resume)
        if session is None:
            return None
        try:
            result = run_flow(session, self.library, prepared["payload"],
                              action_id=prepared["action_id"], source_id=prepared["source_id"],
                              page_id=prepared["page_id"], params=prepared["params"],
                              trial=trial, only=only, run_id=run_id)
        except (LibraryError, FlowError) as exc:
            self._notify(flow_error_text(exc), error=True)
            return None
        self.last_result = result
        self._show(result, trial=trial, prepared=prepared)
        return result

    def _show(self, result, *, trial, prepared):
        steps = [step for step in result.get("steps") or () if isinstance(step, dict)]
        self.table.setRowCount(len(steps))
        for row, step in enumerate(steps):
            status = STATUS_LABELS.get(str(step.get("status")), str(step.get("status", "")))
            cells = (str(step.get("id", "")), str(step.get("action", "")), status,
                     str(step.get("error_code") or ""), str(step.get("result_page_id") or ""),
                     str(step.get("filename") or ""))
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if step.get("status") == "failed":
                    item.setToolTip(str(step.get("error_code") or ""))
                self.table.setItem(row, column, item)
        self._failed = None
        if result.get("ok"):
            text = f"完成 · {len(steps)} 步 · 运行编号 {result.get('run_id', '')}"
            if trial:
                text += " · 试算没有建页、没有写文件"
            if result.get("files"):
                text += " · 文件 " + "、".join(str(name) for name in result["files"])
            self._notify(text)
        else:
            code = str(result.get("error_code") or "")
            reason = _HINTS.get(code, code or "运行未完成")
            failed = str(result.get("failed_step") or "")
            text = f"在第 {failed} 步停止 · {reason}" if failed else reason
            missing = result.get("missing_scopes") or []
            if missing:
                text += " · 缺少授权：" + "、".join(str(item) for item in missing)
            blocked = [item for item in result.get("problems") or () if isinstance(item, dict)]
            for item in blocked[:4]:
                text += f"\n· 第 {item.get('step')} 步 {item.get('action')}：{_DEPENDENCY_TEXT.get(str(item.get('reason')), item.get('reason'))}"
            if result.get("next_action"):
                text += " " + str(result["next_action"])
            self._notify(text, error=True)
            if not trial and failed:
                self._failed = {"run_id": result.get("run_id"), "steps": [failed],
                                "signature": self._signature(prepared)}
        self._sync_retry()

    def _sync_retry(self):
        current = self._prepare(quiet=True) if self.library is not None else None
        ready = bool(self._failed and current and self._signature(current) == self._failed["signature"])
        self.retry_button.setEnabled(ready)
        if ready:
            self.retry_button.setToolTip(
                f"只补做第 {self._failed['steps'][0]} 步（运行编号 {self._failed['run_id']}）")
        else:
            self.retry_button.setToolTip("先运行一次；失败后可以只补做失败的步骤。输入改变后需要整条重跑。")

    def _outline(self, prepared) -> str:
        payload, params = prepared["payload"], prepared["params"]
        steps = [step for step in payload.get("steps") or () if isinstance(step, dict)]
        pages = [str(step.get("id")) for step in steps
                 if step.get("action") == "run_selection_edc"
                 and (step.get("args") or {}).get("register") is True]
        files = []
        for step in steps:
            if step.get("action") != "export_1d":
                continue
            name = _bound((step.get("args") or {}).get("filename"), params)
            files.append((str(step.get("id")), name))
        lines = ["将执行这条流程："]
        if pages:
            lines.append("· 新建结果页：步骤 " + "、".join(pages) + "（不切换当前页面）")
        if files:
            lines.append("· 写入目录：" + (prepared["directory"] or "未选择"))
            for step_id, name in files:
                lines.append(f"   - {step_id}：{name}")
        lines.append("确认后运行；写入失败时，只补做失败的步骤。")
        return "\n".join(lines)

    def _confirm_algorithm(self, _name, detail) -> bool:
        """Show what generated code will read and compute; nothing runs without a yes."""
        test = detail.get("test") or {}
        outputs = "、".join(f"{item.get('name')}（{item.get('kind')}，{item.get('unit') or '无单位'}）"
                           for item in detail.get("outputs") or () if isinstance(item, dict))
        text = "\n".join([
            "将用这个算法读取真实数据：",
            f"· 修订：{detail['action']}（内容摘要 {str(detail['digest'])[:12]}）",
            f"· 合成测试：{'已通过' if test.get('passed') else '未通过'}",
            f"· 数据源：{detail['source_id']}",
            f"· 页面：{detail['page_title']}（{detail['page_kind']}）",
            f"· 坐标：x = {detail['axes']['x']}，y = {detail['axes']['y']}",
            f"· 参数：{json.dumps(detail['params'], ensure_ascii=False, sort_keys=True)}",
            f"· 输出：{outputs or '无'}",
            "· 计算定义：展开「详细信息」查看算法源码。",
            "确认后才读取页面数据；版本、页面或参数变化时会重新确认。",
        ])
        if callable(self.confirm):
            return bool(self.confirm(text))
        box = QMessageBox(self)
        box.setWindowTitle("运行算法")
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        box.setDetailedText(str(detail.get("source") or ""))
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec_() == QMessageBox.Yes

    def _ask(self, text) -> bool:
        if callable(self.confirm):
            return bool(self.confirm(text))
        box = QMessageBox(self)
        box.setWindowTitle("运行流程")
        box.setTextFormat(Qt.PlainText)
        box.setText(text)
        box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        box.setDefaultButton(QMessageBox.No)
        return box.exec_() == QMessageBox.Yes

    def _changed(self, *_args):
        self._sync_retry()

    def _notify(self, text, *, error=False):
        self.status.setStyleSheet(
            f"color: {theme.DANGER if error else theme.TEXT_1}; font-size: 12px;")
        self.status.setText(text)
        self.summary.setText(text)

    def closeEvent(self, event):
        self._release_session()
        super().closeEvent(event)


_DEPENDENCY_TEXT = {
    "missing": "绑定的算法版本不存在",
    "not_usable": "绑定的算法版本还不是可用版本",
    "content_mismatch": "绑定的算法内容与库里记录不符",
    "disabled": "绑定的算法或其条目已停用",
    "execution_unavailable": "这个算法没有执行入口，不能运行",
}


def _bound(value, params):
    """A filename as it will be bound: a $name reference reads the run's parameter."""
    if isinstance(value, str) and value.startswith("$") and len(value) > 1:
        value = params.get(value[1:], value)
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return str(value or "")

