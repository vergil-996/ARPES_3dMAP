"""TaskController cancel/pause/clarification intent tests using the shared offline harness."""
import copy
import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests.integration.test_agent_task_controller import (
    Harness, PLAN_ARGS, answer, batch_reply, tool_reply,
)

QUESTION = {"id": "q1", "prompt": "要先去噪吗？", "context": "数据有噪声，需要确认是否先处理。",
            "selection": "single", "options": [], "allow_text": True}
SKILL_ARGS = {"source_message_id": "", "name": "去噪流程", "summary": "对数据去噪并切片",
              "body": "1. 去噪\n2. 切片"}


class CancelIntentHarness(Harness):
    def seed_result(self, name="kept.csv"):
        self.controller.task.evidence.append({
            "tool": "export_1d", "kind": "file", "ref": name, "summary": "已完成",
            "facts": {"filename": name}, "refs": [name],
        })

    def slow_answer(self, started, release, text="旧回复不应展示"):
        def respond(body):
            started.set()
            release.wait(10)
            return answer(text)
        return respond

    def assert_one_stop_notice(self, text_start="好的，已停止。"):
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        notice = notices[0]
        self.assertEqual(notice.get("code"), "stopped")
        self.assertTrue(notice.get("text", "").startswith(text_start), notice)
        self.assertIn("计费", notice.get("detail", ""))
        self.assertNotIn("计费", notice.get("text", ""))
        entries = [entry for entry in self.entries("notice")
                   if entry.get("code") == "stopped"]
        self.assertEqual(len(entries), 1)
        self.assertIn("计费", entries[0].get("detail", ""))
        return notice

    def start_question_task(self, prompt="处理数据"):
        self.transport.push(tool_reply("ask_user", {"questions": [QUESTION]}))
        self.send(prompt)
        self.wait_state("waiting_answer")
        card = self.latest_card("question", "open")
        self.assertIsNotNone(card)
        return card


class CancelIntentStateTests(CancelIntentHarness):
    def test_stop_while_generating_discards_late_reply(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release))
        self.send("开始任务")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        task_id = self.controller.task.id
        self.seed_result()
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assertEqual(self.controller.task.id, task_id)
        notice = self.assert_one_stop_notice()
        self.assertEqual(notice["text"], "好的，已停止。已完成的结果保留在原处：kept.csv。")
        self.assertTrue(self.controller._cancel_event.is_set())
        release.set()
        for _ in range(20):
            self.controller.tick()
            time.sleep(0.002)
        self.assertEqual(self.transport.calls, calls_before)
        self.assertFalse(any("旧回复" in str(entry.get("text", ""))
                             for entry in self.entries()))
        self.assertEqual(self.host.calls, [])
        self.assertTrue(any(entry.get("ref") == "kept.csv"
                            for entry in self.controller.task.evidence))

    def test_stop_while_waiting_answer_cancels_question_card(self):
        self.controller.set_policy("always")
        card = self.start_question_task()
        self.seed_result()
        calls_before = self.transport.calls
        host_before = list(self.host.calls)
        self.events.clear()
        self.assertTrue(self.controller.send("取消这次任务"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        notice = self.assert_one_stop_notice()
        self.assertIn("已完成的结果保留在原处：kept.csv。", notice["text"])
        self.assertEqual(self.latest_card("question")["status"], "cancelled")
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.host.calls, host_before)
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(len(self.notices()), 1)
        self.assertIsNone(self.controller._open_question)
        self.assertTrue(any(entry.get("ref") == "kept.csv"
                            for entry in self.controller.task.evidence))

    def test_stop_while_waiting_permission_supersedes_card_without_executing(self):
        self.controller.set_policy("ask")
        self.transport.push(tool_reply("run_plugin_action", {
            "action_id": "plugin:demo:run", "request_id": "perm1"}))
        self.send("运行插件操作")
        self.wait_state("waiting_permission")
        card = self.latest_card("permission", "open")
        self.assertIsNotNone(card)
        self.seed_result()
        calls_before = self.transport.calls
        host_before = list(self.host.calls)
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assert_one_stop_notice()
        self.assertEqual(self.latest_card("permission")["status"], "superseded")
        self.assertFalse(self.controller.approve(card["id"]))
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.host.calls, host_before)
        self.assertFalse(any(call[0] == "run_plugin_action" for call in self.host.calls))
        self.assertTrue(any(entry.get("ref") == "kept.csv"
                            for entry in self.controller.task.evidence))

    def test_stop_while_waiting_plan_supersedes_plan_without_retry(self):
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋")
        self.wait_state("waiting_plan")
        card = self.latest_card("plan", "draft")
        self.assertIsNotNone(card)
        self.seed_result()
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        notice = self.assert_one_stop_notice()
        self.assertIn("已完成的结果保留在原处：kept.csv。", notice["text"])
        self.assertEqual(self.latest_card("plan")["status"], "superseded")
        self.assertFalse(self.controller.plan_action(card["id"], card["version"], "execute"))
        for _ in range(10):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertFalse(any(event.get("code") == "plan_missing" for event in self.notices()))
        self.assertFalse(self.cards("plan")[1:])
        self.assertTrue(any(entry.get("ref") == "kept.csv"
                            for entry in self.controller.task.evidence))

    def test_stop_while_background_reports_finishing_and_discards_late_result(self):
        self.controller.set_policy("always")
        self.host.run_receipt = {"ok": True, "summary": "started", "task_id": "bg1",
                                 "state": "running"}
        self.transport.push(tool_reply("run_plugin_action", {
            "action_id": "plugin:demo:run", "request_id": "bg"}))
        self.send("后台计算")
        task = self.controller._grant.tasks.start("bg1", timeout=60)
        self.wait_state("waiting_background")
        self.seed_result()
        calls_before = self.transport.calls
        host_before = list(self.host.calls)
        self.events.clear()
        self.assertTrue(self.controller.send("取消这次任务"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        notice = self.assert_one_stop_notice()
        self.assertIn("还有一步正在收尾，完成后不会再改动任何内容。", notice["text"])
        self.assertEqual(self.controller.task.background["bg1"]["state"], "cancelled")
        self.assertEqual(task.state, "cancelled")
        # A late result arriving after stop is refused by the generation check.
        self.controller.task.background["bg1"]["status"] = {
            "task_id": "bg1", "state": "succeeded", "progress": 1.0,
            "result": {"value": 1},
        }
        self.controller._waiting_background = "bg1"
        evidence_before = len(self.controller.task.evidence)
        self.assertFalse(self.controller._poll_background())
        self.assertIsNone(self.controller._waiting_background)
        self.assertEqual(self.controller.task.background["bg1"]["state"], "cancelled")
        self.assertEqual(len(self.controller.task.evidence), evidence_before)
        self.assertFalse(any(event.get("code") == "background_done" for event in self.notices()))
        for _ in range(10):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.host.calls, host_before)
        self.assertFalse(any(entry.get("ref") == "bg1"
                            for entry in self.controller.task.evidence
                            if isinstance(entry, dict)))

    def test_stop_while_paused_keeps_completed_results(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.assertTrue(self.controller.pause())
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.seed_result()
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        notice = self.assert_one_stop_notice()
        self.assertIn("已完成的结果保留在原处：kept.csv。", notice["text"])
        self.assertEqual(self.transport.calls, calls_before)
        self.assertTrue(any(entry.get("ref") == "kept.csv"
                            for entry in self.controller.task.evidence))

    def test_cancel_without_active_task_never_starts_task_or_request(self):
        for text in ("算了不做了", "取消这次任务", "帮我取消这次任务", "取消一下",
                     "先停一下", "算了", "结束", "别做了"):
            with self.subTest(text=text):
                self.events.clear()
                self.assertTrue(self.controller.send(text))
                self.assertIsNone(self.controller.task)
                self.assertEqual(self.transport.calls, 0)
                self.assertEqual(self.entries("assistant"), [])
                notices = self.notices()
                self.assertEqual(len(notices), 1, notices)
                self.assertEqual(notices[0]["code"], "no_active_task")
                self.assertEqual(notices[0]["text"], "好的，现在没有正在进行的任务。")
        # A finished task also stays untouched.
        self.controller.set_policy("always")
        self.transport.push(answer("完成了"))
        self.send("做一件事")
        self.wait_state("done")
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "done")
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.notices()[0]["code"], "no_active_task")

    def test_quoted_feedback_is_ordinary_text_and_keeps_paused_state(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "暂停前的答复"))
        self.send("开始任务")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.pause())
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        token = self.controller._task_token
        task_id = self.controller.task.id
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("为什么我说‘算了不做了’你还给计划？"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertEqual(self.controller._task_token, token)
        self.assertEqual(self.controller.task.id, task_id)
        self.assertFalse(self.controller._cancel_event.is_set())
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.notices(), [])
        self.assertTrue(any("算了不做了" in str(item.get("text", ""))
                            for item in self.controller._queued_appends))
        release.set()
        self.settle(lambda: self.controller._request is None)

    def test_pause_text_then_continue_resumes_same_task(self):
        self.controller.set_policy("always")
        self.start_question_task()
        task_id = self.controller.task.id
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("先停一下"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertEqual(self.controller.task.id, task_id)
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["text"], "好的，先暂停。进度已保留，随时可以继续。")
        self.assertEqual(self.transport.calls, calls_before)
        self.events.clear()
        self.assertTrue(self.controller.send("继续"))
        self.assertEqual(self.controller.snapshot()["state"], "waiting_answer")
        self.assertEqual(self.controller.task.id, task_id)
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["text"], "好的，继续。")
        self.assertEqual(self.transport.calls, calls_before)

    def test_ambiguous_pauses_asks_once_and_skip_continues_with_system_directive(self):
        self.controller.set_policy("always")
        self.start_question_task()
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["text"], "是跳过去噪，还是整个任务都停下？")
        self.assertEqual(notices[0]["code"], "intent_ambiguous")
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.controller._ambiguous_pending.get("step"), "去噪")
        self.assertIsNone(self.latest_card("question"))
        self.assertIsNotNone(self.controller._open_question)
        self.assertEqual(self.controller._open_question["card"]["status"], "open")
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        # Clarify: skip denoise and continue with the remaining goals.
        self.transport.push(answer("好的，继续切片"))
        self.events.clear()
        self.assertTrue(self.controller.send("跳过去噪"))
        self.assertEqual(self.latest_card("question")["status"], "cancelled")
        self.wait_state("done")
        self.assertEqual(self.transport.calls, calls_before + 1)
        body = self.transport.bodies[-1]
        system = body["messages"][0]["content"]
        self.assertIn("用户取消了「去噪」这一步", system)
        self.assertIn("请不要执行它，按剩余目标继续", system)
        self.assertIn("如果这一步已经执行或已生效", system)
        self.assertNotIn("这一步已经执行或已生效，请先用一句话", system)
        user_texts = [str(message.get("content", "")) for message in body["messages"]
                      if message.get("role") == "user"]
        self.assertFalse(any("用户取消了" in text for text in user_texts))
        self.assertTrue(any("跳过去噪" in text for text in user_texts))
        self.assertTrue(any(entry.get("text") == "跳过去噪" for entry in self.entries("user")))
        self.assertFalse(any("用户取消了" in str(entry.get("text", ""))
                             for entry in self.entries()))

    def test_ambiguous_clarify_stop_stops_task(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertIsNone(self.latest_card("question"))
        self.assertIsNotNone(self.controller._open_question)
        self.assertEqual(self.controller._open_question["card"]["status"], "open")
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("都停下"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assert_one_stop_notice()
        self.assertEqual(self.transport.calls, calls_before)
        self.assertIsNone(self.controller._open_question)
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)

    def test_cancel_done_step_directive_states_it_already_took_effect(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "阶段回复"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.steps = [
            {"id": "s1", "text": "去噪", "milestone": True, "status": "done"},
            {"id": "s2", "text": "切片", "milestone": False},
        ]
        calls_before = self.transport.calls
        self.assertTrue(self.controller.send("不去噪了，继续切片"))
        release.set()
        self.transport.push(answer("已说明现状并完成切片"))
        self.wait_state("done")
        self.assertEqual(self.transport.calls, calls_before + 1)
        system = self.transport.bodies[-1]["messages"][0]["content"]
        self.assertIn("用户取消了「去噪」这一步", system)
        self.assertIn("这一步已经执行或已生效", system)
        self.assertIn("不要回滚或改动已有结果", system)
        self.assertFalse(any("用户取消了" in str(entry.get("text", ""))
                             for entry in self.entries()))

    def test_plan_missing_retry_is_disabled_after_stop(self):
        self.controller.set_builtin("plan")
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(answer("先说明一下思路"))
        self.transport.push(self.slow_answer(started, release, "第二次纯文字"))
        self.send("比较两个口袋")
        self.assertTrue(self.settle(lambda: started.is_set()))
        self.assertTrue(self.controller._plan_no_card_retry)
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assertFalse(self.controller._plan_no_card_retry)
        self.assertIsNone(self.controller._pending_turn_prompt)
        self.assert_one_stop_notice()
        release.set()
        for _ in range(20):
            self.controller.tick()
            time.sleep(0.002)
        self.assertEqual(self.transport.calls, calls_before)
        self.assertFalse(any(event.get("code") == "plan_missing" for event in self.notices()))
        self.assertFalse(self.cards("plan"))
        self.assertFalse(any("第二次纯文字" in str(entry.get("text", ""))
                             for entry in self.entries()))

    def test_tool_call_completed_after_stop_is_not_recorded(self):
        self.controller.set_policy("always")
        self.start_question_task()
        grant = self.controller._grant

        class FakeTurn:
            def __init__(self):
                self.settled = []

            def settle(self, *args, **kwargs):
                self.settled.append((args, kwargs))

        def late_call(name, args):
            self.controller.stop()
            return {"ok": True, "summary": "迟到的写入", "page_id": "p1"}

        grant.call = late_call
        self.events.clear()
        turn = FakeTurn()
        result = self.controller._execute_tool_call(
            "late-1", "manage_view",
            {"source_id": "s1", "page_id": "p1", "action": "new", "request_id": "late"},
            turn)
        self.assertEqual(result.get("summary"), "迟到的写入")
        self.assertEqual(turn.settled, [])
        self.assertEqual(self.entries("tool"), [])
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assertFalse(any(isinstance(item, dict) and item.get("kind") == "intent"
                             for item in self.controller.task.pending))

    def test_oneshot_cancel_callback_checks_generation(self):
        self.controller.set_policy("always")
        self.start_question_task()
        captured = {}

        def runner(window, args, *, sources, directory, cancelled=None):
            captured["cancelled"] = cancelled
            return {"ok": True, "summary": "ok"}

        self.controller._oneshot_runner = runner
        result = self.controller._run_oneshot({"code": "result = 1"})
        self.assertTrue(result.get("ok"))
        callback = captured["cancelled"]
        self.assertFalse(callback())
        self.assertTrue(self.controller.stop())
        self.assertTrue(callback())

    def test_stop_cancels_open_skill_preview_card(self):
        self.controller.set_policy("always")
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(tool_reply("propose_skill", dict(SKILL_ARGS)))
        self.send("把刚才的流程保存为 Skill")
        source_id = self.user_message_id("把刚才的流程保存为 Skill")
        self.transport.replies[0] = tool_reply("propose_skill",
                                               dict(SKILL_ARGS, source_message_id=source_id))
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.settle(lambda: started.is_set())
        card = self.latest_card("skill_preview", "open")
        self.assertIsNotNone(card)
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assert_one_stop_notice()
        self.assertEqual(self.latest_card("skill_preview")["status"], "cancelled")
        self.assertEqual(self.transport.calls, calls_before)
        release.set()

    def test_stop_text_ends_restorable_pending_task_without_model_request(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.controller.task.state = "paused"
        self.controller._restorable_pending = True
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertFalse(self.controller._restorable_pending)
        self.assertEqual(self.controller.snapshot()["state"], "stopped")
        self.assertEqual(self.transport.calls, calls_before)
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["code"], "restore_end")
        for _ in range(5):
            self.controller.tick()
        self.assertEqual(self.transport.calls, calls_before)

    def test_extended_cancel_variants_idle_never_start_task_or_request(self):
        variants = ("算了，取消吧", "算了别弄了", "算了算了别弄了", "不做了，停止",
                    "不要再继续了", "结束", "取消掉", "行了，停下吧", "先这样吧，不做了",
                    "我说算了不做了", "跳过这一步", "取消这一步", "停止")
        for text in variants:
            with self.subTest(text=text):
                self.events.clear()
                self.assertTrue(self.controller.send(text))
                self.assertIsNone(self.controller.task)
                self.assertEqual(self.transport.calls, 0)
                self.assertEqual(self.entries("assistant"), [])
                notices = self.notices()
                self.assertEqual(len(notices), 1, notices)
                self.assertEqual(notices[0]["code"], "no_active_task")

    def test_extended_cancel_variants_waiting_plan_do_not_revise_plan(self):
        variants = ("算了，取消吧", "算了别弄了", "算了算了别弄了", "不做了，停止",
                    "不要再继续了", "结束", "取消掉", "行了，停下吧", "先这样吧，不做了",
                    "我说算了不做了")
        for text in variants:
            with self.subTest(text=text):
                self.controller = self.make_controller()
                self.transport.replies.clear()
                self.transport.bodies.clear()
                self.transport.calls = 0
                self.controller.set_builtin("plan")
                self.transport.push(tool_reply("present_plan", PLAN_ARGS))
                self.assertTrue(self.controller.send("比较两个口袋"))
                self.wait_state("waiting_plan")
                first = self.latest_card("plan", "draft")
                self.assertIsNotNone(first)
                calls_before = self.transport.calls
                self.events.clear()
                self.assertTrue(self.controller.send(text))
                self.assertEqual(self.controller.snapshot()["state"], "stopped")
                self.assertIn("stopped", [item["code"] for item in self.notices()])
                for _ in range(5):
                    self.controller.tick()
                self.assertEqual(self.transport.calls, calls_before)
                self.assertEqual(self.latest_card("plan")["status"], "superseded")
                self.assertFalse(any(card.get("id") != first["id"]
                                     for card in self.cards("plan")))

    def test_cancel_step_records_unfinished_step_syncs_and_clears(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.assertTrue(self.controller.send("不去噪了，继续切片"))
        self.assertEqual(self.controller._cancelled_steps, ["去噪"])
        self.controller._sync_intent_guards()
        self.assertEqual(self.controller._grant.cancelled_steps, ("去噪",))
        refused = self.controller._grant.call(
            "operate_control", {"source_id": "s1", "page_id": "p1", "request_id": "denoise-c",
                                "control_id": "denoise", "value": "[]"})
        self.assertEqual(refused.get("error_code"), "step_cancelled", refused)
        self.assertTrue(self.controller.send("算了不做了"))
        self.assertEqual(self.controller._cancelled_steps, [])
        self.assertFalse(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        self.controller._cancelled_steps = ["去噪"]
        self.controller._blank_view_requested = True
        self.controller._blank_view_consented = True
        self.assertTrue(self.controller.select_session(None))
        self.assertEqual(self.controller._cancelled_steps, [])
        self.assertFalse(self.controller._blank_view_requested)
        self.assertFalse(self.controller._blank_view_consented)
        release.set()

    def test_cancel_step_done_is_not_recorded_or_blocked(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.steps = [
            {"id": "s1", "text": "去噪", "milestone": True, "status": "done"},
            {"id": "s2", "text": "切片", "milestone": False},
        ]
        self.assertTrue(self.controller.send("不去噪了，继续切片"))
        self.assertEqual(self.controller._cancelled_steps, [])
        self.controller._sync_intent_guards()
        self.assertEqual(self.controller._grant.cancelled_steps, ())
        result = self.controller._grant.call(
            "operate_control", {"source_id": "s1", "page_id": "p1", "request_id": "denoise-d",
                                "control_id": "denoise", "value": "[]"})
        self.assertNotEqual(result.get("error_code"), "step_cancelled", result)
        release.set()

    def test_restorable_pending_pause_cancel_step_and_ambiguous_use_restore_notice(self):
        self.controller.set_policy("always")
        self.start_question_task()
        task_id = self.controller.task.id
        self.controller.task.state = "paused"
        self.controller._restorable_pending = True
        calls_before = self.transport.calls
        for text in ("先停一下", "取消去噪", "算了"):
            with self.subTest(text=text):
                self.events.clear()
                self.assertTrue(self.controller.send(text))
                self.assertTrue(self.controller._restorable_pending)
                self.assertEqual(self.controller.task.id, task_id)
                self.assertEqual(self.controller.task.state, "paused")
                self.assertEqual(self.transport.calls, calls_before)
                notices = self.notices()
                self.assertEqual(len(notices), 1, notices)
                self.assertEqual(notices[0]["code"], "restore_pending")
                self.assertEqual(notices[0]["text"],
                                 "上一次的任务还没结束。请先选择「继续」或「结束任务」。")
        self.events.clear()
        self.assertFalse(self.controller.send("继续处理数据"))
        self.assertTrue(self.controller._restorable_pending)
        self.assertEqual(self.transport.calls, calls_before)
        self.assertEqual(self.notices()[0]["text"],
                         "上次任务尚未完成，请先选择「继续」或「结束任务」。")

    def test_manual_continue_clears_ambiguous_pending(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertIsNotNone(self.controller._ambiguous_pending)
        self.assertTrue(self.controller.resume())
        self.assertIsNone(self.controller._ambiguous_pending)
        if self.controller.task.state == "paused":
            self.assertTrue(self.controller.restore_continue())
        else:
            self.assertTrue(self.controller.pause())
            self.controller._ambiguous_pending = {"step": "去噪", "ask": "x", "step_done": False}
            self.assertTrue(self.controller.restore_continue())
        self.assertIsNone(self.controller._ambiguous_pending)

    def test_clarify_continue_submits_open_question_as_answer(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertIsNotNone(self.controller._ambiguous_pending)
        self.assertIsNotNone(self.controller._open_question)
        self.assertEqual(self.controller._open_question["card"]["status"], "open")
        self.assertIsNone(self.latest_card("question"))
        calls_before = self.transport.calls
        self.transport.push(answer("已按你的回答继续"))
        self.events.clear()
        self.assertTrue(self.controller.send("继续"))
        self.assertIsNone(self.controller._ambiguous_pending)
        self.assertIsNone(self.controller._open_question)
        answered = self.latest_card("question")
        self.assertEqual(answered["status"], "answered")
        self.assertEqual(answered["answers"]["q1"]["text"], "继续")
        self.assertNotEqual(answered.get("status"), "cancelled")
        self.assertTrue(any(item.get("text") == "好的，继续。" for item in self.notices()))
        self.wait_state("done")
        self.assertEqual(self.transport.calls, calls_before + 1)
        body = self.transport.bodies[-1]
        tool_texts = [str(message.get("content", "")) for message in body["messages"]
                      if message.get("role") == "tool"]
        self.assertTrue(any("继续" in text for text in tool_texts), tool_texts)
        self.assertNotEqual(self.controller.snapshot()["state"], "stopped")

    def test_idle_object_cancel_phrases_are_ordinary_tasks(self):
        for text in ("取消这个页面的选区", "不要去噪了", "取消去噪"):
            with self.subTest(text=text):
                self.controller = self.make_controller()
                self.transport.replies.clear()
                self.transport.bodies.clear()
                self.transport.calls = 0
                self.events.clear()
                self.transport.push(answer("好的"))
                self.assertTrue(self.controller.send(text))
                self.assertIsNotNone(self.controller.task)
                self.assertEqual(self.controller.task.goal, text)
                self.wait_state("done")
                self.assertEqual(self.transport.calls, 1)

    def test_ambiguous_repeat_keeps_paused_and_repeats_same_question_once(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        first = self.notices()[0]
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        calls_before = self.transport.calls
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        notices = self.notices()
        self.assertEqual(len(notices), 1, notices)
        self.assertEqual(notices[0]["code"], "intent_ambiguous")
        self.assertEqual(notices[0]["text"], first["text"])
        self.assertIsNotNone(self.controller._ambiguous_pending)
        self.assertEqual(self.controller._ambiguous_pending.get("ask"), first["text"])
        self.assertIsNotNone(self.controller._open_question)
        self.assertEqual(self.controller._open_question["card"]["status"], "open")
        self.assertIsNone(self.latest_card("question"))
        self.assertEqual(self.transport.calls, calls_before)

    def test_ambiguous_other_text_resumes_and_reaches_model_with_directive(self):
        self.controller.set_policy("always")
        self.start_question_task()
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertIsNotNone(self.controller._open_question)
        calls_before = self.transport.calls
        self.transport.push(answer("按新消息继续"))
        self.events.clear()
        self.assertTrue(self.controller.send("先把当前页面截图保存"))
        self.assertIsNone(self.controller._ambiguous_pending)
        self.assertIsNone(self.controller._open_question)
        answered = self.latest_card("question")
        self.assertEqual(answered["status"], "answered")
        self.assertEqual(answered["answers"]["q1"]["text"], "先把当前页面截图保存")
        self.wait_state("done")
        self.assertEqual(self.transport.calls, calls_before + 1)
        body = self.transport.bodies[-1]
        directive = "用户没有直接回答澄清问题；请按用户的新消息继续，不要重复追问同一个问题。"
        self.assertIn(directive, str(body["messages"][0]["content"]))
        user_texts = [str(message.get("content", "")) for message in body["messages"]
                      if message.get("role") == "user"]
        self.assertFalse(any(directive in text for text in user_texts))
        seen = " ".join(str(message.get("content", "")) for message in body["messages"]
                        if message.get("role") in ("user", "tool"))
        self.assertIn("先把当前页面截图保存", seen)
        self.assertNotEqual(self.controller.snapshot()["state"], "paused")

    def test_ambiguous_other_without_question_resumes_and_sends_user_text(self):
        self.controller.set_builtin("plan")
        plan = dict(PLAN_ARGS, steps=[
            {"id": "s1", "text": "去噪", "milestone": True},
            {"id": "s2", "text": "切片", "milestone": True},
        ])
        self.transport.push(tool_reply("present_plan", plan))
        self.send("比较两个口袋")
        self.wait_state("waiting_plan")
        self.events.clear()
        self.assertTrue(self.controller.send("算了"))
        self.assertEqual(self.controller.snapshot()["state"], "paused")
        self.assertIsNone(self.controller._open_question)
        self.assertIsNotNone(self.controller._ambiguous_pending)
        calls_before = self.transport.calls
        self.transport.push(tool_reply("present_plan", plan))
        self.events.clear()
        self.assertTrue(self.controller.send("先把当前页面截图保存"))
        self.assertIsNone(self.controller._ambiguous_pending)
        self.assertNotEqual(self.controller.snapshot()["state"], "paused")
        self.assertTrue(self.settle(lambda: self.transport.calls == calls_before + 1))
        self.settle(lambda: self.controller._request is None)
        body = self.transport.bodies[-1]
        directive = "用户没有直接回答澄清问题；请按用户的新消息继续，不要重复追问同一个问题。"
        self.assertIn(directive, str(body["messages"][0]["content"]))
        user_texts = [str(message.get("content", "")) for message in body["messages"]
                      if message.get("role") == "user"]
        self.assertTrue(any("先把当前页面截图保存" in text for text in user_texts), user_texts)
        self.assertFalse(any(directive in text for text in user_texts))
        stored = [entry for entry in self.controller.session.entries
                  if isinstance(entry, dict) and entry.get("kind") == "user"
                  and entry.get("text") == "先把当前页面截图保存"]
        self.assertEqual(len(stored), 1, stored)

    def test_cancel_multiple_steps_blocks_all_unfinished_steps(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.steps = [
            {"id": "s1", "text": "去噪", "milestone": True},
            {"id": "s2", "text": "切片", "milestone": False},
        ]
        self.assertTrue(self.controller.send("取消去噪和切片"))
        self.assertEqual(self.controller._cancelled_steps, ["去噪", "切片"])
        self.controller._sync_intent_guards()
        self.assertEqual(self.controller._grant.cancelled_steps, ("去噪", "切片"))
        target = {"source_id": "s1", "page_id": "p1"}
        refused_denoise = self.controller._grant.call(
            "operate_control", dict(target, request_id="denoise-m", control_id="denoise",
                                    value="[]"))
        self.assertEqual(refused_denoise.get("error_code"), "step_cancelled", refused_denoise)
        refused_slice = self.controller._grant.call(
            "create_result", dict(target, request_id="slice-m", action="slice_xy"))
        self.assertEqual(refused_slice.get("error_code"), "step_cancelled", refused_slice)
        release.set()

    def test_cancel_multiple_steps_with_done_step_only_blocks_unfinished(self):
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.steps = [
            {"id": "s1", "text": "去噪", "milestone": True, "status": "done"},
            {"id": "s2", "text": "切片", "milestone": False},
        ]
        self.assertTrue(self.controller.send("取消去噪和切片"))
        self.assertEqual(self.controller._cancelled_steps, ["切片"])
        self.controller._sync_intent_guards()
        target = {"source_id": "s1", "page_id": "p1"}
        denoise = self.controller._grant.call(
            "operate_control", dict(target, request_id="denoise-md", control_id="denoise",
                                    value="[]"))
        self.assertNotEqual(denoise.get("error_code"), "step_cancelled", denoise)
        refused_slice = self.controller._grant.call(
            "create_result", dict(target, request_id="slice-md", action="slice_xy"))
        self.assertEqual(refused_slice.get("error_code"), "step_cancelled", refused_slice)
        release.set()

    def test_stop_notice_avoids_hex_page_id_when_title_missing(self):
        hex_id = "a" * 32
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.evidence.append({
            "tool": "manage_view", "facts": {"page_id": hex_id}, "refs": [hex_id],
            "scope": self.controller._scope_version(), "summary": "复制页面",
        })
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        notice = self.notices()[0]
        self.assertNotIn(hex_id, notice["text"])
        self.assertIn("结果页", notice["text"])
        release.set()

    def test_stop_notice_prefers_page_title_for_hex_page_id(self):
        hex_id = "b" * 32
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        self.transport.push(self.slow_answer(started, release, "稍后完成"))
        self.send("处理数据")
        self.assertTrue(self.settle(lambda: self.controller._request is not None))
        self.assertTrue(started.wait(5))
        self.controller.task.evidence.append({
            "tool": "manage_view", "facts": {"page_id": hex_id}, "refs": [hex_id],
            "scope": self.controller._scope_version(), "summary": "复制页面",
        })

        class Spec:
            page_id = hex_id
            title = "WSe2 XY 切片"

        self.window.left_workspace.page_by_id = lambda pid: Spec() if pid == hex_id else None
        self.events.clear()
        self.assertTrue(self.controller.send("算了不做了"))
        notice = self.notices()[0]
        self.assertNotIn(hex_id, notice["text"])
        self.assertIn("WSe2 XY 切片", notice["text"])
        release.set()

    def test_normal_plan_submit_and_revision_still_work(self):
        self.controller.set_builtin("plan")
        self.transport.push(tool_reply("present_plan", PLAN_ARGS))
        self.send("比较两个口袋")
        self.wait_state("waiting_plan")
        first = self.latest_card("plan", "draft")
        self.assertEqual(first["version"], 1)
        revised = dict(PLAN_ARGS, steps=[
            {"id": "s1", "text": "先检查能窗", "milestone": True},
            {"id": "s2", "text": "计算曲线", "milestone": True},
        ])
        self.transport.push(tool_reply("present_plan", revised))
        self.assertTrue(self.controller.send("把步骤改成先检查能窗"))
        self.settle(lambda: (self.latest_card("plan", "draft") or {}).get("version") == 2)
        second = self.latest_card("plan", "draft")
        self.assertEqual(second["version"], 2)
        old_status = [card["status"] for card in self.cards("plan")
                      if card["id"] == first["id"]][-1]
        self.assertEqual(old_status, "superseded")
        self.assertTrue(self.controller.plan_action(second["id"], 2, "execute"))
        self.transport.push(answer("执行完成"))
        self.wait_state("done")


class StepCancelledExecutionTests(unittest.TestCase):
    """Real workspace guard: cancelled denoise is refused, slice still runs, done steps pass."""

    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        from bandscope.app.agent_operations import AgentSession
        from tests.support.view_recipe import control_window, synthetic_npz
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = w = control_window()
        self.addCleanup(w.close)
        filename = self.root / "step_guard.npz"
        synthetic_npz(filename, seed=4)
        self.assertTrue(w.load_data(str(filename)))
        w.core.source_identity.future.result(timeout=15)
        self.sid = w.source_manager.active_id
        self.pid = w.left_workspace.current_spec().page_id
        self.session = AgentSession(w, [self.sid], self.root, mode="always")
        self.target = {"source_id": self.sid, "page_id": self.pid}

    def denoise_state(self):
        w = self.window
        return (copy.deepcopy(w.page_render.get_denoise_settings()),
                copy.deepcopy(w.global_denoise_methods))

    def test_cancelled_denoise_refused_and_slice_executes(self):
        session = self.session
        session.cancelled_steps = ("去噪",)
        before = self.denoise_state()
        refused = session.call("operate_control", dict(
            self.target, control_id="denoise", request_id="denoise-1",
            value=json.dumps([{"label": "高斯平滑"}])))
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["error_code"], "step_cancelled")
        self.assertIs(refused["executed"], False)
        self.assertEqual(refused["message"], "「去噪」这一步你已经取消，我不会执行它。")
        self.assertEqual(refused["hint"], "「去噪」这一步你已经取消，我不会执行它。")
        self.assertEqual(refused["next_action"], "该步骤已被用户取消，不要再尝试；按剩余目标继续。")
        self.assertEqual(self.denoise_state(), before)
        # A step marked done is not kept in cancelled_steps, so the control is allowed.
        session.cancelled_steps = ()
        allowed = session.call("operate_control", dict(
            self.target, control_id="denoise", request_id="denoise-2",
            value=json.dumps([{"label": "高斯平滑"}])))
        self.assertTrue(allowed["ok"], allowed)
        self.assertNotEqual(self.denoise_state(), before)
        # Cancelling denoise does not block the slice step.
        session.cancelled_steps = ("去噪",)
        made = session.call("create_result", dict(self.target, action="slice_xy", request_id="slice-1"))
        self.assertTrue(made["ok"], made)

    def test_cancelled_denoise_and_slice_refused_without_side_effect(self):
        session = self.session
        session.cancelled_steps = ("去噪", "切片")
        before = self.denoise_state()
        source = self.window.source_manager.get(self.sid)
        pages_before = len(source.page_ids)
        views_before = len(self.window.left_workspace.view_order)
        refused = session.call("operate_control", dict(
            self.target, control_id="denoise", request_id="denoise-m1",
            value=json.dumps([{"label": "高斯平滑"}])))
        self.assertFalse(refused["ok"], refused)
        self.assertEqual(refused["error_code"], "step_cancelled")
        self.assertIs(refused["executed"], False)
        self.assertEqual(self.denoise_state(), before)
        refused_slice = session.call("create_result", dict(
            self.target, action="slice_xy", request_id="slice-m1"))
        self.assertFalse(refused_slice["ok"], refused_slice)
        self.assertEqual(refused_slice["error_code"], "step_cancelled")
        self.assertIs(refused_slice["executed"], False)
        self.assertEqual(len(source.page_ids), pages_before)
        self.assertEqual(len(self.window.left_workspace.view_order), views_before)


if __name__ == "__main__":
    unittest.main()
