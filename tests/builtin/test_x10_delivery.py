"""Regressions from ordinary unbound chats, directory choices and interrupted session saves."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PyQt5.QtWidgets import QApplication

from bandscope.builtin.agent import export_history, operations, runtime_conflicts, sessions, tool_dispatch
from bandscope.builtin.agent.arithmetic import inconsistent_preview
from bandscope.exporting.file_commit import observe_commit, publish_file
from bandscope.builtin.agent.deepseek import Settings, Turn, estimate_tokens
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.project_conflict import _check_completion
from bandscope.builtin.agent.task_state import DONE, PAUSED, RUNNING, STOPPED, TaskRecord
from bandscope.builtin.agent.tools import TOOLS, Rejected
from bandscope.contracts.agent import AuthorizationClass


class DeliveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        ctx = SimpleNamespace(data_dir=self.root / "lab", plugin_id="builtin.agent",
                              settings_store=lambda: None, contributions=lambda ext: (),
                              publish=lambda *a, **kw: None)
        self.rt = AgentRuntime(ctx, provider_store=SimpleNamespace(list=lambda: ([], None), get=lambda key: None))
        self.addCleanup(self.rt.close)
        self.session = self.rt.active_session()
        self.store = self.rt.sessions_store

    def test_missing_advisory_flag_does_not_block_real_user_choice(self):
        opts = [dict(id=key, label=key, reason="样品来源不同") for key in ("a","b")]
        question = dict(id="source", prompt="使用哪份样品？", context="存在同名数据", selection="single",
                        options=opts)
        spec = TOOLS["ask_user"]
        spec.validate({"questions": [question]})
        for o in opts:
            o["recommended"] = True
        with self.assertRaises(Rejected):
            spec.validate({"questions": [question]})
        with self.assertRaises(Rejected):
            spec.validate({"questions": [dict(question, options=[])]})
        spec.validate({"questions": [dict(question, options=[], allow_text=True)]})

    def test_reading_previews_check_explicit_arithmetic_only(self):
        for line in ("**+25 meV**（26 − 30；基准未变）", "9 ps - 30 ps = 21 ps",
                     "20 + 4 = 16 fs", "-0.1 - -0.2 = 2 meV"):
            with self.subTest(line=line):
                self.assertTrue(inconsistent_preview(line))
        for line in ("26 − 30 = −4 meV", "0.12 eV - 20 meV = 100 meV", "无读数",
                     "1.24 + 2.21 = 3.5 eV", "测量区域 2–20 meV", "1 + 3 - 2 = 2 meV",
                     "3 - 1 = 2 meV/ps", "反例 1+2=0 eV", "0 - 9 = -9 fs"):
            self.assertFalse(inconsistent_preview(line), line)

    def test_one_tool_free_correction_without_replaying_wrong_draft(self):
        def reply(text):
            return {"choices": [{"message": {"role": "assistant", "content": text},
                                 "finish_reason": "stop"}]}

        for answer in ("26 − 30 = −4 meV", "26 − 30 = 25 meV"):
            turn = Turn(Settings("", endpoint="http://localhost"), {"measure": TOOLS["measure"]},
                        "只预览测量结果", focus={"work_mode": "analysis"}, instruction="请核对")
            wrong = "**+25 meV**（26 − 30；基准未变）"
            self.assertIsNone(turn.receive(reply(wrong)))
            self.assertTrue(turn.report()["arithmetic_review"])
            self.assertNotIn(wrong, str(turn.messages))
            self.assertEqual(turn._tools_payload(), [])
            if "25" in answer:
                with self.assertRaises(Rejected):
                    turn.receive(reply(answer))
            else:
                self.assertEqual(turn.receive(reply(answer)), answer)

    def test_menu_retry_never_aliases_or_dispatches_a_malformed_batch(self):
        def call(cid, name):
            return {"type":"function", "id":cid, "function":{"name":name, "arguments":"{}"}}

        def batch(*calls):
            return {"choices":[{"message":{"role":"assistant", "content":"", "tool_calls":list(calls)},
                                "finish_reason":"tool_calls"}]}

        visible = {name:TOOLS[name] for name in ("get_workspace", "run_plugin_action")}
        for valid_second_attempt in (False, True):
            turn = Turn(Settings("", endpoint="http://localhost"), visible, "检查当前插件",
                        focus={"work_mode":"analysis"}, instruction="核对菜单")
            unsupported = batch(call("a","get_workspace"), call("b","not_on_menu:unknown_action"))
            self.assertIsNone(turn.receive(unsupported))
            self.assertTrue(turn.report()["tool_name_retry"])
            self.assertEqual(turn.hold_batch(), [])
            self.assertNotIn("not_on_menu", str(turn.messages))
            self.assertEqual(set(turn.tools), set(visible))
            if valid_second_attempt:
                turn.receive(batch(call("c","get_workspace")))
                self.assertEqual(turn.hold_batch(), [("c","get_workspace",{})])
            else:
                with self.assertRaisesRegex(Rejected, "unknown_tool"):
                    turn.receive(unsupported)
                self.assertEqual(turn.hold_batch(), [])

    def test_duplicate_ids_are_rejected_before_retry(self):
        turn = Turn(Settings("",endpoint="http://localhost"), {"get_workspace":TOOLS["get_workspace"]},
                    "核对", focus={"work_mode":"analysis"}, instruction="核对")
        item = {"id":"dup", "type":"function","function":{"name":"get_workspace", "arguments":"{}"}}
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.receive({"choices":[{"message":{"tool_calls":[item,item]},"finish_reason":"tool_calls"}]})
        self.assertFalse(turn.tool_name_retry)

    def test_late_controller_cannot_adopt_another_chat_after_deletion(self):
        ctrl = self.rt.controller(self.session.id)
        next_chat = self.rt.create_session("other")
        self.rt.close_session(self.session.id)
        self.store.delete(self.session.id)
        self.assertIs(ctrl.session, self.session)
        self.assertEqual(ctrl.session_id, self.session.id)
        self.assertFalse(ctrl.send("继续").get("ok"))
        self.assertIs(self.rt.active_session(), next_chat)
        self.assertEqual(next_chat.entries, [])

    def test_switch_provider_drops_only_this_chats_grants_even_on_return(self):
        ctrl = self.rt.controller(self.session.id)
        other = self.rt.create_session("other")
        first, second = "a" * 32, "b" * 32
        self.session.recipient_key = first
        self.rt.toggle_source(self.session.id, "input", True)
        self.rt.toggle_source(other.id, "other", True)
        ctrl._select_recipient(first)
        self.assertTrue(self.rt.can_access_source(self.session, "input"))
        ctrl._select_recipient(second)
        self.assertFalse(self.rt.can_access_source(self.session, "input"))
        self.rt.toggle_source(self.session.id, "second", True)
        ctrl._select_recipient(first)
        self.assertFalse(self.rt.can_access_source(self.session, "second"))
        self.assertFalse(self.rt.can_access_source(self.session, "input"))
        self.assertTrue(self.rt.can_access_source(other, "other"))

    def test_explicit_stop_ends_pending_restore_without_sending_a_request(self):
        for phrase in ("停止当前任务", "取消当前任务", "结束这次任务", "终止当前任务"):
            session = self.rt.create_session("interrupted")
            ctrl = self.rt.controller(session.id)
            ctrl.task = TaskRecord(id="pending", session_id=session.id, state=PAUSED)
            ctrl._restorable_pending = True
            ctrl.transport = lambda *_a, **_kw: self.fail("stop must remain local")
            self.assertTrue(ctrl.send(phrase)["ok"], phrase)
            self.assertFalse(ctrl._restorable_pending)
            self.assertEqual(ctrl.task.state, STOPPED)
            self.assertEqual(self.store.load(session.id).task["state"], STOPPED)

    def test_bare_continue_cannot_turn_completed_single_file_edit_into_other_writes(self):
        ctrl = self.rt.controller(self.session.id)
        self.session.work_mode = "authoring"
        self.session.project_id = "lab"
        self.session.task = TaskRecord(id="edit", session_id=self.session.id, state=DONE,
                                       goal="只补全 analysis.py，先不试用。").to_dict()
        self.session.entries.append({"kind":"tool", "name":"edit_project_file", "task_id":"edit",
                                     "recipient_key":self.session.recipient_key,
                                     "args":{"project_id":"lab","path":"analysis.py"}, "result":{"ok":True}})
        self.assertEqual(ctrl._completed_file_edit(self.session), "analysis.py")
        self.session.task["state"] = PAUSED
        self.assertFalse(ctrl._completed_file_edit(self.session))
        self.session.task["state"] = DONE
        self.session.entries[-1]["result"]["ok"] = False
        self.assertFalse(ctrl._completed_file_edit(self.session))
        self.session.entries[-1]["result"]["ok"] = True
        self.session.task["goal"] = "完成插件并准备试用"
        self.assertFalse(ctrl._completed_file_edit(self.session))

    def test_completion_preserves_public_entry_and_distinguishes_rename_and_stale_file(self):
        raw = b"def analyze(data):\n    raise NotImplementedError\n"
        projects = SimpleNamespace(read_file_raw_checked=lambda *_a, **_kw: ("analysis.py",raw,"original"),
                                   store=SimpleNamespace(digest=lambda _:"project"))
        args = dict(project_id="lab", path="analysis.py", baseline="",
                    content="def calculate(a,b,c):\n    return c-(a+b)/2\n")
        goal = "请只补全 analysis.py，其他文件别动。"
        for baseline in ("", "original", "project"):
            result = _check_completion(projects, goal, dict(args, baseline=baseline))
            self.assertFalse(result["executed"])
            self.assertEqual(result["reason"], "incomplete_public_interface")
        self.assertIsNone(_check_completion(projects, goal, dict(args,baseline="stale")))
        self.assertIsNone(_check_completion(projects, "补全 analysis.py 并把函数改名。", args))
        self.assertIsNone(_check_completion(projects, "用这个版本覆盖 analysis.py", args))
        self.assertIsNone(_check_completion(projects, goal, dict(args,content="def analyze(data): return data")))
        projects.read_file_raw_checked = lambda *_a, **_kw: ("analysis.py", b"# skeleton", "empty")
        self.assertIsNone(_check_completion(projects, goal, args))

    def test_reentrant_dialog_needs_its_own_single_use_decision(self):
        args = {"page_id":"p", "filename":"a.csv"}
        def grant(sid):
            return self.rt.approved_tool_call(session_id=sid, task_id="task", call_id="export",
                                              name="export_1d", args=args)
        def context(sid, **kw):
            return tool_dispatch.CallContext(session_id=sid, task_id="task", call_id="export", **kw)
        outer, inner = context("first"), context("second")
        prompt = {"kind":"tool_confirm", "tool":"export_1d"}
        with grant("first"):
            previous = runtime_conflicts.APPROVAL.get()
            self.assertTrue(previous.issued_here(None))
            previous.bind(self.rt, outer, "export_1d", args)
            with tool_dispatch.call_context_scope(outer):
                self.assertFalse(previous.issued_here(outer))
                with grant("second"):
                    decision = runtime_conflicts.APPROVAL.get()
                    self.assertFalse(decision.issued_here(context("first")))
                    self.assertTrue(decision.issued_here(outer))
                    decision.bind(self.rt, inner, "export_1d", dict(args,filename="other.csv"))
                    self.assertIsNone(decision.call)
                    decision.bind(self.rt, inner, "export_1d", args)
                    with tool_dispatch.call_context_scope(inner):
                        self.assertFalse(previous.consume(self.rt, prompt))
                        self.assertTrue(decision.consume(self.rt, prompt))
                        self.assertFalse(decision.consume(self.rt, prompt))
                self.assertIs(runtime_conflicts.APPROVAL.get(), previous)
                self.assertTrue(previous.consume(self.rt, prompt))
        for parent in (outer, context("other", caller="mcp", mcp_grant=object())):
            with tool_dispatch.call_context_scope(parent), grant("first"):
                self.assertFalse(runtime_conflicts.APPROVAL.get().issued_here(parent))

    def test_unset_destination_requires_independent_choice_after_peer_selects(self):
        ctrl = self.rt.controller(self.session.id)
        ctrl.task = TaskRecord(id="export", session_id=self.session.id, state=RUNNING)
        args = {"filename": "scan.csv", "page_id": "p", "fmt": "csv"}
        with patch.object(ctrl, "_turn", object()), \
                patch.object(ctrl, "_active_config_matches_turn", return_value=True), \
                patch.object(ctrl, "_dispatch_call", return_value={"ok": True}) as dispatch:
            ctrl._open_permission_card("a", "export_1d", args, {"op_class": "export"})
            cid = ctrl._held_call["card_id"]
            self.rt.set_export_directory(self.root)
            self.assertFalse(ctrl.approve_permission(cid)["executed"])
            self.assertFalse(ctrl.approve_permission(cid)["ok"])
            self.assertEqual(ctrl.state, "waiting_question")
            dispatch.assert_not_called()
            next_id = ctrl._held_call["card_id"]
            self.assertTrue(ctrl.resolve_precondition(next_id, "select", path=self.root)["ok"])
            self.assertFalse(ctrl.resolve_precondition(next_id, "select", path=self.root)["ok"])
            dispatch.assert_called_once_with("a", "export_1d", args, approved=True)

    def test_first_directory_choice_never_overrides_a_revoked_binding(self):
        ctrl = self.rt.controller(self.session.id)
        ctrl.task = TaskRecord(id="export", session_id=self.session.id, state=RUNNING)
        with patch.object(ctrl, "_turn", object()), \
                patch.object(ctrl, "_active_config_matches_turn", return_value=True), \
                patch.object(ctrl, "_revoke_pending_call", return_value={"ok": False}) as revoked:
            ctrl._open_permission_card("b", "export_map", {"filename":"scan.png"}, {})
            cid = ctrl._held_call["card_id"]
            self.rt.set_export_directory(self.root)
            self.rt.set_export_directory(None)
            self.rt.set_export_directory(self.root)
            self.assertFalse(ctrl.approve_permission(cid)["ok"])
            self.assertIsNone(ctrl._precondition_hold)
            revoked.assert_called_once()

    def test_unselected_workspace_gives_action_without_disclosing_source(self):
        hidden = SimpleNamespace(source_id="private-id", title="private-label")
        self.rt.workspace = SimpleNamespace(list_sources=lambda: [hidden], list_pages=lambda: [],
                                            list_views=lambda: [], active_view=lambda: None,
                                            active_page=lambda: None)
        self.rt.toggle_source(self.session.id, hidden.source_id, False)
        self.rt.auth.set_level("auto")
        reply = self.rt.execute_tool("get_workspace", {}, session_id=self.session.id)
        self.assertEqual(reply["sources"], [])
        self.assertIn("勾选", reply["next_action"])
        self.assertNotIn("private", str(reply))

    def test_read_command_returns_sequence_in_successful_envelope(self):
        contribution = SimpleNamespace(handler=None, command_id="example:formats", op_class=AuthorizationClass.READ)
        self.rt.shell = SimpleNamespace(execute_command=lambda *a, **kw: SimpleNamespace(
            ok=True, result=("csv","png")))
        result = self.rt._run_contribution(contribution, {})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["result"], ["csv","png"])

    def test_plugin_destinations_require_selection_and_never_overwrite(self):
        for field in ("path", "target_path"):
            self.rt.set_export_directory(None)
            params = {field: "报告 01.csv", "overwrite": True}
            failure = self.rt._prepare_export_paths(params)
            self.assertEqual(failure["reason"], "directory_not_selected")
            self.assertFalse(failure["executed"])
            self.rt.set_export_directory(self.root)
            target = self.root / params[field]
            target.write_bytes(b"old")
            self.assertEqual(self.rt._prepare_export_paths(params)["error_code"], "file_exists")
            self.assertEqual(target.read_bytes(), b"old")
            target.unlink()
            self.assertIsNone(self.rt._prepare_export_paths(params))
            self.assertEqual(params[field], str(target))
            self.assertFalse(params["overwrite"])
            for path in ("../outside.csv", str(self.root.parent / "elsewhere.csv"), "file:stream", ".."):
                self.assertFalse(self.rt._prepare_export_paths({field:path})["executed"])

    def test_replayed_receipt_requires_current_authorization_and_published_bytes(self):
        self.rt.set_export_directory(self.root)
        self.rt.workspace = SimpleNamespace(get_page=lambda _: SimpleNamespace(source_id="source"))
        path = self.root / "test.csv"
        tmp = self.root / "before.csv"
        args = {"page_id": "p", "filename": path.name, "fmt": "csv", "request_id": "first"}
        identity = {"tool": "export_1d", "directory": str(self.root), "params": args}
        context = SimpleNamespace(caller="agent", caller_id="agent", session_id=self.session.id,
                                  task_id="t", call_id="model-call")
        calls = []

        def writer():
            calls.append(1)
            tmp.write_bytes(b"test")
            with observe_commit("p", "csv", path) as commit:
                publish_file(str(tmp), str(path), page_id="p", format_id="csv", overwrite=False)
            return self.rt._verified_export(commit, {"ok": True})

        def send():
            return operations._idempotent(self.rt, "first", identity, writer)

        with patch.object(operations.tool_dispatch, "current_call_context", return_value=context):
            self.assertTrue(send()["executed"])
            self.assertTrue(send()["reused"])
            context.call_id = ""
            self.assertTrue(send()["executed"])
            self.assertFalse(send()["reused"])
            path.write_bytes(b"changed")
            self.assertEqual(send()["reason"], "export_changed")
            path.unlink()
            self.assertEqual(send()["error_code"], "write_unknown")
            self.assertFalse(path.exists())
            path.write_bytes(b"test")
            self.rt.set_export_directory(None)
            self.rt.set_export_directory(self.root)
            self.assertEqual(send()["reason"], "request_scope_changed")
            self.assertEqual(calls, [1])

    def test_verify_directory_cannot_substitute_an_equal_file_or_a_modified_one(self):
        directory = self.root / "earlier"
        directory.mkdir()
        self.rt.set_export_directory(directory)
        path = directory / "sample.csv"
        path.write_bytes(b"old data")
        ctrl = self.rt.controller(self.session.id)
        proof = ctrl._export_proof({"filename":path.name})
        self.assertNotIn(str(directory), proof["directory_digest"])
        prior = [dict(proof, name=path.name)]
        self.assertEqual(export_history.verify(directory, prior), prior)
        (self.root / path.name).write_bytes(path.read_bytes())
        with self.assertRaises(ValueError):
            export_history.verify(self.root, prior)
        path.write_bytes(b"changed!")
        with self.assertRaises(ValueError):
            export_history.verify(directory, prior)
        path.unlink()
        self.assertEqual(export_history.verify(directory, prior), [])

    def test_fresh_ids_can_only_reuse_matching_page_and_backing_data(self):
        path = self.root / "input"
        path.write_bytes(b"input")
        src = SimpleNamespace(source_id="s",file_path=str(path),shape=(8,),dims=("X",),data_generation=1)
        params = {"x": [0,1], "y": [2,3]}
        page = SimpleNamespace(page_id="old",source_id="s",provenance={"params":params},page_kind="test",
                               title="A",owner_plugin_id="test",state_version=1,parent_page_id=None)
        ws = SimpleNamespace(list_sources=lambda: [src], get_page=lambda _:page)
        original = export_history.page_stamp(ws, "old")
        self.assertTrue(original["page_stamp"])
        page.page_id = "new"
        src.source_id = page.source_id = "reopened"
        self.assertEqual(original, export_history.page_stamp(ws, "new"))
        params["x"][1] = -1
        self.assertNotEqual(original, export_history.page_stamp(ws, "new"))
        params["x"][1] = 1
        path.write_bytes(b"new input")
        self.assertNotEqual(original, export_history.page_stamp(ws, "new"))

    def test_oversized_save_preserves_last_readable_snapshot(self):
        self.store.save(self.session)
        path = self.store.root / (self.session.id + ".json")
        committed = path.read_bytes()
        with patch.object(sessions, "_MAX_FILE", len(committed)):
            self.session.entries.append(dict(kind="user", text="中" * 300))
            with self.assertRaises(OSError):
                self.store.save(self.session)
            self.assertEqual(path.read_bytes(), committed)
            self.assertIsNotNone(self.store.load(self.session.id))
            self.assertFalse(list(self.store.root.glob("*.tmp")))
        self.store.save(self.session)
        self.assertEqual(self.store.load(self.session.id).entries[-1]["text"], "中"*300)

    def test_summary_failure_keeps_same_recipient_user_facts_without_tool_payloads(self):
        history = [
            {"role": "user", "content": "最初两张参考谱是 20 和 40 meV，只看预览。"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "old", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "old", "content": "private-tool-output"},
            {"role": "assistant", "content": "第一次完成", "reasoning_content": "not-for-summary"},
            {"role": "user", "content": "更正，如果其中任一帧缺失就留空。"},
            {"role": "assistant", "content": "明白"},
        ]
        sent = []

        def unavailable(_settings, body, *_a):
            sent.append(body)
            raise OSError("unavailable")

        turn = Turn(Settings("", endpoint="http://localhost"), {}, "请继续", history=history,
                    instruction="只有预览", context=24000)
        for _ in range(3):
            turn._compact(unavailable)
            compact = json.dumps(turn.messages, ensure_ascii=False)
            self.assertEqual(compact.count("20 和 40 meV"), 1)
            self.assertIn("缺失就留空", compact)
            self.assertEqual(turn.messages[-1]["content"], "请继续")
            self.assertLess(estimate_tokens(turn.messages), 24000)
        self.assertEqual(len(sent), 3)
        for body in sent:
            self.assertNotIn("private-tool-output", str(body))
            self.assertNotIn("not-for-summary", str(body))
        partial = {"choices":[{"message":{"content":"残缺的摘要"},"finish_reason":"length"}],
                   "usage":{"total_tokens":130}}
        turn._compact(lambda *args: partial)
        self.assertFalse(turn.compactions[-1]["summarized"])
        self.assertEqual(turn.compactions[-1]["summary_tokens"], 130)
        self.assertNotIn("残缺的摘要", str(turn.messages))
        self.assertIn("缺失就留空", str(turn.messages))

    def test_recipe_must_check_ancestors_before_dispatch(self):
        parent = SimpleNamespace(page_id="u", parent_page_id=None, source_id="different")
        leaf = SimpleNamespace(page_id="v", parent_page_id="u", source_id="selected")
        self.rt.workspace = SimpleNamespace(
            get_page={"u":parent,"v":leaf}.get, list_sources=lambda:[parent,leaf])
        self.rt.toggle_source(self.session.id,"selected",True)
        with self.assertRaises(Rejected) as blocked:
            self.rt._check_tool_sources(self.session, "builtin.persistence:save_recipe", {"page_id": "v"})
        self.assertEqual(blocked.exception.receipt()["reason"], "recipe_scope")
        self.rt.toggle_source(self.session.id,"different",True)
        self.rt._check_tool_sources(self.session,"builtin.persistence:save_recipe",{"page_id":"v"})

    def _unconfirmed_export(self):
        folder = self.root / "original"
        folder.mkdir()
        target = folder / "scan.csv"
        ctrl = self.rt.controller(self.session.id)
        ctrl.task = TaskRecord(id="recovery", session_id=self.session.id, state=PAUSED)
        ctrl._restorable_pending = True
        self.rt.set_export_directory(folder)
        fields = dict(filename=target.name, fmt="csv", page_id="p", request_id="req-1")
        _, _, error = ctrl._before_side_effect("export_1d", fields, strict=True)
        self.assertIsNone(error)
        old = self.store.load(self.session.id)
        pending = export_history.interrupted_exports(TaskRecord.from_dict(old.task))
        self.assertEqual([r["name"] for r in pending], [target.name])
        self.assertNotIn("digest", pending[0])
        target.write_bytes(b"same name is not proof")
        with self.assertRaises(ValueError):
            export_history.verify(folder, pending)
        self.rt.set_export_directory(self.root)
        card = ctrl._record_card(ctrl._restore_options(dict(
            kind="choice", card_id="check", options=[dict(id="redo_missing")])))
        ctrl._restore_choice_cards["check"] = dict(card=card, status="open")
        self.assertEqual(card["options"][0]["id"], "verify_exports")
        self.assertFalse(ctrl.choice_action("check", {"option":"redo_missing"})["ok"])
        with patch.object(ctrl.config, "settings", return_value=Settings("", endpoint="http://localhost")), \
                patch.object(ctrl, "_switch_needed", return_value=False), \
                patch.object(ctrl, "_start_restored_task") as start:
            result = ctrl.verify_previous_exports("check", folder)
            start.assert_not_called()
        self.assertEqual(result["status"], "confirm_export")
        self.assertNotEqual(result["card_id"], "check")
        return ctrl, result["card_id"], target

    def test_missing_export_receipt_needs_user_inspection_and_one_fresh_choice(self):
        ctrl, card, path = self._unconfirmed_export()
        original = path.read_bytes()
        self.assertEqual(ctrl.restore_continue()["card_id"], card)
        self.assertEqual(set(ctrl._restore_choice_cards), {card})
        with patch.object(ctrl.config, "settings", return_value=Settings("", endpoint="http://localhost")), \
                patch.object(ctrl, "_switch_needed", return_value=False), \
                patch.object(ctrl, "_start_restored_task", return_value={"ok":True}) as start:
            self.assertFalse(ctrl.choice_action(card, "redo_missing")["ok"])
            self.assertTrue(ctrl.choice_action(card, "keep_checked")["ok"])
            self.assertFalse(ctrl.choice_action(card, "keep_checked")["ok"])
            start.assert_called_once()
            kept = start.call_args.kwargs["verified"]
            self.assertTrue(kept[0]["user_confirmed"])
            self.assertIn("用户核对", export_history.summary(kept))
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse((self.root / path.name).exists())

    def test_changed_content_invalidates_pending_user_confirmation(self):
        ctrl, card, path = self._unconfirmed_export()
        path.write_bytes(b"x" * path.stat().st_size)
        with patch.object(ctrl.config, "settings", return_value=Settings("", endpoint="http://localhost")), \
                patch.object(ctrl, "_switch_needed", return_value=False), \
                patch.object(ctrl, "_start_restored_task") as start:
            self.assertEqual(ctrl.choice_action(card, "keep_checked")["error_code"], "input_unavailable")
            start.assert_not_called()
        self.assertFalse(ctrl.choice_action(card, "save_another")["ok"])

    def test_returning_to_same_directory_does_not_revive_a_confirmation(self):
        ctrl, card, path = self._unconfirmed_export()
        self.rt.set_export_directory(path.parent)
        self.rt.set_export_directory(self.root)
        self.assertEqual(ctrl.choice_action(card, "keep_checked")["error_code"], "revoked")

    def test_restored_export_counts_distinguish_retained_files_from_new_writes(self):
        counts = export_history.RecoveryCounts([{"directory_digest":"old"}, {}, {"user_confirmed":True}])
        receipt = {"ok":True, "filename":"new.csv"}
        proof = {"directory_digest":"where"}
        for row, evidence in ((dict(receipt, reused=True), proof), (receipt, {}),
                              (dict(receipt, ok=False), proof), (dict(receipt, executed=False), proof)):
            self.assertEqual(counts.record(row, evidence)["本次确认新写入"], 0)
        for _ in range(2):
            self.assertEqual(counts.record(receipt, proof),
                {"原文件摘要一致":2, "用户核对保留":1, "本次确认新写入":1, "合计保留及新写入":4, "涉及目录数":2})

    def test_an_inconsistent_directory_claim_only_retries_the_answer(self):
        counts = export_history.RecoveryCounts([{"directory_digest":"old"}] * 2 + [
            {"directory_digest":"old", "user_confirmed":True}])
        for i in range(5):
            counts.record(dict(ok=True, filename=f"{i}.csv"), {"directory_digest":"next"})
        for incorrect in ("8 个文件已全部保存到同一目录。", "6 项已全部写入成功，原有文件未被覆盖。",
                          "本轮补存了 7 个文件"):
            self.assertTrue(counts.contradiction(incorrect), incorrect)
        for correct in ("本次补存 5 个文件。", "8 份文件不在同一目录。", "本次补存的 5 份在同一个目录。",
                        "8 份已全部写入成功。3 份原件和 5 份补存文件。"):
            self.assertFalse(counts.contradiction(correct), correct)
        def reply(text):
            return {"choices":[{"message":{"role":"assistant", "content":text}, "finish_reason":"stop"}]}
        turn = Turn(Settings("", endpoint="http://localhost"), {"export_1d":TOOLS["export_1d"]},
                    "继续补存", focus={"work_mode":"analysis"}, instruction="请核对")
        turn.recovery_counts = counts
        self.assertIsNone(turn.receive(reply("8 个文件已全部保存到同一目录。")))
        self.assertTrue(turn.delivery_review)
        self.assertFalse(turn.tools)
        self.assertFalse(turn.pending)
        self.assertEqual(turn.receive(reply("原目录 3 份，补存 5 份。")), "原目录 3 份，补存 5 份。")

    def test_rejected_copy_cannot_be_counted_as_delivered(self):
        ctrl, card, path = self._unconfirmed_export()
        with patch.object(ctrl.config, "settings", return_value=Settings("", endpoint="http://localhost")), \
                patch.object(ctrl, "_switch_needed", return_value=False), \
                patch.object(ctrl, "_start_restored_task", return_value={"ok":True}) as start:
            self.assertTrue(ctrl.choice_action(card, "save_another")["ok"])
            self.assertEqual(start.call_args.kwargs["verified"], [])
            self.assertIn(path.name, start.call_args.kwargs["instruction"])

    def test_restoration_verifies_files_evicted_from_rolling_evidence(self):
        directory = self.root / "first"
        directory.mkdir()
        ctrl = self.rt.controller(self.session.id)
        task = ctrl.task = TaskRecord(id="export", session_id=self.session.id, state=RUNNING)
        self.rt.set_export_directory(directory)
        # Exercise settlement and eviction, persisting the completed batch once.
        with patch.object(ctrl, "_save_session"):
            for i in range(128):
                path = directory / f"data-{i}.csv"
                path.write_text(f"x,y\n0,{i}\n", encoding="utf8")
                ok, _ = ctrl._settle_one_call(str(i), "export_1d",
                    {"filename":path.name, "fmt":"csv", "request_id":str(i)},
                    {"ok":True, "executed":True, "filename":path.name, "path":str(path)})
                self.assertTrue(ok)
        self.assertLess(len(task.evidence), 128)
        ctrl._save_session()
        self.rt.close_session(self.session.id)
        restored = self.rt.controller(self.session.id)
        diffs, summary = restored._verify_restore(task)
        self.assertFalse(diffs, diffs)
        self.assertIn("128",summary)
        (directory / "data-0.csv").write_text("wrong",encoding="utf8")
        diffs, _ = restored._verify_restore(task)
        self.assertTrue(any("data-0.csv" in d for d in diffs))
        other = self.root / "second"
        other.mkdir()
        self.rt.set_export_directory(other)
        diffs, _ = restored._verify_restore(task)
        self.assertTrue(any("目录已变化" in d for d in diffs))

    def test_interrupted_replace_is_visible_and_not_sent_to_model(self):
        dialog = AgentDialog(self.rt)
        self.addCleanup(dialog.deleteLater)
        ctrl = dialog.controller
        self.store.save(ctrl.session)
        with patch.object(sessions.os, "replace", side_effect=OSError("private-filename")):
            ctrl._record_entry({"kind": "user", "text": "先预览再说"})
            dialog.refresh_all()
            self.assertFalse(dialog.save_warning.isHidden())
            self.assertNotIn("private-filename", dialog.save_warning.text())
            self.assertNotIn("private-filename", json.dumps(ctrl.session.to_dict()))
            self.assertEqual(self.store.load(ctrl.session_id).entries, [])
            self.assertFalse(list(self.store.root.glob("*.tmp")))
            old = ctrl.session.title
            self.assertFalse(dialog.rename_session(ctrl.session_id, "改名"))
            self.assertEqual(ctrl.session.title, old)
        ctrl._save_session()
        dialog.refresh_all()
        self.assertTrue(dialog.save_warning.isHidden())
        self.assertEqual(self.store.load(ctrl.session_id).entries[-1]["text"], "先预览再说")
