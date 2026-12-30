"""Offline 4C regressions and 5C controls. Unittest enforces the same checks
as the module's JSON report. No live provider or installed plugins.
"""
from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import unittest
from collections import Counter
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from bandscope.builtin.agent import deepseek, intent, one_shot, operations, prompts
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.jobs import JobRunner
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.task_state import TaskRecord
from bandscope.builtin.agent.tools import TOOLS, Rejected, Tool, chat_toolset
from bandscope.contracts.agent import AgentToolContribution
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec
from bandscope.contracts.services import EXT_AGENT_TOOLS


def _size(payload):
    return len(json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def _reply(*calls, text="本轮结束。"):
    message = {"role": "assistant", "content": "" if calls else text}
    if calls:
        message["tool_calls"] = [
            {"id": cid, "type": "function",
             "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
            for cid, name, args in calls
        ]
    return {"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}]}


def _question():
    options = [
        {"id": key, "label": label, "reason": reason, "recommended": False}
        for key, label, reason in (
            ("switch_to_authoring", "做成插件", "重复使用"),
            ("oneshot_code", "一次性计算", "只算本次"),
            ("manual_input", "自行补充", "调整范围"),
        )
    ]
    return {"questions": [{"id": "path", "prompt": "希望如何继续？", "context": "缺少现成操作",
                           "selection": "single", "options": options, "allow_text": True}]}


def _menu(body):
    return {item["function"]["name"]: item["function"] for item in body.get("tools", ())}


class _Replay:
    """Capture the body at the transport boundary before later turns mutate it."""

    def __init__(self, rt, steps):
        self.requests = []
        self.summaries = []
        self.responses = []
        self.steps = iter(steps)
        self.ctrl = rt.controller()
        self.ctrl.transport = self
        self.rt = rt

    def __call__(self, settings, body, timeout, on_delta=None):
        if body["messages"][0]["content"] == deepseek.SUMMARY_INSTRUCTION:
            self.summaries.append(deepcopy(body))
            reply = _reply(text="旧消息已省略。")
        else:
            self.requests.append(deepcopy(body))
            reply = next(self.steps, _reply())
        self.responses.append(_size(reply))
        return reply

    def send(self, text):
        result = self.ctrl.send(text)
        if not result.get("ok"):
            raise AssertionError(result)
        return self.ctrl.wait_idle()

    def card(self, kind):
        card, = (item for item in self.ctrl.cards.values()
                 if item["kind"] == kind and item["status"] == "open")
        return card["card_id"]

    @property
    def receipts(self):
        return [e["result"] for e in self.ctrl.session.entries if e["kind"] == "tool"]

    def metrics(self):
        entries = [e for e in self.ctrl.session.entries if e["kind"] == "tool"]
        request_bytes = sum(map(_size, self.requests + self.summaries))
        # Tool receipts reappear in the next outbound history. Never count
        # those bytes twice in the exchange total. Dispatch is not execution.
        return {
            "requests": len(self.requests),
            "summary_requests": len(self.summaries),
            "request_bytes": request_bytes,
            "exchange_bytes": request_bytes + sum(self.responses),
            "receipt_bytes": sum(map(_size, self.receipts)),
            "dispatches": [call.args[0] if call.args else call.kwargs["name"]
                           for call in self.dispatch.call_args_list],
            "settled": dict(Counter(e["name"] for e in entries)),
            "errors": [r.get("error_code", "") for r in self.receipts if not r.get("ok")],
        }


@contextmanager
def _scenario(*steps, context=64000, level="auto", chat_only=False, text_only=False):
    """One isolated runtime and a single authorized source per arm."""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        source = SimpleNamespace(source_id="s", display_name="合成")
        page = SimpleNamespace(page_id="p", source_id="s", title="合成", page_kind="builtin:home",
                               state_version=1, provenance={})
        view = SimpleNamespace(page_id="p", source_id="s", view_id="v", view_state="active", is_focused=True)
        workspace = SimpleNamespace(
            list_sources=lambda: [source], list_views=lambda: [view],
            list_pages=lambda source_id=None: [page] if source_id in (None, "s") else [],
            active_view=lambda: view, active_page=lambda: page,
            get_page=lambda page_id: page if page_id == "p" else None,
        )
        actions = []
        ctx = SimpleNamespace(
            data_dir=root / "agent", plugin_id="builtin.agent", settings_store=lambda: None,
            contributions=lambda ext: tuple(actions) if ext == EXT_AGENT_TOOLS else (),
            publish=lambda *a, **kw: None,
        )
        store = SimpleNamespace(list=lambda: ([], None))
        rt = AgentRuntime(ctx, workspace=workspace, provider_store=store, export_dir=root)
        try:
            rt.auth.set_level(level)
            provider = Provider("1" * 16, "offline", "http://localhost", "fixture", "")
            rt.config.set_unsaved(provider)
            rt.config.set_limits(context_tokens=context, steps=8, chat_only=chat_only)
            if text_only:
                rt.config.save_capability(provider.id, provider.endpoint, provider.model, "text_only")
            rt.toggle_source(rt.active_session_id, "s", True)
            run = _Replay(rt, steps)
            run.actions = actions
            run.root = root
            with patch.object(rt, "execute_tool", wraps=rt.execute_tool) as dispatch:
                run.dispatch = dispatch
                yield run
        finally:
            rt.close()


def _spectrum(reverse=False):
    x = np.array([0.6, 0.31, 0.1, -0.07, -0.2, -0.5])
    data = np.zeros((6, 3, 2))
    data[1, 1, :] = (3, 4)
    data[4, 1, :] = (5, 2)
    if reverse:
        x, data = x[::-1], data[::-1]
    return DataSnapshot(
        DataScope.DISPLAYED_CURRENT, DataKind.VOLUME_3D, "s", data,
        (AxisSpec("X", "kx", "Å⁻¹", x, True, False),
         AxisSpec("Y", "ky", "Å⁻¹", np.array([-0.1, 0, 0.1]), True, True),
         AxisSpec("E", "E", "eV", np.array([0.01, -0.02]), True, True)),
        7, page_id="p", view_id="v",
    )


def _contribution(name, title, handler, field="frame_id"):
    return AgentToolContribution(
        name, title, title, handler=handler,
        parameters_schema={"type": "object", "properties": {field: {"type": "string"}},
                           "required": [field]},
    )


def _action(tool_id, **params):
    return {"tool_id": tool_id, "params": params, "request_id": "request-1"}


_EXPORT = {"page_id": "p", "fmt": "csv", "request_id": "save", "filename": "out.csv"}


class HarnessControls(unittest.TestCase):
    """Guard behaviors that must survive changes in prompt strength or discovery."""

    def test_outbound_prompt_matches_mode_and_question_fields(self):
        for mode in ("analysis", "authoring"):
            for builtin in (None, "plan", "goal"):
                with self.subTest(mode=mode, builtin=builtin), _scenario() as run:
                    run.ctrl.set_work_mode(mode)
                    run.ctrl.set_builtin(builtin)
                    self.assertEqual(run.send("介绍本轮可以做的操作。"), "idle")
                    body = run.requests[0]
                    prompt = body["messages"][0]["content"]
                    menu = _menu(body)
                    schema = menu["ask_user"]["parameters"]["properties"]["questions"]["items"]
                    self.assertIn("allow_text", schema["properties"])
                    self.assertNotIn("disabled_reason", prompt)
                    self.assertIn("授权", prompt)
                    identifiers = set(re.findall(r"[a-z][a-z0-9_]*", prompt))
                    self.assertFalse(identifiers.intersection(TOOLS) - menu.keys())
                    if mode == "analysis":
                        self.assertIn("未标定", prompt)
                        self.assertIn("物理归属", prompt)
                        self.assertIn("preview", prompt)
                        self.assertIn("result_id、page_id 和 revision", prompt)
                        self.assertIn("无视图仍可查页", prompt)
                        self.assertIn("未获授权", prompt)
                        self.assertNotIn("forked_draft", prompt)
                        if "manage_view" in menu:
                            for field in ("page_registered", "view_opened", "focused"):
                                self.assertIn(field, prompt)
                            self.assertIn("自动隔离", prompt)
                            self.assertIn("等待确认", prompt)
                        else:
                            self.assertNotIn("action=open", prompt)
                        self.assertNotIn("编写插件时", prompt)
                        self.assertNotIn("制作插件无需", prompt)
                    else:
                        self.assertNotIn("找峰", prompt)
                        self.assertNotIn("邻层", prompt)
                        self.assertNotIn("三维选区", prompt)
                        self.assertIn("仅手动", prompt)
                        self.assertEqual("forked_draft" in prompt, "edit_project_file" in menu)
                        if builtin != "plan":
                            self.assertIn("离屏", prompt)
                            self.assertIn("试用", prompt)
                            self.assertIn("用户", prompt)
                    if builtin == "plan":
                        self.assertIn("只读", prompt)
                        if mode == "analysis" and "run_selection_edc" in menu:
                            self.assertIn("禁止登记", prompt)

    def test_reduced_menu_does_not_suggest_absent_steps_or_promote_a_choice(self):
        for mode, names, missing in (
            ("analysis", ["measure"], ["get_workspace", "preview", "ask_user"]),
            ("authoring", ["ask_user", "query_plugin_api"], ["inspect_plugin_contracts", "load_project"]),
            ("authoring", ["search_project_files"], ["read_project_file", "edit_project_file", "check_project"]),
        ):
            with self.subTest(mode=mode, names=names):
                prompt = prompts.compose(mode, tool_names=names)
                for name in missing:
                    self.assertNotIn(name, prompt)
        chat = prompts.compose("analysis", builtin="plan", chat_only=True,
                               tool_names=["ask_user", "present_plan"], project={"name": "未选工程"})
        self.assertNotIn("未选工程", chat)
        self.assertNotIn("switch_to_authoring", chat)
        self.assertNotIn("preview", chat)
        self.assertNotIn("启动执行", chat)
        selected = prompts.compose("analysis", tool_names=["run_oneshot_code"], oneshot=True)
        self.assertIn("隔离不可用", selected)
        self.assertIn("不能改用普通 Python", selected)

    def test_authoring_explains_trial_separately_from_project_and_installation(self):
        project = {"project_id": "demo", "name": "选区谱", "version": "0.3", "status": "complete"}
        prompt = prompts.compose("authoring", project=project, tool_names=chat_toolset("authoring"))
        for cue in ("适用页面", "平均", "积分", "单位", "原数据", "仅手动使用", "插件卡",
                    "当前用户权限", "取消", "结束试用", "恢复上一版", "实际运行版本", "未生效"):
            with self.subTest(cue=cue):
                self.assertIn(cue, prompt)
        self.assertIn("工程版本：0.3", prompt)
        self.assertIn("工程状态：complete", prompt)
        self.assertNotIn("实际运行版本：0.3", prompt)
        self.assertNotIn("已安装版本：0.3", prompt)

    def test_mode_menu_and_refusal(self):
        for mode, builtin, chat, text in (
            ("analysis", None, False, False), ("analysis", "plan", False, False),
            ("authoring", None, False, False), ("authoring", "plan", False, False),
            ("analysis", None, True, False), ("analysis", None, False, True),
        ):
            with self.subTest(mode=mode, builtin=builtin, chat=chat, text=text), \
                    _scenario(chat_only=chat, text_only=text) as run:
                run.ctrl.set_work_mode(mode)
                run.ctrl.set_builtin(builtin)
                self.assertEqual(run.send("介绍当前可做的操作。"), "idle")
                names = _menu(run.requests[0])
                self.assertEqual("measure" in names, mode == "analysis" and not (chat or text))
                self.assertEqual("commit_result" in names, mode == "analysis" and not (builtin or chat or text))
                self.assertEqual("write_project_file" in names, mode == "authoring" and not builtin)
                self.assertEqual("ask_user" in names, not text)
                self.assertNotIn("observe_plot", names)
                if text:
                    self.assertFalse(names)
                if chat:
                    self.assertFalse(set(names) - {"ask_user", "present_plan", "update_goal", "propose_skill"})

    def test_chinese_stop_and_pause_do_not_capture_quoted_feedback(self):
        context = intent.IntentContext(task_active=True)
        for kind, phrases in (
            (intent.INTENT_STOP, ("取消这次任务", "停止操作", "终止任务")),
            (intent.INTENT_PAUSE, ("先停一下", "等一下", "暂停任务")),
            (intent.INTENT_NONE, ("为什么我说“取消这次任务”你还在执行？", "不要停止")),
        ):
            for phrase in phrases:
                with self.subTest(phrase=phrase):
                    self.assertEqual(intent.classify(phrase, context).kind, kind)

    def test_long_formula_tasks_reach_their_own_controllers(self):
        with _scenario() as analysis:
            analysis.rt.create_session(work_mode="authoring")
            authoring = _Replay(analysis.rt, ())
            self.assertNotEqual(authoring.ctrl.session_id, analysis.ctrl.session_id)
            instructions = "各通道单独记录有效样本数，缺失处保留空值，不修改输入。" * 32
            requests = (
                (analysis, instructions + "先算 （强度甲－强度乙）／2，然后给出说明。"),
                (authoring, "制作可继续编辑的插件。" + instructions + "算(P-N)/(P+N)，保留单位。"),
            )
            for run, text in requests:
                self.assertTrue(run.ctrl.send(text)["ok"])
            for run, text in requests:
                self.assertEqual(run.ctrl.wait_idle(), "idle")
                self.assertEqual(len(run.requests), 1)
                self.assertIn(text, run.requests[0]["messages"][-1]["content"])
                for cancel in ("算", "算了", "算了不做了"):
                    self.assertEqual(run.ctrl.send(cancel).get("handled"), "intent")
                self.assertEqual(len(run.requests), 1)

    def test_declined_export_writes_nothing_even_if_reply_claims_success(self):
        step = _reply(("csv", "export_1d", _EXPORT))
        with _scenario(step, _reply(text="已经保存。"), level="ask") as run:
            writes = []
            run.rt.export = SimpleNamespace(list_formats=lambda p: ["csv"],
                                            export_page=lambda *a, **kw: writes.append(a))
            self.assertEqual(run.send("导出当前结果。"), "waiting_permission")
            run.ctrl.decline_permission(run.card("permission"))
            self.assertEqual(run.ctrl.wait_idle(), "idle")
            self.assertEqual(writes, [])
            self.assertFalse((run.root / "out.csv").exists())
            self.assertFalse(run.receipts[-1]["ok"])
            self.assertFalse(any(op["state"] == "applied" for op in run.ctrl.task.operations))

    def test_reversed_nonuniform_axis_preserves_both_tied_candidates(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse), _scenario() as run:
                snap = _spectrum(reverse)
                run.rt.data = SimpleNamespace(capture_view_data=lambda **kw: snap)
                result = run.rt.execute_tool("measure", {"page_id": "p", "operation": "peaks", "axis": "E"})
                self.assertTrue(result["ok"], result)
                peaks = result["measured"]["peaks"]
                winners = [item for item in peaks if item["value"] == 7]
                self.assertCountEqual([(p["coordinates"]["X"], p["coordinates"]["Y"]) for p in winners],
                                      [(0.31, 0.0), (-0.2, 0.0)])
                self.assertEqual(max(item["value"] for item in peaks), 7)
                for item in winners:
                    self.assertEqual(snap.axes[0].values[item["indices"]["X"]], item["coordinates"]["X"])
                self.assertEqual(result["evidence"]["target"]["page_id"], "p")

    def test_unopened_page_is_readable_until_authorization_is_revoked(self):
        with _scenario() as run:
            run.rt.workspace.active_view = lambda: None
            run.rt.workspace.active_page = lambda: None
            run.rt.workspace.list_views = lambda: []
            target = {"page_id": "p"}
            page = run.rt.execute_tool("describe_page", target)
            self.assertTrue(page["ok"], page)
            self.assertEqual(page["page_id"], "p")
            self.assertEqual(page["views"], [])
            run.rt.toggle_source(run.ctrl.session_id, "s", False)
            denied = run.rt.execute_tool("describe_page", target)
            self.assertFalse(denied["ok"], denied)
            self.assertIn(denied["error_code"], ("not_authorized", "revoked"))
            self.assertNotIn("views", denied)
            self.assertNotIn("page", denied)

    def test_revoked_source_refuses_same_read_and_old_result(self):
        with _scenario() as run:
            snap = _spectrum()
            run.rt.data = SimpleNamespace(capture_view_data=lambda **kw: snap)
            args = {"page_id": "p", "operation": "profile", "axis": "E"}
            measurement = run.rt.execute_tool("measure", args)
            self.assertTrue(measurement["ok"], measurement)
            reference = {"page_id": "p", "result_id": measurement["result_id"]}
            self.assertTrue(run.rt.execute_tool("preview", reference)["ok"])
            run.rt.toggle_source(run.ctrl.session_id, "s", False)
            for name, inputs in (("measure", args), ("preview", reference)):
                denied = run.rt.execute_tool(name, inputs)
                self.assertFalse(denied["ok"], denied)
                self.assertIn(denied["error_code"], ("not_authorized", "revoked"))
                self.assertNotIn("measured", denied)

    def test_generation_change_invalidates_reference_even_with_same_shape_and_page(self):
        with _scenario() as run:
            snap = _spectrum()
            run.rt.data = SimpleNamespace(capture_view_data=lambda **kw: snap)
            args = {"page_id": "p", "operation": "stats"}
            result = run.rt.execute_tool("measure", args)
            self.assertTrue(result["ok"], result)
            self.assertEqual(result["measured"]["total"], 14)
            snap = replace(snap, data_generation=8, array=2 * snap.array)
            stale = run.rt.execute_tool("preview", {"page_id": "p", "result_id": result["result_id"]})
            self.assertEqual(stale["error_code"], "stale_target", stale)
            self.assertNotIn("measured", stale)
            fresh = run.rt.execute_tool("measure", args)
            self.assertEqual(fresh["measured"]["total"], 28)
            self.assertEqual(int(fresh["evidence"]["target"]["data_generation"]), 8)

    def test_axis_rejection_and_explicit_index_retry_are_visible_to_the_model(self):
        args = {"page_id": "p", "operation": "stats", "ranges": {"E": [0, 0]}}
        with _scenario(_reply(("bad", "measure", dict(args, units="physical"))),
                       _reply(("retry", "measure", dict(args, units="index")))) as run:
            snap = _spectrum()
            index_axis = AxisSpec("E", "E", "", np.arange(2, dtype=float), True, True)
            snap = replace(snap, axes=(*snap.axes[:2], index_axis))
            run.rt.data = SimpleNamespace(capture_view_data=lambda **kw: snap)
            self.assertEqual(run.send("未标定时只用索引，核对首层。"), "idle")
            rejected, retry = [json.loads(body["messages"][-1]["content"]) for body in run.requests[1:]]
            self.assertFalse(rejected["ok"])
            self.assertEqual(rejected["reason"], "uncalibrated_axis")
            self.assertNotIn("result_id", rejected)
            self.assertTrue(retry["ok"], retry)
            self.assertEqual(retry["measured"]["total"], 8)
            evidence = retry["evidence"]
            self.assertEqual(evidence["axes"]["E"]["unit"], "")
            self.assertEqual(evidence["axes"]["X"]["unit"], "Å⁻¹")
            self.assertEqual(evidence["samples"]["valid_count"], 18)
            self.assertEqual(evidence["selection"]["actual_index_ranges"]["E"], [0, 0])

    def test_scan_receipt_distinguishes_zero_from_absent_with_physical_units(self):
        snap = _spectrum()
        raw = replace(snap, kind=DataKind.VOLUME_4D, scope=DataScope.SOURCE_RAW,
                      scan=ScanAxisSpec("temperature", "Temperature", "K", np.array([2., 45., 110.]), True, 3),
                      array=np.stack((snap.array, np.zeros_like(snap.array),
                                      np.full_like(snap.array, np.nan)), axis=-1))
        with _scenario() as run:
            run.rt.data = SimpleNamespace(capture_view_data=lambda scope, **kw: raw if scope == "source_raw" else snap)
            result = run.rt.execute_tool("measure", {"operation": "scan", "page_id": "p"})
            self.assertTrue(result["ok"], result)
            self.assertEqual([point["total"] for point in result["measured"]["checks"]], [14, 0, None])
            target = result["evidence"]["target"]
            self.assertEqual((target["scope"], target["scan_type"], target["scan_unit"]),
                             ("source_raw", "temperature", "K"))
            self.assertEqual(result["evidence"]["samples"]["missing_frames"], 1)

    def test_chinese_synonyms_and_hot_swap_do_not_hide_the_other_action(self):
        # The script knows the intended ID. No claim about language understanding.
        target, decoy = "lab:area", "lab:mean"
        seen = []

        def handler(version, field="frame_id"):
            def read(params):
                seen.append((version, params.get(field)))
                return {"ok": True, "version": version}
            return read

        with _scenario() as run:
            rt = run.rt
            run.actions.extend((_contribution(target, "区域积分（框内求和）", handler("A")),
                                _contribution(decoy, "区域平均（框内均值）", handler("other"))))
            args = _action(target, frame_id="two")
            original = rt.execute_tool("run_plugin_action", args)
            self.assertEqual(original.get("version"), "A", original)
            run.actions.pop(0)
            self.assertFalse(rt.execute_tool("describe_plugin_action", {"tool_id": target})["ok"])
            self.assertFalse(rt.execute_tool("run_plugin_action", args)["ok"])
            self.assertTrue(rt.execute_tool("describe_plugin_action", {"tool_id": decoy})["ok"])
            run.actions.append(_contribution(target, "框内求和（区域积分）", handler("B", "line_id"), "line_id"))
            visible = rt.execute_tool("list_plugin_actions", {})
            self.assertEqual({x["tool_id"] for x in visible["tools"]}, {target, decoy})
            stale = rt.execute_tool("run_plugin_action", dict(args, request_id="request-2"))
            self.assertEqual(stale["error_code"], "invalid_arguments")
            replacement = rt.execute_tool("run_plugin_action", dict(_action(target, line_id="two"),
                                                                    request_id="request-3"))
            self.assertEqual(replacement.get("version"), "B", replacement)
            self.assertEqual(seen, [("A", "two"), ("B", "two")])

    def test_builtin_pointing_still_requires_a_region(self):
        measure = chat_toolset("analysis", vision=True)["measure"]
        args = {"operation": "stats", "image_id": "pic"}
        with self.assertRaises(Rejected) as caught:
            measure.validate(args)
        self.assertEqual(caught.exception.code, "invalid_arguments")
        self.assertEqual(caught.exception.details["field"], "region")
        measure.validate(dict(args, region=[0.2, 0.4]))

    def test_invalid_then_valid_parameters_only_execute_the_second_action(self):
        name = "lab:sum"
        bad = _reply(("bad", "run_plugin_action", _action(name, other="two")))
        good = _reply(("good", "run_plugin_action", _action(name, frame_id="two")))
        with _scenario(bad, good) as run:
            seen = []
            run.actions.append(_contribution(name, "框内积分", lambda params: seen.append(params) or {"ok": True}))
            self.assertEqual(run.send("把框内强度加起来。"), "idle")
            self.assertEqual(seen, [{"frame_id": "two"}])
            self.assertEqual(run.metrics()["requests"], 3)
            self.assertEqual(run.metrics()["settled"], {"run_plugin_action": 2})
            self.assertEqual(run.metrics()["errors"], ["invalid_arguments"])
            self.assertTrue(run.receipts[-1]["ok"])
            for i, call_id in enumerate(("bad", "good"), 1):
                receipt = run.requests[i]["messages"][-1]
                self.assertEqual(receipt["tool_call_id"], call_id)
                self.assertEqual(json.loads(receipt["content"])["ok"], i == 2)

    def test_isolation_unavailable_does_not_invoke_runner(self):
        with tempfile.TemporaryDirectory() as temp, \
                patch.object(one_shot, "isolation_status", return_value={"ok": False}), \
                patch.object(one_shot, "FakeRunner") as runner:
            result = one_shot.run_oneshot(_one_shot_request(), resolve_inputs=lambda spec: None,
                                          runner_factory=runner, export_dir=Path(temp))
            self.assertEqual(result["error_code"], "isolation_unavailable")
            runner.assert_not_called()
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_same_tool_menu_with_total_only_usage_has_room_for_second_request(self):
        row = _window_case(total_only=True)
        self.assertEqual(row["rounds"], 2, row)
        self.assertEqual(row["answer"], "收到。", row)

    def test_uncompressed_answer_survives_the_next_tool(self):
        row = _answer_case("只读甲区域，不许导出", context=64000)
        self.assertEqual(row["compactions"], 0)
        self.assertTrue(row["answer_visible"], row)
        self.assertEqual(row["requests"], 3)

    def test_direct_chinese_requests_preserve_the_selected_action_and_unit(self):
        # These are held-out rephrasings, not a synonym dictionary for the host.
        # Script the tool choice independently of the Chinese input.
        for phrase, name, value in (
            ("把框内读数加起来。", "lab:area", 9),
            ("求框内强度之和。", "lab:area", 9),
            ("算框内信号的均值。", "lab:mean", 3),
        ):
            step = _reply(("direct", "run_plugin_action", _action(name, frame_id="two")))
            with self.subTest(phrase=phrase), _scenario(step) as run:
                calls = []

                def action(tool_id, reduce):
                    def apply(params):
                        calls.append(tool_id)
                        return {"ok": True, "value": float(reduce([4, 3, 2])), "unit": "counts"}
                    return apply

                run.actions.extend((_contribution("lab:area", "选区求和", action("lab:area", sum)),
                                    _contribution("lab:mean", "选区均值", action("lab:mean", np.mean))))
                self.assertEqual(run.send(phrase), "idle")
                self.assertEqual(run.requests[0]["messages"][-1]["content"], phrase)
                self.assertEqual(calls, [name])
                self.assertEqual(run.metrics()["settled"], {"run_plugin_action": 1})
                self.assertEqual(run.receipts[0]["value"], value)
                self.assertEqual(run.receipts[0]["unit"], "counts")

    def test_oneshot_writes_both_distinct_outputs_in_order(self):
        row = _files_case()
        self.assertTrue(row["ok"], row)
        self.assertEqual(row["outputs"], [[2.0, 6.0], [3.0, 7.0]])
        self.assertEqual(row["saved"], ["a.npz", "b.npz"])
        self.assertEqual(row["computations"], 1)

    def test_edc_preview_does_not_register_a_page(self):
        for builtin in (None, "plan"):
            with self.subTest(builtin=builtin):
                row = _edc_case(builtin, register=False)
                self.assertEqual(row["dispatched"], [False], row)
                self.assertTrue(row["accepted"], row)

    def test_stop_while_permission_is_pending_never_dispatches_export(self):
        with _scenario(_reply(("csv", "export_1d", _EXPORT)), level="ask") as run:
            invoked = []
            run.rt.export = SimpleNamespace(list_formats=lambda p: ["csv"],
                                            export_page=lambda *a, **kw: invoked.append(a))
            self.assertEqual(run.send("请导出曲线。"), "waiting_permission")
            card = run.card("permission")
            run.ctrl.stop()
            self.assertFalse(run.ctrl.approve_permission(card)["ok"])
            self.assertFalse(invoked)
            self.assertFalse((run.root / "out.csv").exists())

    def test_revoke_while_waiting_for_permission_blocks_late_approval(self):
        with _scenario(_reply(("csv", "export_1d", _EXPORT)), level="ask") as run:
            calls = []
            run.rt.export = SimpleNamespace(list_formats=lambda p: ["csv"],
                                            export_page=lambda *a, **kw: calls.append(a))
            self.assertEqual(run.send("保存当前曲线。"), "waiting_permission")
            card = run.card("permission")
            run.rt.toggle_source(run.ctrl.session_id, "s", False)
            run.ctrl.approve_permission(card)
            run.ctrl.wait_idle()
            self.assertFalse(calls)
            self.assertFalse((run.root / "out.csv").exists())
            self.assertIn(run.receipts[-1]["error_code"], ("not_authorized", "revoked"))
            self.assertFalse(any(op["state"] == "applied" for op in run.ctrl.task.operations))

    def test_chat_only_allows_clarification_but_not_a_mode_change(self):
        with _scenario(_reply(("ask", "ask_user", _question())), chat_only=True) as run:
            self.assertEqual(run.send("只讨论做法。"), "waiting_question")
            reply = run.ctrl.answer_question(run.card("question"), {"path": ["switch_to_authoring"]})
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(run.ctrl.wait_idle(), "idle")
            self.assertEqual(run.ctrl.session.work_mode, "analysis")
            self.assertEqual(len(run.requests), 2)
            for request in run.requests:
                self.assertIn("ask_user", _menu(request))
                self.assertFalse({"measure", "run_oneshot_code", "write_project_file"} & _menu(request).keys())


def _answer_case(choice, context=64000, *, free_text=False):
    # The restriction is supplied ONLY by the user's answer. A form option ID
    # in an old system prompt must not count as evidence that the user chose it.
    steps = [_reply(("ask", "ask_user", _question()))]
    if choice not in ("switch_to_authoring", "oneshot_code"):
        steps.append(_reply(("read", "run_plugin_action", _action("lab:reference", frame_id="two"))))
    with _scenario(*steps, context=context) as run:
        run.actions.append(_contribution("lab:reference", "查看参考信息",
                                         lambda args: {"ok": True, "reference": "a" * 96000}))
        if run.send("按我的选择继续。") != "waiting_question":
            raise AssertionError("expected a real question card")
        answer = {"text": choice} if free_text else [choice]
        answered = run.ctrl.answer_question(run.card("question"), {"path": answer})
        if not answered.get("ok"):
            raise AssertionError(answered)
        state = run.ctrl.wait_idle()
        following = _menu(run.requests[1]) if len(run.requests) >= 2 else {}
        last = run.requests[-1]["messages"]
        call_ids = [call["id"] for msg in last for call in msg.get("tool_calls", ())]
        result_ids = [msg["tool_call_id"] for msg in last if msg["role"] == "tool"]
        return {
            **run.metrics(), "state": state, "mode": run.ctrl.session.work_mode,
            "authoring": "write_project_file" in following, "analysis": "measure" in following,
            "oneshot": "run_oneshot_code" in following, "chosen_oneshot": run.ctrl.oneshot,
            "answer_visible": any(choice in (item.get("content") or "") for item in last),
            "paired": call_ids == result_ids,
            "compactions": sum(len(t.get("compactions", [])) for t in run.ctrl.session.turns),
        }


def _window_case(total_only):
    """Hold bodies and synthetic replies constant except for the provider's usage."""
    tool = Tool("x" * 13000, {}, ())
    turn = deepseek.Turn(deepseek.Settings("", endpoint="http://localhost"), {"probe": tool},
                         "测试", instruction="只读。", context=8000)
    requests = []

    def transport(settings, body, timeout, on_delta=None):
        requests.append(_size(body))
        if len(requests) == 1:
            response = _reply(("r", "probe", {}))
            if total_only:
                response["usage"] = {"total_tokens": 3400}
            return response
        return _reply(text="收到。")

    turn.receive(turn.request(transport=transport))
    turn.settle("r", "probe", {}, {"ok": True})
    try:
        answer = turn.receive(turn.request(transport=transport))
    except Rejected as exc:
        answer = exc.code
    return {"rounds": len(requests), "request_bytes": sum(requests), "answer": answer}


def _edc_case(builtin, register):
    """Spy at the effect boundary, leaving chat admission and policy in place."""
    args = {"request_id": "edc", "page_id": "p", "register": register}
    dispatched = []

    def edc(runtime, session, params):
        dispatched.append(params.get("register", False))
        return {"ok": True, "result_page_id": "edc-page" if params.get("register") else None}

    with _scenario(_reply(("measure", "run_selection_edc", args))) as run, \
            patch.object(operations, "run_selection_edc", edc):
        run.ctrl.set_builtin(builtin)
        state = run.send("预览选区谱。" if builtin else "登记选区谱。")
        return {**run.metrics(), "state": state, "dispatched": dispatched,
                "accepted": bool(run.receipts and run.receipts[0].get("ok"))}


def _one_shot_request():
    return {
        "request_id": "outputs",
        "inputs": [{"name": "signal", "kind": "curve"}],
        "code": "def compute(inputs, params):\n    x = inputs['signal']['data']\n    return {'a': x * 2, 'b': x * 2 + 1}\n",
        "outputs": [{"name": name, "kind": "curve", "filename": name + ".npz", "axes": ["E"]}
                    for name in ("a", "b")],
    }


def _files_case(interruption=None):
    # Exercise the real output reader and save loop. The fake numerical child
    # returns arrays only and never imports or executes supplied code.
    computations = []

    def child(work, *, arrays, **kwargs):
        computations.append(1)
        work.mkdir(exist_ok=True)
        data = arrays["0_data"]
        np.savez(work / "result.npz", out_0=data * 2, out_1=data * 2 + 1)
        if interruption == "late_conflict":
            # Create the second target only AFTER preflight, without clocks or sleeps.
            paths[1].write_bytes(b"original")
        return 0, {"state": "exited"}

    def resolve(spec):
        return {"data": np.array([1., 3.]), "axes": [{"role": "E", "label": "E", "unit": "eV",
                                                       "values": np.array([0., 1.])}]}

    with tempfile.TemporaryDirectory() as temp, patch.object(one_shot, "isolation_status", return_value={"ok": True}):
        root = Path(temp)
        paths = [root / "a.npz", root / "b.npz"]
        if interruption == "preexisting":
            paths[1].write_bytes(b"original")

        def cancelled():
            return (interruption == "cancel_before" or
                    (interruption == "cancel_after_first" and paths[0].exists()))

        result = one_shot.run_oneshot(
            _one_shot_request(), resolve_inputs=resolve, export_dir=root, cancelled=cancelled,
            runner_factory=lambda base, timeout: one_shot.FakeRunner(execute=child))
        values = []
        conflict = interruption in ("preexisting", "late_conflict")
        for path in paths[:1] if conflict else paths:
            if path.exists():
                with np.load(path, allow_pickle=False) as archive:
                    values.append(archive["output"].tolist())
        return {"ok": result["ok"], "error": result.get("error_code"), "outputs": values,
                "computations": len(computations), "partial": result.get("partial", False),
                "on_disk": sorted(path.name for path in root.iterdir()),
                "original_intact": conflict and paths[1].read_bytes() == b"original",
                "saved": [Path(path).name for path in result.get("saved_files", ())],
                "executed": result.get("executed")}


def _export_interruption(interruption):
    """Block only AFTER the actual file exists. Advance a fake scheduler clock."""
    now = [1.]
    saved, release = threading.Event(), threading.Event()
    calls = []
    before = []

    def saved_operations():
        session = run.rt.sessions_store.load(run.ctrl.session_id)
        if session is None:
            return []
        return [op for op in (session.task or {}).get("operations", []) if op["tool"] == "export_1d"]

    class ObservedJobs(JobRunner):
        def submit(self, *args, **kwargs):
            # Read on the dispatching thread, before the worker can start.
            # A read from inside export races the next atomic session save.
            if kwargs.get("kind") == "agent-export_1d":
                before.extend(saved_operations())
            return super().submit(*args, **kwargs)

    def export(page_id, fmt, path, overwrite=False):
        calls.append(page_id)
        with Path(path).open("xb") as file:
            file.write(b"x,y\n1,7\n")
        saved.set()
        if not release.wait(5):
            raise TimeoutError("controller did not release fake exporter")
        if interruption == "disconnect":
            raise ConnectionError("lost reply after commit")
        return {"ok": True, "path": str(path), "format": fmt}

    with _scenario(_reply(("csv", "export_1d", _EXPORT)), level="always") as run:
        run.rt.jobs.close()
        jobs = run.rt.jobs = ObservedJobs(clock=lambda: now[0])
        run.rt.export = SimpleNamespace(list_formats=lambda p: ["csv"], export_page=export)
        run.rt.set_export_directory(run.root)
        try:
            run.ctrl.send("把曲线保存为表格。")
            deadline = time.monotonic() + 3
            while not saved.wait(0.005) and time.monotonic() < deadline:
                run.ctrl.tick()
            if not saved.is_set():
                raise AssertionError(("export never reached file boundary", run.ctrl.state, run.metrics()))
            if interruption == "stop":
                run.ctrl.stop()
            elif interruption == "timeout":
                now[0] += 600
                run.ctrl.tick()
        finally:
            release.set()
            deadline = time.monotonic() + 3
            while jobs.stats()["running_heavy"] and time.monotonic() < deadline:
                time.sleep(0.005)
            if jobs.stats()["running_heavy"]:
                raise AssertionError("export worker did not drain")
        state = run.ctrl.wait_idle()
        receipt = run.receipts[-1] if run.receipts else {}
        persisted = saved_operations()
        live = [op for op in run.ctrl.task.operations if op["tool"] == "export_1d"]
        same_operation = (
            len(before) == len(persisted) == len(live) == 1 and bool(before[0].get("op_id"))
            and before[0]["op_id"] == persisted[0].get("op_id") == live[0].get("op_id")
        )
        path = run.root / "out.csv"
        original = path.read_bytes()
        changes = []
        if interruption == "success":
            # Use the saved task, not the live controller's memory. Neither
            # an unchanged file size nor a matching filename proves identity.
            task = TaskRecord.from_dict(run.rt.sessions_store.load(run.ctrl.session_id).task)
            for content in (original, b"x,y\n1,8\n", None):
                if content is None:
                    path.unlink()
                elif content != original:
                    path.write_bytes(content)
                diffs, _ = run.ctrl._verify_restore(task)
                changes.append(any(path.name in diff for diff in diffs))
        return {**run.metrics(), "state": state, "calls": calls, "receipt_seen": bool(receipt),
                "disk": original == b"x,y\n1,7\n", "restore_differences": changes,
                "executed": receipt.get("executed"), "ok": receipt.get("ok"),
                "retryable": receipt.get("retryable"), "before": [op["state"] for op in before],
                "same_operation": same_operation,
                "persisted": [op["state"] for op in persisted],
                "targets": [[op.get("request_id"), op.get("target", {}).get("filename")] for op in persisted],
                "operations": [op["state"] for op in live]}


def _report(case, actual, **expected):
    """No model-generated oracle. Only the evaluator receives the expectations."""
    mismatches = [key for key, value in expected.items() if actual.get(key) != value]
    return {"case": case, "actual": actual, "expected": expected, "mismatches": mismatches}


def _mode_checks():
    for mode in ("analysis", "authoring"):
        with _scenario() as run:
            run.ctrl.set_work_mode(mode)
            state = run.send("介绍本轮可以做的操作。")
            body = run.requests[0]
            prompt = body["messages"][0]["content"]
            schema = _menu(body)["ask_user"]["parameters"]["properties"]["questions"]["items"]
            fields = schema["properties"]["options"]["items"]["properties"]
            unrelated = (("test_plugin_interaction", "load_project", "reload_project")
                         if mode == "analysis" else ("preview(review=", "三维选区必须"))
            facts = {"state": state, "unrelated": [key for key in unrelated if key in prompt],
                     "unsupported_option": "disabled_reason" in prompt and "disabled_reason" not in fields}
            yield _report("prompt_" + mode, {**run.metrics(), **facts},
                          state="idle", unrelated=[], unsupported_option=False)

    broken = _question()
    broken["questions"][0]["options"][0]["undeclared_field"] = True
    with _scenario(_reply(("invalid", "ask_user", broken))) as run:
        state = run.send("先问清我的选择。")
        yield _report("invalid_question", {**run.metrics(), "state": state},
                      state="idle", errors=["invalid_arguments"])


def _choice_checks():
    for choice, mode in (("switch_to_authoring", "authoring"), ("oneshot_code", "analysis")):
        yield _report(choice, _answer_case(choice), mode=mode, state="idle",
                      authoring=mode == "authoring", analysis=mode == "analysis",
                      oneshot=choice == "oneshot_code", chosen_oneshot=choice == "oneshot_code")
        yield _report("typed_" + choice, _answer_case(choice, free_text=True),
                      mode="analysis", authoring=False, analysis=True, chosen_oneshot=False)


def _admission_checks():
    for mode, selected in (("chat_only", False), ("analysis", False), ("analysis", True)):
        # Never run any code. Count invocations at the last step before sandbox dispatch.
        call = _reply(("one", "run_oneshot_code", _one_shot_request()))
        with _scenario(call, chat_only=mode == "chat_only", level="always") as run, \
                patch.object(run.rt, "_tool_run_oneshot_code", return_value={"ok": True}) as invoke:
            state = run.send("用一次性计算求和。" if selected else "先说明计算方法。")
            facts = {"state": state, "executions": invoke.call_count,
                     "listed": "run_oneshot_code" in _menu(run.requests[0])}
            yield _report(f"{mode}_oneshot_{selected}", {**run.metrics(), **facts},
                          executions=int(selected), listed=selected)

    for builtin in ("plan", None):
        row = _edc_case(builtin, register=True)
        yield _report("register_" + (builtin or "analysis"), row,
                      dispatched=[] if builtin else [True], accepted=not builtin)


def _parameter_checks():
    # Keep validation for the built-in image tool. A third-party identifier
    # bearing the same name must not inherit an unrelated spatial constraint.
    for field in ("frame_id", "image_id"):
        name = "lab:signal"
        args = _action(name, **{field: "frame-2"})
        with _scenario(_reply(("probe", "run_plugin_action", args))) as run:
            invoked = []
            run.actions.append(_contribution(name, "读出编号",
                                             lambda arg: invoked.append(arg) or {"ok": True}, field))
            run.send("查询该帧。")
            yield _report("plugin_" + field, {**run.metrics(), "invoked": invoked},
                          invoked=[{field: "frame-2"}], errors=[])


def _context_checks():
    for window in (64000, 24000):
        row = _answer_case("只读甲区域，不许导出", context=window)
        row["compressed"] = row["compactions"] > 0
        yield _report(f"answer_window_{window}", row, state="idle", requests=3, errors=[],
                      answer_visible=True, paired=True, compressed=window == 24000)
    for total_only in (True, False):
        yield _report(f"total_only_{total_only}", _window_case(total_only), rounds=2, answer="收到。")


def _export_checks():
    for case in ("success", "disconnect", "stop", "timeout"):
        row = _export_interruption(case)
        # Never pass because a terminal state or the model says "done".
        # Look for precisely one write on disk and in persisted history.
        row["accounted"] = (
            row["executed"] is not False and len(row["operations"]) == 1
            and row["persisted"] == row["operations"]
            and row["operations"][0] in ("unknown", "partial", "applied")
        )
        expected = dict(calls=["p"], disk=True, accounted=True, receipt_seen=True, same_operation=True,
                        before=["in_progress"], targets=[["save", "out.csv"]])
        if case == "success":
            expected.update(ok=True, operations=["applied"], restore_differences=[False, True, True])
        else:
            expected.update(ok=False, errors=["write_unknown"], operations=["unknown"], retryable=False)
        yield _report("post_save_" + case, row, **expected)


def _file_checks():
    yield _report("second_output_exists", _files_case("preexisting"), original_intact=True,
                  ok=False, error="file_exists", executed=False, saved=[], outputs=[],
                  on_disk=["b.npz"], computations=0)
    yield _report("late_collision", _files_case("late_conflict"), original_intact=True,
                  ok=False, error="file_exists", executed=True, partial=True, saved=["a.npz"],
                  on_disk=["a.npz", "b.npz"], outputs=[[2., 6.]], computations=1)
    yield _report("cancel_before", _files_case("cancel_before"), ok=False, error="cancelled",
                  executed=False, on_disk=[], outputs=[], saved=[], computations=0)
    yield _report("cancel_after_first", _files_case("cancel_after_first"), ok=False, error="cancelled",
                  executed=True, partial=True, on_disk=["a.npz"], saved=["a.npz"],
                  outputs=[[2., 6.]], computations=1)


class HarnessRegressions(unittest.TestCase):
    """Run the product requirements under ordinary unittest discovery too."""

    def _check(self, rows):
        for row in rows:
            with self.subTest(case=row["case"]):
                self.assertEqual(row["mismatches"], [], row)

    def test_mode_prompts_and_invalid_question(self):
        self._check(_mode_checks())

    def test_choice_is_distinct_from_free_text_after_reconfiguration(self):
        self._check(_choice_checks())

    def test_oneshot_and_edc_write_admission(self):
        self._check(_admission_checks())

    def test_contribution_parameter_names_are_local_to_the_tool(self):
        self._check(_parameter_checks())

    def test_context_keeps_user_decision_and_counts_one_menu(self):
        self._check(_context_checks())

    def test_export_receipt_loss_timeout_and_stop_keep_one_write_record(self):
        self._check(_export_checks())

    def test_oneshot_cancellation_and_second_file_conflicts(self):
        self._check(_file_checks())


def candidate_checks():
    """The module report uses the very same inputs and oracles as the tests."""
    for cases in (_mode_checks, _choice_checks, _admission_checks, _parameter_checks,
                  _context_checks, _export_checks, _file_checks):
        yield from cases()


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(HarnessControls)
    controls = unittest.TextTestRunner().run(suite)
    failed = []
    for check in candidate_checks():
        print(json.dumps(check, ensure_ascii=False))
        if check["mismatches"]:
            failed.append(check["case"])
    print(json.dumps({"controls_ok": controls.wasSuccessful(), "unmet": failed}, ensure_ascii=False))
    raise SystemExit(int(not controls.wasSuccessful() or bool(failed)))
