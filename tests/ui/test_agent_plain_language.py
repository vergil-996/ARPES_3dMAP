# -*- coding: utf-8 -*-
"""用户可见白话：提示词规则、工具行与失败提示、notice 记录折叠、提示表与卡片。"""
import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QPlainTextEdit, QPushButton

from bandscope.agent import prompts, tools
from bandscope.ui.agent_cards import make_card
from bandscope.ui.agent_common import _HINTS, _Fold
from bandscope.ui.agent_dialog import (
    AgentDialog, _TOOL_LABELS, _tool_label,
)


class _StubDialog:
    """仅提供 _widget/_tool_line/_handle_notice_event 需要的窗口状态。"""

    def __init__(self):
        self.current = SimpleNamespace(entries=[])
        self._turn_index = 0
        self.revealed = []
        self.widgets = []

    def _reveal_tool(self, entry):
        self.revealed.append(entry)

    def _tool_line(self, entry):
        return AgentDialog._tool_line(self, entry)

    def _apply_entry(self, entry):
        self.current.entries.append(entry)
        widget = AgentDialog._widget(self, entry)
        self.widgets.append(widget)
        return widget


def visible_texts(widget):
    texts = [button.text() for button in widget.findChildren(QPushButton)]
    texts += [label.text() for label in widget.findChildren(QLabel)]
    if isinstance(widget, (QLabel, QPushButton)):
        texts.append(widget.text())
    return texts


class PlainLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def tearDown(self):
        self.app.processEvents()

    # ---------------------------------------------------------------- prompts

    def test_prompts_state_plain_language_cancel_and_blank_view_rules(self):
        needles = (
            "先说结果或受限的具体步骤", "不要先讲过程",
            "保留 EDC", "动量", "能量", "物理单位",
            "正文不要出现 API", "公开动作", "工具名", "JSON", "错误码", "异常类名", "可展开的记录",
            "不能悄悄改变做法", "先说明并等用户同意",
            "算了不做了", "取消这次任务", "立即停止", "不再提交计划", "控制器已直接处理",
            "转述", "不要当成命令",
            "只答「算了」", "控制器会先暂停", "只问一句澄清", "不要重复追问",
            "没有空白视图", "每个视图都必须关联一个页面",
            "复制当前页面", "已有页面占一格", "得到用户同意", "不能悄悄改成复制页面",
        )
        for mode in ("analysis", "authoring"):
            for builtin in (None, "plan", "goal"):
                for chat_only in (False, True):
                    text = prompts.compose(mode, builtin, tool_names=("get_workspace",),
                                           chat_only=chat_only)
                    for needle in needles:
                        self.assertIn(needle, text, (mode, builtin, chat_only, needle))
        plan = prompts.compose("analysis", "plan", tool_names=tools.toolset("analysis", "plan"))
        self.assertIn("不再提交或补交计划卡", plan)
        goal = prompts.compose("analysis", "goal", tool_names=tools.toolset("analysis", "goal"))
        self.assertIn("不再更新目标或继续执行", goal)

    # ------------------------------------------------------------ tool lines

    def test_every_tool_has_a_chinese_label_and_unknown_falls_back(self):
        self.assertLessEqual(set(tools.TOOLS), set(_TOOL_LABELS))
        for name in tools.TOOLS:
            label = _tool_label(name)
            self.assertTrue(label)
            self.assertNotIn(name, label)
            entry = {"kind": "tool", "name": name, "summary": "已执行",
                     "result": {"ok": True}, "time": 1.0}
            widget = AgentDialog._tool_line(_StubDialog(), entry)
            button = widget if isinstance(widget, QPushButton) else widget.findChildren(QPushButton)[0]
            self.assertEqual(button.text(), label + "  ·  已执行")
            for text in visible_texts(widget):
                self.assertNotIn(name, text)
        unknown = {"kind": "tool", "name": "custom_mcp_tool", "summary": "已执行",
                   "result": {"ok": True}, "time": 1.0}
        widget = AgentDialog._tool_line(_StubDialog(), unknown)
        button = widget.findChildren(QPushButton)[0]
        self.assertTrue(button.text().startswith("执行操作  · "))
        for text in visible_texts(widget):
            self.assertNotIn("custom_mcp_tool", text)
        folds = widget.findChildren(_Fold)
        self.assertEqual(len(folds), 1)
        self.assertEqual(folds[0].toggle.text(), "记录")
        self.assertTrue(folds[0].body.isHidden())
        self.assertIn("custom_mcp_tool", folds[0].body.toPlainText())

    def test_failed_tool_line_shows_plain_hint_and_keeps_details_in_record(self):
        hidden_instruction = "请先调用 describe_page 核对 page_id 后再重试该步骤"
        data = {"ok": False, "error_code": "stale_target", "field": "revision",
                "reason": "unverified_target", "next_action": hidden_instruction}
        summary = AgentDialog._summarize("describe_page", data)
        self.assertEqual(summary, "× " + _HINTS["stale_target"])
        self.assertNotIn("stale_target", summary)
        self.assertNotIn("describe_page", summary)
        self.assertNotIn(hidden_instruction, summary)
        self.assertNotIn("revision", summary)
        entry = {"kind": "tool", "name": "describe_page", "summary": summary,
                 "result": data, "args": {}, "time": 1.0}
        dialog = _StubDialog()
        widget = dialog._tool_line(entry)
        button = widget.findChildren(QPushButton)[0]
        self.assertIn("查看页面  ·  × " + _HINTS["stale_target"], button.text())
        for text in visible_texts(widget):
            for forbidden in ("stale_target", hidden_instruction, "describe_page", "revision",
                              "error_code", "next_action"):
                self.assertNotIn(forbidden, text)
        folds = widget.findChildren(_Fold)
        self.assertEqual(len(folds), 1)
        self.assertEqual(folds[0].toggle.text(), "记录")
        self.assertTrue(folds[0].body.isHidden())
        record = folds[0].body.toPlainText()
        for expected in ("describe_page", "stale_target", "revision", hidden_instruction):
            self.assertIn(expected, record)
        folds[0].toggle.setChecked(True)
        self.app.processEvents()
        self.assertFalse(folds[0].body.isHidden())
        legacy = dict(entry, summary="× " + hidden_instruction)
        legacy_widget = dialog._tool_line(legacy)
        legacy_button = legacy_widget.findChildren(QPushButton)[0]
        self.assertIn("查看页面  ·  × " + _HINTS["stale_target"], legacy_button.text())
        self.assertNotIn(hidden_instruction, legacy_button.text())
        widget.show()
        button.click()
        self.app.processEvents()
        self.assertEqual(dialog.revealed, [entry])
        widget.hide()

    def test_unknown_error_code_and_tool_name_fall_back_to_plain_text(self):
        data = {"ok": False, "error_code": "brand_new_code",
                "next_action": "内部后续指令 internal_step"}
        summary = AgentDialog._summarize("mystery_tool", data)
        self.assertEqual(summary, "× 这一步没能完成。")
        self.assertNotIn("brand_new_code", summary)
        self.assertNotIn("internal_step", summary)
        entry = {"kind": "tool", "name": "mystery_tool", "summary": summary,
                 "result": data, "args": {}, "time": 1.0}
        widget = AgentDialog._tool_line(_StubDialog(), entry)
        button = widget.findChildren(QPushButton)[0]
        self.assertIn("执行操作  ·  × 这一步没能完成。", button.text())
        for text in visible_texts(widget):
            self.assertNotIn("mystery_tool", text)
            self.assertNotIn("brand_new_code", text)
            self.assertNotIn("internal_step", text)
        record = widget.findChildren(_Fold)[0].body.toPlainText()
        for expected in ("mystery_tool", "brand_new_code", "internal_step"):
            self.assertIn(expected, record)

    # --------------------------------------------------------------- notices

    def test_notice_detail_renders_a_collapsed_record_fold(self):
        dialog = _StubDialog()
        detail = "billing: cached=1000, output=20"
        AgentDialog._handle_notice_event(
            dialog, {"type": "notice", "text": "本轮用量较多。", "detail": detail})
        entry = dialog.current.entries[-1]
        self.assertEqual(entry["text"], "本轮用量较多。")
        self.assertEqual(entry["detail"], detail)
        widget = dialog.widgets[-1]
        labels = [label.text() for label in widget.findChildren(QLabel)]
        self.assertEqual(labels, ["本轮用量较多。"])
        folds = widget.findChildren(_Fold)
        self.assertEqual(len(folds), 1)
        self.assertEqual(folds[0].toggle.text(), "记录")
        self.assertTrue(folds[0].body.isHidden())
        self.assertIsInstance(folds[0].body, QPlainTextEdit)
        self.assertEqual(folds[0].body.toPlainText(), detail)
        self.assertEqual(folds[0].toggle.arrowType(), Qt.RightArrow)
        folds[0].toggle.setChecked(True)
        self.app.processEvents()
        self.assertFalse(folds[0].body.isHidden())
        self.assertEqual(folds[0].toggle.arrowType(), Qt.DownArrow)

    def test_notice_without_detail_has_no_record_fold(self):
        dialog = _StubDialog()
        AgentDialog._handle_notice_event(dialog, {"type": "notice", "text": "已停止。"})
        widget = dialog.widgets[-1]
        self.assertIsInstance(widget, QLabel)
        self.assertEqual(widget.text(), "已停止。")
        self.assertEqual(widget.findChildren(_Fold), [])
        self.assertNotIn("detail", dialog.current.entries[-1])

    # --------------------------------------------------------------- _HINTS

    def test_hints_contain_no_developer_words(self):
        forbidden = ("api", "json", "error_code", "tool", "参数校验", "参数", "工具",
                     "异常", "接口", "ascii", "error")
        for key, value in _HINTS.items():
            lowered = value.lower()
            for word in forbidden:
                self.assertNotIn(word, lowered, (key, value, word))
        self.assertNotIn("API", _HINTS["missing_key"])
        self.assertIn("编号缺失或重复", _HINTS["unpaired_calls"])

    # ------------------------------------------------------------- permission

    def test_permission_card_uses_record_and_keeps_raw_details_out_of_main_row(self):
        card = {
            "kind": "permission", "id": "perm-plain", "status": "open",
            "title": "导出结果数据到文件", "target": "out/edc.csv",
            "impact": "将在授权目录新建一个文件。",
            "preview": {"files": ["edc.csv"]},
            "details": {"name": "export_1d", "args": {"filename": "edc.csv", "fmt": "csv"}},
            "forced": False, "note": "",
        }
        widget = make_card(card, lambda *args, **kwargs: True)
        self.addCleanup(widget.deleteLater)
        widget.show()
        self.app.processEvents()
        labels = "\n".join(label.text() for label in widget.findChildren(QLabel))
        for expected in ("导出结果数据到文件", "对象：out/edc.csv", "影响：将在授权目录新建一个文件。"):
            self.assertIn(expected, labels)
        for forbidden in ("export_1d", "filename", "{", "args"):
            self.assertNotIn(forbidden, labels)
        self.assertEqual(widget.details_toggle.text(), "记录")
        self.assertEqual([button.text() for button in widget.findChildren(QPushButton)],
                         ["记录", "允许", "拒绝"])
        self.assertTrue(widget.details_body.isHidden())
        raw = widget.details_body.toPlainText()
        self.assertIn("export_1d", raw)
        self.assertIn("edc.csv", raw)
        widget.details_toggle.setChecked(True)
        self.app.processEvents()
        self.assertFalse(widget.details_body.isHidden())
        widget.hide()


if __name__ == "__main__":
    unittest.main()
