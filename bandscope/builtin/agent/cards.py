"""Agent conversation cards: clarification, plan, goal progress, plugin, Skill preview and choice.

Every card is a pure view over its JSON-safe payload (plan §8.7). User actions are forwarded
through the dispatch callback supplied by the window; the card never owns business state, so a
card widget can be rebuilt from its payload at any time.
"""
from __future__ import annotations

import json

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QAction, QButtonGroup, QCheckBox, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QPlainTextEdit, QRadioButton, QVBoxLayout, QWidget,
)

from bandscope.ui import theme
from .language import ui
from .widgets import FlowLayout, _button, _mono, _note

CARD_KINDS = ("question", "plan", "goal", "plugin", "skill_preview", "choice", "permission")
ENTRY_CARD_KINDS = {
    "question": "question",
    "plan": "plan",
    "goal": "goal",
    "plugin": "plugin",
    "skill": "skill_preview",
    "skill_preview": "skill_preview",
    "choice": "choice",
    "permission": "permission",
}


def _clear_layout(layout):
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            # Never detach or destroy the emitting button synchronously inside its own click
            # handler: hide now and let deleteLater retire it after the signal returns.
            widget.hide()
            widget.deleteLater()
        elif item.layout() is not None:
            _clear_layout(item.layout())


def _text(value):
    """Render a payload field that may be a string, a list or a mapping as plain text."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            rendered = _text(item)
            if rendered:
                parts.append(f"{key}：{rendered}")
        return "\n".join(parts)
    if isinstance(value, (list, tuple)):
        lines = []
        for item in value:
            rendered = _text(item)
            if rendered:
                lines.append(rendered)
        return "\n".join(lines)
    return str(value)


def _bullets(value):
    if isinstance(value, (list, tuple)):
        parts = [_text(item) for item in value]
        parts = [part for part in parts if part]
        return "\n".join(f"• {part}" for part in parts)
    return _text(value)


class CardFrame(QFrame):
    """Shared frame: rounded surface, vertical layout, rebuild-on-update."""

    def __init__(self, card, dispatch, parent=None):
        super().__init__(parent)
        self.card = view_payload(card or {})
        self.dispatch = dispatch
        self.setObjectName("agent_card_" + str(self.card.get("kind", "card")))
        self.setProperty("agentCard", True)
        self.setStyleSheet(
            f"QFrame[agentCard='true'] {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}"
            "QFrame[agentCard='true'] QLabel { background: transparent; }")
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(12, 10, 12, 10)
        self._layout.setSpacing(6)
        self._build()

    def apply_theme(self):
        self.setStyleSheet(
            f"QFrame[agentCard='true'] {{ background: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}"
            "QFrame[agentCard='true'] QLabel { background: transparent; }")

    @property
    def card_id(self):
        return str(self.card.get("id") or "")

    def _reset(self):
        _clear_layout(self._layout)

    def _title(self, text):
        label = QLabel(text)
        label.setStyleSheet(theme.card_title_qss())
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        return label

    def _section(self, title, value, *, bullets=False):
        text = _bullets(value) if bullets else _text(value)
        if not text:
            return None
        label = QLabel(title)
        label.setStyleSheet(theme.field_label_qss())
        body = _note(text)
        if self.card.get("kind") in ("plan", "goal", "skill_preview"):
            body.setProperty("i18nSkip", True)
        body.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self._layout.addWidget(label)
        self._layout.addWidget(body)
        return body

    def _send(self, *args, **kwargs):
        if callable(self.dispatch):
            return self.dispatch(*args, **kwargs)
        return None

    def update_card(self, card):
        self.card = view_payload(card or {})
        self._reset()
        self._build()

    def _build(self):
        raise NotImplementedError


# ----------------------------------------------------------------- question card

class QuestionCard(CardFrame):
    """1–3 clarification questions with options, a recommended mark, free text and a Q&A record."""

    def __init__(self, card, dispatch, parent=None):
        self.option_widgets = {}
        self.text_edits = {}
        self.groups = {}
        self.step_pages = []
        self.step_bar = None
        self.step_label = None
        self.prev_button = None
        self.next_button = None
        self.submit_button = None
        self.cancel_button = None
        self.error = None
        self._current_step = 0
        self._question_ids = []
        super().__init__(card, dispatch, parent)

    @staticmethod
    def _option_tip_style():
        return (
            f"QToolTip {{ background-color: {theme.BG_2}; color: {theme.TEXT_1};"
            f" border: 1px solid {theme.BORDER_HEX}; padding: 6px 8px; }}"
        )

    def apply_theme(self):
        super().apply_theme()
        for options in self.option_widgets.values():
            for option in options.values():
                if option.toolTip():
                    option.setStyleSheet(self._option_tip_style())

    def _reset(self):
        self.option_widgets = {}
        self.text_edits = {}
        self.groups = {}
        self.step_pages = []
        self.step_bar = None
        self.step_label = None
        self.prev_button = None
        self.next_button = None
        self.submit_button = None
        self.cancel_button = None
        self.error = None
        super()._reset()

    def update_card(self, card):
        incoming = view_payload(card or {})
        incoming_status = str(incoming.get("status") or "open").strip().lower()
        incoming_questions = [q for q in (incoming.get("questions") or []) if isinstance(q, dict)]
        incoming_qids = [str(q.get("id") or i) for i, q in enumerate(incoming_questions)]
        draft_selected = {}
        draft_text = {}
        keep_draft = (
            incoming_status not in ("answered", "cancelled")
            and bool(incoming_qids)
            and incoming_qids == self._question_ids
        )
        if keep_draft:
            for qid, widgets in self.option_widgets.items():
                draft_selected[qid] = [oid for oid, widget in widgets.items() if widget.isChecked()]
            for qid, edit in self.text_edits.items():
                draft_text[qid] = edit.text()
            saved_step = self._current_step
        else:
            saved_step = 0
        self.card = incoming
        self._current_step = max(0, min(saved_step, max(0, len(incoming_questions) - 1)))
        self._reset()
        self._build()
        if keep_draft:
            for qid, selected in draft_selected.items():
                widgets = self.option_widgets.get(qid, {})
                for oid in selected:
                    widget = widgets.get(oid)
                    if widget is not None:
                        widget.setChecked(True)
            for qid, text in draft_text.items():
                edit = self.text_edits.get(qid)
                if edit is not None:
                    edit.setText(text)

    @staticmethod
    def _multiple(question):
        return str(question.get("selection") or "single").strip().lower() in (
            "multiple", "multi", "multi_select", "multi-select", "checkbox", "多选")

    def _answer_text(self, question, answers):
        answer = answers.get(question.get("id")) if isinstance(answers, dict) else None
        labels = {str(opt.get("id")): str(opt.get("label") or opt.get("id") or "")
                  for opt in (question.get("options") or [])}
        pieces = []
        if isinstance(answer, dict):
            selected = (answer.get("selected") or answer.get("selection")
                        or answer.get("options") or answer.get("choice") or [])
            if isinstance(selected, str):
                selected = [selected]
            for item in selected:
                key = str(item)
                pieces.append(labels.get(key, key))
            text = str(answer.get("text") or "").strip()
            if text:
                unit = str(question.get("unit") or "").strip()
                pieces.append(text + (f" {unit}" if unit else ""))
        elif isinstance(answer, (list, tuple)):
            for item in answer:
                key = str(item)
                pieces.append(labels.get(key, key))
        elif isinstance(answer, str) and answer.strip():
            pieces.append(answer.strip())
        return "；".join(piece for piece in pieces if piece)

    def _build(self):
        status = str(self.card.get("status") or "open").strip().lower()
        questions = [q for q in (self.card.get("questions") or []) if isinstance(q, dict)]
        self._question_ids = [str(q.get("id") or i) for i, q in enumerate(questions)]
        if status in ("answered", "cancelled"):
            title = self._title("已回答的问题" if status == "answered" else "已取消询问")
            self._layout.addWidget(title)
            answers = self.card.get("answers") or self.card.get("responses") or {}
            for question in questions:
                prompt = str(question.get("prompt") or "")
                label = QLabel(f"问：{prompt}")
                label.setStyleSheet(theme.field_label_qss())
                label.setWordWrap(True)
                self._layout.addWidget(label)
                if status == "answered":
                    answer = self._answer_text(question, answers) or "已提交回答"
                    record = QLabel(f"答：{answer}")
                    record.setWordWrap(True)
                    record.setTextFormat(Qt.PlainText)
                    record.setTextInteractionFlags(Qt.TextSelectableByMouse)
                else:
                    record = _note("已取消本次询问。")
                self._layout.addWidget(record)
            return
        total = len(questions)
        stepped = total > 1
        self._current_step = max(0, min(self._current_step, total - 1)) if stepped else 0
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        header.addWidget(self._title("需要你回答"), 1)
        if stepped:
            self.step_bar = QWidget()
            bar_layout = QHBoxLayout(self.step_bar)
            bar_layout.setContentsMargins(0, 0, 0, 0)
            bar_layout.setSpacing(4)
            self.step_label = QLabel(f"{self._current_step + 1}/{total}")
            self.step_label.setObjectName("agent_question_step_label")
            self.step_label.setStyleSheet(
                f"QLabel {{ color: {theme.TEXT_2}; font-size: 11px; font-weight: 600;"
                f" border: 1px solid {theme.BORDER_HEX}; border-radius: 4px; padding: 1px 6px; }}")
            bar_layout.addWidget(self.step_label)
            header.addWidget(self.step_bar)
        self._layout.addLayout(header)
        self.option_widgets = {}
        self.text_edits = {}
        self.groups = {}
        self.step_pages = []
        for index, question in enumerate(questions):
            qid = str(question.get("id") or index)
            page = QWidget()
            page.setObjectName(f"agent_question_step_{index + 1}")
            page_layout = QVBoxLayout(page)
            page_layout.setContentsMargins(0, 0, 0, 0)
            page_layout.setSpacing(6)
            prompt = QLabel(str(question.get("prompt") or ""))
            generated = not (self.card.get("project_choices") or self.card.get("local_calculation"))
            prompt.setProperty("i18nSkip", generated)
            prompt.setStyleSheet(theme.card_title_qss())
            prompt.setWordWrap(True)
            prompt.setTextFormat(Qt.PlainText)
            page_layout.addWidget(prompt)
            context = str(question.get("context") or "").strip()
            if context:
                context_label = _note(context)
                context_label.setProperty("i18nSkip", generated)
                page_layout.addWidget(context_label)
            options = [opt for opt in (question.get("options") or []) if isinstance(opt, dict)]
            multiple = self._multiple(question)
            group = None
            if not multiple and options:
                group = QButtonGroup(page)
                group.setExclusive(True)
                self.groups[qid] = group
            widgets = {}
            for opt in options:
                oid = str(opt.get("id"))
                label = str(opt.get("label") or oid)
                row = QWidget()
                box = QVBoxLayout(row)
                box.setContentsMargins(0, 0, 0, 0)
                box.setSpacing(2)
                line = QHBoxLayout()
                line.setContentsMargins(0, 0, 0, 0)
                line.setSpacing(6)
                widget = QCheckBox(label) if multiple else QRadioButton(label)
                widget.setProperty("i18nSkip", generated)
                widget.setObjectName(f"agent_option_{qid}_{oid}")
                reason = str(opt.get("reason") or "").strip()
                if reason:
                    widget.setStyleSheet(self._option_tip_style())
                    widget.setToolTip(reason)
                if group is not None:
                    group.addButton(widget)
                line.addWidget(widget)
                if opt.get("recommended"):
                    badge = QLabel("推荐")
                    badge.setStyleSheet(
                        f"QLabel {{ color: {theme.ACCENT}; font-size: 11px; font-weight: 600;"
                        f" border: 1px solid {theme.ACCENT}; border-radius: 4px; padding: 0 4px; }}")
                    line.addWidget(badge)
                line.addStretch(1)
                box.addLayout(line)
                if reason:
                    tip = _note(reason)
                    tip.setProperty("i18nSkip", generated)
                    tip.setContentsMargins(22, 0, 0, 0)
                    box.addWidget(tip)
                page_layout.addWidget(row)
                widgets[oid] = widget
            self.option_widgets[qid] = widgets
            allow_text = question.get("allow_text")
            show_text = bool(allow_text) if allow_text is not None else not options
            if not options:
                show_text = True
            if show_text:
                row = QHBoxLayout()
                row.setContentsMargins(0, 0, 0, 0)
                row.setSpacing(6)
                edit = QLineEdit()
                edit.setStyleSheet(theme.value_input_qss())
                unit = str(question.get("unit") or "").strip()
                edit.setPlaceholderText("写下你的要求…" if not unit else f"填写数值或要求（{unit}）")
                edit.returnPressed.connect(self._advance_or_submit)
                row.addWidget(edit, 1)
                if unit:
                    unit_label = QLabel(f"单位：{unit}")
                    unit_label.setStyleSheet(theme.field_label_qss())
                    row.addWidget(unit_label)
                page_layout.addLayout(row)
                self.text_edits[qid] = edit
            self._layout.addWidget(page)
            self.step_pages.append(page)
        self.error = QLabel("")
        self.error.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
        self.error.hide()
        self._layout.addWidget(self.error)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.cancel_button = _button("取消", self._cancel)
        self.cancel_button.setObjectName("agent_question_cancel")
        row.addWidget(self.cancel_button)
        row.addStretch(1)
        if stepped:
            self.prev_button = _button("上一题", self.prev_step, "quiet")
            self.prev_button.setObjectName("agent_question_prev")
            self.next_button = _button("下一题", self.next_step, "primary")
            self.next_button.setObjectName("agent_question_next")
            row.addWidget(self.prev_button)
            row.addWidget(self.next_button)
        self.submit_button = _button("提交回答", self._submit, "primary")
        self.submit_button.setObjectName("agent_question_submit")
        row.addWidget(self.submit_button)
        self._layout.addLayout(row)
        self._sync_step()

    def _sync_step(self):
        total = len(self.step_pages)
        if total <= 1:
            if self.step_pages:
                self.step_pages[0].setVisible(True)
            if self.submit_button is not None:
                self.submit_button.setVisible(True)
            return
        self._current_step = max(0, min(self._current_step, total - 1))
        for idx, page in enumerate(self.step_pages):
            page.setVisible(idx == self._current_step)
        if self.step_label is not None:
            self.step_label.setText(f"{self._current_step + 1}/{total}")
        if self.prev_button is not None:
            self.prev_button.setEnabled(self._current_step > 0)
        on_last = self._current_step == total - 1
        if self.next_button is not None:
            self.next_button.setVisible(not on_last)
        if self.submit_button is not None:
            self.submit_button.setVisible(on_last)

    def go_to_step(self, index):
        total = len(self.step_pages)
        if total <= 1:
            return
        target = max(0, min(int(index), total - 1))
        if target != self._current_step:
            self._current_step = target
            if self.error is not None:
                self.error.hide()
            self._sync_step()
            self.updateGeometry()

    def prev_step(self):
        self.go_to_step(self._current_step - 1)

    def next_step(self):
        self.go_to_step(self._current_step + 1)

    def _advance_or_submit(self):
        if len(self.step_pages) > 1 and self._current_step < len(self.step_pages) - 1:
            self.next_step()
            return
        self._submit()

    def _question_answered(self, index):
        questions = [q for q in (self.card.get("questions") or []) if isinstance(q, dict)]
        if not (0 <= index < len(questions)):
            return True
        qid = str(questions[index].get("id") or index)
        widgets = self.option_widgets.get(qid, {})
        selected = any(widget.isChecked() for widget in widgets.values())
        edit = self.text_edits.get(qid)
        text = edit.text().strip() if edit is not None else ""
        if not widgets and edit is None:
            return True
        return bool(selected or text)

    def collect(self):
        answers = {}
        complete = True
        questions = [q for q in (self.card.get("questions") or []) if isinstance(q, dict)]
        for index, question in enumerate(questions):
            qid = str(question.get("id") or index)
            widgets = self.option_widgets.get(qid, {})
            selected = [oid for oid, widget in widgets.items() if widget.isChecked()]
            edit = self.text_edits.get(qid)
            text = edit.text().strip() if edit is not None else ""
            if (widgets or edit is not None) and not selected and not text:
                complete = False
            answers[qid] = {"selected": selected, "text": text}
        return complete, answers

    def _submit(self):
        complete, answers = self.collect()
        if not complete:
            questions = [q for q in (self.card.get("questions") or []) if isinstance(q, dict)]
            missing = next((i for i in range(len(questions)) if not self._question_answered(i)), None)
            if len(questions) > 1 and missing is not None:
                self.go_to_step(missing)
                self.error.setText(f"请先回答第 {missing + 1} 题，或取消本次询问。")
            else:
                self.error.setText("请先回答每个问题，或取消本次询问。")
            self.error.show()
            return
        self.error.hide()
        if self.prev_button is not None:
            self.prev_button.setEnabled(False)
        if self.next_button is not None:
            self.next_button.setEnabled(False)
        self.submit_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self._send("answer", self.card_id, answers)

    def _cancel(self):
        if self.prev_button is not None:
            self.prev_button.setEnabled(False)
        if self.next_button is not None:
            self.next_button.setEnabled(False)
        self.submit_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self._send("cancel_card", self.card_id)


# --------------------------------------------------------------------- plan card

_PLAN_LABELS = {
    "execute": "执行计划",
    "revise": "继续修改",
    "exit": "退出计划",
    "goal": "转为目标执行",
}
_PLAN_ALIASES = {
    "execute": ("execute", "run", "approve", "execute_plan", "执行计划", "执行"),
    "revise": ("revise", "edit", "continue", "modify", "继续修改", "修改"),
    "exit": ("exit", "cancel", "quit", "exit_plan", "退出计划", "退出"),
    "goal": ("goal", "to_goal", "execute_goal", "as_goal", "转为目标执行", "转目标执行"),
}
_PLAN_STATUS = {
    "draft": "待确认", "pending": "待确认", "proposed": "待确认", "approved": "已批准",
    "executing": "执行中", "superseded": "历史版本", "done": "已完成", "completed": "已完成",
    "cancelled": "已取消", "rejected": "已拒绝",
}


class PlanCard(CardFrame):
    """Plan review card; actions bind to the card id and version they were shown for."""

    def __init__(self, card, dispatch, parent=None, *, active=True):
        self.active = bool(active)
        self.buttons = {}
        super().__init__(card, dispatch, parent)

    def _resolve_action(self, key):
        raw_actions = self.card.get("actions")
        if raw_actions is None:
            return key, True
        if isinstance(raw_actions, str):
            raw_actions = [raw_actions]
        if not isinstance(raw_actions, (list, tuple)):
            raw_actions = []
        aliases = _PLAN_ALIASES[key]
        for item in raw_actions:
            text = str(item)
            if text in aliases or text.strip().lower() in aliases:
                return text, True
        return key, False

    def _button_enabled(self, key, status):
        if not self.active:
            return False
        if status not in ("", "draft", "pending", "proposed"):
            return False
        return self._resolve_action(key)[1]

    def _build(self):
        status = str(self.card.get("status") or "draft").strip().lower()
        version = self.card.get("version")
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = self._title(f"计划 · v{version}")
        head.addWidget(title)
        head.addStretch(1)
        status_text = _PLAN_STATUS.get(status, status or "待确认")
        badge = QLabel(status_text)
        badge.setStyleSheet(theme.field_label_qss())
        head.addWidget(badge)
        self._layout.addLayout(head)
        if not self.active or status in ("superseded",):
            self._layout.addWidget(_note("历史版本，仅供查看，按钮已停用。"))
        self._section("目标", self.card.get("goal"))
        self._section("交付物", self.card.get("deliverables"), bullets=True)
        self._section("范围", self.card.get("scope"), bullets=True)
        self._section("排除项", self.card.get("excluded"), bullets=True)
        self._section("用户选择", self.card.get("choices"), bullets=True)
        self._section("假设", self.card.get("assumptions"), bullets=True)
        steps = self.card.get("steps") or []
        if steps:
            label = QLabel("步骤")
            label.setStyleSheet(theme.field_label_qss())
            self._layout.addWidget(label)
            body = _note("")
            self._step_text = body
            body.setProperty("i18nSkip", True)
            body.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self._layout.addWidget(body)
            self.retranslate_ui()
        self._section("预期改动", self.card.get("changes"), bullets=True)
        self._section("验证", self.card.get("verification"), bullets=True)
        row = FlowLayout()
        self.buttons = {}
        for key in ("execute", "goal", "revise", "exit"):
            raw, _allowed = self._resolve_action(key)
            button = _button(_PLAN_LABELS[key], lambda _checked=False, k=key: self._trigger(k),
                             "primary" if key == "execute" else "secondary")
            button.setEnabled(self._button_enabled(key, status))
            button.setProperty("planAction", raw)
            self.buttons[key] = button
            row.addWidget(button)
        self._layout.addLayout(row)
        self.execute_button = self.buttons["execute"]
        self.goal_button = self.buttons["goal"]
        self.revise_button = self.buttons["revise"]
        self.exit_button = self.buttons["exit"]

    def retranslate_ui(self):
        steps = self.card.get("steps") or []
        if not steps or not hasattr(self, "_step_text"):
            return
        lines = []
        for index, step in enumerate(steps, 1):
            text = str(step.get("text") or "") if isinstance(step, dict) else str(step)
            if isinstance(step, dict) and step.get("milestone"):
                text += ui("（里程碑）")
            lines.append(f"{index}. {text}")
        self._step_text.setText("\n".join(lines))

    def _trigger(self, key):
        if not self._button_enabled(key, str(self.card.get("status") or "draft").strip().lower()):
            return
        raw, _allowed = self._resolve_action(key)
        self._send("plan_action", self.card_id, self.card.get("version"), raw)


# --------------------------------------------------------------- goal progress card

_GOAL_ACCEPTED = {"accepted", "passed", "done", "verified", "complete", "completed",
                  "已验收", "通过", "已完成"}
_GOAL_FAILED = {"failed", "fail", "error", "rejected", "未通过", "失败", "错误"}
_GOAL_USER = {"waiting_user", "pending_user", "needs_user", "user", "待用户", "待你处理",
              "等待用户", "待确认", "待验收"}
_GOAL_RUNNING = {"running", "in_progress", "active", "进行中", "执行中"}


def _criterion_kind(state):
    text = str(state or "").strip().lower()
    if any(word in text for word in ("fail", "error", "reject", "未通过", "失败", "错误")):
        return "failed"
    if text in _GOAL_ACCEPTED or any(word in text for word in ("通过", "已验收", "已完成", "accepted", "passed")):
        return "accepted"
    if text in _GOAL_USER or any(word in text for word in ("user", "用户", "待验收", "待确认")):
        return "pending_user"
    if text in _GOAL_RUNNING or any(word in text for word in ("running", "doing", "进行中", "执行中")):
        return "running"
    return "pending"


_CRITERION_LABELS = {
    "accepted": "已验收", "failed": "未通过", "pending_user": "待你处理",
    "running": "进行中", "pending": "待处理",
}
_WAITING_LABELS = {
    "user": "等待你处理",
    "background": "后台计算中",
    "model": "正在请求模型",
}


def _format_usage(usage):
    if usage is None or usage == "" or usage == {}:
        return ""
    if isinstance(usage, str):
        return usage
    if isinstance(usage, (int, float)) and not isinstance(usage, bool):
        return str(usage)
    if isinstance(usage, dict):
        if isinstance(usage.get("text"), str) and usage["text"].strip():
            return usage["text"].strip()
        names = {"tokens": "tokens", "total_tokens": "tokens", "context_tokens": "上下文",
                 "requests": "次请求", "steps": "步", "elapsed": "秒", "seconds": "秒",
                 "percent": "%", "share": "%", "segments": "段"}
        pieces = []
        for key, value in usage.items():
            if value is None or value == "":
                continue
            name = names.get(str(key), str(key))
            pieces.append(f"{name} {value}" if name not in ("%", "次请求", "步", "秒", "段")
                          else f"{value}{name}")
        if pieces:
            return " · ".join(pieces)
    try:
        return json.dumps(usage, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(usage)


class GoalCard(CardFrame):
    """One collapsible progress card per long task: criteria with evidence, waiting state, artifacts."""

    def __init__(self, card, dispatch, parent=None):
        self.body = None
        self.toggle = None
        self.criteria_rows = []
        self.artifact_buttons = []
        self.waiting_label = None
        self.progress_label = None
        self.pending_label = None
        self.usage_label = None
        self.current_step_label = None
        super().__init__(card, dispatch, parent)

    def _build(self):
        criteria = [item for item in (self.card.get("criteria") or []) if isinstance(item, dict)]
        kinds = [(_criterion_kind(item.get("state")), item) for item in criteria]
        accepted = sum(1 for kind, _item in kinds if kind == "accepted")
        total = len(criteria)
        pending_items = [item for kind, item in kinds if kind == "pending_user"]
        goal = str(self.card.get("goal") or "目标")
        waiting = str(self.card.get("waiting") or "").strip().lower()
        status = str(self.card.get("status") or "").strip().lower()
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.toggle = _button("目标进度", lambda: self._toggle_body(), "quiet")
        self.toggle.setCheckable(True)
        self.toggle.setChecked(True)
        header.addWidget(self.toggle)
        header.addStretch(1)
        if waiting in _WAITING_LABELS:
            waiting_text = _WAITING_LABELS[waiting]
        elif status in ("done", "completed", "完成", "已完成"):
            waiting_text = "已完成"
        elif status in ("paused", "暂停"):
            waiting_text = "已暂停"
        else:
            waiting_text = ""
        self.waiting_label = QLabel(waiting_text)
        self.waiting_label.setStyleSheet(
            f"color: {theme.WARNING}; font-size: 12px; font-weight: 600;")
        self.waiting_label.setVisible(bool(waiting_text))
        header.addWidget(self.waiting_label)
        self._layout.addLayout(header)
        title = self._title(goal)
        title.setProperty("i18nSkip", bool(self.card.get("goal")))
        self._layout.addWidget(title)
        summary = QVBoxLayout()
        summary.setContentsMargins(0, 0, 0, 0)
        summary.setSpacing(2)
        self.current_step_label = _note("")
        self.progress_label = _note(f"已验收 {accepted}/{total}")
        self.pending_label = _note("")
        self.usage_label = _note("")
        summary.addWidget(self.current_step_label)
        summary.addWidget(self.progress_label)
        summary.addWidget(self.pending_label)
        summary.addWidget(self.usage_label)
        self._layout.addLayout(summary)
        self.body = QWidget()
        body_layout = QVBoxLayout(self.body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(6)
        self._layout.addWidget(self.body)
        self._populate_summary(pending_items, waiting)
        self.criteria_rows = []
        self.artifact_buttons = []
        if criteria:
            label = QLabel("验收条件")
            label.setStyleSheet(theme.field_label_qss())
            body_layout.addWidget(label)
            for question_kind, item in kinds:
                row = QWidget()
                row_layout = QVBoxLayout(row)
                row_layout.setContentsMargins(0, 0, 0, 0)
                row_layout.setSpacing(1)
                line = QHBoxLayout()
                line.setContentsMargins(0, 0, 0, 0)
                line.setSpacing(6)
                badge = QLabel(_CRITERION_LABELS.get(question_kind, "待处理"))
                badge.setStyleSheet(self._badge_style(question_kind))
                line.addWidget(badge)
                text = QLabel(str(item.get("text") or ""))
                text.setProperty("i18nSkip", True)
                text.setWordWrap(True)
                text.setTextFormat(Qt.PlainText)
                line.addWidget(text, 1)
                row_layout.addLayout(line)
                evidence = str(item.get("evidence") or "").strip()
                if question_kind == "failed":
                    detail = "失败原因：" + (evidence or "未提供")
                elif evidence:
                    detail = "依据：" + evidence
                else:
                    detail = "尚无依据"
                detail_label = _note(detail)
                detail_label.setContentsMargins(0, 0, 0, 0)
                row_layout.addWidget(detail_label)
                body_layout.addWidget(row)
                self.criteria_rows.append({
                    "id": str(item.get("id") or ""), "text": str(item.get("text") or ""),
                    "state": str(item.get("state") or ""), "kind": question_kind,
                    "evidence": evidence, "widget": row,
                })
        pending_block = [str(item.get("text") or "") for item in pending_items]
        if pending_block:
            label = QLabel("待用户处理")
            label.setStyleSheet(theme.field_label_qss())
            body_layout.addWidget(label)
            body_layout.addWidget(_note("\n".join(f"• {line}" for line in pending_block if line)))
        if self.card.get("segments") not in (None, ""):
            body_layout.addWidget(_note(f"分段：{_text(self.card.get('segments'))}"))
        artifacts = [item for item in (self.card.get("artifacts") or []) if isinstance(item, dict)]
        if artifacts:
            label = QLabel("产物")
            label.setStyleSheet(theme.field_label_qss())
            body_layout.addWidget(label)
            flow = FlowLayout()
            for artifact in artifacts:
                kind = str(artifact.get("kind") or "").strip().lower()
                label_text = str(artifact.get("label") or artifact.get("ref") or "未命名产物")
                kind_name = {"page": "结果页", "result": "结果页", "result_page": "结果页",
                             "file": "文件", "path": "文件", "plugin": "插件"}.get(kind, kind or "产物")
                button = _button(f"定位{kind_name}：{label_text}",
                                 lambda _checked=False, item=artifact: self._send("locate_artifact", item),
                                 "quiet")
                button.setToolTip(str(artifact.get("ref") or label_text))
                button.setProperty("artifactRef", str(artifact.get("ref") or ""))
                self.artifact_buttons.append(button)
                flow.addWidget(button)
            body_layout.addLayout(flow)
        else:
            empty = _note("暂无产物。")
            body_layout.addWidget(empty)
        self.toggle.toggled.connect(self._toggle_body)

    def _badge_style(self, kind):
        colors = {"accepted": theme.SUCCESS, "failed": theme.DANGER,
                  "pending_user": theme.WARNING, "running": theme.ACCENT}
        color = colors.get(kind, theme.TEXT_2)
        return f"color: {color}; font-size: 11px; font-weight: 600;"

    def _populate_summary(self, pending_items, waiting):
        step = self.card.get("current_step")
        self.current_step_label.setText(f"当前步骤：{_text(step)}" if _text(step) else "当前步骤：—")
        if pending_items:
            names = "、".join(str(item.get("text") or "") for item in pending_items if item.get("text"))
            self.pending_label.setText(f"待你处理：{len(pending_items)} 项" + (f"（{names}）" if names else ""))
        elif waiting == "user":
            self.pending_label.setText("待你处理：等待你的回答或批准")
        else:
            self.pending_label.setText("待你处理：无")
        usage = _format_usage(self.card.get("usage"))
        self.usage_label.setText(f"用量：{usage}" if usage else "用量：—")

    def _toggle_body(self, *_args):
        if self.body is not None:
            self.body.setVisible(bool(self.toggle.isChecked()))


# ------------------------------------------------------------------- plugin card

_PLUGIN_LABELS = {
    "source": "查看源码", "diff": "查看修改差异", "open_dir": "打开目录",
    "reload": "重新加载", "restore_previous": "恢复上一版", "end_trial": "结束试用",
}
_PLUGIN_ALIASES = {
    "open": ("open", "open_plugin", "打开插件"),
    "install": ("install", "update", "update_install", "更新安装", "安装"),
    "export": ("export", "export_plugin", "导出插件"),
    "source": ("source", "view_source", "查看源码"),
    "diff": ("diff", "view_diff", "查看修改差异"),
    "open_dir": ("open_dir", "open_directory", "打开目录"),
    "reload": ("reload", "重新加载"),
    "restore_previous": ("restore_previous", "restore", "恢复上一版"),
    "end_trial": ("end_trial", "end", "结束试用"),
}
_PLUGIN_STATUS = {
    "loaded": "● 已热加载", "not_loaded": "○ 未加载", "failed": "× 加载失败",
    "missing": "× 工程已不存在",
}
PLUGIN_SCOPE_LABELS = {
    "manual": "仅手动使用",
    "internal": "内置助手也能用",
    "external": "内置助手和已连接的外部助手也能用",
}
_TRIAL_WARNING = "试用会在主程序中运行插件代码，隔离自测不能保证安全。"
_TRIAL_ACTIONS = ("load_project", "reload_project", "rollback_project")
_TRIAL_NOT_STARTED = {
    "confirmation_required": "未确认试用，本次未运行新代码。",
    "selftest_required": "试用前还需完成自测。",
    "content_changed": "确认后内容已变化，请重新检查。",
    "not_authorized": "当前授权不允许试用。",
    "declined": "已取消试用。",
}


class PluginCard(CardFrame):
    """Plugin authoring result card with hot-load state, test state, install/export and more menu."""

    def __init__(self, card, dispatch, parent=None):
        self.open_button = None
        self.install_button = None
        self.export_button = None
        self.more_button = None
        self.more_menu = None
        self.menu_actions = {}
        self.status_label = None
        self.test_label = None
        self.install_caption = None
        self.install_request_label = None
        self.output_busy_label = None
        self.scope_buttons = {}
        self._model_outputting = bool((card or {}).get("model_outputting"))
        super().__init__(card, dispatch, parent)

    def _resolve_action(self, key):
        raw_actions = self.card.get("actions")
        if raw_actions is None:
            return key, True
        if isinstance(raw_actions, str):
            raw_actions = [raw_actions]
        if not isinstance(raw_actions, (list, tuple)):
            raw_actions = []
        aliases = _PLUGIN_ALIASES[key]
        for item in raw_actions:
            text = str(item)
            if text in aliases or text.strip().lower() in aliases:
                return text, True
        return key, False

    def _enabled(self, key, status):
        raw, allowed = self._resolve_action(key)
        if self._model_outputting:
            return raw, False
        if not allowed:
            return raw, False
        if key == "open":
            return raw, status == "loaded"
        if key == "install":
            return raw, bool(self.card.get("can_install") or self.card.get("can_update"))
        if key == "end_trial":
            return raw, status == "loaded"
        if key == "restore_previous" and "rollback_available" in self.card:
            return raw, bool(self.card["rollback_available"])
        if key == "reload" and self.card.get("project"):
            return raw, bool(self.card.get("complete"))
        return raw, True

    def set_model_outputting(self, active):
        busy = bool(active)
        if busy == self._model_outputting and self.output_busy_label is not None:
            return
        self._model_outputting = busy
        status = str(self.card.get("status") or "not_loaded").strip().lower()
        if self.output_busy_label is not None:
            self.output_busy_label.setVisible(busy)
        if self.open_button is not None:
            _, open_on = self._enabled("open", status)
            self.open_button.setEnabled(open_on)
        if self.install_button is not None:
            _, install_on = self._enabled("install", status)
            self.install_button.setEnabled(install_on)
        if self.export_button is not None:
            _, export_on = self._enabled("export", status)
            self.export_button.setEnabled(export_on)
        for key, action in self.menu_actions.items():
            _, allowed = self._enabled(key, status)
            action.setEnabled(bool(allowed))
        for button in self.scope_buttons.values():
            button.setEnabled(not busy)
        if self.more_button is not None:
            self.more_button.setEnabled(not busy and any(a.isEnabled() for a in self.menu_actions.values()))

    def _build_scopes(self, status):
        """Display only read-back permissions. A menu click requests a change, never grants it."""
        self.scope_buttons = {}
        scopes = self.card.get("action_scopes")
        if self.card.get("scope_unavailable") or (scopes is None and status == "loaded"):
            self._layout.addWidget(_note("使用范围 · 请刷新作品以核实当前设置"))
            return
        if not scopes:
            self._layout.addWidget(_note("使用范围 · 仅手动使用"))
            return
        self._layout.addWidget(_note("使用范围 · 助手仍需获得授权"))
        if any(not row.get("active") and row.get("title") == key for key, row in scopes.items()):
            self._layout.addWidget(_note("有些功能尚未提供名称，建议先手动试用，核对功能后再调整。"))
        for index, (key, row) in enumerate(scopes.items(), 1):
            title = row.get("title")
            if not title or title == key:
                title = f"功能 {index}"
            active = row.get("active", status == "loaded")
            current = row.get("scope") if active else None
            selected = row.get("selected") or current or "manual"
            if active:
                state = PLUGIN_SCOPE_LABELS.get(current, "使用范围待核实")
                if row.get("legacy"):
                    state += "（沿用旧版设置）"
                if row.get("pending"):
                    state += f"\n待重新试用 · {PLUGIN_SCOPE_LABELS.get(selected, '待核实')}，尚未生效"
            else:
                state = f"尚未运行 · 已选「{PLUGIN_SCOPE_LABELS.get(selected, '待核实')}」"
            line = QHBoxLayout()
            line.addWidget(_note(f"{title} · {state}"), 1)
            if row.get("editable"):
                button = _button("调整", lambda: None, "quiet")
                button.setAccessibleName(f"调整「{title}」的使用范围")
                menu = QMenu(button)
                for scope, label in PLUGIN_SCOPE_LABELS.items():
                    action = menu.addAction(label)
                    action.setData(scope)
                    action.triggered.connect(
                        lambda _checked=False, k=key, s=scope, b=button: self._request_scope(k, s, b))
                button.setMenu(menu)
                button.setEnabled(not self._model_outputting)
                self.scope_buttons[key] = button
                line.addWidget(button)
            self._layout.addLayout(line)

    def _request_scope(self, key, scope, button):
        if not self._model_outputting and self.scope_buttons.get(key) is button:
            self._send("plugin_scope", self.card_id, key, scope)

    def _build_guidance(self, status, version, trial_version):
        receipt = self.card.get("last_receipt") or {}
        failed = receipt.get("ok") is False
        trial_failed = failed and self.card.get("last_action") in ("load_project", "reload_project")
        blocked = _TRIAL_NOT_STARTED.get(receipt.get("error_code")) if trial_failed else ""
        draft = self.card.get("digest")
        running = self.card.get("trial_digest")
        different = (draft and running and draft != running) or (
            trial_version and version and trial_version != version)
        if blocked:
            self._layout.addWidget(_note(blocked))
        elif failed and self.card.get("last_action") == "rollback_project":
            self._layout.addWidget(_note("未能恢复上一版，请核对当前试用状态。"))
        elif trial_failed or (status == "loaded" and different):
            prefix = "试用失败。" if trial_failed else ""
            if status == "loaded" and receipt.get("restored_previous"):
                prefix += "已恢复上一个可用版本。"
            self._layout.addWidget(_note(prefix + "本次修改尚未生效，已保留供继续修改。"))
        risk = _text(self.card.get("risk")) or "尚未核实会读取哪些数据、是否写文件或更改页面。"
        self._layout.addWidget(_note(f"使用影响 · {risk}\n{_TRIAL_WARNING}"))
        self._build_scopes(status)
        next_step = _text(self.card.get("next_step"))
        if trial_failed and not blocked:
            next_step = "请助手修正并重新自测，再试用修改版。"
        elif not next_step:
            next_step = "点「打开插件」查看效果，或告诉助手要改什么。" if status == "loaded" else (
                "告诉助手想怎么改，或请它检查后试用。")
        self._layout.addWidget(_note(
            f"下一步 · {next_step}\n可在确认时取消。试用后在「···」中结束试用，有可用备份时可恢复上一版。"
            "试用不会自动安装。"))

    def _build_details(self):
        fields = {key: self.card[key] for key in (
            "project_id", "digest", "trial_digest", "action_scopes", "last_receipt", "selftest"
        ) if self.card.get(key)}
        if not fields:
            return
        details = _mono(json.dumps(fields, ensure_ascii=False, indent=2))
        details.hide()
        toggle = _button("技术详情", details.setVisible, "quiet")
        toggle.setCheckable(True)
        self._layout.addWidget(toggle, 0, Qt.AlignLeft)
        self._layout.addWidget(details)

    def _build(self):
        status = str(self.card.get("status") or "not_loaded").strip().lower()
        version = str(self.card.get("version") or "")
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        name = self._title(str(self.card.get("name") or "插件"))
        head.addWidget(name)
        head.addStretch(1)
        prefix = "编辑版 " if self.card.get("project") else ""
        version_label = QLabel(f"{prefix}v{version}" if version else "")
        version_label.setTextFormat(Qt.PlainText)
        version_label.setStyleSheet(theme.field_label_qss())
        head.addWidget(version_label)
        self._layout.addLayout(head)
        description = str(self.card.get("description") or "").strip()
        if description:
            self._layout.addWidget(_note(description))
        for key, label in (("source_label", "来源"), ("applicability", "适用"), ("changes", "本次修改")):
            value = _text(self.card.get(key))
            if value:
                self._layout.addWidget(_note(f"{label} · {value}"))
        status_row = QHBoxLayout()
        status_row.setContentsMargins(0, 0, 0, 0)
        status_row.setSpacing(12)
        self.status_label = QLabel(_PLUGIN_STATUS.get(status, _PLUGIN_STATUS["not_loaded"]))
        if self.card.get("project") and status != "missing":
            self.status_label.setText({"loaded": "● 正在试用", "failed": "× 试用失败"}.get(status, "○ 未试用"))
        self.status_label.setStyleSheet(theme.field_label_qss())
        status_row.addWidget(self.status_label)
        test = self.card.get("test") if isinstance(self.card.get("test"), dict) else {}
        test_state = str(test.get("state") or "not_run").strip().lower()
        detail = str(test.get("detail") or "").strip()
        if test_state == "passed":
            test_text = "✓ 测试通过" + (f" · {detail}" if detail else "")
            color = theme.SUCCESS
        elif test_state == "failed":
            test_text = "× 测试失败" + (f" · {detail}" if detail else "，可请助手检查原因")
            color = theme.DANGER
        elif test_state == "stale":
            test_text = "修改后需重新测试"
            color = theme.TEXT_2
        else:
            test_text = "未测试" + (f" · {detail}" if detail else "")
            color = theme.TEXT_2
        self.test_label = QLabel(test_text)
        self.test_label.setTextFormat(Qt.PlainText)
        self.test_label.setWordWrap(True)
        self.test_label.setStyleSheet(f"color: {color}; font-size: 12px;")
        status_row.addWidget(self.test_label, 1)
        self._layout.addLayout(status_row)
        installed = str(self.card.get("installed_version") or "").strip()
        if "trial_version" in self.card:
            trial_version = str(self.card.get("trial_version") or "").strip()
        else:
            trial_version = version if status == "loaded" and version else ""
        if "next_version" in self.card:
            next_version = str(self.card.get("next_version") or "").strip()
        else:
            next_version = installed or version
        caption_parts = []
        if trial_version:
            caption_parts.append(f"当前试用 v{trial_version}")
        if next_version:
            caption_parts.append(f"下次启动 v{next_version}")
        caption = " · ".join(caption_parts)
        if installed:
            caption += f"（已安装 v{installed}）"
        self.install_caption = _note(caption)
        if not caption:
            self.install_caption.hide()
        self._layout.addWidget(self.install_caption)
        self._build_guidance(status, version, trial_version)
        install_reason = str(self.card.get("install_reason") or "").strip()
        show_install_prompt = (
            bool(self.card.get("install_requested"))
            and bool(self.card.get("can_install") or self.card.get("can_update"))
        )
        if show_install_prompt:
            prompt_text = (
                f"待确认安装：{install_reason}"
                if install_reason
                else "待确认安装：点击下方「安装」/「更新安装」将其加入「已安装插件」。"
            )
            selftest_warning = str(self.card.get("selftest_warning") or "").strip()
            if selftest_warning:
                prompt_text += f"\n⚠ {selftest_warning}"
            self.install_request_label = QLabel(prompt_text)
            self.install_request_label.setTextFormat(Qt.PlainText)
            self.install_request_label.setObjectName("plugin_install_request_label")
            self.install_request_label.setWordWrap(True)
            color = theme.WARNING if selftest_warning and hasattr(theme, "WARNING") else theme.ACCENT
            self.install_request_label.setStyleSheet(
                f"color: {color}; font-size: 12px; font-weight: 500;"
            )
            self._layout.addWidget(self.install_request_label)
        else:
            self.install_request_label = None
        self.output_busy_label = QLabel("模型正在输出或任务仍待处理。制作任务结束后可操作插件。")
        self.output_busy_label.setObjectName("plugin_output_busy_label")
        self.output_busy_label.setWordWrap(True)
        busy_color = theme.WARNING if hasattr(theme, "WARNING") else theme.TEXT_2
        self.output_busy_label.setStyleSheet(
            f"color: {busy_color}; font-size: 12px; font-weight: 500;"
        )
        self.output_busy_label.setVisible(self._model_outputting)
        self._layout.addWidget(self.output_busy_label)
        flow = FlowLayout()
        self.open_raw, open_on = self._enabled("open", status)
        self.open_button = _button("打开插件", lambda: self._act("open", self.open_raw), "secondary")
        self.open_button.setEnabled(open_on)
        install_raw, install_on = self._enabled("install", status)
        install_label = "更新安装" if self.card.get("can_update") else "安装"
        self.install_button = _button(install_label,
                                      lambda: self._act("install", self.install_raw), "primary")
        self.install_button.setEnabled(install_on)
        self.install_button.setToolTip(caption)
        self.install_raw = install_raw
        export_raw, export_on = self._enabled("export", status)
        self.export_raw = export_raw
        self.export_button = _button("导出插件", lambda: self._act("export", self.export_raw),
                                     "secondary")
        self.export_button.setEnabled(export_on)
        if self.more_menu is not None:
            self.more_menu.deleteLater()
        self.more_menu = QMenu(self)
        self.menu_actions = {}
        for key in ("source", "diff", "open_dir", "reload", "restore_previous", "end_trial"):
            raw, allowed = self._enabled(key, status)
            label = _PLUGIN_LABELS[key]
            if key == "reload" and self.card.get("project"):
                label = "重新试用" if status == "loaded" else "开始试用"
            action = QAction(label, self.more_menu)
            action.setEnabled(bool(allowed))
            action.setData(raw)
            action.triggered.connect(
                lambda _checked=False, value=raw: self._send("plugin_action", self.card_id, value))
            self.more_menu.addAction(action)
            self.menu_actions[key] = action
        self.more_button = _button("···", self._open_more, "quiet")
        self.more_button.setToolTip("更多操作")
        self.more_button.setMenu(self.more_menu)
        self.more_button.setEnabled(not self._model_outputting and any(a.isEnabled() for a in self.menu_actions.values()))
        for button in (self.open_button, self.install_button, self.export_button, self.more_button):
            flow.addWidget(button)
        self._layout.addLayout(flow)
        self._build_details()

    def _act(self, key, raw):
        if self._model_outputting:
            return
        raw, allowed = self._enabled(key, str(self.card.get("status") or "not_loaded").strip().lower())
        if allowed:
            self._send("plugin_action", self.card_id, raw)

    def _open_more(self):
        if self._model_outputting:
            return
        self.more_menu.exec_(self.more_button.mapToGlobal(self.more_button.rect().bottomLeft()))


# ------------------------------------------------------------- skill preview card

class SkillPreviewCard(CardFrame):
    """Editable Skill preview with explicit same-name conflict choices."""

    def __init__(self, card, dispatch, parent=None):
        self.name_edit = None
        self.summary_edit = None
        self.body_edit = None
        self.save_button = None
        self.cancel_button = None
        self.save_as_new_button = None
        self.replace_button = None
        self.conflict_label = None
        self.error = None
        super().__init__(card, dispatch, parent)

    def _editable(self):
        return str(self.card.get("status") or "open").strip().lower() == "open"

    def _edits(self):
        return {
            "name": self.name_edit.text().strip(),
            "summary": self.summary_edit.text().strip(),
            "body": self.body_edit.toPlainText().strip(),
        }

    def _build(self, overrides=None):
        self.name_edit = None
        self.summary_edit = None
        self.body_edit = None
        self.save_button = None
        self.cancel_button = None
        self.save_as_new_button = None
        self.replace_button = None
        self.conflict_label = None
        self.error = None
        status = str(self.card.get("status") or "open").strip().lower()
        if status in ("saved", "cancelled"):
            name = str(self.card.get("name") or "")
            if status == "saved":
                self._layout.addWidget(self._title(f"已保存 Skill「{name}」"))
            else:
                self._layout.addWidget(self._title("已取消保存 Skill"))
            summary = str(self.card.get("summary") or "").strip()
            if summary:
                self._layout.addWidget(_note(summary))
            return
        self._layout.addWidget(self._title("Skill 预览"))
        values = overrides or {
            "name": str(self.card.get("name") or ""),
            "summary": str(self.card.get("summary") or ""),
            "body": str(self.card.get("body") or ""),
        }
        for title, key, multi in (("名称", "name", False), ("简介", "summary", False),
                                  ("执行说明", "body", True)):
            label = QLabel(title)
            label.setStyleSheet(theme.field_label_qss())
            self._layout.addWidget(label)
            if multi:
                edit = QPlainTextEdit(values.get(key, ""))
                edit.setMaximumHeight(170)
                edit.setStyleSheet(theme.value_input_qss())
                self.body_edit = edit
            else:
                edit = QLineEdit(values.get(key, ""))
                edit.setStyleSheet(theme.value_input_qss())
                if key == "name":
                    self.name_edit = edit
                else:
                    self.summary_edit = edit
            self._layout.addWidget(edit)
        conflict = self.card.get("conflict")
        existing_name = ""
        if isinstance(conflict, str):
            existing_name = conflict
        elif isinstance(conflict, dict):
            existing_name = str(conflict.get("name") or conflict.get("existing") or "")
        conflict_on = bool(conflict) and status == "open"
        self.error = QLabel("")
        self.error.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
        self.error.hide()
        self._layout.addWidget(self.error)
        row = FlowLayout()
        if conflict_on:
            self.conflict_label = QLabel(
                f"已存在同名 Skill「{existing_name or values.get('name', '')}」。可以改名另存、替换或取消。")
            self.conflict_label.setWordWrap(True)
            self.conflict_label.setStyleSheet(f"color: {theme.WARNING}; font-size: 12px;")
            self._layout.addWidget(self.conflict_label)
            self.save_as_new_button = _button("改名另存", self._save_as_new, "primary")
            self.replace_button = _button("替换", self._replace, "secondary")
            self.cancel_button = _button("取消", self._cancel, "secondary")
            row.addWidget(self.save_as_new_button)
            row.addWidget(self.replace_button)
            row.addWidget(self.cancel_button)
            self.save_button = None
            self._sync_save_as_new()
            self.name_edit.textChanged.connect(self._sync_save_as_new)
        else:
            self.save_button = _button("保存", self._save, "primary")
            self.cancel_button = _button("取消", self._cancel, "secondary")
            row.addWidget(self.save_button)
            row.addWidget(self.cancel_button)
        self._layout.addLayout(row)

    def _sync_save_as_new(self, *_args):
        if self.save_as_new_button is None or self.name_edit is None:
            return
        existing = self.conflict_label.text() if self.conflict_label is not None else ""
        conflict = self.card.get("conflict")
        name = ""
        if isinstance(conflict, str):
            name = conflict
        elif isinstance(conflict, dict):
            name = str(conflict.get("name") or conflict.get("existing") or "")
        current = self.name_edit.text().strip()
        self.save_as_new_button.setEnabled(bool(current) and current != name)
        if not self.save_as_new_button.isEnabled():
            self.save_as_new_button.setToolTip("请先修改名称，再另存为新 Skill。")
        else:
            self.save_as_new_button.setToolTip("")

    def _show_error(self, text):
        self.error.setText(text)
        self.error.show()

    def _save(self):
        edits = self._edits()
        if not edits["name"]:
            self._show_error("请填写 Skill 名称。")
            return
        self._send("skill_action", self.card_id, "save", **edits)

    def _save_as_new(self):
        edits = self._edits()
        if not edits["name"]:
            self._show_error("请填写 Skill 名称。")
            return
        conflict = self.card.get("conflict")
        existing = conflict if isinstance(conflict, str) else (
            (conflict or {}).get("name", "") if isinstance(conflict, dict) else self.card.get("name"))
        if edits["name"] == existing:
            return
        self._send("skill_action", self.card_id, "save", **edits)

    def _replace(self):
        edits = self._edits()
        if not edits["name"]:
            self._show_error("请填写 Skill 名称。")
            return
        self._send("skill_action", self.card_id, "replace", **edits)

    def _cancel(self):
        self._send("skill_action", self.card_id, "cancel")

    def update_card(self, card):
        overrides = None
        if self._editable() and self.name_edit is not None and self.summary_edit is not None \
                and self.body_edit is not None:
            overrides = self._edits()
        self.card = view_payload(card or {})
        self._reset()
        if self._editable() and overrides is not None:
            self._build(overrides)
        else:
            self._build()


# ------------------------------------------------------------------- choice card

class ChoiceCard(CardFrame):
    """Path-choice card (§4.5): options with reasons, disabled reasons and free text."""

    def __init__(self, card, dispatch, parent=None):
        self.option_widgets = {}
        self.group = None
        self.text_edit = None
        self.confirm_button = None
        self.cancel_button = None
        self.error = None
        super().__init__(card, dispatch, parent)

    def _answer_text(self):
        choice = self.card.get("choice")
        if choice is None:
            choice = self.card.get("resolution")
        if choice is None:
            choice = self.card.get("answer")
        labels = {str(opt.get("id")): str(opt.get("label") or opt.get("id") or "")
                  for opt in (self.card.get("options") or []) if isinstance(opt, dict)}
        if isinstance(choice, dict):
            parts = []
            option = choice.get("option") or choice.get("id") or choice.get("selected")
            if isinstance(option, (list, tuple)):
                option = option[0] if option else ""
            if option:
                parts.append(labels.get(str(option), str(option)))
            text = str(choice.get("text") or "").strip()
            if text:
                parts.append(text)
            return "；".join(parts)
        if isinstance(choice, str) and choice:
            return labels.get(choice, choice)
        return ""

    def _build(self):
        status = str(self.card.get("status") or "open").strip().lower()
        prompt = str(self.card.get("prompt") or "")
        if status == "resolved":
            self._layout.addWidget(self._title(prompt or "已选择"))
            context = str(self.card.get("context") or "").strip()
            if context:
                self._layout.addWidget(_note(context))
            self._layout.addWidget(_note("已选择：" + (self._answer_text() or "已提交。")))
            return
        if self.card.get("family") == "precondition":
            title = str(self.card.get("title") or prompt or "需要补齐执行条件")
            self._layout.addWidget(self._title(title))
            context = str(self.card.get("context") or "").strip()
            if context:
                self._layout.addWidget(_note(context))
            err_msg = str(self.card.get("error_message") or "").strip()
            self.error = QLabel(err_msg)
            self.error.setWordWrap(True)
            self.error.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
            self.error.setVisible(bool(err_msg))
            self._layout.addWidget(self.error)
            row = QHBoxLayout()
            row.setSpacing(6)
            row.addStretch(1)
            options = [opt for opt in (self.card.get("options") or []) if isinstance(opt, dict)]
            select_label = str(next((o.get("label") for o in options if o.get("id") == "select"), "选择目录…"))
            skip_label = str(next((o.get("label") for o in options if o.get("id") == "skip"), "跳过本次导出"))
            self.confirm_button = _button(select_label, lambda: self._send("precondition_select", self.card_id), "primary")
            self.cancel_button = _button(skip_label, lambda: self._send("precondition_skip", self.card_id))
            row.addWidget(self.confirm_button)
            row.addWidget(self.cancel_button)
            self._layout.addLayout(row)
            return
        self._layout.addWidget(self._title(prompt or "请选择下一步"))
        context = str(self.card.get("context") or "").strip()
        if context:
            self._layout.addWidget(_note(context))
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.option_widgets = {}
        for index, option in enumerate(self.card.get("options") or []):
            if not isinstance(option, dict):
                continue
            oid = str(option.get("id") if option.get("id") is not None else index)
            enabled = option.get("enabled", True)
            row = QWidget()
            box = QVBoxLayout(row)
            box.setContentsMargins(0, 0, 0, 0)
            box.setSpacing(2)
            line = QHBoxLayout()
            line.setContentsMargins(0, 0, 0, 0)
            line.setSpacing(6)
            widget = QRadioButton(str(option.get("label") or oid))
            widget.setObjectName(f"choice_{oid}")
            widget.setEnabled(bool(enabled))
            reason = str(option.get("reason") or "").strip()
            disabled_reason = str(option.get("disabled_reason") or "").strip()
            tip = reason if enabled else (disabled_reason or reason)
            if tip:
                widget.setToolTip(tip)
            self.group.addButton(widget)
            line.addWidget(widget)
            if option.get("recommended"):
                badge = QLabel("推荐")
                badge.setStyleSheet(
                    f"QLabel {{ color: {theme.ACCENT}; font-size: 11px; font-weight: 600;"
                    f" border: 1px solid {theme.ACCENT}; border-radius: 4px; padding: 0 4px; }}")
                line.addWidget(badge)
            line.addStretch(1)
            box.addLayout(line)
            if reason:
                reason_label = _note(reason)
                reason_label.setContentsMargins(22, 0, 0, 0)
                box.addWidget(reason_label)
            if not enabled and disabled_reason:
                disabled_label = _note("不可用：" + disabled_reason)
                disabled_label.setContentsMargins(22, 0, 0, 0)
                box.addWidget(disabled_label)
            self._layout.addWidget(row)
            self.option_widgets[oid] = widget
        if self.card.get("allow_text", True):
            self.text_edit = QLineEdit()
            self.text_edit.setStyleSheet(theme.value_input_qss())
            self.text_edit.setPlaceholderText("也可以写下自己的做法或要求…")
            self._layout.addWidget(self.text_edit)
        self.error = QLabel("")
        self.error.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
        self.error.hide()
        self._layout.addWidget(self.error)
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addStretch(1)
        self.cancel_button = _button("取消", self._cancel)
        self.confirm_button = _button("确认选择", self._confirm, "primary")
        row.addWidget(self.cancel_button)
        row.addWidget(self.confirm_button)
        self._layout.addLayout(row)

    def _confirm(self):
        selected = ""
        for oid, widget in self.option_widgets.items():
            if widget.isChecked() and widget.isEnabled():
                selected = oid
                break
        text = self.text_edit.text().strip() if self.text_edit is not None else ""
        if not selected and not text:
            self.error.setText("请选择一个选项，或填写你的做法。")
            self.error.show()
            return
        self.error.hide()
        self.confirm_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self._send("choice_action", self.card_id, {"option": selected or None, "text": text})

    def _cancel(self):
        self.confirm_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self._send("cancel_card", self.card_id)


_PREVIEW_LABELS = {
    "image": "图片", "images": "图片", "image_ref": "图片引用", "png": "图片",
    "files": "文件", "file": "文件", "filenames": "文件名单", "filename": "文件名",
    "values": "关键数值", "value": "关键数值", "numbers": "关键数值",
    "pages": "页面", "page": "页面", "summary": "摘要", "text": "说明",
    "dir": "目录", "directory": "目录", "path": "路径",
}
_PERMISSION_STATUS = {
    "approved": "已允许",
    "declined": "已拒绝",
    "superseded": "已被新确认替代",
    "auto": "已按新授权继续",
}
def _preview_text(preview):
    if preview is None:
        return ""
    if not isinstance(preview, dict):
        return _text(preview)
    lines = []
    for key, value in preview.items():
        label = _PREVIEW_LABELS.get(str(key).lower(), str(key))
        if isinstance(value, (list, tuple)):
            rendered = "、".join(part for part in (_text(item) for item in value) if part)
        else:
            rendered = _text(value)
        if rendered:
            lines.append(f"{label}：{rendered}")
    return "\n".join(lines)


class PermissionCard(CardFrame):
    """Permission request card: title/target/impact/preview, expandable raw details, allow/decline."""

    def __init__(self, card, dispatch, parent=None):
        self.allow_button = None
        self.deny_button = None
        self.forced_label = None
        self.preview_label = None
        self.details_toggle = None
        self.details_body = None
        self.record_label = None
        super().__init__(card, dispatch, parent)

    def _build(self):
        status = str(self.card.get("status") or "open").strip().lower()
        title = str(self.card.get("title") or "需要你的确认")
        target = str(self.card.get("target") or "").strip()
        impact = str(self.card.get("impact") or "").strip()
        note = str(self.card.get("note") or "").strip()
        self.allow_button = None
        self.deny_button = None
        self.forced_label = None
        self.preview_label = None
        self.details_toggle = None
        self.details_body = None
        self.record_label = None
        if status in ("approved", "declined", "superseded", "auto"):
            self._layout.addWidget(self._title(title))
            record_text = _PERMISSION_STATUS.get(status, status)
            if status == "auto" and note and note not in record_text:
                record_text = f"{record_text} · {note}"
            self.record_label = QLabel(record_text)
            self.record_label.setWordWrap(True)
            color = {"approved": theme.SUCCESS, "declined": theme.DANGER,
                     "auto": theme.ACCENT}.get(status, theme.TEXT_2)
            self.record_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: 600;")
            self._layout.addWidget(self.record_label)
            details = []
            if target:
                details.append(f"对象：{target}")
            if impact:
                details.append(f"影响：{impact}")
            if details:
                self._layout.addWidget(_note("\n".join(details)))
            return
        self._layout.addWidget(self._title(title))
        if self.card.get("forced"):
            self.forced_label = QLabel("强制确认 · 此确认不能自动放行")
            self.forced_label.setWordWrap(True)
            self.forced_label.setStyleSheet(
                f"color: {theme.WARNING}; font-size: 12px; font-weight: 600;"
                f" border: 1px solid {theme.WARNING}; border-radius: 4px; padding: 1px 4px;")
            self._layout.addWidget(self.forced_label)
        for label_text, value in (("对象", target), ("影响", impact)):
            if value:
                line = _note(f"{label_text}：{value}")
                line.setTextInteractionFlags(Qt.TextSelectableByMouse)
                self._layout.addWidget(line)
        preview_text = _preview_text(self.card.get("preview"))
        if preview_text:
            caption = QLabel("预览")
            caption.setStyleSheet(theme.field_label_qss())
            self._layout.addWidget(caption)
            self.preview_label = _note(preview_text)
            self.preview_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            self._layout.addWidget(self.preview_label)
        if note:
            self._layout.addWidget(_note(note))
        details = self.card.get("details")
        if details:
            self.details_toggle = _button("详情", lambda: None, "quiet")
            self.details_toggle.setCheckable(True)
            try:
                self.details_toggle.clicked.disconnect()
            except (TypeError, RuntimeError):
                pass
            self.details_toggle.setToolTip("展开原始工具参数")
            try:
                body_text = json.dumps(details, ensure_ascii=False, indent=2)
            except (TypeError, ValueError):
                body_text = str(details)
            self.details_body = _mono(body_text)
            self.details_body.hide()
            self.details_toggle.toggled.connect(self.details_body.setVisible)
            self._layout.addWidget(self.details_toggle)
            self._layout.addWidget(self.details_body)
        row = QHBoxLayout()
        row.setSpacing(6)
        self.allow_button = _button("允许", self._approve, "primary")
        self.deny_button = _button("拒绝", self._decline)
        self.allow_button.setObjectName("agent_permission_approve")
        self.deny_button.setObjectName("agent_permission_decline")
        row.addWidget(self.allow_button)
        row.addWidget(self.deny_button)
        row.addStretch(1)
        self._layout.addLayout(row)

    def _approve(self):
        if self.allow_button is not None:
            self.allow_button.setEnabled(False)
            self.deny_button.setEnabled(False)
        self._send("approve", self.card_id)

    def _decline(self):
        if self.allow_button is not None:
            self.allow_button.setEnabled(False)
            self.deny_button.setEnabled(False)
        self._send("decline", self.card_id)


class _FallbackCard(CardFrame):
    """Shown for an unknown card kind so history stays readable after a format change."""

    def _build(self):
        self._layout.addWidget(self._title(str(self.card.get("kind") or "卡片")))
        text = _text(self.card.get("text") or self.card.get("summary") or self.card.get("goal"))
        if text:
            self._layout.addWidget(_note(text))


def view_payload(entry):
    """把控制器持久化的记录映射到卡片字段，不改写会话历史。"""
    card = dict(entry)
    card.setdefault("id", card.get("card_id"))
    kind = card["kind"] = ENTRY_CARD_KINDS.get(card.get("kind"), card.get("kind"))
    status = card.get("status")
    if kind == "plan":
        card = {**(card.get("plan") or {}), **card}
        if status == "open":
            card["status"] = "draft"
    elif kind == "question" and status == "declined":
        card["status"] = "cancelled"
    elif kind == "choice":
        card.setdefault("options", card.get("choices") or [])
        if status in ("cancelled", "declined", "superseded"):
            card.update(status="resolved", choice={"text": "已取消"})
    elif kind == "permission":
        if card.get("tool") in ("load_project", "reload_project"):
            card.setdefault("title", "确认试用插件")
            if not card.get("target") or card["target"] == (card.get("args") or {}).get("project_id"):
                card["target"] = "当前作品"
            card.setdefault("impact", _text(card.get("message")) + "\n" + _TRIAL_WARNING +
                            "选择「拒绝」可取消本次试用。")
        card.setdefault("target", card.get("tool"))
        card.setdefault("impact", card.get("message"))
        card.setdefault("details", card.get("args"))
        if status == "cancelled":
            card["status"] = "superseded"
    elif kind == "plugin" and "project" in card:
        project = card.get("project") or {}
        card = {**project, **card}
        if not card.get("name") or card["name"] == card.get("project_id"):
            card["name"] = "我的插件"
        installed = card.get("installed_version")
        # An editable copy is not an installed version, even after a successful trial.
        card.setdefault("next_version", installed or "")
        complete = project.get("complete")
        changed = installed != project.get("version") or (
            card.get("installed_digest") and card["installed_digest"] != project.get("digest"))
        card.setdefault("can_install", bool(complete and not installed))
        card.setdefault("can_update", bool(complete and installed and changed))
        if not complete:
            card.setdefault("actions", [key for key in _PLUGIN_ALIASES if key not in ("export", "install")])
        last = card.get("last_action")
        receipt = card.get("last_receipt") or {}
        if status in ("open", "error"):
            was_loaded = last in _TRIAL_ACTIONS and receipt.get("ok")
            loaded = card.get("trial_loaded", was_loaded)
            failed = (status == "error" and last in _TRIAL_ACTIONS
                      and receipt.get("error_code") not in _TRIAL_NOT_STARTED)
            card["status"] = "loaded" if loaded else ("failed" if failed else "not_loaded")
        if card.get("status") != "loaded":
            card["trial_version"] = ""
        elif "trial_version" not in card:
            card["trial_version"] = receipt.get("version") if last in _TRIAL_ACTIONS else ""
        if "test" not in project and last in ("test_project", "test_plugin_interaction"):
            card["test"] = {"state": "passed" if receipt.get("passed") else "failed",
                            "content_sha256": receipt.get("content_sha256")}
        tested = (card.get("test") or {}).get("content_sha256")
        if tested and tested != project.get("digest"):
            card["test"] = {"state": "stale"}
    return card


def make_card(card, dispatch, *, active=True, parent=None):
    """Build the widget for one card payload, or None when it is not a card."""
    if not isinstance(card, dict):
        return None
    kind = ENTRY_CARD_KINDS.get(card.get("kind"), card.get("kind"))
    if kind not in CARD_KINDS:
        return _FallbackCard(card, dispatch, parent)
    if kind == "question":
        return QuestionCard(card, dispatch, parent)
    if kind == "plan":
        return PlanCard(card, dispatch, parent, active=active)
    if kind == "goal":
        return GoalCard(card, dispatch, parent)
    if kind == "plugin":
        return PluginCard(card, dispatch, parent)
    if kind == "skill_preview":
        return SkillPreviewCard(card, dispatch, parent)
    if kind == "permission":
        return PermissionCard(card, dispatch, parent)
    return ChoiceCard(card, dispatch, parent)
