"""Pure intent classification rules (no Qt, no IO)."""
import unittest

from bandscope.agent.intent import (
    INTENT_AMBIGUOUS, INTENT_CANCEL_STEP, INTENT_NONE, INTENT_PAUSE, INTENT_RESUME,
    INTENT_STOP, IntentContext, blank_view_request, cancelled_step_for_tool, classify,
    has_blank_view_intent, has_consent,
)


class IntentRuleTests(unittest.TestCase):
    def test_whole_sentence_stop_phrases(self):
        context = IntentContext(task_active=True)
        for text in ("算了不做了", "算了，不做了！", "取消这次任务", "取消任务",
                     "停止任务", "停掉", "终止任务", "结束任务", "不干了",
                     "放弃这个任务", "别弄了", "不用继续了", "取消吧", "停止吧"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_STOP, (text, decision))
                self.assertEqual(decision.reason, "whole_stop")

    def test_quoted_and_feedback_never_stop(self):
        context = IntentContext(task_active=True)
        for text in ("为什么我说‘算了不做了’你还给计划？",
                     "你刚才说的“取消这次任务”是什么意思？",
                     "反馈：用户提到『不做了』，请解释",
                     "是不是我说“先停一下”有问题？"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_NONE, (text, decision))
                self.assertIn("quoted", decision.reason)

    def test_quote_priority_over_explicit_stop(self):
        decision = classify("“算了不做了”", IntentContext(task_active=True))
        self.assertEqual(decision.kind, INTENT_NONE)
        self.assertEqual(decision.reason, "quoted")
        decision = classify("为什么“取消任务”没有生效", IntentContext(task_active=True))
        self.assertEqual(decision.kind, INTENT_NONE)
        self.assertIn("quoted", decision.reason)

    def test_stop_priority_over_step_cancel_and_ambiguous(self):
        context = IntentContext(task_active=True, pending_steps=("去噪", "切片"))
        self.assertEqual(classify("算了不做了", context).kind, INTENT_STOP)
        self.assertEqual(classify("算了不弄了", context).kind, INTENT_STOP)
        self.assertEqual(classify("取消任务", context).kind, INTENT_STOP)

    def test_cancel_one_step_forms_and_continuation(self):
        context = IntentContext(task_active=True, pending_steps=("去噪", "再切片"))
        cases = (
            "不去噪了",
            "不要去噪了",
            "别去噪了",
            "不用去噪了",
            "跳过切片",
            "跳掉去噪",
            "取消去噪这一步",
            "切片先不做",
            "先不去噪了",
            "不去噪了，继续切片",
            "别去噪了，然后继续剩下的",
        )
        for text in cases:
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_CANCEL_STEP, (text, decision))
                self.assertFalse(decision.step_done)

    def test_cancel_step_marks_done_and_matches_builtin_words(self):
        context = IntentContext(task_active=True, pending_steps=("裁剪",),
                                done_steps=("对当前数据做去噪",))
        decision = classify("不去噪了，继续裁剪", context)
        self.assertEqual(decision.kind, INTENT_CANCEL_STEP)
        self.assertEqual(decision.step, "去噪")
        self.assertTrue(decision.step_done)
        # Built-in operation words work even without plan steps.
        bare = IntentContext(task_active=True)
        for text, step in (("不去噪了", "去噪"), ("跳过EDC", "EDC"),
                           ("取消导出这一步", "导出"), ("先不平滑了", "平滑")):
            with self.subTest(text=text):
                decision = classify(text, bare)
                self.assertEqual(decision.kind, INTENT_CANCEL_STEP, (text, decision))
                self.assertEqual(decision.step, step)

    def test_step_cancel_priority_over_pause_and_ambiguous(self):
        context = IntentContext(task_active=True, pending_steps=("去噪",))
        decision = classify("不去噪了，先停一下", context)
        self.assertEqual(decision.kind, INTENT_CANCEL_STEP)
        self.assertEqual(decision.step, "去噪")

    def test_pause_phrases(self):
        context = IntentContext(task_active=True)
        for text in ("先停一下", "暂停", "先暂停", "暂停一下", "等一下", "先等等",
                     "先别继续", "停一停"):
            with self.subTest(text=text):
                self.assertEqual(classify(text, context).kind, INTENT_PAUSE, text)

    def test_ambiguous_single_words_and_question(self):
        self.assertEqual(classify("算了", IntentContext(task_active=True)).kind, INTENT_AMBIGUOUS)
        self.assertEqual(classify("不用了", IntentContext(task_active=True)).kind, INTENT_AMBIGUOUS)
        self.assertEqual(classify("不要了", IntentContext(task_active=True)).kind, INTENT_AMBIGUOUS)
        self.assertEqual(classify("取消", IntentContext(task_active=True)).kind, INTENT_AMBIGUOUS)
        self.assertEqual(classify("停", IntentContext(task_active=True)).kind, INTENT_AMBIGUOUS)
        with_question = IntentContext(task_active=True, open_question="要先去噪吗？")
        decision = classify("算了", with_question)
        self.assertEqual(decision.kind, INTENT_AMBIGUOUS)
        self.assertEqual(decision.step, "去噪")
        self.assertEqual(decision.ask, "是跳过去噪，还是整个任务都停下？")
        with_pending = IntentContext(task_active=True, pending_steps=("先去噪", "再切片"))
        decision = classify("算了", with_pending)
        self.assertEqual(decision.step, "去噪")
        self.assertEqual(decision.ask, "是跳过去噪，还是整个任务都停下？")
        plain = classify("算了", IntentContext(task_active=True))
        self.assertEqual(plain.ask, "是跳过当前这一步，还是整个任务都停下？")
        # Even with no active task/steps the phrase is still ambiguous.
        idle = classify("算了", IntentContext(task_active=False))
        self.assertEqual(idle.kind, INTENT_AMBIGUOUS)
        self.assertEqual(idle.ask, "是跳过当前这一步，还是整个任务都停下？")

    def test_ambiguous_pending_answers(self):
        context = IntentContext(task_active=True, state="paused", ambiguous_pending=True,
                                open_question="是跳过去噪，还是整个任务都停下？")
        skip = classify("跳过去噪", context)
        self.assertEqual(skip.kind, INTENT_CANCEL_STEP)
        self.assertEqual(skip.step, "去噪")
        self.assertEqual(classify("只取消这一步", context).kind, INTENT_CANCEL_STEP)
        self.assertEqual(classify("继续其余", context).kind, INTENT_CANCEL_STEP)
        self.assertEqual(classify("都停下", context).kind, INTENT_STOP)
        self.assertEqual(classify("整个任务都停下", context).kind, INTENT_STOP)
        self.assertEqual(classify("不做了", context).kind, INTENT_STOP)
        for text in ("继续", "接着做", "照原计划", "没事"):
            with self.subTest(text=text):
                self.assertEqual(classify(text, context).kind, INTENT_RESUME, text)
        other = classify("先把当前页面截图保存", context)
        self.assertEqual(other.kind, INTENT_NONE)

    def test_resume_only_when_paused(self):
        paused = IntentContext(task_active=True, state="paused")
        for text in ("继续", "继续吧", "接着做", "照原计划", "没事"):
            with self.subTest(text=text):
                self.assertEqual(classify(text, paused).kind, INTENT_RESUME, text)
        running = IntentContext(task_active=True, state="running")
        self.assertEqual(classify("继续", running).kind, INTENT_NONE)
        self.assertEqual(classify("继续", IntentContext(task_active=False)).kind, INTENT_NONE)

    def test_unrelated_text_and_empty_input(self):
        context = IntentContext(task_active=True, pending_steps=("去噪",))
        self.assertEqual(classify("进度怎么样？", context).kind, INTENT_NONE)
        self.assertEqual(classify("把步骤改成先检查能窗", context).kind, INTENT_NONE)
        self.assertEqual(classify("", context).kind, INTENT_NONE)
        self.assertEqual(classify("   ", context).kind, INTENT_NONE)

    def test_clause_filler_and_combination_stop_variants(self):
        context = IntentContext(task_active=True, pending_steps=("去噪", "切片"))
        for text in ("算了，取消吧", "算了别弄了", "算了算了别弄了", "不做了，停止",
                     "不要再继续了", "结束", "取消掉", "行了，停下吧", "先这样吧，不做了",
                     "我说算了不做了", "停止", "算了算了", "可以停了", "不要再做",
                     "不用再继续", "别再继续", "结束这次任务", "取消这个", "算了取消",
                     "算了停", "算了不要", "算了不用", "算了别做", "算了不用", "算了不弄",
                     "别做了", "别再弄了", "停吧", "先取消吧", "那取消吧", "帮我取消吧",
                     "帮我取消这次任务", "那还是取消吧", "不想做了", "够了，停吧"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_STOP, (text, decision))
        for text in ("取消", "取消一下", "停", "算了", "不用了", "不要了", "不必了"):
            with self.subTest(text=text, ambiguous=True):
                self.assertEqual(classify(text, context).kind, INTENT_AMBIGUOUS, text)

    def test_negation_and_conditional_guards(self):
        context = IntentContext(task_active=True, pending_steps=("去噪",))
        for text in ("不要停", "别停", "不用停止", "不要取消", "别取消任务", "不需要结束",
                     "先别暂停", "不要取消选中，继续", "不要停在当前页，切到下一页",
                     "不要空白视图"):
            with self.subTest(text=text):
                self.assertEqual(classify(text, context).kind, INTENT_NONE, text)
        for text in ("如果效果不好就停止", "如果效果不好，停止", "要是效果不好，算了不做了",
                     "效果不好的话，就取消掉", "假如失败了，结束"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_NONE, (text, decision))
        self.assertEqual(classify("如果效果不好，停止", context).reason, "conditional")

    def test_cancel_step_extended_generic_and_done(self):
        context = IntentContext(task_active=True, pending_steps=("去噪", "切片"))
        cases = (("取消去噪", "去噪"), ("取消导出", "导出"), ("取消复制页面", "复制页面"),
                 ("取消这一步", "去噪"), ("跳过这一步", "去噪"), ("取消这步", "去噪"),
                 ("这一步不做了", "去噪"), ("这步不要了", "去噪"), ("跳过这步", "去噪"),
                 ("跳过切片", "切片"), ("先不去噪了", "去噪"))
        for text, step in cases:
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_CANCEL_STEP, (text, decision))
                self.assertEqual(decision.step, step)
                self.assertFalse(decision.step_done)
        bare = IntentContext(task_active=True)
        for text in ("跳过这一步", "取消这一步", "取消这步", "这一步不做了", "这步不要了", "跳过这步"):
            with self.subTest(text=text, bare=True):
                decision = classify(text, bare)
                self.assertEqual(decision.kind, INTENT_AMBIGUOUS, (text, decision))
                self.assertEqual(decision.ask, "是跳过当前这一步，还是整个任务都停下？")
        done = IntentContext(task_active=True, pending_steps=("切片",), done_steps=("去噪",))
        decision = classify("不去噪了，继续切片", done)
        self.assertEqual(decision.kind, INTENT_CANCEL_STEP)
        self.assertEqual(decision.step, "去噪")
        self.assertTrue(decision.step_done)

    def test_paused_resume_with_filler_and_questions(self):
        paused = IntentContext(task_active=True, state="paused")
        for text in ("好了，继续吧", "没事，继续", "怎么停了，继续", "可以继续了",
                     "恢复吧", "继续吧", "接着做"):
            with self.subTest(text=text):
                self.assertEqual(classify(text, paused).kind, INTENT_RESUME, text)
        running = IntentContext(task_active=True, state="running")
        decision = classify("怎么停了，继续", running)
        self.assertEqual(decision.kind, INTENT_NONE)
        self.assertEqual(decision.reason, "feedback_question")

    def test_statement_markers_are_not_feedback_but_questions_are(self):
        context = IntentContext(task_active=True)
        for text in ("怎么停了，继续", "是不是应该取消掉", "为什么我说算了不做了你还给计划"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_NONE, (text, decision))
                self.assertIn("feedback", decision.reason)
        for text in ("为什么还不停止任务", "刚才不是让你停止吗", "怎么还不取消", "这个任务怎么还没结束"):
            with self.subTest(text=text):
                decision = classify(text, context)
                self.assertEqual(decision.kind, INTENT_STOP, (text, decision))
                self.assertEqual(decision.reason, "rhetorical_stop")
        for text in ("之前提到停止条件", "刚才说过去噪", "我说算了不做了"):
            decision = classify(text, context)
            if text == "我说算了不做了":
                self.assertEqual(decision.kind, INTENT_STOP)
            else:
                self.assertEqual(decision.kind, INTENT_NONE, text)
                self.assertEqual(decision.reason, "", text)

    def test_blank_view_request_negation_and_consent(self):
        for text in ("不要空白视图，直接复制当前页", "不用空白视图", "别新建空白视图",
                     "不需要空白视图", "复制当前页面", "网格里有空位吗", ""):
            with self.subTest(text=text):
                self.assertFalse(blank_view_request(text), text)
        for text in ("帮我新建一个空白视图", "来个空视图", "create a blank view"):
            with self.subTest(text=text):
                self.assertTrue(blank_view_request(text), text)
        for text in ("可以", "同意", "行", "好", "好的", "确认", "复制", "就用", "没问题",
                     "嗯", "是的", "照你说的", "按你说的", "都可以", "帮我复制", "复制吧",
                     "复制当前页", "用当前页", "用已有的", "那就复制", "这样也行",
                     "可以，复制吧"):
            with self.subTest(text=text):
                self.assertTrue(has_consent(text), text)
        for text in ("不用复制", "不可以", "不要复制当前页", "不行", "算了，先看看", "",
                     "好的，继续切片", "帮我新建空白视图可以吗", "继续做切片吧"):
            with self.subTest(text=text):
                self.assertFalse(has_consent(text), text)
        # "不是空白视图" is a negated request; the explicit copy in it is still consent.
        self.assertFalse(blank_view_request("不是空白视图，复制当前页"))
        self.assertTrue(has_consent("不是空白视图，直接复制当前页"))

    def test_step_guard_mapping(self):
        self.assertEqual(cancelled_step_for_tool(("去噪",), "operate_control",
                                                 {"control_id": "denoise"}), "去噪")
        self.assertEqual(cancelled_step_for_tool(("去噪",), "operate_control",
                                                 {"control": "denoise"}), "去噪")
        self.assertEqual(cancelled_step_for_tool(("去噪",), "operate_control",
                                                 {"control_id": "gamma"}), "")
        self.assertEqual(cancelled_step_for_tool(("切片",), "create_result",
                                                 {"action": "slice_xy"}), "切片")
        self.assertEqual(cancelled_step_for_tool(("切片",), "create_result",
                                                 {"action": "energy_dos"}), "")
        for step, tool, args in (
                ("裁剪", "operate_control", {"control_id": "crop"}),
                ("裁剪", "operate_control", {"control_id": "erase"}),
                ("积分", "run_selection_edc", {}),
                ("积分", "create_result", {"action": "slice_dos"}),
                ("积分", "create_result", {"action": "energy_dos"}),
                ("二阶导数", "create_result", {"action": "second_derivative"}),
                ("导出", "export_1d", {}), ("导出", "export_map", {}),
                ("色阶", "operate_control", {"control_id": "colormap_low"}),
                ("色阶", "operate_control", {"control_id": "gamma"}),
                ("增强", "operate_control", {"control_id": "enhancement"}),
                ("旋转", "operate_control", {"control_id": "rotation"}),
                ("选区", "operate_control", {"control_id": "selection"}),
                ("选区", "operate_control", {"control_id": "remove_selection"}),
                ("路径", "operate_control", {"control_id": "path_slice"}),
                ("折线", "operate_control", {"control_id": "path_slice"}),
                ("复制页面", "manage_view", {"action": "new"})):
            with self.subTest(step=step, tool=tool, args=args):
                self.assertEqual(cancelled_step_for_tool((step,), tool, args), step)
        self.assertEqual(cancelled_step_for_tool(("复制页面",), "manage_view",
                                                 {"action": "open"}), "")
        self.assertEqual(cancelled_step_for_tool((), "operate_control",
                                                 {"control_id": "denoise"}), "")
        self.assertEqual(cancelled_step_for_tool(("未知步骤",), "operate_control",
                                                 {"control_id": "denoise"}), "")

    def test_blank_view_intent_detection(self):
        for text in ("帮我新建一个空白视图", "来个空视图", "用空白格子放按钮",
                     "create a blank view", "新建空的视图", "blank page"):
            with self.subTest(text=text):
                self.assertTrue(has_blank_view_intent(text), text)
        for text in ("复制当前页面", "打开已有页面", "网格里有空位吗", "处理当前数据", ""):
            with self.subTest(text=text):
                self.assertFalse(has_blank_view_intent(text), text)


if __name__ == "__main__":
    unittest.main()
