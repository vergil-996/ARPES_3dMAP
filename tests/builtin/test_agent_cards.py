# -*- coding: utf-8 -*-
"""Agent 卡片：需求卡、计划卡、目标进度卡、插件卡、Skill 预览卡与路径选择卡的渲染、键盘操作与命令分发。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QLabel, QLineEdit, QPlainTextEdit, QPushButton, QRadioButton,
)

from bandscope.builtin.agent.cards import make_card


def labels(widget):
    return [label.text() for label in widget.findChildren(QLabel)]


def button_texts(widget):
    return [button.text() for button in widget.findChildren(QPushButton)]


class CardTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, card, *, active=True):
        calls = []

        def dispatch(*args, **kwargs):
            calls.append((args, kwargs))
            return True

        widget = make_card(card, dispatch, active=active)
        self.addCleanup(widget.hide)
        self.addCleanup(widget.deleteLater)
        return widget, calls

    def show(self, widget):
        widget.show()
        self.app.processEvents()


class QuestionCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "question", "id": "q1", "status": "open",
            "questions": [{
                "id": "which", "prompt": "比较哪一种变化？", "context": "两个选区面积不同",
                "selection": "single",
                "options": [
                    {"id": "avg", "label": "每个有效采样点的平均强度",
                     "reason": "平均值更适合比较局部亮度。", "recommended": True},
                    {"id": "sum", "label": "选区总强度",
                     "reason": "保留选区面积对总信号的贡献。", "recommended": False},
                ],
                "allow_text": True, "unit": "meV",
            }],
        }
        card.update(overrides)
        return card

    def test_renders_question_options_recommendation_reasons_unit_and_text(self):
        card, _calls = self.make(self.payload())
        texts = labels(card)
        self.assertIn("需要你回答", texts)
        self.assertIn("比较哪一种变化？", texts)
        self.assertIn("两个选区面积不同", texts)
        self.assertEqual(sorted(widget.text() for widget in card.option_widgets["which"].values()),
                         ["每个有效采样点的平均强度", "选区总强度"])
        self.assertIn("推荐", texts)
        self.assertIn("平均值更适合比较局部亮度。", texts)
        self.assertIn("保留选区面积对总信号的贡献。", texts)
        self.assertTrue(any("单位：meV" in text for text in texts))
        self.assertEqual(card.text_edits["which"].placeholderText(), "填写数值或要求（meV）")
        # 推荐项不会被自动提交或预先选中。
        self.assertFalse(any(widget.isChecked() for widget in card.option_widgets["which"].values()))
        self.assertEqual([button.text() for button in (card.cancel_button, card.submit_button)],
                         ["取消", "提交回答"])

    def test_question_option_tooltip_uses_opaque_theme_colors(self):
        from PyQt5.QtCore import QEvent
        from PyQt5.QtGui import QColor, QHelpEvent, QPalette
        from bandscope.ui import theme

        self.addCleanup(theme.initialize_theme, theme.current_theme())
        card, _ = self.make(self.payload())
        self.show(card)
        for mode, key in (("light", "avg"), ("dark", "sum")):
            with self.subTest(mode=mode):
                theme.initialize_theme(mode)
                card.apply_theme()
                option = card.option_widgets["which"][key]
                point = option.rect().center()
                self.app.sendEvent(option, QHelpEvent(QEvent.ToolTip, point, option.mapToGlobal(point)))
                self.app.processEvents()
                tip = next(w for w in self.app.topLevelWidgets()
                           if w.windowType() == Qt.ToolTip and w.isVisible())
                try:
                    self.assertEqual(tip.text(), option.toolTip())
                    self.assertEqual(tip.palette().color(QPalette.ToolTipBase), QColor(theme.BG_2))
                    self.assertEqual(tip.palette().color(QPalette.ToolTipText), QColor(theme.TEXT_1))
                finally:
                    tip.close()

    def test_empty_submit_is_blocked_then_keyboard_selection_and_submit_dispatch(self):
        card, calls = self.make(self.payload())
        self.show(card)
        card.submit_button.click()
        self.assertEqual(calls, [])
        self.assertFalse(card.error.isHidden())
        radio = card.option_widgets["which"]["avg"]
        radio.setFocus()
        QTest.keyClick(radio, Qt.Key_Space)
        self.app.processEvents()
        self.assertTrue(radio.isChecked())
        card.submit_button.setFocus()
        QTest.keyClick(card.submit_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args, ("answer", "q1", {"which": {"selected": ["avg"], "text": ""}}))
        self.assertEqual(kwargs, {})

    def test_multiple_selection_and_free_text_and_cancel(self):
        card, calls = self.make({
            "kind": "question", "id": "q2", "status": "open",
            "questions": [{
                "id": "frames", "prompt": "保留哪些帧？", "context": "",
                "selection": "multiple",
                "options": [{"id": "all", "label": "全部", "reason": "完整序列", "recommended": True},
                            {"id": "ten", "label": "前十帧", "reason": "只要演化早期", "recommended": False}],
                "allow_text": True, "unit": "",
            }],
        })
        checkboxes = [widget for widget in card.option_widgets["frames"].values()]
        self.assertTrue(all(isinstance(widget, QCheckBox) for widget in checkboxes))
        checkboxes[0].setChecked(True)
        checkboxes[1].setChecked(True)
        card.text_edits["frames"].setText("只要前 10 帧")
        card.submit_button.click()
        self.assertEqual(calls[0][0], ("answer", "q2", {"frames": {
            "selected": ["all", "ten"], "text": "只要前 10 帧"}}))
        card2, calls2 = self.make(self.payload(id="q3"))
        card2.cancel_button.click()
        self.assertEqual(calls2[0][0], ("cancel_card", "q3"))

    def test_answered_and_cancelled_cards_collapse_into_reviewable_records(self):
        answered = self.payload(status="answered", answers={"which": {"selected": ["avg"], "text": "10"}})
        card, _calls = self.make(answered)
        texts = labels(card)
        self.assertTrue(any(text.startswith("问：比较哪一种变化？") for text in texts))
        self.assertTrue(any("答：" in text and "平均强度" in text and "10 meV" in text for text in texts))
        self.assertEqual(card.findChildren(QRadioButton), [])
        self.assertEqual(card.findChildren(QLineEdit), [])
        self.assertIsNone(card.submit_button)
        cancelled, _calls = self.make(self.payload(id="q4", status="cancelled"))
        self.assertTrue(any("已取消" in text for text in labels(cancelled)))

    def test_multi_question_stepped_view_navigation_draft_and_validation(self):
        payload = {
            "kind": "question", "id": "q-multi", "status": "open",
            "questions": [
                {
                    "id": "q1", "prompt": "第一题：选哪种归一化？", "selection": "single",
                    "options": [{"id": "avg", "label": "平均"}, {"id": "sum", "label": "总和"}],
                    "allow_text": False,
                },
                {
                    "id": "q2", "prompt": "第二题：保留哪些帧？", "selection": "multiple",
                    "options": [{"id": "all", "label": "全部"}, {"id": "early", "label": "前十帧"}],
                    "allow_text": True,
                },
                {
                    "id": "q3", "prompt": "第三题：补充备注？",
                    "options": [], "allow_text": True,
                },
            ],
        }
        card, calls = self.make(payload)
        self.show(card)
        self.assertEqual(card.step_label.text(), "1/3")
        self.assertFalse(card.prev_button.isEnabled())
        self.assertFalse(card.next_button.isHidden())
        self.assertTrue(card.submit_button.isHidden())
        self.assertFalse(card.step_pages[0].isHidden())
        self.assertTrue(card.step_pages[1].isHidden())
        self.assertTrue(card.step_pages[2].isHidden())

        # Select q1 and move to step 2.
        card.option_widgets["q1"]["avg"].setChecked(True)
        card.next_button.click()
        self.app.processEvents()
        self.assertEqual(card.step_label.text(), "2/3")
        self.assertTrue(card.prev_button.isEnabled())
        self.assertTrue(card.step_pages[0].isHidden())
        self.assertFalse(card.step_pages[1].isHidden())

        # Update card with identical question IDs keeps step and draft selections.
        card.option_widgets["q2"]["early"].setChecked(True)
        card.update_card(dict(payload))
        self.app.processEvents()
        self.assertEqual(card.step_label.text(), "2/3")
        self.assertTrue(card.option_widgets["q1"]["avg"].isChecked())
        self.assertTrue(card.option_widgets["q2"]["early"].isChecked())

        # Move to step 3 via Enter in q2's text box.
        QTest.keyClick(card.text_edits["q2"], Qt.Key_Return)
        self.app.processEvents()
        self.assertEqual(card.step_label.text(), "3/3")
        self.assertTrue(card.next_button.isHidden())
        self.assertFalse(card.submit_button.isHidden())

        # Submit with q3 missing stays on step 3 and blocks dispatch.
        card.submit_button.click()
        self.assertEqual(calls, [])
        self.assertFalse(card.error.isHidden())
        self.assertIn("第 3 题", card.error.text())

        # Uncheck q2, fill q3, submit -> jumps back to first unanswered question (step 2).
        card.option_widgets["q2"]["early"].setChecked(False)
        card.text_edits["q3"].setText("输出 CSV")
        card.submit_button.click()
        self.assertEqual(calls, [])
        self.assertEqual(card.step_label.text(), "2/3")
        self.assertIn("第 2 题", card.error.text())

        # Answer q2, go to step 3, submit successfully.
        card.option_widgets["q2"]["all"].setChecked(True)
        card.next_button.click()
        card.submit_button.click()
        self.assertEqual(calls, [(("answer", "q-multi", {
            "q1": {"selected": ["avg"], "text": ""},
            "q2": {"selected": ["all"], "text": ""},
            "q3": {"selected": [], "text": "输出 CSV"},
        }), {})])

        # Answered card shows all Q&A records together.
        card.update_card({
            **payload, "status": "answered",
            "answers": {
                "q1": {"selected": ["avg"], "text": ""},
                "q2": {"selected": ["all"], "text": ""},
                "q3": {"selected": [], "text": "输出 CSV"},
            },
        })
        self.assertIsNone(card.step_bar)
        all_labels = "\n".join(labels(card))
        for expected in ("第一题", "平均", "第二题", "全部", "第三题", "输出 CSV"):
            self.assertIn(expected, all_labels)


class PlanCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "plan", "id": "plan-1", "version": 3, "status": "draft",
            "goal": "比较两个口袋的时间演化", "deliverables": ["时间演化曲线", "导出 CSV"],
            "scope": "两个选区的 EDC", "excluded": ["不做三维拟合"],
            "choices": ["按面积归一化"], "assumptions": ["能量轴为索引"],
            "steps": [{"id": "s1", "text": "读取源与选区", "milestone": False},
                      {"id": "s2", "text": "导出曲线并核对", "milestone": True}],
            "changes": ["新建结果页"], "verification": ["重读结果页轴与点数"],
            "actions": ["execute", "revise", "exit", "goal"],
        }
        card.update(overrides)
        return card

    def test_renders_all_sections_steps_and_milestones(self):
        card, _calls = self.make(self.payload())
        texts = labels(card)
        joined = "\n".join(texts)
        for expected in ("比较两个口袋的时间演化", "时间演化曲线", "导出 CSV", "两个选区的 EDC",
                         "不做三维拟合", "按面积归一化", "能量轴为索引", "新建结果页",
                         "重读结果页轴与点数", "里程碑", "v3", "待确认"):
            self.assertIn(expected, joined)
        self.assertEqual(button_texts(card), ["执行计划", "转为目标执行", "继续修改", "退出计划"])

    def test_buttons_dispatch_current_version_and_keyboard_works(self):
        card, calls = self.make(self.payload())
        self.show(card)
        card.execute_button.setFocus()
        QTest.keyClick(card.execute_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(calls[0][0], ("plan_action", "plan-1", 3, "execute"))
        card.goal_button.click()
        card.revise_button.click()
        card.exit_button.click()
        self.assertEqual([call[0][3] for call in calls],
                         ["execute", "goal", "revise", "exit"])
        self.assertTrue(all(call[0][1:3] == ("plan-1", 3) for call in calls))

    def test_older_or_non_draft_versions_disable_buttons(self):
        old_card, old_calls = self.make(self.payload(id="plan-0", version=2, status="superseded"))
        self.assertTrue(all(not button.isEnabled() for button in old_card.buttons.values()))
        old_card.execute_button.click()
        self.assertEqual(old_calls, [])
        inactive, inactive_calls = self.make(self.payload(id="plan-2", version=4), active=False)
        self.assertTrue(all(not button.isEnabled() for button in inactive.buttons.values()))
        inactive.execute_button.click()
        self.assertEqual(inactive_calls, [])
        approved, approved_calls = self.make(self.payload(status="approved"))
        self.assertTrue(all(not button.isEnabled() for button in approved.buttons.values()))
        approved.execute_button.click()
        self.assertEqual(approved_calls, [])

    def test_actions_payload_maps_available_action_names(self):
        card, calls = self.make(self.payload(actions=["execute", "revise", "to_goal"]))
        self.assertTrue(card.execute_button.isEnabled())
        self.assertTrue(card.goal_button.isEnabled())
        self.assertFalse(card.exit_button.isEnabled())
        card.goal_button.click()
        self.assertEqual(calls[-1][0], ("plan_action", "plan-1", 3, "to_goal"))


class GoalCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "goal", "id": "goal-1", "status": "executing",
            "goal": "完成时间演化比较并导出",
            "criteria": [
                {"id": "c1", "text": "曲线点数符合要求", "state": "accepted",
                 "evidence": "已重读结果页 page-9"},
                {"id": "c2", "text": "导出文件存在", "state": "failed",
                 "evidence": "导出目录中没有 a.csv"},
                {"id": "c3", "text": "用户确认配色", "state": "waiting_user", "evidence": ""},
                {"id": "c4", "text": "后台计算剩余帧", "state": "running", "evidence": "3/10"},
            ],
            "current_step": "导出并核对文件", "waiting": "user",
            "usage": {"tokens": 1200, "requests": 4},
            "artifacts": [
                {"kind": "page", "ref": "page-9", "label": "EDC 结果"},
                {"kind": "file", "ref": "C:/out/a.csv", "label": "a.csv"},
                {"kind": "plugin", "ref": "demo", "label": "演示插件"},
            ],
            "segments": 2,
        }
        card.update(overrides)
        return card

    def test_summary_details_waiting_and_artifact_dispatch(self):
        card, calls = self.make(self.payload())
        self.assertEqual(card.progress_label.text(), "已验收 1/4")
        self.assertIn("导出并核对文件", card.current_step_label.text())
        self.assertIn("待你处理：1 项", card.pending_label.text())
        self.assertIn("用户确认配色", card.pending_label.text())
        self.assertEqual(card.waiting_label.text(), "等待你处理")
        self.assertIn("1200", card.usage_label.text())
        self.assertIn("4次请求", card.usage_label.text())
        self.assertEqual(len(card.criteria_rows), 4)
        kinds = {row["id"]: row["kind"] for row in card.criteria_rows}
        self.assertEqual(kinds, {"c1": "accepted", "c2": "failed", "c3": "pending_user", "c4": "running"})
        failed_texts = labels(card.criteria_rows[1]["widget"])
        self.assertTrue(any("失败原因：导出目录中没有 a.csv" in text for text in failed_texts))
        accepted_texts = labels(card.criteria_rows[0]["widget"])
        self.assertTrue(any("依据：已重读结果页 page-9" in text for text in accepted_texts))
        self.assertEqual(len(card.artifact_buttons), 3)
        self.assertIn("定位结果页：EDC 结果", card.artifact_buttons[0].text())
        self.assertIn("定位文件：a.csv", card.artifact_buttons[1].text())
        self.assertIn("定位插件：演示插件", card.artifact_buttons[2].text())
        card.artifact_buttons[0].click()
        self.assertEqual(calls[-1][0], ("locate_artifact", {"kind": "page", "ref": "page-9",
                                                           "label": "EDC 结果"}))
        self.show(card)
        self.assertFalse(card.body.isHidden())
        card.toggle.click()
        self.assertTrue(card.body.isHidden())
        card.toggle.click()
        self.assertFalse(card.body.isHidden())

    def test_waiting_states_are_distinguished(self):
        card, _calls = self.make(self.payload(waiting="background"))
        self.assertEqual(card.waiting_label.text(), "后台计算中")
        card2, _calls = self.make(self.payload(id="goal-2", waiting="model"))
        self.assertEqual(card2.waiting_label.text(), "正在请求模型")
        card3, _calls = self.make(self.payload(id="goal-3", waiting="", status="done"))
        self.assertEqual(card3.waiting_label.text(), "已完成")


class PluginCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "plugin", "id": "plug-1", "project_id": "demo", "name": "背景扣除与积分",
            "version": "1.0.0", "description": "对 E–k 切片执行背景扣除并计算 I(k)",
            "status": "loaded", "test": {"state": "passed", "detail": ""},
            "installed_version": "", "can_install": True, "can_update": False,
            "actions": ["open", "install", "export", "source", "diff", "open_dir", "reload",
                        "restore_previous", "end_trial"],
        }
        card.update(overrides)
        return card

    def test_loaded_card_states_versions_and_buttons(self):
        card, calls = self.make(self.payload())
        self.assertIn("背景扣除与积分", labels(card))
        self.assertIn("v1.0.0", labels(card))
        self.assertIn("对 E–k 切片执行背景扣除并计算 I(k)", labels(card))
        self.assertEqual(card.status_label.text(), "● 已热加载")
        self.assertIn("测试通过", card.test_label.text())
        self.assertIn("当前试用 v1.0.0", card.install_caption.text())
        self.assertIn("下次启动 v1.0.0", card.install_caption.text())
        self.assertEqual(card.install_button.text(), "安装")
        self.show(card)
        card.open_button.setFocus()
        QTest.keyClick(card.open_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(calls[-1][0], ("plugin_action", "plug-1", "open"))
        card.install_button.click()
        card.export_button.click()
        self.assertEqual([call[0][2] for call in calls], ["open", "install", "export"])

    def test_failed_not_tested_update_and_loading_states(self):
        failed, _calls = self.make(self.payload(
            status="failed", test={"state": "failed", "detail": "入口文件缺少 create_plugin"}))
        self.assertEqual(failed.status_label.text(), "× 加载失败")
        self.assertIn("测试失败", failed.test_label.text())
        self.assertIn("入口文件缺少 create_plugin", failed.test_label.text())
        self.assertFalse(failed.open_button.isEnabled())
        untested, _calls = self.make(self.payload(
            id="plug-2", status="not_loaded", test={"state": "not_run",
                                                    "detail": "界面插件无合成数值测试，已检查清单与兼容性"}))
        self.assertEqual(untested.status_label.text(), "○ 未加载")
        self.assertIn("未测试", untested.test_label.text())
        self.assertIn("已检查清单与兼容性", untested.test_label.text())
        update, _calls = self.make(self.payload(
            id="plug-3", version="1.0.0", installed_version="0.9.0", can_install=False,
            can_update=True))
        self.assertEqual(update.install_button.text(), "更新安装")
        self.assertIn("当前试用 v1.0.0", update.install_caption.text())
        self.assertIn("下次启动 v0.9.0", update.install_caption.text())
        self.assertIn("已安装 v0.9.0", update.install_caption.text())

    def test_more_menu_has_six_actions_and_actions_list_restricts_them(self):
        card, calls = self.make(self.payload())
        self.assertEqual([action.text() for action in card.more_menu.actions()],
                         ["查看源码", "查看修改差异", "打开目录", "重新加载", "恢复上一版", "结束试用"])
        for key in ("source", "diff", "open_dir", "reload", "restore_previous", "end_trial"):
            card.menu_actions[key].trigger()
        self.assertEqual([call[0][2] for call in calls],
                         ["source", "diff", "open_dir", "reload", "restore_previous", "end_trial"])
        restricted, _calls = self.make(self.payload(id="plug-4", actions=["open", "export", "reload"]))
        self.assertTrue(restricted.open_button.isEnabled())
        self.assertFalse(restricted.install_button.isEnabled())
        self.assertTrue(restricted.export_button.isEnabled())
        self.assertTrue(restricted.menu_actions["reload"].isEnabled())
        for key in ("source", "diff", "open_dir", "restore_previous", "end_trial"):
            self.assertFalse(restricted.menu_actions[key].isEnabled(), key)


    def test_next_version_is_shown_as_next_start_version(self):
        card, _calls = self.make(self.payload(
            version="1.0.1", trial_version="1.0.0", next_version="1.0.1"))
        caption = card.install_caption.text()
        self.assertIn("当前试用 v1.0.0", caption)
        self.assertIn("下次启动 v1.0.1", caption)
        self.assertNotIn("当前试用 v1.0.1", caption)
        self.assertIn("下次启动 v1.0.1", card.install_button.toolTip())

    def test_running_trial_and_next_start_are_independent(self):
        updating, _calls = self.make(self.payload(
            version="1.2.0", trial_version="1.0.0", next_version="1.2.0",
            installed_version="1.0.0", can_install=False, can_update=True))
        caption = updating.install_caption.text()
        self.assertIn("当前试用 v1.0.0", caption)
        self.assertIn("下次启动 v1.2.0", caption)
        self.assertIn("已安装 v1.0.0", caption)
        self.assertEqual(updating.install_button.text(), "更新安装")
        no_trial, _calls = self.make(self.payload(
            id="plug-notrial", version="1.0.1", trial_version="", next_version="1.0.1"))
        self.assertNotIn("当前试用", no_trial.install_caption.text())
        self.assertIn("下次启动 v1.0.1", no_trial.install_caption.text())
        loaded_fallback, _calls = self.make(self.payload(
            id="plug-fallback", version="2.0.0", installed_version="1.0.0",
            can_install=False, can_update=True))
        fallback = loaded_fallback.install_caption.text()
        self.assertIn("当前试用 v2.0.0", fallback)
        self.assertIn("下次启动 v1.0.0", fallback)
        not_loaded, _calls = self.make(self.payload(
            id="plug-notloaded", status="not_loaded", version="2.0.0",
            installed_version=""))
        self.assertNotIn("当前试用", not_loaded.install_caption.text())
        self.assertIn("下次启动 v2.0.0", not_loaded.install_caption.text())

    def test_model_outputting_disables_all_buttons_and_shows_hint(self):
        card, calls = self.make(self.payload())
        self.show(card)
        self.assertTrue(card.output_busy_label.isHidden())
        self.assertTrue(card.open_button.isEnabled())
        self.assertTrue(card.install_button.isEnabled())
        self.assertTrue(card.export_button.isEnabled())
        self.assertTrue(card.more_button.isEnabled())

        card.set_model_outputting(True)
        self.app.processEvents()
        self.assertFalse(card.output_busy_label.isHidden())
        self.assertIn("模型正在输出", card.output_busy_label.text())
        for btn in (card.open_button, card.install_button, card.export_button, card.more_button):
            self.assertFalse(btn.isEnabled())
        for action in card.menu_actions.values():
            self.assertFalse(action.isEnabled())
        card._act("install", "install")
        self.assertEqual(calls, [])

        card.set_model_outputting(False)
        self.app.processEvents()
        self.assertTrue(card.output_busy_label.isHidden())
        self.assertTrue(card.open_button.isEnabled())
        self.assertTrue(card.install_button.isEnabled())
        self.assertTrue(card.export_button.isEnabled())
        self.assertTrue(card.more_button.isEnabled())
        self.assertTrue(card.menu_actions["source"].isEnabled())


class SkillPreviewCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "skill_preview", "id": "skill-1", "status": "open",
            "name": "EDC 背景扣除与积分", "summary": "提取 EDC，扣除背景并导出",
            "body": "1. 检查能量轴。\n2. 扣除背景。", "conflict": None,
        }
        card.update(overrides)
        return card

    def test_edit_save_cancel_and_validation(self):
        card, calls = self.make(self.payload())
        self.assertEqual(card.name_edit.text(), "EDC 背景扣除与积分")
        self.assertEqual(card.summary_edit.text(), "提取 EDC，扣除背景并导出")
        self.assertIn("检查能量轴", card.body_edit.toPlainText())
        card.summary_edit.setText("新的简介")
        card.body_edit.setPlainText("新的执行说明")
        card.save_button.click()
        self.assertEqual(calls[-1][0], ("skill_action", "skill-1", "save"))
        self.assertEqual(calls[-1][1], {"name": "EDC 背景扣除与积分", "summary": "新的简介",
                                        "body": "新的执行说明"})
        card.name_edit.setText("  ")
        before = len(calls)
        card.save_button.click()
        self.assertEqual(len(calls), before)
        self.assertFalse(card.error.isHidden())
        card.name_edit.setText("名称")
        card.cancel_button.click()
        self.assertEqual(calls[-1][0], ("skill_action", "skill-1", "cancel"))

    def test_conflict_offers_rename_replace_or_cancel(self):
        card, calls = self.make(self.payload(conflict="EDC 背景扣除与积分"))
        self.assertIsNotNone(card.conflict_label)
        self.assertIn("同名", card.conflict_label.text())
        self.assertIn("改名另存", [button.text() for button in (
            card.save_as_new_button, card.replace_button, card.cancel_button)])
        self.assertFalse(card.save_as_new_button.isEnabled())
        card.name_edit.setText("EDC 背景扣除与积分 副本")
        self.assertTrue(card.save_as_new_button.isEnabled())
        card.save_as_new_button.click()
        self.assertEqual(calls[-1][0], ("skill_action", "skill-1", "save"))
        self.assertEqual(calls[-1][1]["name"], "EDC 背景扣除与积分 副本")
        card.replace_button.click()
        self.assertEqual(calls[-1][0], ("skill_action", "skill-1", "replace"))
        self.assertEqual(calls[-1][1]["name"], "EDC 背景扣除与积分 副本")
        card.cancel_button.click()
        self.assertEqual(calls[-1][0], ("skill_action", "skill-1", "cancel"))

    def test_update_card_keeps_unsaved_edits_when_conflict_arrives(self):
        card, _calls = self.make(self.payload())
        card.summary_edit.setText("用户改过的简介")
        updated = self.payload(conflict="EDC 背景扣除与积分")
        card.update_card(updated)
        self.app.processEvents()
        self.assertEqual(card.summary_edit.text(), "用户改过的简介")
        self.assertIsNotNone(card.conflict_label)
        self.assertFalse(card.save_as_new_button.isEnabled())

    def test_saved_and_cancelled_cards_collapse(self):
        saved, _calls = self.make(self.payload(status="saved"))
        self.assertTrue(any("已保存 Skill" in text for text in labels(saved)))
        self.assertIsNone(saved.name_edit)
        cancelled, _calls = self.make(self.payload(id="skill-2", status="cancelled"))
        self.assertTrue(any("已取消保存 Skill" in text for text in labels(cancelled)))


class ChoiceCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "choice", "id": "choice-1", "status": "open",
            "prompt": "现有工具做不到这项拟合，接下来怎么办？",
            "context": "已经核对过内置工具与已加载插件。",
            "options": [
                {"id": "plugin", "label": "切到插件制作", "reason": "适合反复使用、需要界面或分享",
                 "recommended": True, "enabled": True, "disabled_reason": ""},
                {"id": "oneshot", "label": "写一次性代码", "reason": "适合临时拟合和探索",
                 "recommended": False, "enabled": True, "disabled_reason": ""},
                {"id": "unsupported", "label": "受限计算", "reason": "受限进程执行",
                 "recommended": False, "enabled": False, "disabled_reason": "隔离环境不可用"},
            ],
            "allow_text": True,
        }
        card.update(overrides)
        return card

    def test_renders_prompt_reasons_recommendation_disabled_reason_and_text(self):
        card, _calls = self.make(self.payload())
        texts = labels(card)
        self.assertIn("现有工具做不到这项拟合，接下来怎么办？", texts)
        self.assertIn("已经核对过内置工具与已加载插件。", texts)
        self.assertEqual(card.option_widgets["plugin"].text(), "切到插件制作")
        self.assertEqual(card.option_widgets["oneshot"].text(), "写一次性代码")
        self.assertIn("适合反复使用、需要界面或分享", texts)
        self.assertIn("推荐", texts)
        self.assertTrue(any("不可用：隔离环境不可用" in text for text in texts))
        self.assertTrue(card.option_widgets["unsupported"].isEnabled() is False)
        self.assertFalse(any(widget.isChecked() for widget in card.option_widgets.values()))
        self.assertIsNotNone(card.text_edit)
        self.assertEqual([button.text() for button in (card.cancel_button, card.confirm_button)],
                         ["取消", "确认选择"])

    def test_confirm_dispatches_choice_never_recommended_automatically(self):
        card, calls = self.make(self.payload())
        self.show(card)
        card.confirm_button.click()
        self.assertEqual(calls, [])
        self.assertFalse(card.error.isHidden())
        radio = card.option_widgets["plugin"]
        radio.setFocus()
        QTest.keyClick(radio, Qt.Key_Space)
        self.app.processEvents()
        self.assertTrue(radio.isChecked())
        card.confirm_button.click()
        self.assertEqual(calls[-1][0], ("choice_action", "choice-1",
                                       {"option": "plugin", "text": ""}))
        text_card, text_calls = self.make(self.payload(id="choice-2"))
        text_card.text_edit.setText("先简化范围，只比较两个时间点")
        text_card.confirm_button.click()
        self.assertEqual(text_calls[-1][0], ("choice_action", "choice-2",
                                            {"option": None, "text": "先简化范围，只比较两个时间点"}))
        no_text, _calls = self.make(self.payload(id="choice-3", allow_text=False))
        self.assertIsNone(no_text.text_edit)

    def test_cancel_and_resolved_card(self):
        card, calls = self.make(self.payload())
        card.cancel_button.click()
        self.assertEqual(calls[-1][0], ("cancel_card", "choice-1"))
        resolved, _calls = self.make(self.payload(status="resolved",
                                                  choice={"option": "plugin", "text": ""}))
        texts = labels(resolved)
        self.assertTrue(any("已选择：切到插件制作" in text for text in texts))
        self.assertEqual(resolved.findChildren(QRadioButton), [])
        self.assertIsNone(resolved.confirm_button)


class PermissionCardTests(CardTestCase):
    def payload(self, **overrides):
        card = {
            "kind": "permission", "id": "perm-1", "status": "open",
            "title": "导出结果数据到文件", "target": "out/edc.csv",
            "impact": "将在授权目录新建一个文件，不能覆盖已有文件。",
            "preview": {"image": "page-1 缩略图", "values": ["总强度 12.3", "有效点 4200"],
                        "files": ["edc.csv", "edc.pdf"]},
            "details": {"name": "export_1d", "args": {"filename": "edc.csv", "fmt": "csv"}},
            "forced": False, "note": "",
        }
        card.update(overrides)
        return card

    def test_renders_title_target_impact_preview_details_and_buttons(self):
        card, _calls = self.make(self.payload())
        self.show(card)
        texts = labels(card)
        joined = "\n".join(texts)
        for expected in ("导出结果数据到文件", "对象：out/edc.csv", "影响：将在授权目录新建一个文件",
                         "预览", "图片：page-1 缩略图", "总强度 12.3", "edc.pdf"):
            self.assertIn(expected, joined)
        self.assertIsNotNone(card.details_toggle)
        self.assertEqual(card.details_toggle.text(), "详情")
        self.assertTrue(card.details_body.isHidden())
        card.details_toggle.setFocus()
        QTest.keyClick(card.details_toggle, Qt.Key_Space)
        self.app.processEvents()
        self.assertFalse(card.details_body.isHidden())
        details_text = card.details_body.toPlainText()
        self.assertIn("export_1d", details_text)
        self.assertIn("edc.csv", details_text)
        self.assertEqual([button.text() for button in card.findChildren(QPushButton)],
                         ["详情", "允许", "拒绝"])
        self.assertIsNone(card.forced_label)
        self.assertIsNone(card.record_label)

    def test_keyboard_approve_and_decline_dispatch(self):
        card, calls = self.make(self.payload())
        self.show(card)
        card.allow_button.setFocus()
        QTest.keyClick(card.allow_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(calls[-1][0], ("approve", "perm-1"))
        deny_card, deny_calls = self.make(self.payload(id="perm-2"))
        self.show(deny_card)
        deny_card.deny_button.setFocus()
        QTest.keyClick(deny_card.deny_button, Qt.Key_Space)
        self.app.processEvents()
        self.assertEqual(deny_calls[-1][0], ("decline", "perm-2"))

    def test_forced_badge_and_optional_preview_or_details(self):
        card, _calls = self.make(self.payload(forced=True, preview=None, details={}))
        self.show(card)
        self.assertIsNotNone(card.forced_label)
        self.assertIn("强制确认", card.forced_label.text())
        self.assertIn("不能自动放行", card.forced_label.text())
        self.assertIsNone(card.preview_label)
        self.assertIsNone(card.details_toggle)
        self.assertIsNone(card.details_body)
        self.assertEqual(button_texts(card), ["允许", "拒绝"])

    def test_resolved_cards_collapse_into_records_and_auto_shows_note(self):
        cases = (
            ("approved", "", "已允许"),
            ("declined", "", "已拒绝"),
            ("superseded", "", "已被新确认替代"),
            ("auto", "按新授权继续", "已按新授权继续"),
        )
        for status, note, expected in cases:
            with self.subTest(status=status):
                card, _calls = self.make(self.payload(id=f"perm-{status}", status=status, note=note))
                self.assertIsNotNone(card.record_label)
                self.assertIn(expected, card.record_label.text())
                if status == "auto":
                    self.assertIn("按新授权继续", card.record_label.text())
                self.assertIsNone(card.allow_button)
                self.assertIsNone(card.deny_button)
                self.assertEqual(card.findChildren(QPushButton), [])


if __name__ == "__main__":
    unittest.main()
