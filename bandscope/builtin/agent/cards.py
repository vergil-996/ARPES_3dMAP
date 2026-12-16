# -*- coding: utf-8 -*-
"""Agent 交互卡片：提问、计划、目标、权限、插件、Skill 预览与路径选择。

等价覆盖旧 `ui/agent_cards.py` 的卡片模型与命令分发；拆分到 2.0 后所有动作只经
对话框/控制器公开方法（dispatch），卡片自身不持有运行时或访问宿主私有字段。
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Mapping, Optional

from PyQt5 import QtCore, QtWidgets


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value)


def _bullets(value: Any) -> str:
    if not value:
        return ""
    if isinstance(value, (list, tuple)):
        lines = []
        for item in value:
            if isinstance(item, Mapping):
                label = item.get("text") or item.get("title") or item.get("label") or item
            else:
                label = item
            text = _text(label).strip()
            if text:
                lines.append("• " + text)
        return "\n".join(lines)
    return _text(value)


class CardFrame(QtWidgets.QFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._card = dict(card)
        self._dispatch = dispatch
        self.setFrameShape(QtWidgets.QFrame.StyledPanel)
        self.setObjectName("agent_card_" + _text(card.get("kind") or "card"))
        self._layout = QtWidgets.QVBoxLayout(self)
        self._layout.setContentsMargins(10, 8, 10, 8)
        self._layout.setSpacing(6)

    def card_id(self) -> str:
        return _text(self._card.get("card_id"))

    def _send(self, *args: Any, **kwargs: Any) -> Any:
        if callable(self._dispatch):
            return self._dispatch(*args, **kwargs)
        return None

    def update_card(self, card: Mapping[str, Any]) -> None:
        self._card = dict(card)

    def _title(self, text: str) -> None:
        label = QtWidgets.QLabel(_text(text), self)
        label.setStyleSheet("font-weight: 600;")
        label.setWordWrap(True)
        self._layout.addWidget(label)

    def _section(self, title: str, value: Any, *, bullets: bool = False) -> None:
        body = _bullets(value) if bullets else _text(value)
        if not body.strip():
            return
        label = QtWidgets.QLabel(f"{title}\n{body}", self)
        label.setWordWrap(True)
        label.setTextInteractionFlags(QtCore.Qt.TextSelectableByMouse)
        self._layout.addWidget(label)


class QuestionCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._inputs: Dict[str, Any] = {}
        self._build()

    def _build(self) -> None:
        self._title("需要你确认几个选择")
        questions = list(self._card.get("questions") or ())
        for index, question in enumerate(questions):
            if not isinstance(question, Mapping):
                continue
            qid = _text(question.get("id") or f"q{index + 1}")
            box = QtWidgets.QWidget(self)
            box.setObjectName(f"agent_question_{qid}")
            form = QtWidgets.QVBoxLayout(box)
            form.setContentsMargins(0, 0, 0, 0)
            prompt = QtWidgets.QLabel(_text(question.get("prompt")), box)
            prompt.setWordWrap(True)
            form.addWidget(prompt)
            context_text = _text(question.get("context"))
            if context_text:
                context_label = QtWidgets.QLabel(context_text, box)
                context_label.setWordWrap(True)
                form.addWidget(context_label)
            multiple = _text(question.get("selection") or "single") == "multiple"
            option_widgets: List[QtWidgets.QAbstractButton] = []
            for option in list(question.get("options") or ()):
                if not isinstance(option, Mapping):
                    continue
                oid = _text(option.get("id"))
                label = _text(option.get("label") or oid)
                if option.get("recommended"):
                    label += "（推荐）"
                widget = (QtWidgets.QCheckBox if multiple else QtWidgets.QRadioButton)(label, box)
                widget.setObjectName(f"agent_option_{qid}_{oid}")
                widget.setProperty("optionId", oid)
                widget.setToolTip(_text(option.get("reason")))
                form.addWidget(widget)
                option_widgets.append(widget)
            text_input = None
            if question.get("allow_text"):
                text_input = QtWidgets.QLineEdit(box)
                text_input.setObjectName(f"agent_question_text_{qid}")
                text_input.setPlaceholderText("请输入" + (f"（{question.get('unit')}）" if question.get("unit") else ""))
                form.addWidget(text_input)
            self._inputs[qid] = {
                "multiple": multiple,
                "options": option_widgets,
                "text": text_input,
            }
            self._layout.addWidget(box)
        status = _text(self._card.get("status") or "open")
        row = QtWidgets.QHBoxLayout()
        submit = QtWidgets.QPushButton("提交回答", self)
        submit.setObjectName("agent_question_submit")
        cancel = QtWidgets.QPushButton("取消", self)
        cancel.setObjectName("agent_question_cancel")
        row.addWidget(submit)
        row.addWidget(cancel)
        self._layout.addLayout(row)
        submit.clicked.connect(lambda _checked=False: self._submit())
        cancel.clicked.connect(lambda _checked=False: self._send("question_cancel", self.card_id()))
        if status != "open":
            submit.setEnabled(False)
            cancel.setEnabled(False)
            state = QtWidgets.QLabel(f"状态：{status}", self)
            self._layout.addWidget(state)

    def collect(self) -> Dict[str, List[str]]:
        answers: Dict[str, List[str]] = {}
        for qid, entry in self._inputs.items():
            values: List[str] = []
            for widget in entry["options"]:
                if widget.isChecked():
                    values.append(str(widget.property("optionId")))
            text_widget = entry.get("text")
            if text_widget is not None and text_widget.text().strip():
                values.append(text_widget.text().strip())
            answers[qid] = values
        return answers

    def _submit(self) -> None:
        self._send("question_answer", self.card_id(), self.collect())

    def _cancel(self) -> None:
        self._send("question_cancel", self.card_id())


class PlanCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None, *, active: bool = True) -> None:
        super().__init__(card, dispatch, parent)
        self._active = active
        self._build()

    def _build(self) -> None:
        plan = self._card.get("plan") or {}
        self._title("计划待你确认")
        self._section("目标", plan.get("goal") or "")
        self._section("交付物", plan.get("deliverables") or (), bullets=True)
        self._section("范围", plan.get("scope") or "")
        self._section("不包含", plan.get("excluded") or (), bullets=True)
        self._section("关键选择", plan.get("choices") or (), bullets=True)
        self._section("假设", plan.get("assumptions") or (), bullets=True)
        self._section("步骤", plan.get("steps") or (), bullets=True)
        self._section("预计变更", plan.get("changes") or (), bullets=True)
        self._section("验证方法", plan.get("verification") or "")
        row = QtWidgets.QHBoxLayout()
        self.approve_button = QtWidgets.QPushButton("批准并执行", self)
        self.approve_button.setObjectName("agent_plan_approve")
        self.reject_button = QtWidgets.QPushButton("暂不执行", self)
        self.reject_button.setObjectName("agent_plan_reject")
        edit_button = QtWidgets.QPushButton("编辑计划", self)
        edit_button.setObjectName("agent_plan_edit")
        row.addWidget(self.approve_button)
        row.addWidget(self.reject_button)
        row.addWidget(edit_button)
        self._layout.addLayout(row)
        self.approve_button.clicked.connect(lambda: self._trigger("approve"))
        self.reject_button.clicked.connect(lambda: self._trigger("reject"))
        edit_button.clicked.connect(lambda: self._trigger("edit"))
        status = _text(self._card.get("status") or "open")
        if status != "open":
            self.approve_button.setEnabled(False)
            self.reject_button.setEnabled(False)
            edit_button.setEnabled(False)

    def _trigger(self, action: str) -> None:
        self._send("plan_action", self.card_id(), int(self._card.get("version") or 1), action)


class GoalCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._build()

    def _build(self) -> None:
        self._title("目标与验收条件")
        goal = _text(self._card.get("goal") or "")
        if goal:
            self._section("目标", goal)
        criteria = list(self._card.get("criteria") or ())
        for item in criteria:
            if isinstance(item, Mapping):
                row = QtWidgets.QLabel(
                    f"[{item.get('state', 'pending')}] {item.get('text', '')}"
                    + (f"（依据：{item.get('evidence')}）" if item.get("evidence") else ""),
                    self,
                )
                row.setWordWrap(True)
                self._layout.addWidget(row)
        if self._card.get("reason"):
            self._section("说明", self._card.get("reason"))
        usage = self._card.get("usage")
        if isinstance(usage, Mapping):
            self._section("用量", f"tokens={usage.get('tokens', 0)} context={usage.get('context_tokens', 0)}")


class PermissionCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._build()

    def _build(self) -> None:
        self._title("需要你的操作许可")
        self._section("工具", self._card.get("tool") or "")
        self._section("类别", self._card.get("op_class") or "")
        self._section("说明", self._card.get("message") or "")
        row = QtWidgets.QHBoxLayout()
        self.approve_button = QtWidgets.QPushButton("允许本次操作", self)
        self.approve_button.setObjectName("agent_permission_approve")
        self.decline_button = QtWidgets.QPushButton("拒绝", self)
        self.decline_button.setObjectName("agent_permission_decline")
        row.addWidget(self.approve_button)
        row.addWidget(self.decline_button)
        self._layout.addLayout(row)
        self.approve_button.clicked.connect(lambda: self._send("permission_approve", self.card_id()))
        self.decline_button.clicked.connect(lambda: self._send("permission_decline", self.card_id()))
        status = _text(self._card.get("status") or "open")
        if status != "open":
            self.approve_button.setEnabled(False)
            self.decline_button.setEnabled(False)


class PluginCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._build()

    def _build(self) -> None:
        project = self._card.get("project") or {}
        self._title("插件工程：" + _text(self._card.get("project_id") or project.get("project_id") or ""))
        if isinstance(project, Mapping):
            details = []
            for key in ("name", "version", "status", "digest", "content_sha256", "summary"):
                if project.get(key):
                    details.append(f"{key}: {project.get(key)}")
            if details:
                self._section("状态", "\n".join(details))
        self._section("最近动作", self._card.get("last_action") or "")
        row = QtWidgets.QHBoxLayout()
        for action, label, name in (
            ("check", "检查", "agent_plugin_check"),
            ("test", "测试", "agent_plugin_test"),
            ("load", "热加载", "agent_plugin_load"),
            ("reload", "热重载", "agent_plugin_reload"),
            ("rollback", "回滚", "agent_plugin_rollback"),
        ):
            button = QtWidgets.QPushButton(label, self)
            button.setObjectName(name)
            button.clicked.connect(lambda _checked=False, act=action: self._send("plugin_action", self.card_id(), act))
            row.addWidget(button)
            setattr(self, f"{action}_button", button)
        self._layout.addLayout(row)
        self._section("边界", "安装与导出只能由用户在界面上显式确认，Agent 不提供入口。")


class SkillPreviewCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._build()

    def _build(self) -> None:
        self._title("Skill 预览（可编辑）")
        form = QtWidgets.QFormLayout()
        self.name_edit = QtWidgets.QLineEdit(_text(self._card.get("name")), self)
        self.name_edit.setObjectName("agent_skill_name")
        self.summary_edit = QtWidgets.QLineEdit(_text(self._card.get("summary")), self)
        self.summary_edit.setObjectName("agent_skill_summary")
        self.body_edit = QtWidgets.QPlainTextEdit(_text(self._card.get("body")), self)
        self.body_edit.setObjectName("agent_skill_body")
        form.addRow("名称", self.name_edit)
        form.addRow("简介", self.summary_edit)
        form.addRow("正文", self.body_edit)
        self._layout.addLayout(form)
        row = QtWidgets.QHBoxLayout()
        save = QtWidgets.QPushButton("另存为新 Skill", self)
        save.setObjectName("agent_skill_save")
        replace = QtWidgets.QPushButton("替换已有", self)
        replace.setObjectName("agent_skill_replace")
        cancel = QtWidgets.QPushButton("取消", self)
        cancel.setObjectName("agent_skill_cancel")
        row.addWidget(save)
        row.addWidget(replace)
        row.addWidget(cancel)
        self._layout.addLayout(row)
        save.clicked.connect(lambda: self._send("skill_action", self.card_id(), "save", **self._edits()))
        replace.clicked.connect(lambda: self._send("skill_action", self.card_id(), "replace", **self._edits()))
        cancel.clicked.connect(lambda: self._send("skill_action", self.card_id(), "cancel"))

    def _edits(self) -> Dict[str, Any]:
        return {
            "name": self.name_edit.text(),
            "summary": self.summary_edit.text(),
            "body": self.body_edit.toPlainText(),
        }


class ChoiceCard(CardFrame):
    def __init__(self, card: Mapping[str, Any], dispatch: Callable[..., Any],
                 parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(card, dispatch, parent)
        self._build()

    def _build(self) -> None:
        self._title(_text(self._card.get("title") or "请选择"))
        self._section("说明", self._card.get("message") or "")
        for choice in list(self._card.get("choices") or ()):
            if isinstance(choice, Mapping):
                cid = _text(choice.get("id"))
                label = _text(choice.get("label") or cid)
            else:
                cid = label = _text(choice)
            button = QtWidgets.QPushButton(label, self)
            button.setObjectName(f"agent_choice_{cid}")
            button.clicked.connect(lambda _checked=False, value=cid: self._send("choice_action", self.card_id(), value))
            self._layout.addWidget(button)


class _FallbackCard(CardFrame):
    def _build(self) -> None:
        self._title("Agent 记录")
        self._section("内容", self._card.get("text") or self._card.get("kind") or "")


def make_card(card: Mapping[str, Any], dispatch: Callable[..., Any], *,
              active: bool = True, parent: Optional[QtWidgets.QWidget] = None) -> CardFrame:
    kind = _text(card.get("kind"))
    if kind == "question":
        return QuestionCard(card, dispatch, parent)
    if kind == "plan":
        return PlanCard(card, dispatch, parent, active=active)
    if kind == "goal":
        return GoalCard(card, dispatch, parent)
    if kind == "permission":
        return PermissionCard(card, dispatch, parent)
    if kind == "plugin":
        return PluginCard(card, dispatch, parent)
    if kind == "skill":
        return SkillPreviewCard(card, dispatch, parent)
    if kind == "choice":
        return ChoiceCard(card, dispatch, parent)
    return _FallbackCard(card, dispatch, parent)


__all__ = [
    "CardFrame", "QuestionCard", "PlanCard", "GoalCard", "PermissionCard",
    "PluginCard", "SkillPreviewCard", "ChoiceCard", "make_card",
]
