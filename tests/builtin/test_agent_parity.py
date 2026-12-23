# -*- coding: utf-8 -*-
"""R9B-AgentParity：旧 Agent 能力迁入 builtin.agent 的等价测试覆盖。

覆盖：
- 专用分析与观察工具（observe_plot / measure / preview / commit_result /
  inspect_controls / operate_control / run_selection_edc）经冻结契约落地；
- 聊天回合编排（模式切换、批处理、提问卡、计划卡、目标卡、权限卡、Skill 卡、
  停止/重试、工具历史）；
- 富界面（左会话列表、右工具历史、模式切换在发送框上方、设置页并入设置窗口、
  灯珠五态、会话导出）；
- 旧 `agent/tasks.py` 与 `app/agent_memory.py` 的等价覆盖。

测试纪律：合成数据 + 临时目录 + 离屏；所有提供者存储与 Skill 根目录均为临时隔离，
不读取真实凭据管理器、注册表或已安装插件；模型请求使用确定性离线替身 transport，
不冒充真实模型。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5 import QtCore, QtWidgets

from bandscope.contracts.agent import AuthorizationClass, AuthorizationLevel
from bandscope.contracts.services import EXT_SETTINGS_PAGES, EXT_UI_SLOTS
from bandscope.kernel.lifecycle import KernelRuntime

from bandscope.builtin.agent.config import AgentConfig
from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.tools import TOOLS, Rejected, is_write, toolset
from bandscope.builtin.agent.skills import SkillStore
from bandscope.builtin.agent.export_dialog import ExportDialog
from bandscope.builtin.agent.tasks import (
    CANCELLED,
    FAILED,
    RUNNING,
    SUCCEEDED,
    TIMED_OUT,
    TaskRegistry,
)
from bandscope.builtin.agent.memory import TaskMemory, remember, stale

from tests.builtin.test_agent_support import PROBE_ENTRY, probe_manifest, probe_entry_source, write_probe_project, write_synthetic_npz


def ensure_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class FakeProviderStore:
    """隔离的提供者存储替身：不触碰 Windows 凭据管理器。"""

    def __init__(self) -> None:
        self.providers: List[Any] = []
        self.active: Optional[str] = None
        self.saved: List[Any] = []
        self.deleted: List[str] = []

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
        self.deleted.append(provider_id)
        self.providers = [item for item in self.providers if item.id != provider_id]
        if self.active == provider_id:
            self.active = self.providers[0].id if self.providers else None


class AgentParityCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-agent-parity-")
        self.tmp = Path(self._tmp.name)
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
        self.service = self.runtime.services.lookup("core.agent")
        self.export_dir = self.tmp / "exports"
        self.export_dir.mkdir(parents=True, exist_ok=True)
        self.ar.export_dir = self.export_dir
        self.provider_store = FakeProviderStore()
        self.ar.set_provider_store(self.provider_store)
        self.ar.config.model_fetcher = lambda key, endpoint: []
        self.ar.skill_store = SkillStore(root=self.tmp / "skills")
        self.ar.set_authorization_level("auto")
        # 离线确定性 transport 测试不需要真实密钥/网络，但不伪造真实模型调用。
        self.ar.config.set_unsaved(
            Provider("0" * 16, "offline-stand-in", "http://localhost", "deepseek-flash", "")
        )

    def tearDown(self) -> None:
        try:
            self.runtime.shutdown()
        except Exception:
            pass
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
        self._tmp.cleanup()

    # ------------------------------------------------------------------ 辅助
    @staticmethod
    def reply(content: str = "", calls: Optional[List[Tuple[str, str, Dict[str, Any]]]] = None) -> Dict[str, Any]:
        message: Dict[str, Any] = {"role": "assistant", "content": content}
        finish = "stop"
        if calls:
            message["tool_calls"] = [
                {
                    "id": call_id,
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                }
                for call_id, name, args in calls
            ]
            finish = "tool_calls"
        return {
            "choices": [{"message": message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
        }

    def scripted(self, steps: List[Any]):
        """确定性离线 transport：按请求次数返回预设响应，并记录每次请求体。"""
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

    def controller(self, steps: Optional[List[Any]] = None):
        ctrl = self.ar.controller()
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
            "builtin:home",
            source_id=source_id,
            title="主页",
            params=dict(params if params is not None else {"probe_value": 1}),
            open_view=True,
            activate=True,
        )
        self.assertTrue(created.ok, created.to_dict())
        for _ in range(4):
            self.app.processEvents()
        return source_id, str(created.page_id), str(created.view_id)

    def settings_factory(self):
        pages = {
            item.page_id: item for item in self.runtime.extensions.contributions(EXT_SETTINGS_PAGES)
        }
        return pages["builtin.agent:settings"].factory

    def slot_factory(self, item_id: str):
        slots = {
            item.item_id: item for item in self.runtime.extensions.contributions(EXT_UI_SLOTS)
        }
        return slots[item_id].widget_factory


class ToolCatalogAndModeTests(AgentParityCase):
    def test_migrated_tool_schemas_write_classification_and_mode_toolsets(self):
        expected = {
            "observe_plot", "measure", "preview", "commit_result",
            "inspect_controls", "operate_control", "run_selection_edc",
        }
        for name in expected:
            self.assertIn(name, TOOLS, name)
            self.assertIn(name, self.ar.catalog(), name)
            self.assertIn(name, self.ar.catalog_for_mcp(), name)
        # 校验基本 schema/参数拒绝。
        for bad in (
            ("measure", {}),
            ("measure", {"operation": "stats", "axis": "E"}),
            ("measure", {"operation": "scan", "border": 1}),
            ("preview", {}),
            ("commit_result", {"result_id": "r"}),
            ("inspect_controls", {"section": "bad"}),
            ("operate_control", {"control_id": "param:x"}),
            ("run_selection_edc", {}),
        ):
            result = self.ar.execute_tool(bad[0], bad[1])
            self.assertFalse(result["ok"], bad)
            self.assertEqual(result["error_code"], "invalid_arguments", (bad, result))

        self.assertTrue(is_write("operate_control", {"control_id": "param:x"}))
        self.assertTrue(is_write("commit_result", {}))
        self.assertFalse(is_write("measure", {"operation": "stats"}))
        self.assertFalse(is_write("run_selection_edc", {"register": False}))
        self.assertTrue(is_write("run_selection_edc", {"register": True}))

        analysis = toolset("analysis")
        authoring = toolset("authoring")
        for name in expected:
            self.assertIn(name, analysis, name)
        self.assertIn("write_project_file", authoring)
        self.assertNotIn("measure", authoring)
        plan_analysis = toolset("analysis", "plan")
        self.assertIn("measure", plan_analysis)
        self.assertIn("inspect_controls", plan_analysis)
        self.assertNotIn("operate_control", plan_analysis)
        self.assertNotIn("commit_result", plan_analysis)

    def test_mode_switch_changes_prompt_toolset_and_persists(self):
        ctrl, requests = self.controller([
            {"content": "分析完成。"},
            {"content": "制作完成。"},
        ])
        result = ctrl.send("看看数据", wait=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(ctrl.state, "idle")
        system = requests[0]["messages"][0]["content"]
        self.assertIn("处理分析（analysis）", system)
        self.assertIn("空白视图", system)
        offered = {item["function"]["name"] for item in requests[0]["tools"]}
        self.assertIn("measure", offered)
        self.assertIn("preview", offered)
        self.assertIn("inspect_controls", offered)
        self.assertIn("operate_control", offered)
        self.assertIn("run_selection_edc", offered)
        self.assertNotIn("write_project_file", offered)
        # 离线替身不是支持图像的官方接收方：Turn 按旧实现移除 observe_plot（工具本身仍在词汇表）。
        self.assertIn("observe_plot", toolset("analysis"))
        self.assertNotIn("observe_plot", offered)

        switched = ctrl.set_work_mode("authoring")
        self.assertTrue(switched["ok"])
        self.assertEqual(ctrl.session.work_mode, "authoring")
        result = ctrl.send("做一个 2D/3D 交互插件", wait=True)
        self.assertTrue(result["ok"], result)
        system = requests[1]["messages"][0]["content"]
        self.assertIn("插件制作（authoring）", system)
        self.assertIn("inspect_plugin_contracts", system)
        offered = {item["function"]["name"] for item in requests[1]["tools"]}
        self.assertIn("write_project_file", offered)
        self.assertIn("load_project", offered)
        self.assertNotIn("measure", offered)
        # 模式写回会话文件，重新加载仍为 authoring。
        reloaded = self.ar.sessions_store.load(ctrl.session.id)
        self.assertIsNotNone(reloaded)
        self.assertEqual(reloaded.work_mode, "authoring")

    def test_three_level_authorization_has_no_per_action_switches(self):
        for level in ("ask", "auto", "always"):
            self.assertTrue(self.ar.set_authorization_level(level)["ok"])
            self.assertEqual(self.service.authorization_level(), level)
        page = self.settings_factory()(None, self.ctx)
        combos = page.findChildren(QtWidgets.QComboBox)
        named = [c for c in combos if c.objectName() == "bandscope_agent_authorization_level"]
        self.assertEqual(len(named), 1)
        # 设置页不提供按动作的授权开关：授权页只有三档下拉与回滚按钮。
        self.assertFalse(any("allow_" in child.objectName() or "per_action" in child.objectName()
                             for child in page.findChildren(QtWidgets.QWidget)))
        combo = named[0]
        self.assertEqual([combo.itemData(i) for i in range(combo.count())], ["ask", "auto", "always"])
        combo.setCurrentIndex(combo.findData("always"))
        self.assertEqual(self.ar.auth.level_value(), "always")


class ChatOrchestrationTests(AgentParityCase):
    def test_turn_orchestration_session_persistence_tool_history_and_stop_retry(self):
        ctrl, requests = self.controller([
            {"calls": [("c1", "get_workspace", {})]},
            {"content": "已查看工作区。"},
        ])
        first = ctrl.send("查看工作区", wait=True)
        self.assertTrue(first["ok"], first)
        self.assertEqual(ctrl.state, "idle")
        self.assertEqual(len(requests), 2)
        kinds = [entry.get("kind") for entry in ctrl.session.entries]
        self.assertEqual(kinds, ["user", "tool", "assistant"])
        tool_entry = ctrl.session.entries[1]
        self.assertEqual(tool_entry["name"], "get_workspace")
        self.assertTrue(tool_entry["result"]["ok"])
        self.assertTrue(tool_entry["call_id"])
        self.assertEqual(ctrl.session.entries[2]["text"], "已查看工作区。")
        state = ctrl.describe_state()
        self.assertEqual(len(state["tool_history"]), 1)
        self.assertEqual(state["tool_history"][0]["name"], "get_workspace")
        # 用量与回合观察写入会话并持久化。
        self.assertGreater(ctrl.session.tokens, 0)
        self.assertGreater(ctrl.session.context_tokens, 0)
        self.assertEqual(len(ctrl.session.turns), 1)
        report = ctrl.session.turns[0]
        self.assertEqual(report["model"], "deepseek-flash")
        self.assertIn("tools", report)
        self.assertIn("measure", report["tools"])
        reloaded = self.ar.sessions_store.load(ctrl.session.id)
        self.assertEqual(len(reloaded.entries), 3)
        self.assertEqual([m["role"] for m in reloaded.messages], ["user", "assistant", "tool", "assistant"])
        # 多会话并行：新会话有独立控制器与条目。
        other = self.ar.create_session("第二个会话", work_mode="authoring", activate=True)
        other_ctrl = self.ar.controller(other.id)
        self.assertIsNot(other_ctrl, ctrl)
        self.assertEqual(other_ctrl.session.entries, [])
        self.assertEqual(len(self.ar.list_sessions_summary()), 2)
        self.assertEqual(self.ar.switch_session(ctrl.session.id)["ok"], True)

        # 停止等待中的提问：卡片取消、记录通知、不遗留悬挂工具调用。
        ctrl.transport, _ = self.scripted([
            {"calls": [("q1", "ask_user", {
                "questions": [{"id": "q1", "prompt": "选哪个？", "context": "测试", "selection": "single",
                               "options": [{"id": "a", "label": "A", "reason": "r", "recommended": True},
                                           {"id": "b", "label": "B", "reason": "r2", "recommended": False}],
                               "allow_text": False}]})]},
        ])
        ctrl.send("提问")
        self.assertEqual(ctrl.wait_idle(5), "waiting_question")
        stopped = ctrl.stop()
        self.assertTrue(stopped["ok"])
        self.assertEqual(ctrl.state, "idle")
        self.assertTrue(all(card["status"] != "open" for card in ctrl.cards.values()))
        self.assertIn("已停止", ctrl.session.entries[-1]["text"])
        self.assertEqual(ctrl.describe_state()["open_cards"], [])
        # error 后允许用户重试同一会话。
        ctrl.transport, _ = self.scripted([{"content": ""}])
        ctrl.send("触发空回复")
        self.assertEqual(ctrl.wait_idle(5), "error")
        self.assertTrue(any(e.get("kind") == "notice" for e in ctrl.session.entries))
        ctrl.transport, _ = self.scripted([{"content": "重试成功。"}])
        self.assertTrue(ctrl.send("重试", wait=True)["ok"])
        self.assertEqual(ctrl.state, "idle")
        self.assertEqual(ctrl.session.entries[-1]["text"], "重试成功。")

    @staticmethod
    def plan_offer(goal):
        return {"calls": [("p1", "present_plan", {
            "goal": goal, "deliverables": [goal], "scope": "当前会话", "excluded": [],
            "choices": [], "assumptions": [], "steps": [{"id": "s1", "text": goal, "milestone": True}],
            "changes": [goal], "verification": "核对工具回执",
        })]}

    def test_execute_plan_continues_authoring_in_same_turn(self):
        pid = "probe.planned"
        goal = "创建置零插件工程"
        ctrl, requests = self.controller([
            self.plan_offer(goal),
            {"calls": [
                ("write", "write_project_file", {
                    "project_id": pid, "path": "plugin.json", "baseline": "", "request_id": "create",
                    "content": json.dumps(probe_manifest(pid)),
                }),
            ]},
            "已写入清单。",
        ])
        ctrl.set_work_mode("authoring")
        ctrl.set_builtin("plan")
        ctrl.send("做一个插件")
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")
        task_id = ctrl.task.id
        card = next(c for c in ctrl.cards.values() if c["kind"] == "plan")
        self.assertNotIn("write_project_file", {t["function"]["name"] for t in requests[0]["tools"]})
        self.assertTrue(ctrl.plan_action(card["card_id"], 1, "execute")["ok"])
        self.assertEqual(ctrl.wait_idle(5), "idle", ctrl.last_error)
        self.assertIsNone(ctrl.builtin)
        self.assertIsNone(ctrl.session.task["builtin"])
        self.assertEqual(ctrl.task.id, task_id)
        self.assertEqual(ctrl.task.goal, goal)
        self.assertEqual(ctrl.task.steps, card["plan"]["steps"])
        self.assertEqual(len(requests), 3)
        execution = requests[1]
        offered = {t["function"]["name"] for t in execution["tools"]}
        self.assertTrue({"write_project_file", "edit_project_file"} <= offered)
        self.assertNotIn("check_requirements", offered)
        self.assertNotIn("present_plan", offered)
        self.assertNotIn("必须先调用 present_plan", execution["messages"][0]["content"])
        self.assertIn(goal, execution["messages"][0]["content"])
        self.assertTrue(json.loads(execution["messages"][-1]["content"])["approved"])
        self.assertTrue((self.ar.projects.project_dir(pid) / "plugin.json").is_file())
        self.assertEqual([e["name"] for e in ctrl.session.entries if e["kind"] == "tool"],
                         ["present_plan", "write_project_file"])
        self.assertEqual(len(ctrl.session.turns), 1)
        report = ctrl.session.turns[0]
        self.assertEqual(report["tools"], sorted(offered))
        self.assertEqual(len(report["requests"]), 3)
        self.assertEqual(report["tokens"], 3 * 28)
        self.assertTrue(execution["messages"][0]["content"].startswith(report["instruction"]))
        self.assertIn(report["prompt_fingerprint"], ctrl.session.prompts)

    def test_plan_to_goal_restores_analysis_tools_but_still_checks_permission(self):
        self.ar.set_authorization_level("ask")
        self.ar.confirm_callback = None
        goal = "新建空白视图"
        ctrl, requests = self.controller([
            self.plan_offer(goal),
            {"calls": [
                ("view", "manage_view", {"action": "new_blank", "request_id": "planned-view"}),
            ]},
            "未获得授权。",
        ])
        ctrl.set_builtin("plan")
        ctrl.send(goal)
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "plan")
        self.assertTrue(ctrl.plan_action(card["card_id"], 1, "goal")["ok"])
        self.assertEqual(ctrl.wait_idle(5), "waiting_permission", ctrl.last_error)
        self.assertEqual(ctrl.builtin, "goal")
        self.assertEqual(ctrl.session.task["builtin"], "goal")
        self.assertIn("目标模式（goal）", requests[1]["messages"][0]["content"])
        self.assertNotIn("manage_view", {t["function"]["name"] for t in requests[0]["tools"]})
        offered = {t["function"]["name"] for t in requests[1]["tools"]}
        self.assertIn("manage_view", offered)
        self.assertNotIn("present_plan", offered)
        self.assertNotIn("write_project_file", offered)
        self.assertNotIn("observe_plot", offered)
        permission = next(c for c in ctrl.cards.values() if c["kind"] == "permission")
        self.assertEqual(permission["tool"], "manage_view")
        ctrl.decline_permission(permission["card_id"])
        self.assertEqual(ctrl.wait_idle(5), "idle")

    def test_exit_plan_stops_without_execution(self):
        ctrl, requests = self.controller([self.plan_offer("新建空白视图")])
        ctrl.set_builtin("plan")
        ctrl.send("制定计划")
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "plan")
        self.assertTrue(ctrl.plan_action(card["card_id"], 1, "exit")["ok"])
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertFalse(ctrl.plan_pending)
        self.assertIsNone(ctrl.builtin)
        self.assertFalse(ctrl.plan_action(card["card_id"], 1, "execute")["ok"])
        self.assertEqual(len(requests), 1)

    def test_approved_plan_text_reply_finishes_cleanly_without_forced_pause(self):
        ctrl, requests = self.controller([self.plan_offer("创建工程"), "已确认，说明如下。"])
        ctrl.set_work_mode("authoring")
        ctrl.set_builtin("plan")
        ctrl.send("创建工程")
        self.assertEqual(ctrl.wait_idle(5), "waiting_plan")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "plan")
        ctrl.plan_action(card["card_id"], 1, "execute")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertEqual(ctrl.session.task["state"], "done")
        self.assertEqual(ctrl.session.task.get("stop_code") or "", "")
        self.assertEqual(len(requests), 2)

    def test_resume_legacy_question_after_approved_plan_recovers_goal_without_reapproval(self):
        goal = "创建置零插件工程"
        question = {"id": "path", "prompt": "如何写入？", "context": "创建工程",
                    "selection": "single", "allow_text": False,
                    "options": [{"id": "write", "label": "直接写入", "reason": "创建文件", "recommended": True},
                                {"id": "show", "label": "只展示", "reason": "自行保存", "recommended": False}]}
        transport, _ = self.scripted([self.plan_offer(goal),
                                      {"calls": [("q", "ask_user", {"questions": [question]})]}])
        old = ChatController(self.ar, transport=transport)
        self.addCleanup(old.close)
        old.set_work_mode("authoring")
        old.set_builtin("plan")
        old.send("开始啊")
        self.assertEqual(old.wait_idle(5), "waiting_plan")
        plan = next(c for c in old.cards.values() if c["kind"] == "plan")
        old.plan_action(plan["card_id"], 1, "execute")
        self.assertEqual(old.wait_idle(5), "waiting_question")
        cid = next(c["card_id"] for c in old.cards.values() if c["kind"] == "question")
        session = old.session
        old.close()
        # A pre-fix session recorded the approval, but never changed the task mode or goal.
        session.task.update(builtin="plan", goal="开始啊", steps=[])
        ctrl, requests = self.controller(["收到回答。"])
        self.assertTrue(ctrl.restored_question)
        self.assertFalse(requests)
        self.assertTrue(ctrl.answer_question(cid, {"path": ["write"]})["ok"])
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertEqual(ctrl.task.goal, goal)
        self.assertIsNone(ctrl.builtin)
        self.assertEqual(len(requests), 1)
        offered = {t["function"]["name"] for t in requests[0]["tools"]}
        self.assertIn("write_project_file", offered)
        self.assertNotIn("present_plan", offered)
        self.assertIn("直接写入", requests[0]["messages"][0]["content"])
        self.assertIn("核对工具回执", requests[0]["messages"][-1]["content"])
        self.assertFalse(any(m["role"] == "tool" for m in requests[0]["messages"]))

    def test_question_plan_goal_skill_and_permission_cards(self):
        # --- 提问卡：单选校验与真实回答回填 ---
        ctrl, requests = self.controller([
            {"calls": [("q-call", "ask_user", {
                "questions": [{"id": "q1", "prompt": "选哪个", "context": "测试上下文", "selection": "single",
                               "options": [{"id": "a", "label": "A", "reason": "理由 A", "recommended": True},
                                           {"id": "b", "label": "B", "reason": "理由 B", "recommended": False}],
                               "allow_text": False}]})]},
            lambda index, body: {"content": "收到答案：" + body["messages"][-1]["content"][:80]},
        ])
        ctrl.send("需要澄清")
        self.assertEqual(ctrl.wait_idle(5), "waiting_question")
        card = next(c for c in ctrl.cards.values() if c["kind"] == "question")
        self.assertEqual(card["status"], "open")
        bad = ctrl.answer_question(card["card_id"], {"q1": ["a", "b"]})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error_code"], "invalid_arguments")
        answer = ctrl.answer_question(card["card_id"], {"q1": ["a"]})
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(ctrl.wait_idle(5), "idle")
        self.assertEqual(card["status"], "answered")
        self.assertEqual(card["answers"], {"q1": ["a"]})
        tool_entry = next(e for e in ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "ask_user")
        self.assertEqual(tool_entry["result"]["answers"], {"q1": ["a"]})
        self.assertIn('"answers"', requests[1]["messages"][-1]["content"])

        # --- 计划卡：待决限制、编辑版本、过期版本拒绝与批准执行 ---
        plan_ctrl, plan_requests = self.controller([
            {"calls": [("plan-1", "present_plan", {
                "goal": "验证计划卡", "deliverables": ["报告"], "scope": "只读", "excluded": [],
                "choices": [], "assumptions": [], "steps": [{"id": "s1", "text": "检查", "milestone": True}],
                "changes": [], "verification": "人工核对"})]},
            {"content": "计划已批准并继续。"},
        ])
        self.assertTrue(plan_ctrl.set_builtin("plan")["ok"])
        plan_ctrl.send("制定计划")
        self.assertEqual(plan_ctrl.wait_idle(5), "waiting_plan")
        self.assertTrue(plan_ctrl.plan_pending)
        plan_card = next(c for c in plan_ctrl.cards.values() if c["kind"] == "plan")
        edited = plan_ctrl.plan_action(plan_card["card_id"], 1, "edit", edits={"goal": "修改后的目标"})
        self.assertTrue(edited["ok"])
        self.assertEqual(edited["version"], 2)
        self.assertEqual(edited["plan"]["goal"], "修改后的目标")
        stale = plan_ctrl.plan_action(plan_card["card_id"], 1, "approve")
        self.assertFalse(stale["ok"])
        self.assertEqual(stale["error_code"], "stale_plan")
        self.assertEqual(plan_ctrl.builtin, "plan")
        self.assertTrue(plan_ctrl.plan_pending)
        self.assertEqual(len(plan_requests), 1)
        approved = plan_ctrl.plan_action(plan_card["card_id"], 2, "approve")
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(plan_ctrl.wait_idle(5), "idle")
        self.assertFalse(plan_ctrl.plan_pending)
        self.assertEqual(plan_card["status"], "approved")
        self.assertEqual(len(plan_requests), 2)
        self.assertEqual(plan_ctrl.task.goal, "修改后的目标")
        self.assertIn("修改后的目标", plan_requests[1]["messages"][0]["content"])

        # --- 目标卡：直接采纳模型汇报的验收条件与状态，并保留真实工具回执 ---
        goal_ctrl, _ = self.controller([
            {"calls": [("ws1", "get_workspace", {})]},
            {"calls": [("g1", "update_goal", {
                "criteria": [
                    {"id": "c1", "text": "条件一", "state": "passed", "evidence": "view_count=0 empty_view_count=0"},
                    {"id": "c2", "text": "条件二", "state": "pending"},
                ],
                "status": "continue", "reason": "按模型汇报更新进度"})]},
            {"content": "目标已更新。"},
        ])
        self.assertTrue(goal_ctrl.set_builtin("goal")["ok"])
        goal_ctrl.send("持续核验")
        self.assertEqual(goal_ctrl.wait_idle(5), "idle")
        goal_card = next(c for c in goal_ctrl.cards.values() if c["kind"] == "goal")
        self.assertEqual(goal_card["status"], "continue")
        self.assertEqual([item["state"] for item in goal_card["criteria"]], ["passed", "pending"])
        goal_entries = [e for e in goal_ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "update_goal"]
        self.assertEqual(len(goal_entries), 1)
        self.assertTrue(goal_entries[0]["result"]["ok"])
        self.assertIsNotNone(goal_ctrl.session.task)
        self.assertEqual(len(goal_ctrl.session.task["criteria"]), 2)

        # --- Skill 预览卡：由用户点击保存，模型不直接写文件 ---
        skill_ctrl, _ = self.controller([
            {"calls": [("sk1", "propose_skill", {
                "source_message_id": "u1", "name": "流程技能", "summary": "简介", "body": "步骤一\n步骤二"})]},
            {"content": "已生成预览。"},
        ])
        skill_ctrl.send("请保存为 Skill")
        self.assertEqual(skill_ctrl.wait_idle(5), "idle")
        skill_card = next(c for c in skill_ctrl.cards.values() if c["kind"] == "skill")
        self.assertTrue(skill_card["editable"])
        saved = skill_ctrl.skill_action(skill_card["card_id"], "save", name="流程技能", summary="简介", body="步骤一\n步骤二")
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(len(self.ar.skill_store.list()), 1)
        self.assertEqual(skill_card["status"], "saved")

        # --- 权限卡：ask 档写操作必须用户批准或拒绝 ---
        self.ar.set_authorization_level("ask")
        self.ar.confirm_callback = None
        perm_ctrl, _ = self.controller([
            {"calls": [
                ("m1", "manage_view", {"action": "new_blank", "request_id": "mv-ask"}),
            ]},
            {"content": "已新建空白视图。"},
        ])
        views_before = len(self.ar.workspace.list_views())
        perm_ctrl.send("新建空白视图")
        self.assertEqual(perm_ctrl.wait_idle(5), "waiting_permission")
        pcard = next(c for c in perm_ctrl.cards.values() if c["kind"] == "permission" and c["status"] == "open")
        self.assertEqual(pcard["tool"], "manage_view")
        self.assertEqual(pcard["op_class"], "sensitive")
        declined = perm_ctrl.decline_permission(pcard["card_id"])
        self.assertFalse(declined["ok"])
        self.assertEqual(declined["error_code"], "declined")
        self.assertEqual(perm_ctrl.wait_idle(5), "idle")
        self.assertEqual(len(self.ar.workspace.list_views()), views_before)
        approval_entries = [e for e in perm_ctrl.session.entries if e.get("kind") == "approval"]
        self.assertTrue(approval_entries and approval_entries[-1]["approved"] is False)

        perm_ctrl.transport, _ = self.scripted([
            {"calls": [
                ("m2", "manage_view", {"action": "new_blank", "request_id": "mv-ask-2"}),
            ]},
            {"content": "已新建空白视图。"},
        ])
        perm_ctrl.send("再新建空白视图")
        self.assertEqual(perm_ctrl.wait_idle(5), "waiting_permission")
        pcard2 = next(c for c in perm_ctrl.cards.values() if c["kind"] == "permission" and c["status"] == "open")
        approved = perm_ctrl.approve_permission(pcard2["card_id"])
        self.assertTrue(approved["ok"], approved)
        self.assertEqual(perm_ctrl.wait_idle(5), "idle")
        self.assertEqual(len(self.ar.workspace.list_views()), views_before + 1)
        self.assertTrue(any(e.get("kind") == "approval" and e.get("approved") is True
                            for e in perm_ctrl.session.entries))

    def test_plugin_card_actions_and_install_boundary(self):
        project = write_probe_project(self.ar, project_id="probe.parity", include_selftest=False)
        self.assertTrue(project["digest"])
        ctrl, _ = self.controller([
            {"calls": [("p1", "check_project", {"project_id": "probe.parity"})]},
            {"content": "检查完成。"},
        ])
        ctrl.set_work_mode("authoring")
        ctrl.send("检查插件工程")
        self.assertEqual(ctrl.wait_idle(5), "idle")
        cards = [c for c in ctrl.cards.values() if c["kind"] == "plugin"]
        self.assertEqual(len(cards), 1)
        card = cards[0]
        self.assertEqual(card["project_id"], "probe.parity")
        self.assertEqual(card["last_action"], "check_project")
        refused = ctrl.plugin_action(card["card_id"], "install")
        self.assertFalse(refused["ok"])
        self.assertEqual(refused["error_code"], "not_authorized")
        self.assertTrue(refused.get("requires_ui_confirm"))
        refused_export = ctrl.plugin_action(card["card_id"], "export")
        self.assertFalse(refused_export["ok"])
        self.assertTrue(refused_export.get("requires_ui_confirm"))


class SpecializedAnalysisToolsTests(AgentParityCase):
    def test_observe_measure_preview_commit_controls_and_selection_edc(self):
        source_id, page_id, view_id = self.load_home_data(params={"probe_value": 1})
        desc = self.ar.execute_tool("describe_page", {"page_id": page_id})
        self.assertTrue(desc["ok"], desc)
        revision = desc["revision"]
        snapshot, _vid = self.ar._snapshot_for_page(page_id)
        self.assertIsNotNone(snapshot)
        data = np.asarray(snapshot.array, dtype=np.float64)

        # --- observe_plot：PNG、面板、区域定位/放大、旧图过期 ---
        obs = self.ar.execute_tool("observe_plot", {"page_id": page_id, "revision": revision})
        self.assertTrue(obs["ok"], obs)
        self.assertTrue(obs["image_id"])
        self.assertGreater(obs["bytes"], 1000)
        self.assertEqual(len(obs["panels"]), 5)
        png = self.ar.take_image(obs["image_id"])
        self.assertIsInstance(png, bytes)
        self.assertTrue(png.startswith(b"\x89PNG"))
        obs_region = self.ar.execute_tool("observe_plot", {
            "page_id": page_id, "revision": revision, "image_id": obs["image_id"],
            "panel": 1, "region": [0.1, 0.2, 0.4, 0.6], "zoom": True,
        })
        self.assertTrue(obs_region["ok"], obs_region)
        self.assertEqual(len(obs_region["panels"]), 1)
        self.assertIn("region", obs_region)
        self.assertEqual(obs_region["region"]["axes"], ["X", "Y"])
        self.assertGreaterEqual(obs_region["region"]["valid"], 1)
        measure_region = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "image_id": obs["image_id"],
            "panel": 1, "region": [0.1, 0.2], "operation": "stats",
        })
        self.assertTrue(measure_region["ok"], measure_region)
        self.assertEqual(measure_region["operation"], "stats")

        # --- measure：stats/ranges/boxes/border/profile/peaks/map/scan ---
        stats = self.ar.execute_tool("measure", {"page_id": page_id, "revision": revision, "operation": "stats"})
        self.assertTrue(stats["ok"], stats)
        self.assertAlmostEqual(stats["total"], float(data.sum()), places=4)
        self.assertAlmostEqual(stats["mean"], float(data.mean()), places=5)
        self.assertEqual(stats["count"], int(data.size))
        ranges = {"X": [1, 2], "Y": [0, 1], "E": [0, 1]}
        sub = data[1:3, 0:2, 0:2]
        ranged = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "stats", "ranges": ranges,
        })
        self.assertTrue(ranged["ok"], ranged)
        self.assertAlmostEqual(ranged["total"], float(sub.sum()), places=4)
        self.assertEqual(ranged["count"], int(sub.size))
        boxed = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "stats",
            "boxes": [[0, 0, 0, 0], [3, 3, 2, 2]], "roi_axes": ["X", "Y"],
        })
        self.assertTrue(boxed["ok"], boxed)
        expected_box = data[0, 0, :].sum() + data[3, 2, :].sum()
        self.assertAlmostEqual(boxed["total"], float(expected_box), places=4)
        bordered = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "stats",
            "ranges": {"X": [1, 2], "Y": [0, 1], "E": [0, 4]}, "border": 1,
        })
        self.assertTrue(bordered["ok"], bordered)
        self.assertIn("border", bordered["measured"])
        physical = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "stats", "units": "physical",
            "ranges": {"X": [-1.0, 1.0], "E": [-0.9, 0.9]},
        })
        self.assertTrue(physical["ok"], physical)
        self.assertEqual(physical["count"], int(data[1:3, :, 1:4].size))
        profile = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "profile", "axis": "E",
        })
        self.assertTrue(profile["ok"], profile)
        trace = data.sum(axis=(0, 1))
        self.assertAlmostEqual(profile["total"], float(trace.sum()), places=3)
        self.assertEqual(profile["peak"]["index"], int(np.argmax(trace)))
        self.assertIn("half_max", profile)
        peaks = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "peaks", "axis": "E",
        })
        self.assertTrue(peaks["ok"], peaks)
        projected = data.sum(axis=2)
        self.assertEqual(peaks["peaks"][0]["value"], float(projected.max()))
        expected_index = np.unravel_index(int(np.argmax(projected)), projected.shape)
        self.assertEqual(peaks["peaks"][0]["indices"]["X"], int(expected_index[0]))
        self.assertEqual(peaks["peaks"][0]["indices"]["Y"], int(expected_index[1]))
        mapped = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "map", "axis": "E",
        })
        self.assertTrue(mapped["ok"], mapped)
        self.assertEqual(mapped["shape"], [4, 3])
        self.assertAlmostEqual(mapped["total"], float(data.sum()), places=3)
        scanned = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": revision, "operation": "scan",
        })
        self.assertTrue(scanned["ok"], scanned)
        self.assertEqual(scanned["operation"], "scan")
        self.assertEqual(scanned["measured"]["frame_count"], 4)
        self.assertEqual(len(scanned["measured"]["checks"]), 4)
        # 校验拒绝：旧 revision、错误操作参数。
        stale_measure = self.ar.execute_tool("measure", {
            "page_id": page_id, "revision": "stale-revision", "operation": "stats",
        })
        self.assertFalse(stale_measure["ok"])
        self.assertEqual(stale_measure["error_code"], "stale_target")
        self.assertIn("describe_page", stale_measure["next_action"])

        # --- preview 图像 + commit_result 登记结果页与幂等 ---
        preview = self.ar.execute_tool("preview", {"result_id": mapped["result_id"], "image": True})
        self.assertTrue(preview["ok"], preview)
        self.assertIn("image_id", preview)
        self.assertTrue(self.ar.take_image(preview["image_id"]).startswith(b"\x89PNG"))

        pages_before = len(list(self.ar.workspace.list_pages()))
        committed = self.ar.execute_tool("commit_result", {
            "result_id": mapped["result_id"], "revision": revision, "artifact": "slice_xy",
            "criterion": "已核对投影范围", "request_id": "commit-map-1",
        })
        self.assertTrue(committed["ok"], committed)
        self.assertEqual(len(list(self.ar.workspace.list_pages())), pages_before + 1)
        result_page = self.ar.workspace.get_page(committed["result_page_id"])
        self.assertIsNotNone(result_page)
        self.assertEqual(result_page.page_kind, "builtin:generic_map2d")
        self.assertIn("map", result_page.provenance.get("params", {}))
        again = self.ar.execute_tool("commit_result", {
            "result_id": mapped["result_id"], "revision": revision, "artifact": "slice_xy",
            "criterion": "已核对投影范围", "request_id": "commit-map-1",
        })
        self.assertEqual(again, committed)
        repeated = self.ar.execute_tool("commit_result", {
            "result_id": mapped["result_id"], "revision": revision, "artifact": "slice_xy",
            "criterion": "已核对投影范围", "request_id": "commit-map-2",
        })
        self.assertFalse(repeated["ok"])
        self.assertEqual(repeated["error_code"], "repeated_operation")
        self.assertEqual(self.ar.workspace.active_page().page_id, page_id)
        committed_scan = self.ar.execute_tool("commit_result", {
            "result_id": scanned["result_id"], "revision": revision, "artifact": "slice_dos",
            "criterion": "逐帧积分范围已核对", "request_id": "commit-scan-1",
        })
        self.assertTrue(committed_scan["ok"], committed_scan)
        scan_page = self.ar.workspace.get_page(committed_scan["result_page_id"])
        self.assertEqual(scan_page.page_kind, "builtin:slice_dos")
        self.assertIn("csv", self.ar.export.list_formats(scan_page.page_id))

        # --- inspect_controls / operate_control：页面参数写回 ---
        inspected = self.ar.execute_tool("inspect_controls", {"page_id": page_id})
        self.assertTrue(inspected["ok"], inspected)
        ids = {item["id"] for item in inspected["controls"]}
        self.assertIn("param:probe_value", ids)
        self.assertIn("action:refresh", ids)
        widgets = self.ar.execute_tool("inspect_controls", {"page_id": page_id, "section": "widgets"})
        self.assertTrue(widgets["ok"], widgets)
        self.assertTrue(any(item["id"].startswith("tool:") for item in widgets["controls"]))
        operated = self.ar.execute_tool("operate_control", {
            "page_id": page_id, "request_id": "op-param-1",
            "control_id": "param:probe_value", "value": "7",
        })
        self.assertTrue(operated["ok"], operated)
        self.assertEqual(operated["applied"], 7)
        self.assertEqual(operated["stored"], 7)
        self.assertEqual(self.ar.workspace.get_page(page_id).provenance["params"]["probe_value"], 7)
        duplicate = self.ar.execute_tool("operate_control", {
            "page_id": page_id, "request_id": "op-param-1",
            "control_id": "param:probe_value", "value": "8",
        })
        self.assertFalse(duplicate["ok"])
        self.assertEqual(duplicate["error_code"], "request_conflict")
        # 旧图片引用在页面更新后过期。
        expired = self.ar.execute_tool("observe_plot", {
            "page_id": page_id, "image_id": obs["image_id"],
            "panel": 1, "region": [0.1, 0.2],
        })
        self.assertFalse(expired["ok"])
        self.assertEqual(expired["error_code"], "stale_target")
        self.assertEqual(expired["reason"], "image_expired")

        # --- 选区命令读取 + run_selection_edc 预览/登记/幂等 ---
        added = self.ar.shell.execute_command("builtin.crop_selection:add_selection", view_id=view_id)
        self.assertTrue(added.ok, getattr(added, "message", ""))
        fresh = self.ar.execute_tool("describe_page", {"page_id": page_id})
        fresh_rev = fresh["revision"]
        pages_before_edc = len(list(self.ar.workspace.list_pages()))
        preview_edc = self.ar.execute_tool("run_selection_edc", {
            "page_id": page_id, "revision": fresh_rev, "request_id": "edc-preview-1",
        })
        self.assertTrue(preview_edc["ok"], preview_edc)
        self.assertIsNone(preview_edc["result_page_id"])
        self.assertEqual(len(list(self.ar.workspace.list_pages())), pages_before_edc)
        self.assertEqual(len(preview_edc["curves"]), 1)
        self.assertGreater(preview_edc["curves"][0]["point_count"], 0)
        self.assertEqual(preview_edc["energy"]["unit"], "eV")
        registered = self.ar.execute_tool("run_selection_edc", {
            "page_id": page_id, "revision": fresh_rev, "request_id": "edc-register-1",
            "register": True,
        })
        self.assertTrue(registered["ok"], registered)
        self.assertTrue(registered["result_page_id"])
        edc_page = self.ar.workspace.get_page(registered["result_page_id"])
        self.assertEqual(edc_page.page_kind, "builtin:edc_curve")
        base_curve = edc_page.provenance["params"]["base_curve"]
        expected_edc = data.sum(axis=(0, 1))
        np.testing.assert_allclose(np.asarray(base_curve["y_data"], dtype=float), expected_edc, rtol=1e-5)
        same_request = self.ar.execute_tool("run_selection_edc", {
            "page_id": page_id, "revision": fresh_rev, "request_id": "edc-register-1",
            "register": True,
        })
        self.assertEqual(same_request, registered)
        invalid = self.ar.execute_tool("run_selection_edc", {
            "page_id": page_id, "revision": fresh_rev, "request_id": "edc-bad-1",
            "selection_ids": ["99"],
        })
        self.assertFalse(invalid["ok"])
        self.assertEqual(invalid["error_code"], "invalid_selection")


class RichInterfaceTests(AgentParityCase):
    def test_dialog_mode_switch_sessions_feed_tool_history_cards_and_pet(self):
        self.load_home_data()
        slots = {item.item_id: item for item in self.runtime.extensions.contributions("ui.slot")}
        self.assertNotIn("anchor:status.agent_pet", slots)
        buoy = self.ar.ensure_buoy()
        self.assertIsNotNone(buoy)
        self.assertEqual(buoy.objectName(), "bandscope_agent_buoy")
        self.assertIn("Agent", buoy.text())
        self.assertEqual(buoy.state(), "idle")
        colors = set()
        for state in ("idle", "working", "waiting", "unread", "error"):
            self.ar.set_pet_state(state)
            self.assertEqual(buoy.state(), state)
            self.assertEqual(buoy.property("bandscopeAgentPetState"), state)
            colors.add(buoy.lamp_color())
            self.assertIn("Agent", buoy.text())
        self.assertEqual(len(colors), 5)

        button_factory = self.slot_factory("anchor:tb.agent")
        button = button_factory(None, self.ctx)
        self.assertEqual(button.text(), "Agent")
        self.assertEqual(button.objectName(), "bandscope_agent_toolbar_button")

        dialog = self.ar.open_panel()
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.objectName(), "bandscope_agent_panel")
        self.assertEqual(dialog.windowTitle(), "BandScope Agent")
        dialog.show()
        self.app.processEvents()
        # 通过窗口实际展示的气泡菜单切换工作模式。
        self.assertLess(
            dialog.work_bubble.mapTo(dialog, QtCore.QPoint()).y(),
            dialog.input.mapTo(dialog, QtCore.QPoint()).y(),
        )
        menu = dialog._work_menu()
        self.assertEqual([a.text() for a in menu.actions()], ["处理分析", "插件制作"])
        self.assertTrue(menu.actions()[0].isChecked())
        menu.actions()[1].trigger()
        self.assertEqual(dialog.controller.session.work_mode, "authoring")
        self.assertTrue(dialog._work_menu().actions()[1].isChecked())
        reloaded = self.ar.sessions_store.load(dialog.controller.session.id)
        self.assertEqual(reloaded.work_mode, "authoring")
        dialog._work_menu().actions()[0].trigger()
        self.assertEqual(dialog.controller.session.work_mode, "analysis")

        # 会话列表：新建、切换、重命名、删除；左栏与右栏均来自会话持久化。
        first_id = dialog.controller.session.id
        second = dialog.new_session(title="第二会话", work_mode="authoring")
        self.assertEqual(dialog.session_list.count(), 2)
        self.assertEqual(self.ar.active_session_id, second.id)
        self.assertEqual(dialog.controller.session.id, second.id)
        self.assertTrue(dialog.rename_session(first_id, "重命名后的会话"))
        self.assertIn("重命名后的会话", self.ar.load_session(first_id).title)
        # 选中第一行切换回第一个会话。
        dialog.session_list.setCurrentRow(dialog.session_list.count() - 1)
        self.app.processEvents()
        for row in range(dialog.session_list.count()):
            item = dialog.session_list.item(row)
            if item.data(QtCore.Qt.UserRole) == first_id:
                dialog.session_list.setCurrentItem(item)
                break
        self.app.processEvents()
        self.assertEqual(dialog.controller.session.id, first_id)
        self.assertTrue(dialog.delete_session(second.id))
        self.assertEqual(self.ar.load_session(second.id), None)

        # 对话流 + 工具历史（确定性离线替身，不是真实模型结论）。
        transport, _ = self.scripted([
            {"calls": [("c1", "get_workspace", {})]},
            {"content": "界面回合完成。"},
        ])
        dialog.controller.transport = transport
        result = dialog.send_message("检查界面工具历史")
        self.assertTrue(result["ok"], result)
        self.assertEqual(dialog.controller.wait_idle(5), "idle")
        dialog.refresh_all()
        dialog._set_tools_visible(True)
        self.assertEqual(len(dialog._tool_items), 1)
        tool = next(iter(dialog._tool_items.values()))
        self.assertIn("get_workspace", tool.toggle.text())
        tool.toggle.click()
        self.assertIn('"arguments"', tool.body.toPlainText())
        self.assertIn('"result"', tool.body.toPlainText())
        user_labels = dialog.feed.findChildren(QtWidgets.QLabel, "agent_message_user")
        assistant_labels = dialog.feed.findChildren(QtWidgets.QTextBrowser, "agent_message_assistant")
        self.assertTrue(any("检查界面工具历史" in label.text() for label in user_labels))
        self.assertTrue(any("界面回合完成。" in label.toPlainText() for label in assistant_labels))

        # 提问卡在界面中渲染并提交回答。
        transport, _ = self.scripted([
            {"calls": [("q-ui", "ask_user", {
                "questions": [{"id": "q1", "prompt": "选一个", "context": "界面测试", "selection": "single",
                               "options": [{"id": "a", "label": "选项 A", "reason": "r", "recommended": True},
                                           {"id": "b", "label": "选项 B", "reason": "r2", "recommended": False}],
                               "allow_text": False}]})]},
            {"content": "回答已收到。"},
        ])
        dialog.controller.transport = transport
        dialog.send_message("问我一个问题")
        self.assertEqual(dialog.controller.wait_idle(5), "waiting_question")
        dialog.refresh_all()
        self.assertEqual(dialog.feed.findChildren(QtWidgets.QFrame, "agent_card_question"), [])
        card_widgets = dialog.card_dock.findChildren(QtWidgets.QFrame, "agent_card_question")
        self.assertEqual(len(card_widgets), 1)
        self.assertFalse(dialog.card_dock.isHidden())
        radio = card_widgets[0].findChild(QtWidgets.QRadioButton, "agent_option_q1_a")
        self.assertIsNotNone(radio)
        radio.setChecked(True)
        submit = card_widgets[0].findChild(QtWidgets.QPushButton, "agent_question_submit")
        submit.click()
        self.assertEqual(dialog.controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.assertTrue(dialog.card_dock.isHidden())
        self.assertEqual(len(dialog.feed.findChildren(QtWidgets.QFrame, "agent_card_question")), 1)
        answered = [c for c in dialog.controller.cards.values() if c["kind"] == "question"]
        self.assertEqual(answered[-1]["status"], "answered")

        # 权限卡：ask 档界面点击批准/拒绝。
        self.ar.set_authorization_level("ask")
        self.ar.confirm_callback = None
        transport, _ = self.scripted([
            {"calls": [
                ("mv-ui", "manage_view", {"action": "new_blank", "request_id": "ui-blank-1"}),
            ]},
            {"content": "界面已批准执行。"},
        ])
        dialog.controller.transport = transport
        views_before = len(self.ar.workspace.list_views())
        dialog.send_message("新建空白视图")
        self.assertEqual(dialog.controller.wait_idle(5), "waiting_permission")
        dialog.refresh_all()
        self.assertEqual(dialog.feed.findChildren(QtWidgets.QFrame, "agent_card_permission"), [])
        perm_widgets = dialog.card_dock.findChildren(QtWidgets.QFrame, "agent_card_permission")
        self.assertEqual(len(perm_widgets), 1)
        self.assertFalse(dialog.card_dock.isHidden())
        perm_widgets[0].findChild(QtWidgets.QPushButton, "agent_permission_approve").click()
        self.assertEqual(dialog.controller.wait_idle(5), "idle")
        dialog.refresh_all()
        self.assertTrue(dialog.card_dock.isHidden())
        self.assertEqual(len(dialog.feed.findChildren(QtWidgets.QFrame, "agent_card_permission")), 1)
        self.assertEqual(len(self.ar.workspace.list_views()), views_before + 1)
        dialog.close()

    def test_settings_page_integrated_and_isolated_and_export_dialog(self):
        self.ar.set_authorization_level("ask")
        page = self.settings_factory()(None, self.ctx)
        self.assertEqual(page.objectName(), "bandscope_agent_settings_page")
        self.assertIs(page.runtime, self.ar)
        # 旧默认值原样保留：上下文 1,000,000，步数/会话 Token 0（不限制），仅问答关。
        self.assertEqual(page.context_spin.value(), 1_000_000)
        self.assertEqual(page.steps_spin.value(), 0)
        self.assertEqual(page.session_tokens_spin.value(), 0)
        self.assertFalse(page.chat_only_check.isChecked())
        page.context_spin.setValue(500_000)
        page.steps_spin.setValue(12)
        self.assertEqual(self.ar.config.context_tokens, 500_000)
        self.assertEqual(self.ar.config.steps, 12)
        page.chat_only_check.setChecked(True)
        self.assertTrue(self.ar.config.chat_only)

        # 三档授权 + 风险条 + 回滚按钮。
        combo = page.findChild(QtWidgets.QComboBox, "bandscope_agent_authorization_level")
        self.assertEqual(combo.currentData(), "ask")
        combo.setCurrentIndex(combo.findData("always"))
        self.assertEqual(self.ar.auth.level_value(), "always")
        combo.setCurrentIndex(combo.findData("auto"))
        self.assertEqual(self.ar.auth.level_value(), "auto")
        banner = page.findChild(QtWidgets.QLabel, "bandscope_agent_risk_banner")
        rollback = page.findChild(QtWidgets.QPushButton, "bandscope_agent_rollback_button")
        self.assertIsNotNone(banner)
        self.assertFalse(rollback.isEnabled())
        self.ar.auth.note_loaded("probe.ui", "1.2.3", "abc123", rollback_available=True)
        banner._bandscope_refresh()
        self.assertIn("probe.ui", banner.text())
        self.assertTrue(rollback.isEnabled())

        # 多提供商管理（隔离替身存储，不读真实凭据管理器）。
        page.refresh_providers()
        self.assertEqual(self.provider_store.providers, [])
        page.add_provider()
        page.name_edit.setText("本地服务")
        page.endpoint_edit.setText("http://localhost")
        page.model_edit.setText("deepseek-flash")
        page.key_edit.setText("sk-local-test-key-123456")
        page.save_provider()
        self.assertEqual(len(self.provider_store.providers), 1)
        self.assertEqual(self.provider_store.providers[0].name, "本地服务")
        self.assertEqual(page.provider_list.count(), 1)
        self.assertEqual(self.ar.config.active_id, self.provider_store.providers[0].id)
        page.provider_list.setCurrentRow(0)
        page._provider_selected(0)
        page.model_edit.setText("deepseek-flash")
        page.use_provider()
        self.assertEqual(self.ar.config.active().name, "本地服务")
        page.delete_provider()
        self.assertEqual(self.provider_store.providers, [])
        self.assertEqual(page.provider_list.count(), 0)

        # Skill 管理（临时 SkillStore）。
        page.refresh_skills()
        self.assertEqual(page.skill_list.count(), 0)
        page._skill_new()
        page.skill_name_edit.setText("测试技能")
        page.skill_summary_edit.setText("摘要")
        page.skill_body_edit.setPlainText("步骤")
        page._skill_save()
        self.assertEqual(page.skill_list.count(), 1)
        self.assertEqual(len(self.ar.skill_store.list()), 1)
        page._skill_rename()
        self.assertEqual(page.skill_list.count(), 1)
        page._skill_delete()
        self.assertEqual(page.skill_list.count(), 0)

        # MCP 状态/启停（本机 QLocalServer，不访问网络）。
        page._mcp_enable()
        self.assertIn("已启用", page.mcp_status.text())
        target = page.mcp_target_label.text()
        self.assertTrue(target.startswith("bandscope-"))
        page._mcp_copy()
        page._mcp_stop()
        self.assertEqual(self.ar.mcp_bridge, None)
        self.assertIn("已停用", page.mcp_status.text())

        # 导出会话对话框：脱敏压缩包、不上传、不改会话。
        ctrl, _ = self.controller([{"content": "包含伪造凭据的回复 sk-should-not-leak-123456"}])
        ctrl.send("导出测试", wait=True)
        session = ctrl.session
        dialog = ExportDialog(session, secrets=["sk-should-not-leak-123456"])
        self.assertEqual(dialog.windowTitle(), "导出会话记录")
        bundle = dialog.bundle()
        self.assertIn("manifest.json", bundle.files)
        self.assertIn("session.md", bundle.files)
        self.assertNotIn("sk-should-not-leak-123456", bundle.text("session.md"))
        target_zip = self.tmp / "session-export.zip"
        from bandscope.builtin.agent.export import write_bundle

        write_bundle(target_zip, bundle)
        with zipfile.ZipFile(target_zip) as archive:
            names = set(archive.namelist())
            self.assertIn("manifest.json", names)
            self.assertIn("session.md", names)
            self.assertNotIn("sk-should-not-leak-123456", archive.read("session.md").decode("utf-8"))


class TasksAndMemoryTests(unittest.TestCase):
    def test_task_registry_progress_stop_timeout_and_reclaim(self):
        now = [100.0]
        registry = TaskRegistry(clock=lambda: now[0])
        task = registry.start("t1", timeout=10.0)
        self.assertEqual(task.state, RUNNING)
        task.advance(0.5, "half")
        self.assertAlmostEqual(task.progress, 0.5)
        self.assertEqual(task.note, "half")
        with self.assertRaises(ValueError):
            registry.start("t1", timeout=5.0)
        self.assertTrue(task.finish(SUCCEEDED))
        self.assertFalse(task.finish(FAILED))
        self.assertEqual(registry.query("t1")["state"], SUCCEEDED)
        running = registry.start("t2", timeout=10.0)
        self.assertEqual(registry.active(), ("t2",))
        self.assertTrue(registry.cancel("t2"))
        self.assertEqual(running.state, CANCELLED)
        with self.assertRaises(Rejected) as caught:
            running.check()
        self.assertEqual(caught.exception.code, "task_stopped")
        overdue = registry.start("t3", timeout=5.0)
        now[0] = 106.0
        self.assertEqual(registry.reap(), ("t3",))
        self.assertEqual(overdue.state, TIMED_OUT)
        self.assertEqual(overdue.error_code, "task_timeout")
        with self.assertRaises(Rejected) as caught:
            task_timeout = registry.start("t4", timeout=1.0)
            now[0] = 200.0
            task_timeout.check()
        self.assertEqual(caught.exception.code, "task_timeout")
        registry.cancel_all()

    def test_task_memory_revision_stale_writes_and_verify(self):
        memory = TaskMemory()
        memory.versions["rev1"] = {"target": ("s", "p"), "instance": 1, "axes": 1, "page": 1}
        memory.versions["rev2"] = {"target": ("s", "p"), "instance": 1, "axes": 2, "page": 1}
        memory.check_revision("rev1", "rev1")  # 相同无异常
        with self.assertRaises(Rejected) as caught:
            memory.check_revision("rev1", "rev2")
        self.assertEqual(caught.exception.code, "stale_target")
        self.assertEqual(caught.exception.details.get("reason"), "axes_changed")
        self.assertFalse(caught.exception.details.get("requires_user"))
        with self.assertRaises(Rejected) as caught:
            memory.check_revision("rev1", "rev2", pending_confirmation=True)
        self.assertTrue(caught.exception.details.get("requires_user"))
        with self.assertRaises(Rejected) as caught:
            memory.check_revision("unknown", "rev2")
        self.assertEqual(caught.exception.details.get("reason"), "unverified_target")

        store = {}
        for index in range(4):
            remember(store, f"k{index}", index, limit=3)
        self.assertEqual(list(store), ["k1", "k2", "k3"])

        memory.completed("op1", "create_result", {"source_id": "s", "page_id": "p"}, {"result_page_id": "new-page"})

        class _WorkspaceStub:
            def get_page(self, page_id):
                return object() if page_id == "new-page" else None

        verified = memory.verify(_WorkspaceStub(), None)
        self.assertEqual(verified[0]["tool"], "create_result")
        self.assertEqual(verified[0]["page_id"], "new-page")

        class _MissingPage:
            def get_page(self, page_id):
                return None

        with self.assertRaises(Rejected) as caught:
            memory.verify(_MissingPage(), None)
        self.assertEqual(caught.exception.code, "result_missing")


if __name__ == "__main__":
    unittest.main(verbosity=2)
