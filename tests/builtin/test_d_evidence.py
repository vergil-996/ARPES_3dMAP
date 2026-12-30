"""4C 制作、试用和分析会话共享同一份可核对的合成插件。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from PyQt5.QtWidgets import QApplication

from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.projects import compute_tree_digest
from bandscope.kernel.trial import TrialManager


_PID = "lab_evidence"
_ACTION = "lab_evidence:measure"
_ENTRY = '''
from bandscope.contracts.agent import AgentToolContribution
from bandscope.contracts.plugin import BandScopePlugin


def run(inputs, params):
    values = inputs["values"]
    return {"result": [float(__EXPRESSION__)]}


class Plugin(BandScopePlugin):
    def activate(self, ctx):
        def measure(params):
            return {"ok": True, "value": run(params, {})["result"][0],
                    "version": ctx.version, "instance": ctx.instance_token}
        ctx.contribute("agent.tools", AgentToolContribution(
            tool_id="lab_evidence:measure", title="统计强度", description_plain="统计一组强度。",
            parameters_schema={"type": "object", "required": ["values"], "properties": {
                "values": {"type": "array", "items": {"type": "number"}, "minItems": 1}}},
            handler=measure,
        ))
        if ctx.is_trial and __FAIL_ON_TRIAL__:
            raise RuntimeError("injected trial activation failure")
'''
_INTERACTION = '''
def run(driver):
    assert driver.load_synthetic_data("2d")
    assert driver.trigger_hot_reload()["ok"]
    assert driver.unload_plugin()["ok"]
'''


class ProjectEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.kernel = KernelRuntime(data_root=root / "data")
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok and boot.healthy, boot.to_dict())
        agent = self.kernel.active_instance("builtin.agent")
        self.trials = TrialManager(self.kernel, trial_root=root / "trials")
        self.addCleanup(self.trials.end_all)
        self.assertTrue(agent.plugin.bind_trial_manager(self.trials))
        self.runtime = agent.plugin.runtime
        self.runtime.set_authorization_level("auto")
        self.access = agent.context.get_service("kernel.action_access")
        self.author = self.runtime.create_session(work_mode="authoring")
        self.analysis = self.runtime.create_session(work_mode="analysis")
        self.digest = ""

    def _make(self, name, **kwargs):
        return self.runtime.execute_tool(name, {"project_id": _PID, **kwargs}, session_id=self.author.id)

    def _card(self):
        return self.runtime.projects.card_summary(_PID, access=self.access)

    def _write_revision(self, revision, expression, expected):
        manifest = {
            "manifest_version": 2, "id": _PID, "name": "统计强度", "version": f"0.{revision}.0",
            "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "contributes": {"agent_tools": [_ACTION]},
            "selftest": {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"},
        }
        numeric = {"schema": 1, "entry": "entry.py", "function": "run", "tests": [
            {"name": "known_sample", "inputs": {"values": [1, 2, 6]}, "expected": {"result": [expected]}},
        ]}
        files = {
            "plugin.json": json.dumps(manifest),
            "entry.py": _ENTRY.replace("__EXPRESSION__", expression).replace("__FAIL_ON_TRIAL__", str(revision == 3)),
            "tests/selftest.json": json.dumps(numeric),
        }
        if revision == 1:
            files["tests/ui_selftest.py"] = _INTERACTION
        for index, (path, content) in enumerate(files.items()):
            result = self._make("write_project_file", path=path, content=content,
                                baseline=self.digest, request_id=f"write-{revision}-{index}")
            self.assertTrue(result["ok"], result)
            self.digest = result["project_digest"]
        if revision == 1:
            self.assertEqual(self._card()["action_scopes"][_ACTION]["selected"], "manual")
            choice = self.runtime.projects.set_action_scope(
                _PID, _ACTION, "internal", baseline=self.digest, access=self.access)
            self.assertTrue(choice["ok"], choice)
            self.digest = choice["project"]["digest"]
        self.assertEqual(compute_tree_digest(self.runtime.projects.project_dir(_PID)), self.digest)
        self.assertEqual(self._make("check_project")["digest"], self.digest)

    def _measure(self, label, expected_digest, expected_value):
        active = self.kernel.active_instance(_PID)
        status = self.trials.status(_PID)
        self.assertTrue(active.is_trial and status.active)
        self.assertEqual(active.directory, status.working_copy)
        self.assertEqual(compute_tree_digest(active.directory), expected_digest)
        self.assertEqual(status.content_sha256, expected_digest)
        self.assertEqual(self._card()["trial_digest"], expected_digest)
        self.assertEqual(self.runtime.auth.gate_for(_PID).content_sha256, expected_digest)
        self.assertEqual(self.access.describe(_PID)[_ACTION]["scope"], "internal")
        self.assertNotIn(_ACTION, self.runtime.catalog_for_mcp())
        prior = len(self.analysis.entries)
        result = self.runtime.execute_tool("run_plugin_action", {
            "tool_id": _ACTION, "params": {"values": [2, 4, 9]}, "request_id": label,
        }, session_id=self.analysis.id)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["value"], expected_value)
        self.assertEqual(result["version"], status.version)
        self.assertEqual(result["instance"], active.instance_token)
        self.assertEqual(len(self.analysis.entries), prior + 1)
        self.assertEqual(self.analysis.entries[-1]["result"], result)

    def test_revisions_bind_reports_to_draft_and_analysis_to_active_copy(self):
        # 旧实例持续可用，第三版通过隔离自测后在窗口试用激活时注入失败。
        cases = (("sum(values) / len(values)", 3, 5), ("sum(values)", 9, 15), ("max(values)", 6, 9))
        for revision, (expression, sample, value) in enumerate(cases, 1):
            previous = self.digest
            self._write_revision(revision, expression, sample)
            action = "load_project" if revision == 1 else "reload_project"
            if previous:
                stale = self._card()
                self.assertEqual(stale["test"]["state"], "stale")
                self.assertEqual(stale["selftest"]["content_sha256"], previous)
                rejected = self._make(action, confirmed_content_sha256=previous)
                self.assertEqual(rejected["error_code"], "content_changed", rejected)
                self._measure(f"before-{revision}", previous, cases[revision - 2][2])
            untested = self._make(action, confirmed_content_sha256=self.digest)
            self.assertEqual(untested["error_code"], "selftest_required", untested)
            report = self._make("test_project")
            self.assertTrue(report["ok"] and report["numeric_passed"] and report["interaction_passed"], report)
            self.assertEqual(report["content_sha256"], self.digest)
            loaded = self._make(action, confirmed_content_sha256=self.digest)
            self.assertEqual(loaded["ok"], revision != 3, loaded)
            self.assertTrue(loaded["decision"]["allowed"])
            self.assertEqual(loaded["decision"]["selftest_content_sha256"], self.digest)
            self.assertEqual(self.author.entries[-1]["result"]["content_sha256"], loaded["content_sha256"])
            card = self._card()
            self.assertEqual(card["digest"], self.digest)
            self.assertEqual(card["test"]["state"], "passed")
            self.assertEqual(card["selftest"]["content_sha256"], self.digest)
            self.assertEqual(card["trial_digest"], loaded["status"]["content_sha256"])
            if revision == 3:
                self.assertTrue(loaded["restored_previous"], loaded)
                self.assertEqual(loaded["error_code"], "reload_rolled_back")
                self.assertEqual((card["version"], card["trial_version"]), ("0.3.0", "0.2.0"))
                self.assertNotEqual(previous, self.digest)
                self.assertEqual(compute_tree_digest(self.runtime.projects.project_dir(_PID)), self.digest)
                self.assertEqual(loaded["content_sha256"], previous)
                self._measure("restored", previous, 15)
            else:
                self.assertEqual(loaded["content_sha256"], self.digest)
                self._measure(f"after-{revision}", self.digest, value)
