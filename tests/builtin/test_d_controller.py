"""Offline checks at the chat transport boundary for plugin authors."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.runtime import AgentRuntime


def _question():
    return {
        "id": "path", "prompt": "希望如何继续？", "context": "现有操作无法完成。",
        "selection": "single", "allow_text": True,
        "options": [
            {"id": key, "label": label, "reason": "由你选择。", "recommended": False}
            for key, label in (("switch_to_authoring", "只显示文字"), ("oneshot_code", "计算一次"),
                               ("manual_input", "我来补充"))
        ],
    }


class AuthoringControllerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ctx = SimpleNamespace(
            data_dir=Path(tmp.name), plugin_id="builtin.agent", settings_store=lambda: None,
            contributions=lambda ext: (), publish=lambda *a, **kw: None,
        )
        workspace = SimpleNamespace(list_sources=lambda: [], list_views=lambda: [],
                                    active_page=lambda: None, active_view=lambda: None)
        self.runtime = AgentRuntime(ctx, workspace=workspace, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.runtime.close)
        self.runtime.config.set_unsaved(Provider("2" * 16, "fixture", "http://localhost", "offline", ""))
        self.runtime.config.set_limits(steps=6)
        self.ctrl = self.runtime.controller()
        self.ctrl.transport = self._transport
        self.requests = []
        self.calls = []

    def _transport(self, settings, body, timeout, on_delta=None):
        self.requests.append(deepcopy(body))
        message = {"role": "assistant", "content": "已收到。"}
        if self.calls:
            name, args = self.calls.pop(0)
            message.update(content="", tool_calls=[{
                "id": f"c{len(self.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }])
        return {"choices": [{"message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}

    def _tools(self, index=-1):
        return {item["function"]["name"] for item in self.requests[index].get("tools", [])}

    def _ask(self):
        self.calls.append(("ask_user", {"questions": [_question()]}))
        self.assertTrue(self.ctrl.send("请让我选择下一步。", wait=True)["ok"])
        self.assertEqual(self.ctrl.state, "waiting_question")
        return next(card for card in self.ctrl.cards.values()
                    if card["kind"] == "question" and card["status"] == "open")

    def test_natural_authoring_and_ambiguous_science(self):
        self.assertTrue(self.ctrl.send(
            "给我做一个叫「弱信号断段」的 BandScope 插件，检查当前二维切片。只读原数据。", wait=True,
        )["ok"])
        self.assertIn("write_project_file", self._tools())
        self.assertNotIn("measure", self._tools())
        self.assertFalse(self.ctrl.cards)
        self.assertFalse(self.runtime.projects.list_projects()["projects"])
        self.ctrl.set_work_mode("analysis")
        question = {
            "id": "stat", "prompt": "怎样汇总选区内的信号？", "context": "平均和积分的量纲不同。",
            "selection": "single", "allow_text": True,
            "options": [{"id": "mean", "label": "平均", "reason": "按点数归一", "recommended": False},
                        {"id": "area", "label": "积分", "reason": "按坐标间距加权", "recommended": False}],
        }
        self.calls.append(("ask_user", {"questions": [question]}))
        self.ctrl.send("每次框选后，我想看到这个区域的能谱。帮我做成一个反复用的工具。", wait=True)
        self.assertIn("write_project_file", self._tools())
        card, = self.ctrl.cards.values()
        self.assertEqual(card["questions"], [question])
        self.ctrl.answer_question(card["card_id"], {"stat": ["area"]})
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertIn("怎样汇总选区内的信号？ 积分", self.requests[-1]["messages"][0]["content"])

    def test_discussion_and_negation_do_not_select_authoring(self):
        for text in ("怎么做一个工具插件？", "「帮我做个插件」这句话是什么意思？",
                     "只介绍插件制作流程。", "不要帮我制作插件。", "把平均改成积分，标清单位。"):
            with self.subTest(text=text):
                self.ctrl.send(text, wait=True)
                self.assertEqual(self.ctrl.session.work_mode, "analysis")
                self.assertNotIn("write_project_file", self._tools())

    def test_user_selection_refreshes_the_real_next_request(self):
        card = self._ask()
        self.assertIn("插件", card["questions"][0]["options"][0]["label"])
        self.assertEqual(self.ctrl.session.work_mode, "analysis")
        self.assertIn("measure", self._tools())
        self.assertNotIn("write_project_file", self._tools())
        self.assertTrue(self.ctrl.answer_question(card["card_id"], {"path": ["switch_to_authoring"]})["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertIn("write_project_file", self._tools())
        self.assertNotIn("measure", self._tools())
        self.assertEqual(self.ctrl.session.task["work_mode"], "authoring")
        self.assertEqual(self.ctrl.session.work_mode, "authoring")
        system = self.requests[-1]["messages"][0]["content"]
        self.assertIn('"work_mode": "authoring"', system)
        self.assertNotIn('"work_mode": "analysis"', system)
        self.assertFalse(self.runtime.projects.list_projects()["projects"])
        self.assertFalse(self.ctrl.answer_question(card["card_id"], {"path": ["switch_to_authoring"]})["ok"])

    def test_text_and_decline_do_not_switch_mode(self):
        card = self._ask()
        self.ctrl.answer_question(card["card_id"], {"path": {"text": "switch_to_authoring"}})
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertNotIn("write_project_file", self._tools())
        card = self._ask()
        self.ctrl.decline_question(card["card_id"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertNotIn("write_project_file", self._tools())

    def test_plan_switch_still_read_only(self):
        self.ctrl.set_builtin("plan")
        card = self._ask()
        self.ctrl.answer_question(card["card_id"], {"path": ["switch_to_authoring"]})
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertIn("read_project_file", self._tools())
        self.assertIn("present_plan", self._tools())
        self.assertNotIn("write_project_file", self._tools())

    def test_oneshot_selection_does_not_apply_to_the_next_task(self):
        card = self._ask()
        self.ctrl.answer_question(card["card_id"], {"path": {"selected": ["oneshot_code"], "text": ""}})
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertIn("run_oneshot_code", self._tools())
        self.assertTrue(self.ctrl.oneshot)
        self.ctrl.send("说明测试方法。", wait=True)
        self.assertFalse(self.ctrl.oneshot)
        self.assertNotIn("run_oneshot_code", self._tools())

    def test_chat_only_cannot_select_writes(self):
        self.runtime.config.set_limits(chat_only=True)
        self.ctrl.send("给我做一个检查结果的插件。", wait=True)
        self.assertEqual(self.ctrl.session.work_mode, "analysis")
        card = self._ask()
        self.ctrl.answer_question(card["card_id"], {"path": ["switch_to_authoring"]})
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(self.ctrl.session.work_mode, "analysis")
        self.assertNotIn("write_project_file", self._tools())

    def test_bad_question_cannot_pause_for_user(self):
        question = _question()
        question["options"][0]["disabled_reason"] = "非法字段"
        self.calls.append(("ask_user", {"questions": [question]}))
        self.ctrl.send("列出接下来的选择。", wait=True)
        self.assertEqual(self.ctrl.state, "idle")
        self.assertFalse(self.ctrl.cards)
        self.assertFalse(next(item for item in self.ctrl.session.entries if item["kind"] == "tool")["result"]["ok"])

    def test_named_copy_is_rechecked_before_model_runs(self):
        rows = [
            {"name": "选区能谱", "project_id": pid, "source_label": source, "preview": "在当前图上框选",
             "version": "0.1.0", "digest": str(index) * 64, "modified_at": 1777777777.0}
            for index, (pid, source) in enumerate((("spectrum.a", "助手制作"), ("spectrum.b", "导入的副本")))
        ]
        projects = self.runtime.projects
        with patch.object(projects, "find_project", return_value={"ok": True, "matches": rows}), \
             patch.object(projects, "summary", side_effect=lambda pid: next(r for r in rows if r["project_id"] == pid)), \
             patch.object(projects, "exists", return_value=True):
            sent = self.ctrl.send("修改插件「选区能谱」，增加单位。", wait=True)
            self.assertEqual(self.ctrl.state, "waiting_question")
            card = self.ctrl.cards[sent["card_id"]]
            self.assertIn("导入的副本", card["questions"][0]["options"][1]["label"])
            rows[1]["digest"] = "c" * 64
            again = self.ctrl.answer_question(sent["card_id"], {"project": ["copy_2"]})
            self.assertFalse(self.requests)
            self.assertFalse(self.ctrl.session.project_id)
            self.assertNotEqual(again["card_id"], sent["card_id"])
            self.assertTrue(self.ctrl.answer_question(again["card_id"], {"project": ["copy_2"]})["ok"])
            self.assertEqual(self.ctrl.wait_idle(), "idle")
            self.assertEqual(self.ctrl.session.project_id, "spectrum.b")
            self.assertIn("spectrum.b", self.requests[-1]["messages"][0]["content"])
            self.ctrl.set_work_mode("analysis")
            self.ctrl.send("把平均改成积分，标清单位。", wait=True)
            self.assertIn("write_project_file", self._tools())
            self.assertEqual(self.ctrl.session.project_id, "spectrum.b")

    def test_local_question_reopens_and_selects_actual_copy(self):
        projects = self.runtime.projects
        for index in range(2):
            projects.store.create(f"lab.spectrum{index}", name="选区能谱", description=f"第 {index} 份")
        sent = self.ctrl.send("请帮我修改选区能谱插件，标出单位。", wait=True)
        cid = sent["card_id"]
        saved = self.runtime.sessions_store.load(self.ctrl.session_id)
        self.assertEqual(saved.pending_question()["card_id"], cid)
        self.ctrl.close()
        reopened = ChatController(self.runtime, session_id=saved.id, transport=self._transport)
        self.addCleanup(reopened.close)
        card = reopened.cards[cid]
        choice, = [k for k, stamp in card["project_choices"].items() if stamp["project_id"] == "lab.spectrum1"]
        self.assertTrue(reopened.answer_question(cid, {"project": [choice]})["ok"])
        self.assertEqual(reopened.wait_idle(), "idle")
        self.assertEqual(reopened.session.project_id, "lab.spectrum1")
        self.assertEqual(len(self.requests), 1)
        self.assertIn("lab.spectrum1", self.requests[-1]["messages"][0]["content"])

    def test_failed_trial_and_end_refresh_real_state(self):
        pid = "spectrum.a"
        args = {"project_id": pid}
        state = {**args, "name": "能谱", "version": "0.3.0", "trial_version": "0.2.0",
                 "risk": "仅读取当前图", "digest": "c" * 64, "trial_digest": "b" * 64}
        with patch.object(self.runtime.projects, "card_summary", return_value=state, create=True):
            self.ctrl._maybe_plugin_card("check_project", args, {"ok": True})
            self.ctrl._maybe_plugin_card("reload_project", args, {
                "ok": False, "message": "试用失败，已恢复", "restored_previous": True,
            })
            card, = self.ctrl.cards.values()
            self.assertTrue(card["trial_loaded"])
            self.assertEqual(card["project"]["trial_version"], "0.2.0")
            self.assertEqual(card["status"], "error")
            self.assertTrue(card["last_receipt"]["restored_previous"])
            state.update(trial_version="", trial_digest="")
            self.ctrl.record_project_result(card["card_id"])
            self.assertFalse(card["trial_loaded"])
            self.assertEqual(card["project"]["trial_version"], "")

    def test_project_mismatch_rejected_before_execution(self):
        self.ctrl.session.project_id = "spectrum.b"
        self.calls.append(("write_project_file", {
            "project_id": "spectrum.a", "path": "README.md", "content": "修改",
            "baseline": "", "request_id": "write-a",
        }))
        with patch.object(self.runtime, "execute_tool", wraps=self.runtime.execute_tool) as dispatch:
            self.ctrl.send("改成积分并标单位。", wait=True)
            dispatch.assert_not_called()
        entry, = (row for row in self.ctrl.session.entries if row["kind"] == "tool")
        self.assertEqual(entry["result"]["error_code"], "project_mismatch")
        self.assertFalse(entry["result"]["executed"])

    def test_trial_permission_pins_digest_even_when_model_omits_it(self):
        pid = "spectrum.a"
        self.calls.append(("load_project", {"project_id": pid}))
        project = {"name": "能谱", "risk": "读取当前图", "digest": "3" * 64}
        with patch.object(self.runtime.projects, "card_summary", return_value=project), \
             patch.object(self.runtime, "execute_tool", side_effect=[
                 {"ok": False, "requires_ui_confirm": True, "content_sha256": project["digest"]},
                 {"ok": False, "error_code": "content_changed"},
             ]) as dispatch:
            self.ctrl.set_work_mode("authoring")
            self.ctrl.send("先让我试一下。", wait=True)
            card, = self.ctrl.cards.values()
            self.assertEqual(card["target"], "能谱")
            self.assertIn("读取当前图", card["preview"]["text"])
            project["digest"] = "4" * 64
            self.ctrl.approve_permission(card["card_id"])
            self.assertEqual(self.ctrl.wait_idle(), "idle")
            self.assertEqual(dispatch.call_args.args[1]["confirmed_content_sha256"], "3" * 64)
