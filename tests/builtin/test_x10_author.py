"""Generate model calls from visible receipts in disposable, unbound chat sessions."""
from __future__ import annotations

import ast
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from bandscope.builtin.agent import one_shot, prompts
from bandscope.builtin.agent.contracts_introspection import lookup_contracts
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.intent import (
    declared_existing_work, existing_project_request, explicit_line_append, project_name_in_request,
    read_only_project_request,
)
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.tools import Rejected
from scripts.validation.agent_stress.author import REQUESTS


class ProjectIntentTests(unittest.TestCase):
    def test_new_project_naming_uses_measurement_instead_of_nearby_titles(self):
        writable = "\n".join(prompts._authoring_guidance({"write_project_file", "inspect_plugin_contracts"}))
        self.assertIn("近名旧作品只用于查重", writable)
        self.assertIn("量名、定义和单位", writable)
        self.assertIn("分位能量、峰的半高位置和半高宽", writable)
        self.assertIn("目标缺失、来源不符或缺少所需选区时停止", writable)
        self.assertNotIn("近名旧作品", "\n".join(prompts._authoring_guidance({"read_project_file"})))

    def test_read_and_test_guides_use_public_interfaces(self):
        guide = lookup_contracts("selection")
        self.assertTrue(guide["ok"])
        self.assertEqual(lookup_contracts("get_selection_snapshot")["text"], guide["text"])
        self.assertIn("commit_selection_update", lookup_contracts("add_selection")["text"])
        self.assertIn("parent_page_id=pid", lookup_contracts("builtin:generic_curves")["text"])
        synthetic = lookup_contracts("selftest_data")["text"]
        self.assertEqual(synthetic, lookup_contracts("driver.load_synthetic_data")["text"])
        self.assertIn("receipt.result.source_id", synthetic)
        self.assertIn("不能用作工作区 source_id", lookup_contracts("selftest")["text"])
        for name in ("get_selection_snapshot", "builtin.crop_selection.service", "snap.scan.values",
                     "snap.is_full_frame_sequence", "array_axis_order", "axes_roles",
                     "page.source_id", "include_source_transforms=False", "parent_page_id=pid"):
            self.assertIn(name, guide["text"])
        source = lookup_contracts("selftest")["text"]
        module = ast.parse(source[source.index("def run(driver):"):])
        self.assertEqual(module.body[0].name, "run")

    def test_unbound_edits_are_not_prefix_dependent(self):
        for text in REQUESTS:
            with self.subTest(text=text):
                self.assertFalse(read_only_project_request(text))
                self.assertTrue(existing_project_request(text))
                self.assertEqual(project_name_in_request(text, ("区域面积", "区域均值", "用法")), "区域均值")

    def test_read_only_is_scoped(self):
        for text in ("只读给我看，不要改", "不要改动文件，只展示已有的源码。", "请编辑，但现在只看，不修改。"):
            self.assertTrue(read_only_project_request(text), text)
        for text in ("只改说明，不要改其它。", "只读原数据。", "说明末尾加一行“只读给我看，不要改”。",
                     "刚才只读给我看，现在请修改文件。", "别动其他文件", "不修改原始数据。",
                     "补充说明，不要改代码", "更新文档，不要改原文"):
            self.assertFalse(read_only_project_request(text), text)
        for text in ("这次只做一次性分析，不修改插件。帮我看看当前二维图。",
                     "请问怎么给插件增加按钮？", "用我那个插件求平均。", "别制作插件。", "把这个图做两个版本。"):
            self.assertFalse(existing_project_request(text), text)

    def test_try_an_existing_version_without_editing_its_source(self):
        self.assertTrue(existing_project_request("请把“连续区域”现有的版本在当前窗口里试用，先做自测。"))
        self.assertIsNone(project_name_in_request("把“区域均值”和“区域面积”的 README 补一下。", ("区域均值", "区域面积")))

    def test_existing_input_is_not_an_existing_work(self):
        for text in ("用现有的数据制作比较插件", "用已有模板开发插件", "把原有的代码做成小工具"):
            self.assertFalse(declared_existing_work(text), text)
        self.assertTrue(declared_existing_work("继续开发现有的“数据检查”插件"))

    def test_only_explicit_literal_document_appends_limit_line_layout(self):
        for request in REQUESTS:
            self.assertEqual(explicit_line_append(request, "README.md"), "用法：先框选，再求平均", request)
        self.assertEqual(explicit_line_append("notes.txt 文末附上“新内容”。", "notes.txt"), "新内容")
        for request, path in (
                ("说明文末追加“例子”", "other.txt"),
                ("lib.py 末尾加一行“pass”", "lib.py"),
                ("README 末尾加一行“说明”，前后空行分隔。", "README.md"),
                ("README 末尾加一行“说明”，另起一段。", "README.md"),
                ("README 末尾加一行“说明”，用 CRLF 换行。", "README.md"),
                ("README 末尾加一行说明，内容自定。", "README.md"),
                ("不要在 README 末尾加一行“说明”。", "README.md"),
                ("示例命令：在 README 末尾加一行“说明”。", "README.md"),
                ("修改 README 标题“说明”。", "README.md"),
                ("把“说明”从 README 文末移到前面。", "README.md"),
                ("notes.txt 末尾加一行“说明”。", "note.txt"),
                ("README 末尾加一行“说明”，notes 末尾加一行“示意”。", "README.md")):
            self.assertFalse(explicit_line_append(request, path), request)

    def test_scan_budget_checked_before_slicing(self):
        raw = np.arange(6 * 4 * 3 * 5).reshape(6, 4, 3, 5)
        axes = [{"values": np.arange(n), "role": a} for n, a in zip(raw.shape, "XYET")]
        spec = {"name": "probe", "kind": "volume4d", "frames": [4, 0], "ranges": {"X": [1, 2]}}
        required = 2 * 4 * 3 * 2 * 8 + (2 + 4 + 3 + 2) * 16
        with patch.object(one_shot, "MAX_INPUT_BYTES", required - 1), patch.object(np, "ix_") as ix:
            with self.assertRaises(Rejected) as error:
                one_shot.select_input(spec, raw, axes)
            self.assertEqual(error.exception.code, "input_too_large")
            ix.assert_not_called()
        with patch.object(one_shot, "MAX_INPUT_BYTES", required):
            item = one_shot.select_input(spec, raw, axes, raw % 2 == 0)
            chosen = raw[1:3, :, :, :][..., [4, 0]]
            np.testing.assert_array_equal(item["data"], np.where(chosen % 2 == 0, chosen, np.nan))
            np.testing.assert_array_equal(item["axes"][-1]["indices"], [4, 0])
            self.assertEqual(item["data"].dtype, np.float64)


class ProjectDialogTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        ctx = SimpleNamespace(data_dir=root, plugin_id="builtin.agent", settings_store=lambda: None,
                              contributions=lambda ext: (), publish=lambda *a, **kw: None)
        workspace = SimpleNamespace(list_sources=lambda: [], list_views=lambda: [],
                                    active_page=lambda: None, active_view=lambda: None)
        self.agent = AgentRuntime(ctx, workspace=workspace, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.agent.close)
        self.agent.config.set_unsaved(Provider("c" * 16, "test", "http://localhost", "offline", ""))
        self.agent.set_authorization_level("auto")
        self.ctrl = self.agent.controller()
        self.store = self.agent.projects.store
        self.calls = []
        self.requests = []
        self.ctrl.transport = self.reply

    def reply(self, settings, body, timeout, on_delta=None):
        self.requests.append(body)
        message = {"role": "assistant", "content": "收到。"}
        if self.calls:
            name, args = self.calls.pop(0)
            message.update(content="", tool_calls=[{
                "id": f"call{len(self.requests)}", "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }])
        return {"choices": [{"message": message}]}

    def write(self, project, content):
        self.calls.append(("write_project_file", {"project_id": project, "path": "README.md", "content": content,
                                                   "baseline": self.store.file_digest(project, "README.md"),
                                                   "request_id": "modify_" + str(len(self.requests))}))

    def send(self, text):
        sent = self.ctrl.send(text, wait=True)
        self.assertTrue(sent["ok"], sent)
        return self.ctrl.state

    def test_public_api_uses_query_if_the_section_is_unknown(self):
        lookup = self.agent._tool_query_plugin_api
        session = self.ctrl.session
        query = {"section": "missing_section", "query": "add_selection"}
        self.assertIn("commit_selection_update", lookup(query, session)["text"])
        query["section"] = "selftest"
        self.assertIn("numeric_selftest.py", lookup(query, session)["text"])
        unknown = {"section": "no_such_plugin_section_234", "query": "no_such_plugin_method_234"}
        self.assertEqual(lookup(unknown, session)["error_code"], "not_found")

    def test_file_only_request_never_assumes_a_running_version(self):
        pid = "lab.average"
        self.store.create(pid, name="区域均值")
        with (patch.object(self.agent, "installed_project_info", return_value={"plugin_id": pid, "installed": False}),
              patch.object(self.agent.projects.trial, "status", return_value={"plugin_id": pid, "active": False})):
            self.assertEqual(self.send(REQUESTS[0]), "idle")
        message = json.dumps(self.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("未查到安装记录", message)
        self.assertIn("当前窗口无试用实例", message)
        self.assertIn("目标文件、实际差异和核对结果", message)
        with (patch.object(self.agent, "installed_project_info", return_value={}),
              patch.object(self.agent.projects.trial, "status", return_value=None)):
            summary = self.ctrl._project_summary(self.ctrl.session)
        self.assertEqual(summary["install_status"].count("未核实"), 2)

    def test_restored_binding_without_summary_never_probes_other_project_state(self):
        self.ctrl.session.project_id = "lab.restored"
        for value in (None, {}):
            with (patch.object(self.agent.projects, "summary", return_value=value),
                  patch.object(self.agent, "installed_project_info") as installed,
                  patch.object(self.agent.projects.trial, "status") as trial):
                self.assertIsNone(self.ctrl._project_summary(self.ctrl.session))
                installed.assert_not_called()
                trial.assert_not_called()
        self.assertEqual(self.ctrl.session.project_id, "lab.restored")

    def test_file_receipts_distinguish_bound_trial_and_reference(self):
        pid = "lab.current"
        self.store.create(pid, name="当前工程")
        self.store.create("lab.reference", name="旧资料")
        self.assertEqual(self.send("修改插件「当前工程」，核对 README。"), "idle")
        self.assertEqual(self.ctrl.session.project_id, pid)

        def read(target):
            return self.agent.execute_tool("read_project_file", {"project_id": target, "path": "README.md"},
                                           session_id=self.ctrl.session.id)

        with (patch.object(self.agent.projects.trial, "status", return_value={"plugin_id": pid, "active": False}),
              patch.object(self.agent, "installed_project_info",
                           return_value={"plugin_id": pid, "installed": False}) as installed):
            current = read(pid)
            self.assertIs(current["project_state"]["trial_active"], False)
            self.assertIs(current["project_state"]["installed"], False)
            self.assertIn("没有可对照的安装版", current["project_state"]["scope"])
            self.assertNotIn("project_state", read("lab.reference"))
            installed.assert_called_once_with(pid, require_verified=True)
            result = self.agent.execute_tool(
                "edit_project_file", dict(project_id=pid, path="README.md", request_id="doc_change",
                                          append_lines=["new line"], baseline=current["file_digest"]),
                session_id=self.ctrl.session.id,
            )
            self.assertIs(result["project_state"]["trial_active"], False)
            self.assertIs(result["project_state"]["installed"], False)
        with (patch.object(self.agent.projects.trial, "status", return_value=None),
              patch.object(self.agent, "installed_project_info",
                           return_value={"plugin_id": "lab.reference", "installed": True})):
            unknown = read(pid)["project_state"]
            self.assertIsNone(unknown["trial_active"])
            self.assertIsNone(unknown["installed"])
            self.assertEqual(unknown["install_status"], "未核实")
        with (patch.object(self.agent, "installed_project_info", side_effect=RuntimeError("unavailable")),
              patch.object(self.agent.projects.trial, "status", return_value={"plugin_id": pid, "active": False})):
            self.assertIsNone(read(pid)["project_state"]["installed"])
        active = {"plugin_id": pid, "active": True, "version": "1.2.3", "content_sha256": "a"*64}
        with (patch.object(self.agent.projects.trial, "status", return_value=active),
              patch.object(self.agent, "installed_project_info",
                           return_value={"plugin_id": pid, "installed": True, "version": "0.9.0"})):
            state = read(pid)["project_state"]
            self.assertIs(state["installed"], True)
            self.assertIn("0.9.0", state["install_status"])
            self.assertIs(state["trial_active"], True)
            self.assertEqual(state["trial_version"], active["version"])
            self.assertEqual(state["trial_digest"], active["content_sha256"])

    def test_scope_change_explains_recovery_without_creating_or_mutating(self):
        pid = "lab.compare"
        manifest = {"id": pid, "contributes": {"agent_tools": [pid + ":run"]},
                    "action_access": {"version": 1, "actions": {pid + ":run": "external"}}}
        for creating in (True, False):
            if not creating:
                self.store.create(pid)
            before = self.store.digest(pid) if not creating else None
            result = self.agent.projects.write_file(pid, "plugin.json", json.dumps(manifest))
            self.assertEqual(result.get("error_code"), "not_authorized")
            self.assertEqual(result.get("reason"), "author_scope_required")
            self.assertIn("插件卡", result["next_action"])
            self.assertFalse(result["executed"])
            self.assertEqual(self.agent.projects.exists(pid), not creating)
            if before:
                self.assertEqual(self.store.digest(pid), before)

    def test_pick_stale_copy_before_starting_model(self):
        for index in range(6):
            self.store.create(f"lab_copy{index}", name="弱峰筛选")
        self.assertEqual(self.send("我正在用“弱峰筛选”。给我试一下新的连续三点版本。"), "waiting_question")
        self.assertFalse(self.requests)
        first = self.ctrl.cards[self.ctrl._held_call["card_id"]]
        self.assertTrue(self.ctrl.answer_question(first["card_id"], {"project": ["more"]})["ok"])
        second = self.ctrl.cards[self.ctrl._held_call["card_id"]]
        pid = second["project_choices"]["copy_6"]["project_id"]
        self.store.write_file(pid, "README.md", "external")
        self.assertTrue(self.ctrl.answer_question(second["card_id"], {"project": ["copy_6"]})["ok"])
        self.assertEqual(self.ctrl.state, "waiting_question")
        self.assertFalse(self.ctrl.session.project_id)
        self.assertFalse(self.requests)
        self.assertEqual(len(self.store.list()), 6)

    def test_another_project_then_read_only_then_new_direction(self):
        original = self.store.create("lab.area", name="区域面积")
        self.store.create("lab.average", name="区域均值")
        self.write("lab.area", "area")
        self.assertEqual(self.send("给已有插件“区域面积”的 README 末尾加一行“面积说明”。"), "idle")
        self.assertNotEqual(self.store.digest("lab.area"), original.digest)
        self.write("lab.average", "average")
        self.assertEqual(self.send(REQUESTS[5]), "idle")
        self.assertEqual(self.ctrl.session.project_id, "lab.average")
        self.assertEqual(self.store.read_file("lab.average", "README.md"), b"average")
        self.write("lab.average", "forbidden")
        self.assertEqual(self.send("只读给我看，不要改"), "idle")
        self.assertEqual(self.store.read_file("lab.average", "README.md"), b"average")
        self.write("lab.average", "allowed")
        self.assertEqual(self.send("现在允许修改这个插件。"), "idle")
        self.assertEqual(self.store.read_file("lab.average", "README.md"), b"allowed")
        self.assertEqual(self.store.read_file("lab.area", "README.md"), b"area")

    def test_existing_work_with_creation_verb_targets_implementation(self):
        for pid, title in (("lab.mask", "坏点检查"), ("lab.drift", "漂移校正")):
            self.store.create(pid, name=title)
            self.store.write_file(pid, "analysis.py", "pass\n")
        for pid, title in (("lab.mask", "坏点检查"), ("lab.drift", "漂移校正")):
            self.calls.append(("edit_project_file", {
                "project_id": pid, "path": "analysis.py", "baseline": self.store.file_digest(pid, "analysis.py"),
                "request_id": pid, "edits": [{"old_text": "pass", "new_text": "result = 1"}],
            }))
            self.assertEqual(self.send(
                f"帮我制作现有的“{title}”插件，只补全 analysis.py。不改其他文件，不用运行代码，不要试用或安装。"
            ), "idle")
            self.assertEqual(self.ctrl.session.project_id, pid)
            self.assertEqual(self.store.read_file(pid, "analysis.py"), b"result = 1\n")

    def test_do_not_bind_a_reference_when_making_a_new_tool(self):
        self.store.create("lab.old", name="旧工具")
        self.assertEqual(self.send("请制作一个全新插件，参考现有的“旧工具”插件，别改原工程。"), "idle")
        self.assertFalse(self.ctrl.session.project_id)

    def test_an_unnamed_work_is_a_choice_not_write_authority(self):
        self.store.create("lab.average", name="区域均值")
        self.assertEqual(self.send("上次那个求平均的小工具，帮我补一下用法"), "waiting_question")
        self.assertFalse(self.ctrl.session.project_id)
        self.assertFalse(self.requests)
        self.assertTrue(self.ctrl.answer_question(self.ctrl._held_call["card_id"], {"project": ["copy_1"]})["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(self.ctrl.session.project_id, "lab.average")
        self.assertEqual(self.send("请用这个插件比较两组数据。"), "idle")
        names = [x["function"]["name"] for x in self.requests[-1]["tools"]]
        self.assertIn("run_plugin_action", names)
        self.assertNotIn("edit_project_file", names)
        instruction = json.dumps(self.requests[-1]["messages"], ensure_ascii=False)
        self.assertIn("已有页面和本次调用", instruction)
        self.assertIn("不推断数据来自真实采集或插件首次运行", instruction)
        self.assertEqual(self.ctrl.session.project_id, "lab.average")

    def test_single_calculation_explicit_consent_only(self):
        for decision in ("standard", "cancel", "oneshot_code"):
            self.requests.clear()
            self.assertEqual(self.send("这次先算一次就好。逐帧扣背景后归一化。"), "waiting_question")
            self.assertFalse(self.requests)
            card = self.ctrl._held_call["card_id"]
            if decision == "cancel":
                self.ctrl.decline_question(card)
                self.assertFalse(self.requests)
                continue
            self.assertTrue(self.ctrl.answer_question(card, {"calculation": [decision]})["ok"])
            self.assertEqual(self.ctrl.wait_idle(), "idle")
            names = [x["function"]["name"] for x in self.requests[-1]["tools"]]
            self.assertEqual("run_oneshot_code" in names, decision == "oneshot_code")
            self.assertNotIn("write_project_file", names)
        self.assertEqual(self.send("现在看看当前页的平均值。"), "idle")
        self.assertFalse(self.ctrl.oneshot)
        self.assertEqual(self.store.list(), [])

    def test_append_is_exact_and_idempotent(self):
        pid = "lab.append"
        self.store.create(pid, name="追加文本")
        self.assertEqual(self.send("修改插件「追加文本」，检查文件。"), "idle")
        for n, (prior, after) in enumerate([
            (b"\xef\xbb\xbfintro\r\n", b"\xef\xbb\xbfintro\r\nlast\r\nnext\r\n"),
            (b"intro", b"intro\nlast\nnext"),
            (b"first\rintro", b"first\rintro\rlast\rnext"),
            (b"", b"last\nnext\n"),
        ]):
            saved = self.store.write_file(pid, "notes.txt", prior)
            args = dict(project_id=pid, path="notes.txt", append_lines=["last", "next"],
                        request_id=f"append_{n}", baseline=saved.digest)

            def call(**overrides):
                return self.agent.execute_tool("edit_project_file", dict(args, **overrides),
                                               session_id=self.ctrl.session.id)

            self.assertFalse(call(append_lines=["one\ntwo"])["ok"])
            self.assertFalse(call(edits=[dict(old_text="x", new_text="y")])["ok"])
            first = call()
            self.assertTrue(first["ok"], first)
            self.assertEqual(self.store.read_file(pid, "notes.txt"), after)
            self.assertTrue(call()["ok"])
            self.assertEqual(call(append_lines=["conflict"])["error_code"], "request_conflict")
            duplicate = call(baseline=first["file_digest"], request_id=f"again_{n}")
            self.assertEqual(duplicate.get("reason"), "already_present")
            self.assertEqual(self.store.read_file(pid, "notes.txt"), after)

    def test_strict_append_layout_rejects_only_unrequested_newlines(self):
        pid = "lab.lines"
        self.store.create(pid, name="文字检查")
        for original, expected in [
                (b"notes", b"notes\nnext"),
                (b"notes\r\n\r\n", b"notes\r\n\r\nnext\r\n"),
                (b"\xef\xbb\xbfnotes\n", b"\xef\xbb\xbfnotes\nnext\n"),
                (b"notes\n\n\n", b"notes\n\n\nnext\n")]:
            prior = self.store.write_file(pid, "notes.txt", original)
            args = dict(project_id=pid, path="notes.txt", baseline=prior.digest)
            guard = self.agent.projects.check_append_layout
            self.assertIsNone(guard(dict(args, content=expected.decode()), "next"))
            self.assertIsNone(guard(dict(args, content="unrelated"), "next"))
            wrong = dict(args, content=expected.decode().replace("next", "\nnext"))
            self.assertEqual(guard(wrong, "next")["reason"], "append_layout_changed")
            self.assertIsNone(guard(dict(wrong, baseline="0"*64), "next"))
            self.assertEqual(self.store.read_file(pid, "notes.txt"), original)
        self.store.write_file(pid, "README.md", "start\n")
        base = dict(project_id=pid, path="README.md", baseline=self.store.file_digest(pid, "README.md"))
        self.calls.extend([
            ("edit_project_file", dict(base, edits=[dict(old_text="start", new_text="start\n\nnext")],
                                       request_id="bad_blank")),
            ("edit_project_file", dict(base, append_lines=["next"], request_id="fixed_append")),
        ])
        self.assertEqual(self.send("在插件「文字检查」README 末尾加一行“next”。"), "idle")
        tools = [e["result"] for e in self.ctrl.session.entries if e.get("kind") == "tool"]
        self.assertEqual(tools[0].get("reason"), "append_layout_changed")
        self.assertFalse(tools[0]["executed"])
        self.assertTrue(tools[-1]["ok"])
        self.assertEqual(self.store.read_file(pid, "README.md"), b"start\nnext\n")

    def test_unfamiliar_request_rebinds_without_replaying_old_write(self):
        target = self.store.create("lab.target", name="旧作品")
        self.store.create("lab.other", name="另一个")
        self.write("lab.target", "stale")
        self.assertEqual(self.send("请进入插件制作。"), "waiting_question")
        self.assertFalse(self.ctrl.session.project_id)
        self.assertEqual(target.digest, self.store.digest("lab.target"))
        card = self.ctrl.cards[self.ctrl._held_call["card_id"]]
        option = next(key for key, stamp in card["project_choices"].items()
                      if stamp["project_id"] == "lab.target")
        self.assertTrue(self.ctrl.answer_question(card["card_id"], {"project": [option]})["ok"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(self.ctrl.session.project_id, "lab.target")
        self.assertEqual(target.digest, self.store.digest("lab.target"))
        self.assertNotIn("stale", self.store.read_file("lab.target", "README.md").decode())
        self.assertFalse(self.ctrl.answer_question(card["card_id"], {"project": [option]})["ok"])
        self.agent.set_authorization_level("ask")
        self.write("lab.target", "fresh")
        self.assertEqual(self.send("改一处说明。"), "waiting_permission")
        self.assertEqual(target.digest, self.store.digest("lab.target"))
        self.ctrl.approve_permission(self.ctrl._held_call["card_id"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertEqual(self.store.read_file("lab.target", "README.md"), b"fresh")

    def test_unbound_choice_cancellation_and_revocation_do_not_grant_access(self):
        target = self.store.create("lab.target", name="旧作品")
        for revoke in (False, True):
            self.write("lab.target", "must not run")
            self.assertEqual(self.send("请进入插件制作。"), "waiting_question")
            cid = self.ctrl._held_call["card_id"]
            if revoke:
                self.agent.bump_binding_generation(self.ctrl.session.id)
                self.assertFalse(self.ctrl.answer_question(cid, {"project": ["copy_1"]})["ok"])
            else:
                self.ctrl.decline_question(cid)
            self.assertFalse(self.ctrl.session.project_id)
            self.assertEqual(self.store.digest("lab.target"), target.digest)
            self.assertEqual(self.ctrl.state, "idle")
