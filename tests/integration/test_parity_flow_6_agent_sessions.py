# -*- coding: utf-8 -*-
"""Phase 6 flow 6: Agent dialog, bound sessions, conflicts/authorization, streaming and selftest."""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5 import QtWidgets

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import CORE_AGENT
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.skills import SkillStore
from tests.builtin.test_agent_support import probe_entry_source, write_probe_project
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    process_events,
    synthetic_4d,
    wait_until,
)


class FakeProviderStore:
    def __init__(self) -> None:
        self.providers = []
        self.active = None
        self.saved = []

    def list(self):
        return list(self.providers), self.active

    def get(self, provider_id):
        return next((item for item in self.providers if item.id == provider_id), None)

    def save(self, provider, *, active=None):
        self.saved.append(provider)
        self.providers = [item for item in self.providers if item.id != provider.id] + [provider]
        if active is not None:
            self.active = active
        elif self.active is None:
            self.active = provider.id

    def set_active(self, provider_id):
        if not any(item.id == provider_id for item in self.providers):
            raise ValueError("Unknown provider id")
        self.active = provider_id

    def delete(self, provider_id):
        self.providers = [item for item in self.providers if item.id != provider_id]
        if self.active == provider_id:
            self.active = self.providers[0].id if self.providers else None


class Flow6AgentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow6-")
        self.tmp_root = Path(self._tmp.name)
        runtime, receipt = boot_flow_runtime(self.tmp_root, name="agent")
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.instance = runtime.active_instance("builtin.agent")
        self.assertIsNotNone(self.instance)
        self.plugin = self.instance.plugin
        self.ar = self.plugin.runtime
        export_dir = self.tmp_root / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        self.ar.export_dir = export_dir
        self.provider_store = FakeProviderStore()
        self.ar.set_provider_store(self.provider_store)
        self.ar.config.model_fetcher = lambda key, endpoint: []
        self.ar.skill_store = SkillStore(root=self.tmp_root / "skills")
        self.ar.set_authorization_level("auto")
        self.ar.config.set_unsaved(
            Provider("0" * 16, "offline-stand-in", "http://localhost", "deepseek-flash", "")
        )

    def tearDown(self):
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def make_dialog(self):
        dialog = AgentDialog(self.ar)
        dialog.show()
        process_events(self.app, rounds=3)
        self.addCleanup(self._close_dialog, dialog)
        return dialog

    @staticmethod
    def _close_dialog(dialog):
        try:
            dialog.close()
            dialog.deleteLater()
        except Exception:
            pass
        try:
            QtWidgets.QApplication.processEvents()
        except Exception:
            pass

    def seed_sessions(self, titles, *, entries=None):
        now = time.time()
        seeded = []
        for index, title in enumerate(titles):
            session = self.ar.create_session(title, persist=False, activate=False)
            session.updated = now + 1000 - index
            if entries:
                for entry in (entries(title, index) if callable(entries) else entries):
                    session.entries.append(dict(entry))
            self.ar.sessions_store.save(session)
            seeded.append(session)
        return seeded

    @staticmethod
    def reply(content="", calls=None, finish=None):
        message = {"role": "assistant", "content": content}
        if calls:
            message["tool_calls"] = calls
        if finish is None:
            finish = "tool_calls" if calls else "stop"
        return {
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        }

    @staticmethod
    def call(call_id, name, args=None, raw=None):
        return {
            "id": call_id,
            "type": "function",
            "function": {
                "name": name,
                "arguments": raw if raw is not None else json.dumps(args or {}, ensure_ascii=False),
            },
        }

    def scripted(self, steps):
        requests = []

        def transport(settings, body, timeout, on_delta=None):
            requests.append(dict(body, messages=list(body["messages"])))
            index = len(requests) - 1
            item = steps[index] if index < len(steps) else self.reply("结束。")
            if callable(item):
                item = item(index, body)
            if isinstance(item, str):
                return self.reply(content=item)
            if isinstance(item, dict) and "choices" in item:
                return item
            calls = item.get("calls") if isinstance(item, list) else None
            if isinstance(item, dict) and item.get("calls"):
                calls = item["calls"]
            if calls:
                prepared = [
                    self.call(cid, name, args) if isinstance(cid, str) and isinstance(name, str) and isinstance(args, dict)
                    else cid
                    for cid, name, args in calls
                ] if all(isinstance(item, tuple) for item in calls) else calls
                return self.reply(content=str((item or {}).get("content", "") if isinstance(item, dict) else ""), calls=prepared)
            return self.reply(content=str((item or {}).get("content", "") if isinstance(item, dict) else ""))

        return transport, requests

    def _wait_controller(self, controller, timeout=8.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            process_events(self.app, rounds=1)
            if str(controller.state) in ("idle", "error", "waiting_question", "waiting_permission", "waiting_plan"):
                return str(controller.state)
            time.sleep(0.01)
        return str(controller.state)

    # ------------------------------------------------------------------ 6a
    def test_dialog_search_scroll_draft_mode_pause_resume_stop_and_failure_retry(self):
        titles = ["最新", "第二", "第三", "最旧"] + [f"批量{index:02d}" for index in range(40)]
        seeded = self.seed_sessions(titles)
        dialog = self.make_dialog()
        shown = [dialog.sessions.item(i).text() for i in range(4)]
        self.assertEqual(shown, ["最新", "第二", "第三", "最旧"])
        target = next(s for s in self.ar._sessions.values() if s.title == "第三")
        self.assertTrue(dialog._select_session(target.id))
        process_events(self.app, rounds=2)
        self.assertEqual(dialog._session_id(), target.id)
        dialog.search.setText("第")
        process_events(self.app, rounds=2)
        filtered = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertEqual(filtered, ["第二", "第三"])
        self.assertEqual(dialog.sessions.currentRow(), 1)
        self.assertEqual(dialog._session_id(), target.id)
        oldest = next(s for s in self.ar._sessions.values() if s.title == "最旧")
        oldest.entries.append({"kind": "user", "text": "独有的检索正文"})
        self.ar.sessions_store.save(oldest)
        dialog.search.setText("独有")
        process_events(self.app, rounds=2)
        rows = [dialog.sessions.item(i).text() for i in range(dialog.sessions.count())]
        self.assertEqual(rows, ["最旧"])
        dialog.search.clear()
        process_events(self.app, rounds=2)
        self.assertEqual(dialog.sessions.count(), len(titles))

        # scroll position survives selection and refresh
        dialog.sessions.setFixedHeight(160)
        process_events(self.app, rounds=2)
        bar = dialog.sessions.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        dialog.sessions.setCurrentRow(20)
        process_events(self.app, rounds=2)
        value = bar.value()
        self.assertGreater(value, 0)
        dialog.sessions.setCurrentRow(19)
        process_events(self.app, rounds=2)
        self.assertEqual(bar.value(), value)
        dialog.refresh_sessions()
        process_events(self.app, rounds=2)
        self.assertEqual(bar.value(), value)
        self.assertEqual(dialog.sessions.currentRow(), 19)
        dialog.sessions.setFixedHeight(16777215)

        # per-session drafts survive switching
        first = seeded[0]
        second = seeded[1]
        self.assertTrue(dialog._select_session(first.id))
        process_events(self.app, rounds=2)
        dialog.input.setPlainText("第一会话草稿")
        process_events(self.app, rounds=2)
        self.assertEqual(self.ar.draft_for(first.id), "第一会话草稿")
        self.assertTrue(dialog._select_session(second.id))
        process_events(self.app, rounds=2)
        self.assertEqual(dialog.input.toPlainText(), "")
        dialog.input.setPlainText("第二会话草稿")
        process_events(self.app, rounds=2)
        self.assertTrue(dialog._select_session(first.id))
        process_events(self.app, rounds=2)
        self.assertEqual(dialog.input.toPlainText(), "第一会话草稿")
        self.assertEqual(self.ar.draft_for(second.id), "第二会话草稿")
        dialog.input.clear()
        process_events(self.app, rounds=2)

        # work mode switch; locked while running
        controller = dialog.controller
        allowed = dialog.set_mode("authoring")
        self.assertTrue(allowed.get("ok"), allowed)
        self.assertEqual(controller.session.work_mode, "authoring")
        self.assertIn("插件制作", dialog.work_bubble.text())
        self.assertTrue(dialog.set_mode("analysis").get("ok"))
        self.assertEqual(controller.session.work_mode, "analysis")
        controller.state = "running"
        dialog.refresh_all()
        process_events(self.app, rounds=2)
        locked = dialog.set_mode("authoring")
        self.assertFalse(locked.get("ok"), locked)
        self.assertTrue(bool(dialog.work_bubble.property("locked")))
        self.assertEqual(controller.session.work_mode, "analysis")
        controller.state = "idle"

        # pause / resume with a live gated worker
        gate = threading.Event()

        def gated_transport(settings, body, timeout, on_delta=None):
            gate.wait(5.0)
            return self.reply(content="后台任务完成")

        controller.transport = gated_transport
        dialog.input.setPlainText("开始长任务")
        sent = dialog.send_message()
        self.assertTrue(sent.get("ok"), sent)
        self.assertEqual(controller.state, "running")
        dialog.refresh_all()
        process_events(self.app, rounds=2)
        self.assertTrue(dialog.pause_button.isVisible())
        dialog.pause_button.click()
        process_events(self.app, rounds=2)
        self.assertTrue(controller.paused)
        self.assertEqual(dialog.pause_button.text(), "继续")
        dialog.pause_button.click()
        process_events(self.app, rounds=2)
        self.assertFalse(controller.paused)
        self.assertEqual(dialog.pause_button.text(), "暂停")
        gate.set()
        deadline = time.time() + 6.0
        while time.time() < deadline and controller.state != "idle":
            process_events(self.app, rounds=2)
            time.sleep(0.01)
        self.assertEqual(controller.state, "idle")
        self.assertTrue(
            any(e.get("kind") == "assistant" and "后台任务完成" in e.get("text", "")
                for e in controller.session.entries)
        )

        # stop a running request
        gate2 = threading.Event()

        def gated_transport2(settings, body, timeout, on_delta=None):
            gate2.wait(5.0)
            return self.reply(content="不应出现")

        controller.transport = gated_transport2
        dialog.input.setPlainText("将被停止")
        self.assertTrue(dialog.send_message().get("ok"))
        self.assertEqual(controller.state, "running")
        dialog.refresh_all()
        process_events(self.app, rounds=2)
        dialog.go_button.click()
        process_events(self.app, rounds=2)
        self.assertEqual(controller.state, "idle")
        gate2.set()
        process_events(self.app, rounds=3)
        self.assertTrue(any(e.get("code") == "stopped" or "停止" in str(e.get("text", ""))
                            for e in controller.session.entries))

        # empty reply failure -> retry succeeds in a fresh session
        fresh = dialog.new_session(title="失败重试")
        process_events(self.app, rounds=2)
        dialog._select_session(fresh.id)
        process_events(self.app, rounds=2)
        retry_ctrl = self.ar.controller(fresh.id)
        retry_ctrl.transport = lambda settings, body, timeout, on_delta=None: self.reply(content="")
        dialog.input.setPlainText("请回答这个问题")
        self.assertTrue(dialog.send_message().get("ok"))
        self.assertEqual(retry_ctrl.wait_idle(5), "error")
        self.assertEqual(retry_ctrl.last_error, "empty_reply")
        self.assertTrue(any(e.get("kind") == "notice" for e in retry_ctrl.session.entries))
        retry_ctrl.transport = lambda settings, body, timeout, on_delta=None: self.reply("重试成功")
        dialog.input.setPlainText("请重试")
        self.assertTrue(dialog.send_message().get("ok"))
        self.assertEqual(retry_ctrl.wait_idle(5), "idle")
        self.assertEqual(retry_ctrl.session.entries[-1]["text"], "重试成功")

    # ------------------------------------------------------------------ 6b
    def test_two_sessions_bound_to_different_pages_conflict_and_authorization(self):
        fixture = synthetic_4d(self.tmp_root / "agent_pages.npz")
        source_id = load_source_via_command(
            self.runtime, fixture["path"], display_name="会话源"
        )
        page_a = self.ar.workspace.active_page()
        self.assertIsNotNone(page_a)
        # PAGEA is the auto home at frame 0; create page B at frame 1
        page_b_receipt = self.ar.workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 1},
            title="页面乙", open_view=True, activate=True,
        )
        self.assertTrue(page_b_receipt.ok, page_b_receipt.message)
        page_b = self.ar.workspace.get_page(page_b_receipt.page_id)
        session_a = self.ar.create_session("会话A", activate=True, persist=False)
        session_b = self.ar.create_session("会话B", activate=False, persist=False)
        self.assertTrue(self.ar.set_session_target(session_a.id, source_id, page_a.page_id).get("ok"))
        self.assertTrue(self.ar.set_session_target(session_b.id, source_id, page_b.page_id).get("ok"))
        self.assertEqual(self.ar.load_session(session_a.id).target["page_id"], page_a.page_id)
        self.assertEqual(self.ar.load_session(session_b.id).target["page_id"], page_b.page_id)

        # alternating operations without explicit page_id resolve to each session's bound page
        ctrl_a = self.ar.controller(session_a.id)
        ctrl_a.transport, _req_a = self.scripted([
            {"calls": [
                ("a-desc", "describe_page", {}),
                ("a-op", "operate_control", {
                    "control_id": "param:frame_index", "value": "2", "request_id": "a-op-1",
                }),
            ]},
            {"content": "A 完成"},
        ])
        self.assertTrue(ctrl_a.send("A 操作自己的页面").get("ok"))
        self.assertEqual(ctrl_a.wait_idle(5), "idle")
        self.assertEqual(
            int(self.ar.workspace.get_page(page_a.page_id).provenance["params"]["frame_index"]), 2
        )
        self.assertEqual(
            int(self.ar.workspace.get_page(page_b.page_id).provenance["params"]["frame_index"]), 1
        )
        ctrl_b = self.ar.controller(session_b.id)
        ctrl_b.transport, _req_b = self.scripted([
            {"calls": [
                ("b-desc", "describe_page", {}),
                ("b-op", "operate_control", {
                    "control_id": "param:frame_index", "value": "3", "request_id": "b-op-1",
                }),
            ]},
            {"content": "B 完成"},
        ])
        self.assertTrue(ctrl_b.send("B 操作自己的页面").get("ok"))
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(
            int(self.ar.workspace.get_page(page_a.page_id).provenance["params"]["frame_index"]), 2
        )
        self.assertEqual(
            int(self.ar.workspace.get_page(page_b.page_id).provenance["params"]["frame_index"]), 3
        )
        tools_a = [e for e in ctrl_a.session.entries if e.get("kind") == "tool"]
        tools_b = [e for e in ctrl_b.session.entries if e.get("kind") == "tool"]
        self.assertTrue(tools_a and tools_b)
        desc_a = next(e for e in tools_a if e["name"] == "describe_page")
        desc_b = next(e for e in tools_b if e["name"] == "describe_page")
        self.assertEqual(desc_a["result"].get("page_id"), page_a.page_id)
        self.assertEqual(desc_b["result"].get("page_id"), page_b.page_id)
        run_a = next(e for e in tools_a if e["name"] == "operate_control")
        run_b = next(e for e in tools_b if e["name"] == "operate_control")
        self.assertTrue(run_a["result"]["ok"], run_a)
        self.assertTrue(run_b["result"]["ok"], run_b)
        self.assertEqual(run_a["result"].get("page_id"), page_a.page_id)
        self.assertEqual(run_b["result"].get("page_id"), page_b.page_id)

        # conflict on the same setting: session A writes page A, session B competes
        self.ar.set_authorization_level("auto")
        self.assertTrue(
            self.ar.workspace.update_page_params(
                page_a.page_id, {"denoise_method": "none"}, recompute=False
            ).ok
        )
        first = self.ar.execute_tool(
            "operate_control",
            {
                "page_id": page_a.page_id, "control_id": "param:denoise_method",
                "value": "gaussian", "request_id": "conflict-a-1",
            },
            session_id=session_a.id,
        )
        self.assertTrue(first.get("ok"), first)
        ctrl_b.transport, _ = self.scripted([
            {"calls": [
                ("op-skip", "operate_control", {
                    "page_id": page_a.page_id, "control_id": "param:denoise_method",
                    "value": "boxcar", "request_id": "conflict-b-1",
                }),
            ]},
            {"content": "已跳过冲突操作。"},
        ])
        # If the provider cannot make an independent copy, keep the original
        # settings and ask. A successful fork has its own positive control.
        workspace = mock.Mock(wraps=self.ar.workspace)
        workspace.duplicate_page.return_value = {"ok": False}
        with mock.patch.object(self.ar, "workspace", workspace):
            self.assertTrue(ctrl_b.send("修改同一设置").get("ok"))
            state = ctrl_b.wait_idle(5)
        workspace.duplicate_page.assert_called_once_with(
            page_a.page_id, open_view=False, activate=False, title=None)
        self.assertEqual(state, "waiting_question")
        card = next(
            c for c in ctrl_b.cards.values()
            if c["kind"] == "choice" and c.get("family") == "conflict"
        )
        self.assertEqual(card.get("conflict_action"), "pause_ask")
        self.assertEqual([item["id"] for item in card["options"]], ["wait", "apply", "skip"])
        skipped = ctrl_b.choice_action(card["card_id"], {"option": "skip"})
        self.assertTrue(skipped.get("ok"), skipped)
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(
            self.ar.workspace.get_page(page_a.page_id).provenance["params"]["denoise_method"],
            "gaussian",
        )
        skip_entry = next(
            e for e in ctrl_b.session.entries
            if e.get("kind") == "tool" and e.get("name") == "operate_control"
            and e.get("result", {}).get("error_code") == "skipped"
        )
        self.assertTrue(skip_entry)

        # authorization remains effective in ask mode: decline then approve
        self.ar.set_authorization_level("ask")
        self.ar.confirm_callback = None
        ctrl_b.transport, _ = self.scripted([
            {"calls": [
                ("perm-1", "operate_control", {
                    "page_id": page_b.page_id, "control_id": "param:frame_index",
                    "value": "0", "request_id": "perm-ask-1",
                }),
            ]},
            {"content": "已拒绝。"},
        ])
        self.assertTrue(ctrl_b.send("尝试修改页面乙").get("ok"))
        self.assertEqual(ctrl_b.wait_idle(5), "waiting_permission")
        pcard = next(
            c for c in ctrl_b.cards.values()
            if c["kind"] == "permission" and c["status"] == "open"
        )
        self.assertEqual(pcard["tool"], "operate_control")
        declined = ctrl_b.decline_permission(pcard["card_id"])
        self.assertFalse(declined.get("ok"))
        self.assertEqual(declined.get("error_code"), "declined")
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(
            int(self.ar.workspace.get_page(page_b.page_id).provenance["params"]["frame_index"]), 3
        )
        ctrl_b.transport, _ = self.scripted([
            {"calls": [
                ("perm-2", "operate_control", {
                    "page_id": page_b.page_id, "control_id": "param:frame_index",
                    "value": "1", "request_id": "perm-ask-2",
                }),
            ]},
            {"content": "已批准。"},
        ])
        self.assertTrue(ctrl_b.send("再次修改页面乙").get("ok"))
        self.assertEqual(ctrl_b.wait_idle(5), "waiting_permission")
        pcard2 = next(
            c for c in ctrl_b.cards.values()
            if c["kind"] == "permission" and c["status"] == "open"
        )
        approved = ctrl_b.approve_permission(pcard2["card_id"])
        self.assertTrue(approved.get("ok"), approved)
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(
            int(self.ar.workspace.get_page(page_b.page_id).provenance["params"]["frame_index"]), 1
        )
        # session A's page and authorization-independent state remain intact
        self.assertEqual(
            int(self.ar.workspace.get_page(page_a.page_id).provenance["params"]["frame_index"]), 2
        )
        self.ar.set_authorization_level("auto")

    # ------------------------------------------------------------------ 6c
    def test_stream_interruption_continuation_tool_receipts_and_plugin_selftest_recovery(self):
        dialog = self.make_dialog()
        controller = dialog.controller
        calls = {"n": 0}

        def streaming_transport(settings, body, timeout, on_delta=None):
            index = calls["n"]
            calls["n"] += 1
            if index == 0:
                if on_delta is not None:
                    on_delta("reasoning_content", "先确认工作区")
                    on_delta("content", "第一段")
                return self.reply(content="第一段", finish="length")
            if index == 1:
                return self.reply(
                    calls=[self.call("call-1", "get_workspace", {})], finish="tool_calls"
                )
            return self.reply(content="第二段完成", finish="stop")

        controller.transport = streaming_transport
        dialog.input.setPlainText("流式长回答")
        sent = dialog.send_message()
        self.assertTrue(sent.get("ok"), sent)
        self.assertEqual(controller.wait_idle(8), "idle")
        self.assertEqual(controller.last_error, "")
        self.assertEqual(calls["n"], 3)
        kinds = [e.get("kind") for e in controller.session.entries]
        self.assertIn("reasoning", kinds)
        self.assertIn("tool", kinds)
        self.assertTrue(
            any("第二段完成" in e.get("text", "")
                for e in controller.session.entries if e.get("kind") == "assistant")
        )
        tool_entry = next(
            e for e in controller.session.entries
            if e.get("kind") == "tool" and e.get("name") == "get_workspace"
        )
        self.assertTrue(tool_entry["result"]["ok"], tool_entry)
        self.assertEqual(tool_entry.get("call_id"), "call-1")
        dialog.refresh_all()
        process_events(self.app, rounds=3)
        self.assertTrue(dialog._reveal_tool_entry(tool_entry))
        process_events(self.app, rounds=2)
        fold = dialog._tool_items[id(tool_entry)]
        self.assertIn("get_workspace", fold.toggle.text())
        self.assertEqual(json.loads(fold.body.toPlainText())["result"], tool_entry["result"])

        # token stream interruption mid-way: error notice, then retry succeeds
        def broken_stream(settings, body, timeout, on_delta=None):
            if on_delta is not None:
                on_delta("content", "半截内容")
            raise ConnectionError("stream broken")

        controller.transport = broken_stream
        dialog.input.setPlainText("中断测试")
        self.assertTrue(controller.send("中断测试").get("ok"))
        self.assertEqual(controller.wait_idle(5), "error")
        self.assertEqual(controller.last_error, "ConnectionError")
        self.assertTrue(
            any(e.get("kind") == "notice" and "请求未完成" in str(e.get("text", ""))
                for e in controller.session.entries)
        )
        controller.transport = lambda settings, body, timeout, on_delta=None: self.reply("恢复成功")
        self.assertTrue(controller.send("重试").get("ok"))
        self.assertEqual(controller.wait_idle(5), "idle")
        self.assertEqual(controller.session.entries[-1]["text"], "恢复成功")

        # plugin selftest recovery: selftest_required -> selftest passes -> load -> edit invalidates -> retest
        self.ar.set_authorization_level("auto")
        project_id = "flow6.probe"
        self.assertEqual(controller.session.work_mode, "analysis")
        rejected = self.ar.execute_tool("write_project_file", {
            "project_id": project_id, "path": "plugin.json", "baseline": "",
            "content": "{}", "request_id": "unbound-before-authoring",
        })
        self.assertEqual(rejected["error_code"], "not_authorized")
        self.assertFalse(self.ar.projects.exists(project_id))
        self.assertTrue(controller.set_work_mode("authoring").get("ok"))
        created = write_probe_project(self.ar, project_id=project_id, marker="flow6-v1")
        self.assertEqual(controller.session.project_id, project_id)
        self.assertNotIn("probe.run", self.ar.catalog())
        # 模拟制作者在本地卡片选择内置助手。制作和试用本身不授予调用权。
        access = self.runtime.active_instance("builtin.agent").context.get_service("kernel.action_access")
        choice = self.ar.projects.set_action_scope(
            project_id, "probe.run", "internal", baseline=created["digest"], access=access,
        )
        self.assertTrue(choice["ok"], choice)
        digest = choice["project"]["digest"]
        blocked = self.ar.execute_tool("load_project", {"project_id": project_id})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error_code"], ErrorCode.SELFTEST_REQUIRED.value)
        report = self.ar.test_plugin_interaction(project_id, timeout=90)
        self.assertTrue(report.passed, report.details)
        self.assertEqual(report.content_sha256, digest)
        loaded = self.ar.execute_tool("load_project", {"project_id": project_id})
        self.assertTrue(loaded["ok"], loaded)
        self.assertIsNotNone(self.runtime.active_instance(project_id))
        preview = self.ar.execute_tool("probe.run", {})
        self.assertTrue(preview["ok"], preview)
        self.assertNotIn("probe.run", self.ar.catalog_for_mcp())
        self.assertEqual(preview.get("marker"), "flow6-v1")
        current = self.ar.execute_tool(
            "read_project_file", {"project_id": project_id, "path": "entry.py"}
        )
        self.assertTrue(current["ok"], current)
        written = self.ar.execute_tool(
            "write_project_file",
            {
                "project_id": project_id, "path": "entry.py",
                "content": probe_entry_source(marker="flow6-v1") + "\n# flow6 retest\n",
                "baseline": current["project_digest"], "request_id": "flow6-edit-1",
            },
        )
        self.assertTrue(written["ok"], written)
        stale = self.ar.execute_tool("reload_project", {"project_id": project_id})
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], ErrorCode.SELFTEST_REQUIRED.value)
        report2 = self.ar.test_plugin_interaction(project_id, timeout=90)
        self.assertTrue(report2.passed, report2.details)
        self.assertEqual(report2.content_sha256, written["project_digest"])
        reloaded = self.ar.execute_tool("reload_project", {"project_id": project_id})
        self.assertTrue(reloaded["ok"], reloaded)
        self.assertTrue(self.ar.execute_tool("probe.run", {})["ok"])
        ended = self.ar.projects.end_project(project_id)
        self.assertTrue(ended["ok"], ended)
        self.assertIsNone(self.runtime.active_instance(project_id))


if __name__ == "__main__":
    unittest.main()
