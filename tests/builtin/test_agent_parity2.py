# -*- coding: utf-8 -*-
"""R9C-AgentParity2：Wave 5 删除旧 Agent 前的剩余能力补迁等价测试。

覆盖：
- intent 文本链（暂停/继续/停止/取消步骤/歧义澄清/显式路径/进度问答/排队补充）；
- 多段恢复 restore_continue / restore_end、差异核对与恢复选择卡；
- deferred 后台阶段（进度、完成、停止取消）；
- 冲突卡交互（等待/应用/跳过/拒绝，数据与插件工程冲突）；
- 目标证据核对（回执记录、证据支持校验、拒绝收窄、回复复核降级）；
- 2D 选区 EDC（轴积分页）与 measure/observe_plot 的 crop_regions/rotation_deg 重放；
- 富界面（流式 Markdown/推理折叠、Skill 斜杠候选、数据源气泡/目录选择、草稿、
  外部 MCP 状态面板、会话右键细项与未读、窗口位置记忆、折叠恢复）；
- 界面辅助（滚轮锁、宽度省略、流式布局、灯珠拖动位置记忆/动画/菜单）；
- 设置页在线拉取模型列表；
- 通用结果页观察与 ext.agent_tools 插件动作执行（2.0 等价承接旧插件结果页/API 6/7）。

测试纪律：合成数据 + 临时目录 + 离屏；模型请求使用确定性离线替身 transport，
不冒充真实模型；不访问真实凭据管理器、注册表或已安装插件。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5 import QtCore, QtGui, QtWidgets

from bandscope.contracts.data import DataKind
from bandscope.contracts.services import EXT_SETTINGS_PAGES, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime

from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.pet import AgentPet
from bandscope.builtin.agent.skills import SkillStore
from bandscope.builtin.agent.tools import Rejected
from bandscope.builtin.agent.widgets import (
    FlowLayout,
    MarkdownLabel,
    MarkdownView,
    PromptEdit,
    WheelLockedComboBox,
    WheelLockedSpinBox,
    fit_text_width,
)
from bandscope.core.crop_model import CropSelection

from tests.builtin.test_agent_support import write_probe_project, write_synthetic_npz


def ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeProviderStore:
    def __init__(self) -> None:
        self.providers: List[Any] = []
        self.active: Optional[str] = None
        self.saved: List[Any] = []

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


class Parity2Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-parity2-")
        self.tmp = Path(self._tmp.name).resolve()
        self.data_root = self.tmp / "data"
        settings_dir = self.data_root / "settings"
        settings_dir.mkdir(parents=True, exist_ok=True)
        (settings_dir / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp / "derived")}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.runtime = KernelRuntime(data_root=self.data_root)
        receipt = self.runtime.boot()
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.assertTrue(receipt.healthy, receipt.to_dict())
        self.instance = self.runtime.active_instance("builtin.agent")
        self.assertIsNotNone(self.instance)
        self.plugin = self.instance.plugin
        self.ar = self.plugin.runtime
        self.ctx = self.instance.context
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.ar.export_dir = self.export_dir
        self.provider_store = FakeProviderStore()
        self.ar.set_provider_store(self.provider_store)
        self.ar.config.model_fetcher = lambda key, endpoint: []
        self.ar.skill_store = SkillStore(root=self.tmp / "skills")
        self.ar.set_authorization_level("auto")
        self.ar.config.set_unsaved(
            Provider("0" * 16, "offline-stand-in", "http://localhost", "deepseek-flash", "")
        )

    def tearDown(self) -> None:
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        for _ in range(3):
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            self.app.processEvents()
        self._tmp.cleanup()

    # ------------------------------------------------------------------ 辅助
    @staticmethod
    def reply(content: str = "", calls: Optional[List[Tuple[str, str, Dict[str, Any]]]] = None) -> Dict[str, Any]:
        message: Dict[str, Any] = {"role": "assistant", "content": content}
        finish = "stop"
        if calls:
            message["tool_calls"] = [
                {"id": call_id, "type": "function",
                 "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}
                for call_id, name, args in calls
            ]
            finish = "tool_calls"
        return {
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        }

    def scripted(self, steps: List[Any]):
        requests: List[Dict[str, Any]] = []

        def transport(settings, body, timeout, on_delta=None):
            requests.append(body)
            index = len(requests) - 1
            item = steps[index] if index < len(steps) else self.reply("结束。")
            if callable(item):
                item = item(index, body)
            if isinstance(item, str):
                return self.reply(content=item)
            if isinstance(item, dict) and "choices" in item:
                return item
            calls = item.get("calls") if isinstance(item, dict) else None
            return self.reply(content=str((item or {}).get("content", "")), calls=calls)

        return transport, requests

    def controller(self, steps: Optional[List[Any]] = None, session_id: Optional[str] = None):
        ctrl = self.ar.controller(session_id) if session_id else self.ar.controller()
        if steps is not None:
            transport, requests = self.scripted(steps)
            ctrl.transport = transport
            return ctrl, requests
        return ctrl

    def load_home_data(self, *, params: Optional[Dict[str, Any]] = None):
        path = write_synthetic_npz(self.tmp / "synthetic_4d.npz")
        receipt = self.ar.shell.execute_command("builtin.data.load_source", path=str(path))
        self.assertTrue(receipt.ok, getattr(receipt, "message", ""))
        self.assertTrue(receipt.result.ok, getattr(receipt.result, "message", ""))
        sources = list(self.ar.workspace.list_sources())
        self.assertTrue(sources)
        source_id = str(sources[0].source_id)
        created = self.ar.workspace.create_page(
            "builtin:home", source_id=source_id, title="主页",
            params=dict(params if params is not None else {"probe_value": 1}),
            open_view=True, activate=True,
        )
        self.assertTrue(created.ok, created.to_dict())
        for _ in range(4):
            self.app.processEvents()
        return source_id, str(created.page_id), str(created.view_id)

    def page_axes(self, page_id: str):
        snapshot, _vid = self.ar._snapshot_for_page(page_id)
        self.assertIsNotNone(snapshot)
        array = np.asarray(snapshot.array, dtype=np.float64)
        kind = str(getattr(getattr(snapshot, "kind", ""), "value", getattr(snapshot, "kind", "")))
        roles = []
        axes = list(getattr(snapshot, "axes", ()) or ())
        for index, axis in enumerate(axes[:3]):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in ("X", "Y", "E"):
                role = ("X", "Y", "E")[index % 3]
            roles.append(role)
        return snapshot, array, roles, kind


class IntentTextChainTests(Parity2Case):
    def test_ambiguous_export_keeps_plan_paused_until_the_specific_step_is_selected(self):
        ctrl, requests = self.controller([{"calls": [("p1", "present_plan", {
            "goal": "Analyse", "deliverables": ["one.csv", "two.pdf"], "scope": "2D",
            "excluded": [], "choices": [], "assumptions": [],
            "steps": [{"id": "s1", "text": "Export one.csv", "milestone": False},
                      {"id": "s2", "text": "two.pdf exportieren", "milestone": True}],
            "changes": [], "verification": "Compare outputs",
        })]}])
        ctrl.set_builtin("plan")
        ctrl.send("Zeig mir bitte einen Plan")
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")
        self.assertIn("本轮建议使用德语", requests[0]["messages"][0]["content"])
        self.assertEqual(ctrl.send("跳过导出").get("handled"), "intent")
        self.assertTrue(ctrl.paused)
        self.assertFalse(ctrl.task.skipped_steps)
        ctrl.send("s2")
        self.assertFalse(ctrl.paused)
        self.assertEqual(ctrl.task.skipped_steps[0]["step_id"], "s2")
        self.assertTrue(ctrl._blocked_step("export_map", {"fmt": "pdf", "filename": "two.pdf"}))
        self.assertFalse(ctrl._blocked_step("export_map", {"fmt": "csv", "filename": "one.csv"}))
        ctrl.send("Stop the task.")
        self.assertEqual(ctrl.state, "idle")

    def test_plan_intent_pause_resume_cancel_step_progress_and_stop(self):
        ctrl, _ = self.controller([
            {"calls": [("p1", "present_plan", {
                "goal": "验证 intent 文本链",
                "deliverables": ["报告"],
                "scope": "只读",
                "excluded": [],
                "choices": [],
                "assumptions": [],
                "steps": [{"id": "s1", "text": "检查数据", "milestone": False},
                           {"id": "s2", "text": "导出结果", "milestone": True}],
                "changes": [],
                "verification": "人工核对",
            })]},
        ])
        self.assertTrue(ctrl.set_builtin("plan")["ok"])
        ctrl.send("制定计划")
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")

        # 进度问答：不发模型请求，直接记录当前状态。
        requests_before = len(ctrl.session.turns)
        progress = ctrl.send("进度怎么样？")
        self.assertTrue(progress.get("ok"), progress)
        self.assertEqual(progress.get("handled"), "progress")
        self.assertEqual(ctrl.session.entries[-1]["kind"], "assistant")
        self.assertIn("当前状态", ctrl.session.entries[-1]["text"])
        self.assertEqual(len(ctrl.session.turns), requests_before)

        # 歧义短句：暂停并只问一句澄清。
        ambiguous = ctrl.send("算了")
        self.assertEqual(ambiguous.get("handled"), "intent")
        self.assertTrue(ctrl.paused)
        self.assertEqual(ctrl.state, "paused")
        self.assertIsNotNone(ctrl._ambiguous_pending)
        self.assertTrue(any(e.get("code") == "intent_ambiguous" for e in ctrl.session.entries))

        resumed = ctrl.send("继续")
        self.assertEqual(resumed.get("handled"), "intent")
        self.assertFalse(ctrl.paused)
        self.assertEqual(ctrl.state, "waiting_plan")
        self.assertTrue(any(e.get("code") == "resumed" for e in ctrl.session.entries))

        # 取消步骤：记录被取消步骤与后续指令，后续匹配工具会被跳过。
        cancelled = ctrl.send("跳过导出结果")
        self.assertEqual(cancelled.get("handled"), "intent")
        self.assertTrue(any("导出" in step for step in ctrl._cancelled_steps), ctrl._cancelled_steps)
        self.assertTrue(ctrl._pending_intent_directives)
        self.assertTrue(any(e.get("code") == "intent_cancel_step" for e in ctrl.session.entries))

        # 停止当前任务。
        stopped = ctrl.send("算了不做了")
        self.assertEqual(stopped.get("handled"), "intent")
        self.assertEqual(ctrl.state, "idle")
        self.assertEqual(ctrl.task.state, "stopped")
        self.assertTrue(any(e.get("code") == "stopped" for e in ctrl.session.entries))
        # 空闲态纯取消短语不再触发模型。
        requests_after = len(ctrl.session.entries)
        idle_cancel = ctrl.send("算了")
        self.assertEqual(idle_cancel.get("handled"), "intent")
        self.assertEqual(ctrl.session.entries[-1].get("code"), "no_active_task")
        self.assertEqual(len(ctrl.session.entries), requests_after + 2)  # user + notice

    def test_question_pause_resume_stop_and_explicit_authoring_path(self):
        ctrl, _ = self.controller([
            {"calls": [("q1", "ask_user", {
                "questions": [{"id": "q1", "prompt": "选哪个？", "context": "测试", "selection": "single",
                               "options": [{"id": "a", "label": "A", "reason": "r", "recommended": True},
                                           {"id": "b", "label": "B", "reason": "r2", "recommended": False}],
                               "allow_text": False}]})]},
        ])
        ctrl.send("提问")
        self.assertEqual(ctrl.wait_idle(5), "waiting_question")
        paused = ctrl.send("先停一下")
        self.assertEqual(paused.get("handled"), "intent")
        self.assertTrue(ctrl.paused)
        self.assertEqual(ctrl.state, "paused")
        self.assertTrue(any(e.get("code") == "paused" for e in ctrl.session.entries))
        resumed = ctrl.send("继续")
        self.assertEqual(resumed.get("handled"), "intent")
        self.assertFalse(ctrl.paused)
        self.assertEqual(ctrl.state, "waiting_question")
        self.assertTrue(any(e.get("code") == "resumed" for e in ctrl.session.entries))
        # 问题卡仍可正常回答收尾。
        ctrl.transport, _ = self.scripted([{"content": "回答已收到。"}])
        card = next(c for c in ctrl.cards.values() if c["kind"] == "question")
        self.assertTrue(ctrl.answer_question(card["card_id"], {"q1": ["a"]})["ok"])
        self.assertEqual(ctrl.wait_idle(5), "idle")

        saved = self.ar.sessions_store.load(ctrl.session_id)
        self.assertEqual(saved.task["state"], "done")
        self.assertIn("选哪个？ A", saved.task["decisions"])

        # 显式插件制作路径自动切换并记录。
        other = self.ar.create_session("显式路径", activate=True)
        explicit_ctrl, requests = self.controller([{"content": "开始制作。"}], session_id=other.id)
        sent = explicit_ctrl.send("用插件制作 做一个 2D/3D 插件")
        self.assertTrue(sent.get("ok"), sent)
        self.assertEqual(explicit_ctrl.wait_idle(5), "idle")
        self.assertEqual(other.work_mode, "authoring")
        self.assertTrue(any(e.get("code") == "path_authoring" for e in other.entries))
        self.assertIn("插件制作（authoring）", requests[0]["messages"][0]["content"])


class RestoreTests(Parity2Case):
    def test_cancelled_export_survives_restore_and_does_not_affect_next_task(self):
        session, ctrl, task_id, _page, _source, _view = self._unfinished_session()
        self.assertEqual(ctrl.send("Überspringe den Export.").get("handled"), "intent")
        restored = ChatController(self.ar, session_id=session.id)
        self.assertEqual(restored.task.id, task_id)
        self.assertTrue(restored._blocked_step("export_map", {"filename": "result.pdf"}))
        restored.transport, requests = self.scripted(["Done", "Next"])
        self.assertTrue(restored.restore_continue()["ok"])
        self.assertEqual(restored.wait_idle(5), "idle")
        self.assertIn("Export".lower(), requests[0]["messages"][0]["content"].lower())
        self.assertTrue(restored._blocked_step("export_1d", {"filename": "result.csv"}))
        restored.send("Show the first curve")
        self.assertEqual(restored.wait_idle(5), "idle")
        self.assertNotEqual(restored.task.id, task_id)
        self.assertFalse(restored._blocked_step("export_1d", {"filename": "result.csv"}))

    def _unfinished_session(self, *, params: Optional[Dict[str, Any]] = None):
        source_id, page_id, view_id = self.load_home_data(params=params)
        session = self.ar.create_session("恢复测试", activate=True)
        ctrl, requests = self.controller([
            {"calls": [
                ("d1", "describe_page", {"page_id": page_id}),
                ("q1", "ask_user", {
                    "questions": [{"id": "q1", "prompt": "继续吗？", "context": "恢复", "selection": "single",
                                   "options": [{"id": "a", "label": "A", "reason": "r", "recommended": True},
                                               {"id": "b", "label": "B", "reason": "r2", "recommended": False}],
                                   "allow_text": False}]}),
            ]},
        ], session_id=session.id)
        ctrl.send("开始未完成任务")
        self.assertEqual(ctrl.wait_idle(5), "waiting_question")
        ctrl.pause()
        self.assertEqual(ctrl.task.state, "paused")
        task_id = ctrl.task.id
        return session, ctrl, task_id, page_id, source_id, view_id

    def test_restore_continue_rehydrates_task_and_prompt(self):
        session, ctrl, task_id, page_id, _sid, _vid = self._unfinished_session()
        recovered_file = self.export_dir / "recovered.csv"
        recovered_file.write_text("x,y\n1,2\n", encoding="utf-8")
        ctrl.task.pending.append({
            "kind": "intent", "id": "intent-recover-1", "tool": "export_1d",
            "filename": "recovered.csv", "scope": 1, "status": "started",
        })
        ctrl.session.task = ctrl.task.to_dict()
        ctrl._save_session()
        restored = ChatController(self.ar, session_id=session.id)
        self.assertTrue(restored._restorable_pending)
        self.assertEqual(restored.task.id, task_id)
        transport, requests = self.scripted(["继续完成。"])
        restored.transport = transport
        self.assertEqual(restored.restore_continue()["error_code"], "waiting_question")
        result = restored.answer_question(restored._held_call["card_id"], {"q1": ["a"]})
        self.assertTrue(result, result)
        self.assertTrue(result["ok"])
        self.assertEqual(restored.wait_idle(5), "idle")
        self.assertEqual(restored.task.id, task_id)
        self.assertTrue(any(e.get("code") == "restore_continue" for e in restored.session.entries))
        self.assertTrue(any(e.get("code") == "write_unknown_history" for e in restored.session.entries))
        self.assertEqual(restored.session.entries[-1]["kind"], "assistant")
        self.assertEqual(restored.session.entries[-1]["text"], "继续完成。")
        prompt_texts = [str(m.get("content") or "") for m in requests[0]["messages"]]
        self.assertTrue(any("继续上次未完成的任务" in text for text in prompt_texts), prompt_texts)
        self.assertTrue(any("export_1d" in text and "recovered.csv" in text for text in prompt_texts), prompt_texts)

    def test_restore_diff_card_redo_missing_and_end(self):
        session, ctrl, task_id, page_id, _sid, _vid = self._unfinished_session()
        # 修改页面参数使 describe_page 记录与当前版本不一致。
        receipt = self.ar.workspace.update_page_params(page_id, {"probe_value": 99}, recompute=True)
        self.assertTrue(receipt.ok, getattr(receipt, "message", ""))
        restored = ChatController(self.ar, session_id=session.id)
        self.assertEqual(restored.restore_continue()["error_code"], "waiting_question")
        result = restored.answer_question(restored._held_call["card_id"], {"q1": ["a"]})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result.get("status"), "diff")
        card_id = result.get("card_id")
        card = restored.cards[card_id]
        self.assertEqual([item["id"] for item in card["options"]], ["rebind", "redo_missing", "end"])
        self.assertTrue(any("页面内容已变化" in text for text in result["diffs"]))
        transport, requests = self.scripted(["已按差异重做。"])
        restored.transport = transport
        chosen = restored.choice_action(card_id, {"option": "redo_missing"})
        self.assertTrue(chosen.get("ok"), chosen)
        self.assertEqual(restored.wait_idle(5), "idle")
        self.assertEqual(restored.task.id, task_id)
        prompt = "\n".join(str(m.get("content") or "") for m in requests[0]["messages"])
        self.assertIn("核对差异", prompt)
        self.assertIn("页面内容已变化", prompt)

        # 再来一次并选择结束任务。
        session2, ctrl2, task_id2, page_id2, _sid2, _vid2 = self._unfinished_session()
        self.ar.workspace.update_page_params(page_id2, {"probe_value": 123}, recompute=True)
        restored2 = ChatController(self.ar, session_id=session2.id)
        result2 = restored2.answer_question(restored2._held_call["card_id"], {"q1": ["b"]})
        self.assertEqual(result2.get("status"), "diff")
        ended = restored2.choice_action(result2["card_id"], {"option": "end"})
        self.assertTrue(ended.get("ok"), ended)
        self.assertFalse(restored2._restorable_pending)
        self.assertEqual(restored2.task.state, "stopped")
        self.assertTrue(any(e.get("code") == "restore_end" for e in restored2.session.entries))


class DeferredBackgroundTests(Parity2Case):
    def test_grouped_peak_grid_distance_and_missing_region(self):
        from bandscope.builtin.agent.operations import _grouped_peaks, _selection_mask
        # E, Y, X order with descending Y. A weak, distant feature must survive
        # suppression of two adjacent peaks inside a brighter region.
        data = np.full((2, 4, 9), np.nan)
        data[:, 1, [1, 3, 7]] = [10, 8, 4]
        roles = ["E", "Y", "X"]
        values = {"E": np.arange(2), "Y": np.arange(4)[::-1], "X": np.arange(9) * .5}
        args = dict(boxes=[[0, 8, 0, 2], [0, 8, 3, 3]], layers=[0, 1], min_distance=3)
        mask = _selection_mask(data, roles, values, args)
        groups = _grouped_peaks(data, roles, values, "E", args, mask)
        self.assertEqual([len(g["peaks"]) for g in groups], [2, 2, 0, 0])
        self.assertEqual(groups[0]["coordinate_ranges"]["Y"], [1, 3])
        self.assertEqual(groups[0]["peaks"][1]["coordinates"], {"Y": 2, "X": 3.5})
        self.assertEqual(groups[0]["peaks"], groups[1]["peaks"])

    def test_stale_batch_view_never_creates_a_default_selection(self):
        _, page_id, view_id = self.load_home_data()
        params = dict(page_id=page_id, view_id=view_id, revision="outdated", batch_bounds=[[0, 1, 0, 1]])
        reply = self.ar.execute_tool("run_plugin_action", dict(
            tool_id="builtin.crop_selection:add_selection", request_id="stale", params=params))
        self.assertEqual(reply["error_code"], "stale_target")
        read = self.ar.execute_tool("builtin.crop_selection:list_selections", {"view_id": view_id})
        self.assertEqual(read["result"]["entries"], [])

    def test_plugin_schema_and_mcp_image_authorization(self):
        source_id, page_id, _ = self.load_home_data()
        catalog = self.ar.catalog()
        spec = catalog["builtin.denoise.apply_pipeline"]["tool"]
        spec.validate({"nodes": [{"method": "example", "params": {"sigma": 2}}]})
        invalid = self.ar.execute_tool("builtin.denoise.apply_pipeline", {"nodes": [{"typo": True}]})
        self.assertEqual(invalid["error_code"], "invalid_arguments")
        self.assertEqual(invalid["reason"], "unexpected_field")
        self.ar.confirm_mcp_image = lambda prompt: True
        unbound = self.ar.pair_mcp_session("unbound")
        self.assertEqual(unbound.call("observe_plot", {"page_id": page_id})["error_code"], "not_authorized")
        self.ar.toggle_source(self.ar.active_session_id, source_id, True)
        self.assertEqual(unbound.call("observe_plot", {"page_id": page_id})["error_code"], "not_authorized")
        pair = self.ar.pair_mcp_session("test")
        self.ar.confirm_mcp_image = lambda prompt: False
        denied = pair.call("observe_plot", {"page_id": page_id})
        self.assertEqual(denied["error_code"], "image_declined")
        self.ar.confirm_mcp_image = lambda prompt: True
        accepted = pair.call("observe_plot", {"page_id": page_id})
        self.assertTrue(accepted["ok"], accepted)
        self.assertTrue(pair.take_image(accepted["image_id"]).startswith(b"\x89PNG"))
        self.assertIsNone(pair.take_image(accepted["image_id"]))

    def test_batch_selection_via_controller_and_retry(self):
        _, page_id, view_id = self.load_home_data()
        snapshot, _, roles, _ = self.page_axes(page_id)
        x, y = [np.asarray(snapshot.axes[roles.index(role)].values) for role in ("X", "Y")]
        edges = np.linspace(x.min(), x.max(), 7).tolist()
        boxes = [[a, b, float(y.min()), float(y.max())] for a, b in zip(edges, edges[1:])]
        revision = self.ar.execute_tool("describe_page", {"page_id": page_id})["revision"]
        params = dict(page_id=page_id, view_id=view_id, revision=revision, batch_bounds=boxes, full_axes=["E"])
        create = dict(tool_id="builtin.crop_selection:add_selection", params=params, request_id="six")
        read = dict(tool_id="builtin.crop_selection:list_selections",
                    params={"view_id": view_id}, request_id="check")
        ctrl, _ = self.controller([
            {"calls": [
                ("write", "run_plugin_action", create),
            ]},
            {"calls": [("retry", "run_plugin_action", create), ("read", "run_plugin_action", read)]},
            {"content": "已核对"},
        ])
        ctrl.send("框出六个区域并核对")
        self.assertEqual(ctrl.wait_idle(10), "idle", ctrl.last_error)
        replies = {m["tool_call_id"]: json.loads(m["content"])
                   for m in ctrl.session.messages if m["role"] == "tool"}
        self.assertTrue(replies["write"]["ok"], replies["write"])
        self.assertEqual(replies["retry"], replies["write"])
        self.assertEqual([e["selection"]["bounds"][:4] for e in replies["read"]["result"]["entries"]], boxes)
        params["batch_bounds"] = boxes[:2]
        conflict = self.ar.execute_tool("run_plugin_action", create)
        self.assertEqual(conflict["error_code"], "request_conflict")
        params["batch_bounds"] = boxes[:3] + [[1, 0, 1, 0]]
        failed = self.ar.execute_tool("run_plugin_action", dict(create, request_id="invalid"))
        self.assertFalse(failed["ok"])
        self.assertEqual(len(self.ar.execute_tool("run_plugin_action", read)["result"]["entries"]), 6)

    def test_grouped_peaks_preserve_axis_and_layer_identity(self):
        _, page_id, _ = self.load_home_data()
        snapshot, data, roles, _ = self.page_axes(page_id)
        result = self.ar.execute_tool("measure", dict(page_id=page_id, operation="peaks",
            grouped=True, axis="E", layers=[0, 1], roi_axes=["Y", "X"],
            boxes=[[0, 1, 0, 2], [0, 1, 1, 3]]))
        self.assertTrue(result["ok"], result)
        groups = result["measured"]["groups"]
        self.assertEqual(len(groups), 4)
        xyz = data.transpose([roles.index(role) for role in ("X", "Y", "E")])
        for group in groups:
            start = group["box"] - 1
            expected = xyz[start:start + 3, :2, group["layer"]]
            self.assertAlmostEqual(group["peaks"][0]["value"], float(np.nanmax(expected)))
            self.assertIn("X", group["coordinate_ranges"])

    def test_position_six_plugin_selections(self):
        _, page_id, view_id = self.load_home_data()

        seq = iter(range(1, 1000))

        def action(name, *, expect_ok=True, **params):
            reply = self.ar.execute_tool("run_plugin_action", {
                "tool_id": "builtin.crop_selection:" + name,
                "request_id": f"pos-{next(seq)}", "params": dict(view_id=view_id, **params),
            })
            self.assertEqual(reply["ok"], expect_ok, reply)
            return reply["result"]

        snapshot, _, roles, _ = self.page_axes(page_id)
        x, y = [np.asarray(snapshot.axes[roles.index(role)].values) for role in ("X", "Y")]
        edges = np.linspace(x.min(), x.max(), 7).tolist()
        boxes = [[a, b, float(y.min()), float(y.max())] for a, b in zip(edges, edges[1:])]
        for bounds in boxes:
            result = action("add_selection", bounds=bounds, full_axes=["E"])
            self.assertTrue(result["ok"], result)
        action("add_selection", bounds=[1, 0, 1, 0], expect_ok=False)
        entries = action("list_selections")["entries"]
        self.assertEqual([list(e["selection"]["bounds"][:4]) for e in entries], boxes)

    def test_profile_stats_then_peaks_return_paired_receipts(self):
        _, page_id, _ = self.load_home_data()
        ctrl, requests = self.controller([
            {"calls": [
                ("p", "measure", dict(page_id=page_id, operation="profile", axis="E")),
                ("s", "measure", dict(page_id=page_id, operation="stats")),
            ]},
            {"calls": [("k", "measure", dict(page_id=page_id, operation="peaks", axis="E"))]},
            {"content": "完成"},
        ])
        ctrl.send("帮我把价带顶的6个K点框出来")
        self.assertEqual(ctrl.wait_idle(10), "idle", ctrl.last_error)
        self.assertEqual(len(requests), 3)
        replies = {m["tool_call_id"]: json.loads(m["content"])
                   for m in ctrl.session.messages if m["role"] == "tool"}
        self.assertEqual(set(replies), {"p", "s", "k"})
        self.assertIn("level", replies["p"]["measured"]["half_max"])
        self.assertTrue(replies["s"]["ok"])
        self.assertTrue(replies["k"]["measured"]["peaks"])

    def test_deferred_measure_progress_completion_and_stop_cancel(self):
        source_id, page_id, view_id = self.load_home_data()
        original = self.ar.execute_tool

        def slow(name, args=None, **kwargs):
            if name == "measure":
                time.sleep(0.15)
            return original(name, args, **kwargs)

        ctrl, _ = self.controller([
            {"calls": [("m1", "measure", {"page_id": page_id, "operation": "stats"})]},
            {"content": "测量完成。"},
        ])
        self.ar.execute_tool = slow
        try:
            ctrl.send("测量总强度")
            deadline = time.time() + 2.0
            while time.time() < deadline:
                ctrl.tick()
                if ctrl.describe_state().get("deferred"):
                    break
                time.sleep(0.005)
            state = ctrl.describe_state()
            self.assertTrue(state["deferred"], state)
            self.assertEqual(ctrl.state, "waiting_background")
            self.assertTrue(state["background"])
            self.assertEqual(ctrl.task.state, "waiting_background")
            self.assertEqual(ctrl.wait_idle(5), "idle")
            state = ctrl.describe_state()
            self.assertFalse(state["deferred"])
            tool_entries = [e for e in ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "measure"]
            self.assertTrue(tool_entries)
            self.assertTrue(tool_entries[-1]["result"]["ok"])
            self.assertTrue(any(entry.get("state") == "succeeded"
                                for entry in (ctrl.task.background or {}).values()))
            self.assertEqual(ctrl.session.entries[-1]["text"], "测量完成。")
        finally:
            self.ar.execute_tool = original

        # 停止后台阶段：任务取消、后台句柄标记 cancelled。
        other = self.ar.create_session("后台停止", activate=True)
        ctrl2, _ = self.controller([
            {"calls": [("m2", "measure", {"page_id": page_id, "operation": "stats"})]},
            {"content": "不应到达。"},
        ], session_id=other.id)

        def slower(name, args=None, **kwargs):
            if name == "measure":
                time.sleep(0.4)
            return original(name, args, **kwargs)

        self.ar.execute_tool = slower
        try:
            ctrl2.send("长测量")
            deadline = time.time() + 2.0
            while time.time() < deadline:
                ctrl2.tick()
                if ctrl2.describe_state().get("deferred"):
                    break
                time.sleep(0.005)
            self.assertTrue(ctrl2.describe_state().get("deferred"))
            stopped = ctrl2.stop()
            self.assertTrue(stopped.get("ok"))
            self.assertEqual(ctrl2.state, "idle")
            self.assertEqual(ctrl2.task.state, "stopped")
            self.assertTrue(any(entry.get("state") == "cancelled"
                                for entry in (ctrl2.task.background or {}).values()))
            self.assertTrue(any(e.get("code") == "stopped" for e in ctrl2.session.entries))
        finally:
            self.ar.execute_tool = original


class ConflictInteractionTests(Parity2Case):
    def test_data_conflict_pause_ask_skip_and_wait(self):
        # 复制不可用时仍须支持跳过和等待。自动隔离的成功路径另有独立对照。
        workspace = mock.Mock(wraps=self.ar.workspace)
        workspace.duplicate_page.return_value = {"ok": False}
        self.enterContext(mock.patch.object(self.ar, "workspace", workspace))
        source_id, page_id, view_id = self.load_home_data(
            params={"probe_value": 1, "denoise_method": "none"}
        )
        session_a = self.ar.create_session("数据A", activate=True)
        session_b = self.ar.create_session("数据B", activate=False)
        ctrl_b = self.ar.controller(session_b.id)

        ok_a = self.ar.execute_tool(
            "operate_control",
            {"page_id": page_id, "control_id": "param:denoise_method", "value": "gaussian",
             "request_id": "denoise-a-1"},
            session_id=session_a.id,
        )
        self.assertTrue(ok_a.get("ok"), ok_a)

        ctrl_b.transport, _ = self.scripted([
            {"calls": [
                ("op-skip", "operate_control", {
                    "page_id": page_id, "control_id": "param:denoise_method", "value": "boxcar",
                    "request_id": "denoise-b-skip"}),
            ]},
            {"content": "已跳过冲突操作。"},
        ])
        ctrl_b.send("修改去噪")
        self.assertEqual(ctrl_b.wait_idle(5), "waiting_question")
        card = next(c for c in ctrl_b.cards.values() if c["kind"] == "choice" and c.get("family") == "conflict")
        self.assertEqual(card.get("conflict_action"), "pause_ask")
        self.assertEqual([item["id"] for item in card["options"]], ["wait", "apply", "skip"])
        skipped = ctrl_b.choice_action(card["card_id"], {"option": "skip"})
        self.assertTrue(skipped.get("ok"), skipped)
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(self.ar.workspace.get_page(page_id).provenance["params"]["denoise_method"], "gaussian")
        skip_entry = next(e for e in ctrl_b.session.entries
                          if e.get("kind") == "tool" and e.get("name") == "operate_control")
        self.assertEqual(skip_entry["result"].get("error_code"), "skipped")

        # 等待另一个会话完成：释放 A 后 tick 自动继续执行。
        ctrl_b.transport, _ = self.scripted([
            {"calls": [
                ("op-wait", "operate_control", {
                    "page_id": page_id, "control_id": "param:denoise_method", "value": "boxcar2",
                    "request_id": "denoise-b-wait"}),
            ]},
            {"content": "等待后已完成。"},
        ])
        ctrl_b.send("等待冲突解除")
        self.assertEqual(ctrl_b.wait_idle(5), "waiting_question")
        card2 = next(c for c in ctrl_b.cards.values()
                     if c["kind"] == "choice" and c.get("status") == "open"
                     and c.get("conflict_action") == "pause_ask")
        waited = ctrl_b.choice_action(card2["card_id"], {"option": "wait"})
        self.assertTrue(waited.get("ok"), waited)
        self.assertEqual(ctrl_b.state, "waiting_background")
        self.assertTrue(ctrl_b.describe_state()["conflict_wait"])
        closed = self.ar.close_session(session_a.id)
        self.assertTrue(closed["ok"])
        self.assertEqual(ctrl_b.wait_idle(5), "idle")
        self.assertEqual(self.ar.workspace.get_page(page_id).provenance["params"]["denoise_method"], "boxcar2")
        self.assertEqual(ctrl_b.session.entries[-1]["text"], "等待后已完成。")

    def test_plugin_project_conflict_forks_and_binds_only_the_writing_session(self):
        pid = "probe.conflict"
        original = self.ar.create_session("插件A", work_mode="authoring", activate=True)
        write_probe_project(self.ar, project_id=pid, include_selftest=False)
        baseline = self.ar.projects.store.digest(pid)
        editor = self.ar.create_session("插件B", work_mode="authoring", activate=False)
        ctrl = self.ar.controller(editor.id)
        self.assertTrue(ctrl.set_project(pid))
        ctrl.transport, _ = self.scripted([
            {"calls": [
                ("w1", "write_project_file", {
                    "project_id": pid, "path": "extra.txt", "content": "hello",
                    "baseline": baseline, "request_id": "conflict-fork-1"}),
                # 同一批模型请求中残留了原目标，即使仍持有有效摘要也不能写回。
                ("w2", "write_project_file", {
                    "project_id": pid, "path": "extra2.txt", "content": "second",
                    "baseline": baseline, "request_id": "conflict-fork-2"}),
            ]},
            {"content": "已在独立草稿里继续。"},
        ])
        ctrl.send("继续修改这个插件")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        writes = [e["result"] for e in ctrl.session.entries if e.get("name") == "write_project_file"]
        self.assertEqual(len(writes), 2)
        first, stale = writes
        self.assertTrue(first.get("forked_draft"), first)
        draft = first["project_id"]
        self.assertNotEqual(draft, pid)
        self.assertEqual(first["source_project_id"], pid)
        self.assertEqual(editor.project_id, draft)
        self.assertEqual(original.project_id, pid)
        self.assertFalse(stale["ok"], stale)
        self.assertIs(stale["executed"], False)
        self.assertEqual(self.ar.projects.store.digest(pid), baseline)
        self.assertEqual(self.ar.projects.read_file(draft, "extra.txt")["content"], "hello")
        self.assertFalse(self.ar.projects.read_file(pid, "extra.txt")["ok"])
        self.assertFalse(self.ar.projects.read_file(pid, "extra2.txt")["ok"])
        cards = [c for c in ctrl.cards.values() if c.get("kind") == "plugin"]
        self.assertEqual([c["project_id"] for c in cards], [draft])
        self.assertFalse(any(c.get("family") == "conflict" for c in ctrl.cards.values()))
        self.assertEqual(self.ar.sessions_store.load(editor.id).project_id, draft)


class GoalEvidenceTests(Parity2Case):
    def test_passing_goal_criteria_does_not_finish_a_turn_waiting_for_an_answer(self):
        _, page_id, _ = self.load_home_data()
        ctrl, _requests = self.controller([
            {"calls": [("d", "describe_page", {"page_id": page_id})]},
            {"calls": [("g", "update_goal", {
                "criteria": [{"id": "home", "text": "主页已核对", "state": "passed", "evidence": "home"}],
                "status": "complete", "reason": "已核对",
            })]},
            {"calls": [("q", "ask_user", {"questions": [
                {"id": "label", "prompt": "结果名称？", "context": "展示结果",
                 "selection": "single", "options": [], "allow_text": True},
            ]})]},
            "已收到回答。",
        ])
        ctrl.set_builtin("goal")
        self.assertTrue(ctrl.send("核对主页并询问名称")["ok"])
        self.assertEqual(ctrl.wait_idle(), "waiting_question")
        goal = next(card for card in ctrl.cards.values() if card["kind"] == "goal")
        self.assertEqual(goal["status"], "complete")
        self.assertEqual(ctrl.task.state, "waiting_answer")
        self.assertEqual(ctrl.session.task["state"], "waiting_answer")
        self.assertTrue(ctrl.answer_question(ctrl._held_call["card_id"], {"label": "汇总图"})["ok"])
        self.assertEqual(ctrl.wait_idle(), "idle")
        self.assertEqual(ctrl.task.state, "done")

    def test_update_goal_accepts_model_progress_and_preserves_artifacts(self):
        source_id, page_id, view_id = self.load_home_data()
        ctrl, _ = self.controller([
            {"calls": [("d1", "describe_page", {"page_id": page_id})]},
            {"calls": [("g1", "update_goal", {
                "criteria": [
                    {"id": "c1", "text": "已完成检查", "state": "passed", "evidence": "主页已核对"},
                    {"id": "c2", "text": "待核对", "state": "pending"},
                ],
                "status": "continue", "reason": "汇报进度",
            })]},
            {"content": "目标已更新。"},
        ])
        self.assertTrue(ctrl.set_builtin("goal")["ok"])
        ctrl.send("持续核验")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "goal")
        states = {item["id"]: item for item in card["criteria"]}
        self.assertEqual(states["c1"]["state"], "passed")
        self.assertEqual(states["c1"]["evidence"], "主页已核对")
        self.assertEqual(states["c2"]["state"], "pending")
        self.assertTrue(card.get("artifacts"))
        self.assertFalse(any(e.get("code") == "evidence_rejected" for e in ctrl.session.entries))

        # 增量 updates 与完成状态直接生效，不触发条件收窄拒绝或回复降级。
        session2 = self.ar.create_session("目标更新", activate=True)
        ctrl2, _ = self.controller([
            {"calls": [("d1", "describe_page", {"page_id": page_id})]},
            {"calls": [
                ("g1", "update_goal", {
                    "criteria": [
                        {"id": "c1", "text": "主页已核对", "state": "passed", "evidence": "home"},
                        {"id": "c2", "text": "待核对", "state": "pending"},
                    ],
                    "status": "continue", "reason": "首轮汇报",
                }),
                ("g2", "update_goal", {
                    "updates": [{"id": "c2", "state": "passed", "evidence": "已确认"}],
                    "status": "complete", "reason": "全部完成",
                }),
            ]},
            {"content": "全部完成。"},
        ], session_id=session2.id)
        self.assertTrue(ctrl2.set_builtin("goal")["ok"])
        ctrl2.send("核对主页")
        self.assertEqual(ctrl2.wait_idle(5), "idle")
        self.assertEqual(ctrl2.task.state, "done")
        card2 = next(c for c in ctrl2.cards.values() if c["kind"] == "goal")
        self.assertEqual(card2["status"], "complete")
        self.assertEqual([item["state"] for item in card2["criteria"]], ["passed", "passed"])
        self.assertFalse(any(e.get("code") == "evidence_rejected" for e in ctrl2.session.entries))


class AnalysisReplay2DTests(Parity2Case):
    def test_observe_plot_and_measure_replay_crop_regions_and_rotation(self):
        source_id, page_id, view_id = self.load_home_data()
        desc = self.ar.execute_tool("describe_page", {"page_id": page_id})
        revision = desc["revision"]
        baseline = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "stats",
        })
        self.assertTrue(baseline["ok"], baseline)
        baseline_count = baseline["count"]
        self.assertGreater(baseline_count, 4)

        snapshot, array, roles, kind = self.page_axes(page_id)
        # 构造完整三维坐标上的裁剪框与 30° 旋转。
        ordered = []
        axes = list(getattr(snapshot, "axes", ()) or ())
        for index, role in enumerate(roles[:3]):
            values = np.asarray(getattr(axes[index], "values", np.arange(array.shape[index])), dtype=np.float64)
            ordered.append((role, values))
        values = {role: vals for role, vals in ordered}
        if set(values) != {"X", "Y", "E"}:
            self.skipTest("合成主页快照不是三维 X/Y/E")
        def pair(values: np.ndarray, lo: int, hi: int):
            a, b = float(values[lo]), float(values[hi])
            return (a, b) if a <= b else (b, a)

        xb = pair(values["X"], 0, min(2, values["X"].size - 1))
        yb = pair(values["Y"], 0, min(1, values["Y"].size - 1))
        eb = pair(values["E"], 0, values["E"].size - 1)
        box = CropSelection("3d", ("X", "Y", "E"), (xb[0], xb[1], yb[0], yb[1], eb[0], eb[1]))
        updated = self.ar.workspace.update_page_params(page_id, {
            "rotation_deg": 30.0,
            "crop_regions": [box.to_dict()],
        }, recompute=True)
        self.assertTrue(updated.ok, getattr(updated, "message", ""))
        desc2 = self.ar.execute_tool("describe_page", {"page_id": page_id})
        rev2 = desc2["revision"]

        obs = self.ar.execute_tool("observe_plot", {"page_id": page_id, "revision": rev2})
        self.assertTrue(obs["ok"], obs)
        self.assertGreater(obs["bytes"], 1000)
        png = self.ar.take_image(obs["image_id"])
        self.assertTrue(png.startswith(b"\x89PNG"))

        measured = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": rev2, "operation": "stats",
        })
        self.assertTrue(measured["ok"], measured)
        self.assertLess(measured["count"], baseline_count)
        self.assertNotAlmostEqual(measured["total"], baseline["total"], places=3)
        # 图上圈选区域在重放后仍可定位并测量。
        region_measure = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": rev2, "image_id": obs["image_id"],
            "panel": 1, "region": [0.2, 0.2, 0.6, 0.6], "operation": "stats",
        })
        self.assertTrue(region_measure["ok"], region_measure)
        scanned = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": rev2, "operation": "scan",
        })
        self.assertTrue(scanned["ok"], scanned)
        self.assertEqual(scanned["measured"]["frame_count"], 4)

    def test_run_selection_edc_2d_selection_on_axis_integral_page(self):
        source_id, home_page_id, view_id = self.load_home_data()
        source_snapshot, source_array, source_roles, kind = self.page_axes(home_page_id)
        result = self.ar.shell.execute_command(
            "builtin.slicing:slice_three_directions", source_page_id=home_page_id
        )
        self.assertTrue(result.ok, getattr(result, "message", ""))
        entries = list(getattr(result, "result", None) or ())
        target = None
        for item in entries:
            page_id_item = getattr(item, "page_id", None)
            if not page_id_item:
                continue
            candidate = self.ar.workspace.get_page(page_id_item)
            if candidate is None:
                continue
            params = dict(candidate.provenance.get("params") or {})
            if int(params.get("axis_index", -1)) == 2:
                target = candidate
                break
        self.assertIsNotNone(target, "未找到 axis_index=2 的轴积分页")
        target_id = str(target.page_id)

        # 从轴积分页快照读取 X/Y 物理坐标，构造 2D 选区（X/Y 半幅）。
        snap, array, roles, tkind = self.page_axes(target_id)
        self.assertIsNotNone(snap)
        axes = list(getattr(snap, "axes", ()) or ())
        coords = {}
        for index, role in enumerate(roles[:2]):
            coords[role] = np.asarray(getattr(axes[index], "values", np.arange(array.shape[index])), dtype=np.float64)
        if set(coords) != {"X", "Y"}:
            self.skipTest("轴积分页快照不是 X/Y 二维")
        xa, xb2 = float(coords["X"][0]), float(coords["X"][min(2, coords["X"].size - 1)])
        ya, yb2 = float(coords["Y"][0]), float(coords["Y"][min(1, coords["Y"].size - 1)])
        if xa > xb2:
            xa, xb2 = xb2, xa
        if ya > yb2:
            ya, yb2 = yb2, ya
        selection = CropSelection("2d", ("X", "Y"), (xa, xb2, ya, yb2))
        changed = self.ar.workspace.update_page_params(
            target_id,
            {"selections": [{"selection_id": 1, "label": "Z1", "selection": selection.to_dict()}]},
            recompute=False,
        )
        self.assertTrue(changed.ok, getattr(changed, "message", ""))
        # 也可用外壳命令读取不到条目时回退页面参数；显式设置 revision 为空以读取最新。
        preview = self.ar.execute_tool("run_selection_edc", {
            "page_id": target_id, "request_id": "2d-edc-preview",
        })
        self.assertTrue(preview["ok"], preview)
        self.assertIsNone(preview["result_page_id"])
        self.assertEqual(len(preview["curves"]), 1)
        self.assertGreater(preview["curves"][0]["point_count"], 0)
        self.assertEqual(preview["energy"]["unit"], "eV")

        # 与源三维数据在选区范围内的能量积分对照。
        data = np.asarray(source_array, dtype=np.float64)
        if kind == "3d" and sorted(source_roles[:3]) == ["E", "X", "Y"]:
            order = [source_roles.index(role) for role in ("X", "Y", "E")]
            canonical = np.transpose(data, order) if order != [0, 1, 2] else data
        else:
            canonical = data
        if canonical.ndim == 4:
            canonical = canonical[..., 0]
        x_size = coords["X"].size
        y_size = coords["Y"].size
        xs = np.arange(float(coords["X"][0]), float(coords["X"][0]) + x_size * (coords["X"][1] - coords["X"][0] if x_size > 1 else 1), (coords["X"][1] - coords["X"][0]) if x_size > 1 else 1)
        # 直接按轴索引选取与页面选区对应的 X/Y 索引范围（与物理坐标同一网格）。
        x_hi = min(2, canonical.shape[0] - 1)
        y_hi = min(1, canonical.shape[1] - 1)
        expected = np.nansum(canonical[: x_hi + 1, : y_hi + 1, :], axis=(0, 1))

        registered = self.ar.execute_tool("run_selection_edc", {
            "page_id": target_id, "request_id": "2d-edc-register", "register": True,
        })
        self.assertTrue(registered["ok"], registered)
        self.assertTrue(registered["result_page_id"])
        page = self.ar.workspace.get_page(registered["result_page_id"])
        self.assertEqual(page.page_kind, "builtin:edc_curve")
        base_curve = page.provenance["params"]["base_curve"]
        np.testing.assert_allclose(
            np.asarray(base_curve["y_data"], dtype=float), expected, rtol=1e-5
        )
        self.assertEqual(page.provenance["params"].get("source_page_kind"), "axis_integral")


class RichDialogAndHelpersTests(Parity2Case):
    def _slot_factory(self, item_id: str):
        slots = {item.item_id: item for item in self.runtime.extensions.contributions(EXT_UI_SLOTS)}
        return slots[item_id].widget_factory

    def _settings_factory(self):
        pages = {item.page_id: item for item in self.runtime.extensions.contributions(EXT_SETTINGS_PAGES)}
        return pages["builtin.agent:settings"].factory

    def test_dialog_stream_markdown_reasoning_slash_sources_directory_draft_mcp_geometry(self):
        source_id, page_id, view_id = self.load_home_data()
        self.ar.skill_store.save("拟合流程", "在能带上拖点拟合", "1. 读取当前页\n2. 运行拟合")
        dialog = self.ar.open_panel()
        dialog.show()
        self.app.processEvents()
        self.assertEqual(dialog.objectName(), "bandscope_agent_panel")

        # 流式推理/内容：controller 记录推理条目，界面渲染可折叠推理与 Markdown 回复。
        def streaming_transport(settings, body, timeout, on_delta=None):
            if on_delta:
                on_delta("reasoning_content", "先确认页面。")
                on_delta("content", "**结论**：")
            return self.reply(content="**结论**：界面回合完成。")

        dialog.controller.transport = streaming_transport
        sent = dialog.send_message("流式界面测试")
        self.assertTrue(sent.get("ok"), sent)
        self.assertEqual(dialog.controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.app.processEvents()
        kinds = [entry.get("kind") for entry in dialog.controller.session.entries]
        self.assertIn("reasoning", kinds)
        reasoning_folds = dialog.feed.findChildren(QtWidgets.QWidget, "agent_message_reasoning")
        self.assertTrue(reasoning_folds)
        self.assertIsNone(reasoning_folds[0].body)
        reasoning_folds[0].set_open(True)
        fold_body = reasoning_folds[0].findChild(QtWidgets.QTextBrowser, "agent_message_reasoning_body")
        self.assertIsNotNone(fold_body)
        self.assertIn("先确认页面。", fold_body.toPlainText())
        assistant_labels = dialog.feed.findChildren(QtWidgets.QTextBrowser, "agent_message_assistant")
        self.assertTrue(any("界面回合完成。" in label.toPlainText() for label in assistant_labels))

        # 流式增量实时气泡。
        dialog._apply_delta({"kind": "reasoning_content", "text": "中间推理"})
        dialog._apply_delta({"kind": "content", "text": "**流式**内容"})
        self.assertIsNotNone(dialog._live_reasoning_fold)
        self.assertTrue(dialog._live_reasoning_fold.isVisible())
        self.assertIn("中间推理", dialog._live_reasoning_view.source_text())
        self.assertIn("流式", dialog._live_assistant_view.source_text())

        # Skill 斜杠候选：include skills + builtin。
        dialog.input.setPlainText("/拟合")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._suggest_open())
        names = [dialog.suggest.item(i).text() for i in range(dialog.suggest.count())]
        self.assertIn("拟合流程", names)
        self.assertTrue(dialog._choose_suggest(0))
        self.assertEqual(len(dialog.controller.skills), 1)
        self.assertTrue(dialog.chips_row.isVisible())

        dialog.input.setPlainText("/计划")
        cursor = dialog.input.textCursor()
        cursor.movePosition(QtGui.QTextCursor.End)
        dialog.input.setTextCursor(cursor)
        dialog._update_suggest()
        self.assertTrue(dialog._choose_suggest(0))
        self.assertEqual(dialog.controller.builtin, "plan")

        # 数据源气泡与目录选择。
        dialog._refresh_sources()
        self.assertEqual(dialog.source_bubble.text(), "数据源 · 0 ▾")
        menu = dialog._source_menu()
        source = next(action for action in menu.actions() if action.data() == source_id)
        self.assertIn(self.ar.workspace.list_sources()[0].display_name, source.text())
        self.assertFalse(source.isChecked())
        source.trigger()
        self.assertEqual(dialog.source_bubble.text(), "数据源 · 1 ▾")
        self.assertEqual(dialog.selected_sources(), [source_id])
        dialog.toggle_source(source_id, False)
        self.assertEqual(dialog.selected_sources(), [])
        self.assertEqual(self.ar.selected_sources(dialog.controller.session_id), [])
        dialog.toggle_source(source_id, True)
        self.assertEqual(dialog.selected_sources(), [source_id])
        new_dir = self.tmp / "chosen-export"
        new_dir.mkdir(parents=True, exist_ok=True)
        set_dir = dialog.set_directory(str(new_dir))
        self.assertTrue(set_dir.get("ok"), set_dir)
        self.assertEqual(Path(self.ar.export_dir).resolve(), new_dir.resolve())
        bad_dir = dialog.set_directory(str(self.tmp / "does-not-exist"))
        self.assertFalse(bad_dir.get("ok"), bad_dir)
        self.assertEqual(bad_dir.get("error_code"), "invalid_directory")

        # 草稿：按会话保存、切换恢复。
        first_id = dialog.controller.session.id
        dialog.input.setPlainText("第一会话未发送草稿")
        self.app.processEvents()
        self.assertEqual(self.ar.draft_for(first_id), "第一会话未发送草稿")
        second = dialog.new_session(title="草稿第二会话")
        self.assertEqual(dialog.input.toPlainText(), "")
        dialog.input.setPlainText("第二会话草稿")
        self.app.processEvents()
        self.assertEqual(self.ar.draft_for(second.id), "第二会话草稿")
        self.assertTrue(dialog._select_session(first_id))
        self.app.processEvents()
        self.assertEqual(dialog.input.toPlainText(), "第一会话未发送草稿")

        # 外部 MCP 状态面板（本机 QLocalServer，不访问网络）。
        dialog.refresh_mcp_status()
        self.assertIn("未启用", dialog.mcp_status_label.text())
        enabled = dialog.toggle_mcp()
        self.assertTrue(enabled.get("ok"), enabled)
        self.assertIn("已启用", dialog.mcp_status_label.text())
        self.assertIn("停用", dialog.mcp_toggle_button.text())
        state_text, config_text = dialog.external_state()
        self.assertIn("--agent-mcp", config_text)
        self.assertTrue(dialog.copy_mcp_config())
        disabled = dialog.toggle_mcp()
        self.assertTrue(disabled.get("ok"), disabled)
        self.assertIn("未启用", dialog.mcp_status_label.text())

        # 会话右键细项与未读标记。
        captured_menu: List[str] = []

        def fake_exec(menu, _pos):
            captured_menu.extend(action.text() for action in menu.actions())
            return None

        with mock.patch.object(QtWidgets.QMenu, "exec_", fake_exec):
            dialog._session_menu(QtCore.QPoint(0, 0))
        self.assertEqual(captured_menu, ["重命名", "导出…", "归档", "删除"])
        self.ar.mark_unread(first_id)
        dialog.refresh_sessions()
        marked_row = next(dialog.session_list.item(i) for i in range(dialog.session_list.count())
                        if dialog.session_list.item(i).data(QtCore.Qt.UserRole) == first_id)
        self.assertFalse(marked_row.text().startswith("● "))
        self.assertTrue(marked_row.data(QtCore.Qt.UserRole + 1))
        self.ar.clear_unread(first_id)
        dialog.refresh_sessions()

        # 窗口位置记忆与恢复（浮标折叠逻辑已移除）。
        dialog.resize(912, 654)
        dialog.move(120, 110)
        self.app.processEvents()
        saved_size = (dialog.width(), dialog.height())
        dialog._save_geometry()
        self.assertTrue(dialog.geometry_remembered())
        restored = AgentDialog(self.ar)
        self.assertEqual((restored.width(), restored.height()), saved_size)
        restored.close()
        self.assertFalse(hasattr(dialog, "collapse"))
        self.assertFalse(hasattr(dialog, "hide_pet"))
        self.assertFalse(hasattr(dialog, "surface"))
        dialog.hide()
        self.assertFalse(dialog.isVisible())
        dialog.expand()
        self.assertTrue(dialog.isVisible())
        dialog.close()

    def test_pet_breathing_theme_menu_aggregation_and_widget_helpers(self):
        from bandscope.ui import theme
        from bandscope.ui.floating_layer import NON_BLOCKING_WINDOW_PROP

        original_theme = theme.current_theme()
        host = QtWidgets.QMainWindow()
        host.resize(1200, 800)
        host.show()
        self.addCleanup(host.deleteLater)
        pet = AgentPet(host, settings=self.ar.settings)
        try:
            self.assertEqual(pet.objectName(), "bandscope_agent_buoy")
            self.assertEqual(pet.state(), "idle")
            self.assertEqual(pet.text(), "Agent 空闲")
            self.assertEqual(pet.detail_text(), "空闲")
            self.assertFalse(pet.is_animating())
            self.assertAlmostEqual(pet.dot_alpha(), 1.0)
            self.assertFalse(pet.wanted)

            # 悬停微展开：宽度从紧凑胶囊顺滑展宽露出状态细节，收回后还原。
            compact_w = pet.width()
            pet._animate_hover(1.0)
            expanded_w = pet.width()
            self.assertGreater(expanded_w, compact_w)
            pet._animate_hover(0.0)
            self.assertEqual(pet.width(), compact_w)

            # 拖拽比例记忆与双击/复位。
            pet.set_user_ratio((0.25, 0.35))
            self.assertEqual(pet.user_ratio, (0.25, 0.35))
            pet.clear_user_position(animate=False)
            self.assertIsNone(pet.user_ratio)

            # 前缀圆点会被自动剥离，避免双圆点。
            pet.set_agent_state("waiting", "● Agent 待恢复")
            self.assertEqual(pet.text(), "Agent 待恢复")
            self.assertEqual(pet.detail_text(), "待恢复")
            self.assertFalse(pet.is_animating())
            self.assertAlmostEqual(pet.dot_alpha(), 1.0)

            # 仅工作中启用呼吸灯，且只改变圆点透明度。
            pet.set_agent_state("working")
            self.assertTrue(pet.is_animating())
            before_phase = pet.animation_phase()
            for _ in range(10):
                pet._animate_tick()
            self.assertNotEqual(pet.animation_phase(), before_phase)
            self.assertLess(pet.dot_alpha(), 1.0)
            self.assertGreaterEqual(pet.dot_alpha(), 0.28)
            self.assertIsNotNone(pet.property("bandscopeAgentPetPulse"))

            for steady_state in ("idle", "waiting", "unread", "error"):
                pet.set_agent_state(steady_state)
                self.assertFalse(pet.is_animating())
                self.assertAlmostEqual(pet.dot_alpha(), 1.0)

            # 深/浅主题切换自动更新灯色。
            theme.set_theme("dark", notify=False)
            pet._on_theme_changed("dark")
            dark_idle = pet.lamp_color()
            theme.set_theme("light", notify=False)
            pet._on_theme_changed("light")
            light_idle = pet.lamp_color()
            self.assertNotEqual(dark_idle, light_idle)

            # 右键菜单包含展开、复位默认位置与隐藏浮标。
            menu = pet._menu()
            texts = [action.text() for action in menu.actions() if not action.isSeparator()]
            self.assertIn("展开 Agent 窗口", texts)
            self.assertIn("复位默认位置", texts)
            self.assertIn("隐藏浮标", texts)
            self.assertTrue(hasattr(self.ar, "collapse_panel"))

            # 最小化收缩为浮标 + 展开还原 + 忙碌时关闭自动收为浮标 + 空闲关闭不留浮标 + 强制关闭清理浮标。
            dialog = self.ar.open_panel(parent=host, animate=False)
            self.assertIsNotNone(dialog)
            self.assertTrue(bool(dialog.property(NON_BLOCKING_WINDOW_PROP)))
            self.assertTrue(dialog.isVisible())

            buoy = dialog.collapse_to_buoy(animate=True)
            self.assertIsNotNone(buoy)
            self.assertFalse(dialog.isVisible())
            self.assertTrue(buoy.wanted)

            # 再次打开窗口自动收起浮标。
            self.ar.open_panel(parent=host, animate=True)
            self.assertTrue(dialog.isVisible())
            self.assertFalse(buoy.wanted)

            # 后台工作中或等待确认时点击关闭，自动收缩为浮标；右键可隐藏。
            sid = self.ar.active_session_id
            summary = self.ar._summary(sid)
            orig_state = summary.get("state")
            orig_unread = summary.get("unread")
            controller = self.ar._controllers.get(sid)
            orig_ctrl_state = getattr(controller, "state", None) if controller is not None else None
            try:
                if controller is not None:
                    controller.state = "running"
                summary["state"] = "running"
                dialog.close()
                self.assertFalse(dialog.isVisible())
                self.assertTrue(self.ar.buoy.wanted)
                self.assertEqual(self.ar.buoy.state(), "working")

                # 右键菜单隐藏浮标。
                self.ar.buoy._request_hide()
                self.assertFalse(self.ar.buoy.wanted)

                # 空闲态点击关闭不会弹出浮标。
                self.ar.open_panel(parent=host, animate=False)
                if controller is not None:
                    controller.state = "idle"
                summary["state"] = "idle"
                summary["unread"] = False
                dialog.close()
                self.assertFalse(dialog.isVisible())
                self.assertFalse(self.ar.buoy.wanted)

                # 多会话聚合：paused -> waiting("Agent 待恢复")，waiting_background -> working。
                if controller is not None:
                    controller.state = "paused"
                summary["state"] = "paused"
                summary["unread"] = False
                self.assertEqual(self.ar._aggregate_pet_state(), ("waiting", "Agent 待恢复"))
                if controller is not None:
                    controller.state = "waiting_background"
                summary["state"] = "waiting_background"
                self.assertEqual(self.ar._aggregate_pet_state(), ("working", "Agent 工作中"))

                # 宿主退出调用 close_panel 时即使后台忙碌也必须强制关闭并销毁浮标。
                self.ar.open_panel(parent=host, animate=False)
                self.ar.close_panel()
                self.assertIsNone(self.ar.buoy)
            finally:
                if controller is not None and orig_ctrl_state is not None:
                    controller.state = orig_ctrl_state
                summary["state"] = orig_state
                summary["unread"] = orig_unread
        finally:
            pet.dispose()
            theme.set_theme(original_theme, notify=False)

        # 获得焦点后滚动页面也不能更改模型、授权或数字设置。
        combo = WheelLockedComboBox()
        combo.addItems(["a", "b"])
        spin = WheelLockedSpinBox()
        spin.setRange(0, 10)
        ignored = []
        fake_event = type("FakeWheel", (), {"ignore": lambda self: ignored.append(True)})()
        for focused in (False, True):
            for control in (combo, spin):
                with mock.patch.object(control, "hasFocus", return_value=focused):
                    control.wheelEvent(fake_event)
        self.assertEqual(len(ignored), 4)

        # 宽度辅助与流式布局。
        font = QtGui.QFont()
        elided = fit_text_width("BandScope Agent 很长的文本需要省略", 60, font)
        self.assertLessEqual(len(elided), len("BandScope Agent 很长的文本需要省略"))
        self.assertIn("…", elided)
        host = QtWidgets.QWidget()
        layout = FlowLayout(host)
        for text in ("一", "二", "三", "四"):
            layout.addWidget(QtWidgets.QLabel(text, host))
        self.assertGreater(layout.heightForWidth(40), layout.heightForWidth(400))
        self.assertTrue(isinstance(PromptEdit(), QtWidgets.QPlainTextEdit))

    def test_settings_online_model_list_button_and_wheel_locked_limits(self):
        page = self._settings_factory()(None, self.ctx)
        page.refresh_providers()
        page.add_provider()
        page.name_edit.setText("本地服务")
        page.endpoint_edit.setText("http://localhost")
        page.model_edit.setText("")
        page.key_edit.setText("sk-local-test-key-123456")
        page.save_provider()
        provider = self.provider_store.providers[0]
        button = page.findChild(QtWidgets.QPushButton, "bandscope_agent_provider_fetch_models")
        self.assertIsNotNone(button)
        self.assertEqual(page.context_spin.__class__.__name__, "WheelLockedSpinBox")
        page.fetcher = lambda key, endpoint: ["model-a", "model-b"]
        page.provider_list.setCurrentRow(0)
        page._provider_selected(0)
        button.click()
        deadline = time.time() + 2.0
        while time.time() < deadline and not self.ar.config.models.get(provider.id):
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(self.ar.config.models.get(provider.id), ["model-a", "model-b"])
        self.assertIn("已读取 2 个模型", page.provider_status.text())
        combo_items = [page.model_combo.itemText(i) for i in range(page.model_combo.count())]
        self.assertEqual(combo_items, ["model-a", "model-b"])
        page.model_combo.setCurrentIndex(1)
        self.assertEqual(page.model_edit.text(), "model-b")
        page.save_provider()
        self.assertEqual(self.ar.config.models.get(provider.id), ["model-a", "model-b"])
        self.assertEqual(self.provider_store.providers[0].model, "model-b")
        completer = page.model_edit.completer()
        self.assertIsNotNone(completer)
        completion_model = completer.model()
        values = (completion_model.stringList() if hasattr(completion_model, "stringList")
                  else [completion_model.index(i, 0).data() for i in range(completion_model.rowCount())])
        self.assertIn("model-a", values)

        # 未保存的新服务获取到的模型列表，保存后应转移至 config.models 且保留选中新服务。
        page.add_provider()
        page.name_edit.setText("草稿服务")
        page.endpoint_edit.setText("http://127.0.0.1")
        page.key_edit.setText("sk-draft-test-key-123456")
        page.fetcher = lambda key, endpoint: ["draft-1", "draft-2"]
        button.click()
        deadline = time.time() + 2.0
        while time.time() < deadline and not page._fetched_models:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertEqual(page._fetched_models, ["draft-1", "draft-2"])
        self.assertEqual([page.model_combo.itemText(i) for i in range(page.model_combo.count())],
                         ["draft-1", "draft-2"])
        page.model_combo.setCurrentIndex(1)
        page.save_provider()
        self.assertEqual(len(self.provider_store.providers), 2)
        draft_provider = self.provider_store.providers[1]
        self.assertEqual(draft_provider.model, "draft-2")
        self.assertEqual(self.ar.config.models.get(draft_provider.id), ["draft-1", "draft-2"])
        self.assertEqual(page.provider_list.currentRow(), 1)
        # 修改接口地址后保存应清空旧模型缓存。
        page.endpoint_edit.setText("http://localhost:8080")
        page.save_provider()
        self.assertNotIn(draft_provider.id, self.ar.config.models)
        page.provider_list.setCurrentRow(0)
        page._provider_selected(0)

        def failing(key, endpoint):
            raise Rejected("invalid_service")

        page.fetcher = failing
        page._load_models()
        deadline = time.time() + 2.0
        while time.time() < deadline and "读取" in page.provider_status.text():
            self.app.processEvents()
            time.sleep(0.01)
        self.assertNotIn("正在读取", page.provider_status.text())
        self.assertTrue("无效" in page.provider_status.text() or "失败" in page.provider_status.text(),
                        page.provider_status.text())


class PluginResultAndActionParityTests(Parity2Case):
    def test_source_less_target_roundtrip_and_bound_mcp(self):
        source, active, _ = self.load_home_data()
        session = self.ar.active_session()
        self.ar.toggle_source(session.id, source, False)
        params = {"base_curve": {"x_data": [0, 1, 2], "y_data": [33, 22, 11], "xlabel": "eV"}}
        def create_curve():
            row = self.ar.workspace.create_page("builtin:generic_curve", params=params,
                                                open_view=False, activate=False)
            self.assertTrue(row.ok, row)
            return row.page_id

        page, other = create_curve(), create_curve()
        self.assertFalse(self.ar.set_session_target(session.id, source, page)["ok"])
        self.assertFalse(self.ar.set_session_target(session.id, "", active)["ok"])
        self.assertTrue(self.ar.set_session_target(session.id, "", page)["ok"])
        self.assertEqual(self.ar.selected_sources(session.id), [])
        self.ar.sessions_store.save(session)
        restored = self.ar.sessions_store.load(session.id)
        self.assertEqual(restored.target["source_id"], "")
        binding = self.ar.session_binding(restored)
        self.assertTrue(binding.matches("", page))
        pair = self.ar.pair_mcp_session("source-less")
        self.assertEqual(pair.pages, frozenset({page}))
        self.assertEqual(pair.sources, frozenset())
        got = pair.call("measure", dict(operation="stats"))
        self.assertTrue(got["ok"], got)
        self.assertEqual((got["page_id"], got["count"], got["total"]), (page, 3, 66))
        for hidden in (other, active):
            denied = pair.call("describe_page", dict(page_id=hidden))
            self.assertEqual(denied["error_code"], "not_authorized", denied)
        listing = pair.call("get_workspace", {})
        self.assertEqual([p["page_id"] for p in listing["pages"]], [page])
        self.assertIsNone(listing["active_page"])
        self.assertTrue(self.ar.set_session_target(session.id, "", other)["ok"])
        self.assertFalse(pair.active)

    def test_plugin_specific_fields_and_all_discovery_paths(self):
        from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
        from bandscope.contracts.plugin import BandScopePlugin
        from bandscope.contracts.services import EXT_AGENT_TOOLS
        from bandscope.kernel.manifest import validate_manifest_payload

        source, page, _ = self.load_home_data()
        self.ar.toggle_source(self.ar.active_session_id, source, True)
        ids = ("probe_e:internal", "probe_e:hidden", "probe_e:wrong_kind")
        seen = []
        manifest = validate_manifest_payload({
            "manifest_version": 2, "api_version": "2.0", "id": "probe_e", "name": "scope",
            "version": "1.0.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "contributes": {"agent_tools": list(ids)},
            "action_access": {"version": 1, "actions": {ids[0]: "internal", ids[2]: "external"}},
        })
        self.assertTrue(manifest.ok, manifest.message)

        class Probe(BandScopePlugin):
            def activate(self, ctx):
                for name in ids:
                    ctx.contribute(EXT_AGENT_TOOLS, AgentToolContribution(
                        tool_id=name, title="读取帧编号", description_plain="回读标识",
                        parameters_schema={"type": "object", "properties": {"image_id": {"type": "string"}},
                                           "required": ["image_id"]},
                        applicable_page_kinds=("probe_e:other",) if name == ids[2] else None,
                        op_class=AuthorizationClass.SENSITIVE,
                        handler=lambda args: seen.append(args["image_id"]) or {"ok": True}))

        self.runtime.activate_plugin_object(Probe(), plugin_id="probe_e", version="1.0.0",
                                            manifest=manifest.manifest)
        pair = self.ar.pair_mcp_session("client")
        internal = self.ar.execute_tool
        for call, allowed in ((internal, {ids[0], ids[2]}), (pair.call, {ids[2]})):
            names = set(call("describe_page", {"page_id": page})["available_actions"])
            controls = call("inspect_controls", dict(page_id=page, section="widgets"))["controls"]
            self.assertEqual(names.intersection(ids), allowed)
            self.assertEqual({row["id"][5:] for row in controls}.intersection(ids), allowed)
            for summary in (True, False):
                rows = call("list_plugin_actions", {"summary": summary})["tools"]
                self.assertEqual({row["tool_id"] for row in rows}.intersection(ids), allowed)
                self.assertTrue(all(("parameters_schema" in row) != summary for row in rows))
            for tool_id in set(ids) - allowed:
                args = dict(tool_id=tool_id, params={"image_id": "x"}, request_id="blocked")
                self.assertFalse(call("describe_plugin_action", {"tool_id": tool_id})["ok"])
                self.assertFalse(call("run_plugin_action", args)["ok"])
                self.assertFalse(call(tool_id, args["params"])["ok"])
                self.assertFalse(call("operate_control", dict(page_id=page, control_id="tool:" + tool_id,
                                                             value='{"image_id":"x"}', request_id="deny"))["ok"])
        self.assertEqual(internal(ids[2], {"image_id": "x"})["error_code"], "unsupported_page_kind")
        args = dict(tool_id=ids[0], params={"image_id": "x"}, request_id="apply")
        self.assertTrue(internal("run_plugin_action", args)["ok"])
        self.assertTrue(internal("run_plugin_action", args)["ok"])
        self.assertEqual(seen, ["x"])
        access = self.runtime.active_instance("builtin.shell").context.get_service("kernel.action_access")
        access.restrict("probe_e", ids[0], "manual")
        self.assertEqual(internal("run_plugin_action", args)["error_code"], "not_authorized")
        self.assertEqual(seen, ["x"])
        self.assertEqual(internal("describe_plugin_action", {"tool_id": "unknown"})["error_code"], "not_found")
        self.assertFalse(internal("inspect_plugin_contracts", {"topic": "absent_fragment_xyz"})["matched"])

    def test_canvas_tool_scope_checked_before_cached_retry(self):
        from bandscope.contracts.services import EXT_CANVAS_TOOLS
        source, page, _ = self.load_home_data()
        self.ar.toggle_source(self.ar.active_session_id, source, True)
        access = self.runtime.active_instance("builtin.shell").context.get_service("kernel.action_access")
        entries = self.runtime.extensions.records(EXT_CANVAS_TOOLS)
        record = next(r for r in entries if self.ar._allows_action(r.item, "external"))
        name = "canvas_tool:" + record.item.tool_id
        pair = self.ar.pair_mcp_session("external")
        def menu(call):
            return {row["id"] for row in call("inspect_controls", dict(page_id=page, section="canvas"))["controls"]}

        self.assertIn(name, menu(pair.call))
        args = dict(page_id=page, control_id=name, value="click", request_id="activate")
        with mock.patch.object(self.ar, "canvas", mock.Mock(wraps=self.ar.canvas)) as canvas:
            canvas.activate_tool.return_value = True
            self.assertTrue(pair.call("operate_control", args)["ok"])
            access.restrict(record.owner_plugin_id, record.item.tool_id, "internal")
            self.assertNotIn(name, menu(pair.call))
            self.assertIn(name, menu(self.ar.execute_tool))
            self.assertFalse(pair.call("operate_control", args)["ok"])
            self.assertFalse(pair.call("operate_control", dict(args, request_id="again"))["ok"])
            canvas.activate_tool.assert_called_once()

    def test_generic_result_page_observe_measure_and_ext_agent_tools_actions(self):
        source_id, page_id, view_id = self.load_home_data()
        desc = self.ar.execute_tool("describe_page", {"page_id": page_id})
        revision = desc["revision"]
        mapped = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "map", "axis": "E",
        })
        self.assertTrue(mapped["ok"], mapped)
        committed = self.ar.execute_tool("commit_result", {
            "result_id": mapped["result_id"], "revision": revision,
            "artifact": "slice_xy", "criterion": "核对投影范围", "request_id": "result-page-parity-1",
        })
        self.assertTrue(committed["ok"], committed)
        result_page_id = committed["result_page_id"]
        observed = self.ar.execute_tool("observe_plot", {"page_id": result_page_id})
        self.assertTrue(observed["ok"], observed)
        self.assertGreater(observed["bytes"], 1000)
        self.assertIn("shape", observed)
        self.assertEqual(len(observed["shape"]), 2)
        measured = self.ar.execute_tool("measure", {
            "page_id": result_page_id, "operation": "stats",
        })
        self.assertTrue(measured["ok"], measured)
        self.assertGreater(measured["count"], 0)

        # 旧 API 6/7 插件动作的 2.0 等价：经 ext.agent_tools 列出/描述/执行（命令与 handler 两类）。
        listing = self.ar.execute_tool("list_plugin_actions", {})
        self.assertTrue(listing["ok"], listing)
        tool_ids = {item["tool_id"] for item in listing["tools"]}
        self.assertIn("builtin.crop_selection:list_selections", tool_ids)
        self.assertIn("builtin.agent:list_sessions", tool_ids)
        described_cmd = self.ar.execute_tool("describe_plugin_action", {
            "tool_id": "builtin.crop_selection:list_selections",
        })
        self.assertTrue(described_cmd["ok"], described_cmd)
        self.assertEqual(described_cmd["tool"]["command_id"], "builtin.crop_selection:list_selections")
        ran_cmd = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.crop_selection:list_selections", "params": {"view_id": view_id},
            "request_id": "plugin-action-cmd-1",
        })
        self.assertTrue(ran_cmd["ok"], ran_cmd)
        self.assertIn("result", ran_cmd)
        ran_handler = self.ar.execute_tool("run_plugin_action", {
            "tool_id": "builtin.agent:list_sessions", "params": {},
            "request_id": "plugin-action-handler-1",
        })
        self.assertTrue(ran_handler["ok"], ran_handler)
        self.assertTrue(ran_handler.get("sessions"))

        # 缺失插件占位页在智能体目录中标记为只读占位提供者。
        page_types = self.ar.execute_tool("list_page_types", {})
        self.assertTrue(page_types["ok"], page_types)
        self.assertIn("builtin:home", page_types["page_kinds"])

    def test_missing_plugin_placeholder_page_is_readonly_for_agent_tools(self):
        recipe_path = self.tmp / "missing.bsview.json"
        document = {
            "format": "bandscope.view",
            "schema_version": 8,
            "app_version": "2.0.0",
            "pages": [{
                "page_id": "missing-page-1", "parent_page_id": None,
                "page_kind": "probe:missing_custom", "owner_plugin_id": "probe.missing_owner",
                "plugin_version": "1.2.3", "plugin_schema_version": 2,
                "title": "缺失插件页",
                "display_state": {"zoom": 2.5},
                "payload": {"alpha": 1, "nested": {"note": "保留"}},
                "provenance": {"origin": "synthetic"},
            }],
            "sources": [],
            "views": [{
                "view_id": "saved-view-1", "slot_index": 0, "view_state": "bound",
                "page_id": "missing-page-1", "source_id": None,
                "is_focused": True, "is_zoomed": False,
            }],
            "extra": {"target_page_id": "missing-page-1"},
        }
        recipe_path.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
        loaded = self.ar.shell.execute_command("builtin.persistence:load_recipe", source_path=str(recipe_path))
        self.assertTrue(loaded.ok, getattr(loaded, "message", ""))
        pages = [page for page in self.ar.workspace.list_pages() if page.page_kind == "probe:missing_custom"]
        self.assertTrue(pages)
        page = pages[0]
        described = self.ar.execute_tool("describe_page", {"page_id": page.page_id})
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["kind"], "probe:missing_custom")
        self.assertFalse(described["snapshot"].get("available", False) is True)
        page_types = self.ar.execute_tool("list_page_types", {})
        placeholder_providers = [item for item in page_types.get("providers", [])
                                 if item.get("page_kind") == "probe:missing_custom"]
        self.assertTrue(placeholder_providers)
        self.assertTrue(placeholder_providers[0].get("is_missing_plugin_placeholder"))
        inspected = self.ar.execute_tool("inspect_controls", {"page_id": page.page_id})
        self.assertTrue(inspected["ok"], inspected)
        self.assertTrue(inspected.get("readonly_placeholder"))
        param_controls = [item for item in inspected["controls"] if item["id"].startswith("param:")]
        self.assertTrue(param_controls)
        self.assertTrue(all(item.get("editable") is False for item in param_controls))
        denied = self.ar.execute_tool("operate_control", {
            "page_id": page.page_id, "control_id": "param:alpha", "value": "2",
            "request_id": "placeholder-edit-1",
        })
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "not_authorized")


if __name__ == "__main__":
    unittest.main(verbosity=2)




