# -*- coding: utf-8 -*-
"""流程草稿审阅对话框与宿主生成的运行面板。

草稿审阅只做静态检查，发布不执行任何步骤。运行面板按声明生成参数控件：试算不建页、
不写文件；确认运行才建页并写文件；一次失败之后只补做失败的步骤。所有断言都在离屏窗口上做。
"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QDoubleSpinBox, QLabel, QLineEdit, QSpinBox, QWidget,
)

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.agent.flows import draft_from_calls
from bandscope.agent.personal import PersonalLibrary
from bandscope.agent.sessions import SessionStore, tool_entry
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.core.crop_model import CropSelection
from bandscope.extensions.personal_panel import PersonalPanel
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from bandscope.ui.agent_flow_dialog import FlowDraftDialog, FlowRunDialog
from tests.support.agent import MemoryStore
from tests.support.agent_reference import SELECTIONS, write_source
from tests.support.view_recipe import control_window


def two_step_flow():
    """A well-formed flow: describe, register an EDC, describe it, export the CSV."""
    return {
        "schema": 1, "kind": "flow", "name": "双选区 EDC", "description": "两个选区取 EDC 并导出 CSV",
        "parameters": [
            {"name": "selection_ids", "type": "selection_ids", "label": "选区编号",
             "unit": "", "required": True},
            {"name": "csv_name", "type": "filename", "label": "CSV 文件名", "unit": "",
             "default": "out.csv", "required": True},
        ],
        "inputs": ["source", "page", "directory"],
        "writes": ["page", "directory"],
        "outputs": [{"step": "edc", "kind": "page"}, {"step": "csv", "kind": "file"}],
        "steps": [
            {"id": "describe", "action": "describe_page",
             "args": {"source_id": "$source", "page_id": "$page"}},
            {"id": "edc", "action": "run_selection_edc",
             "args": {"source_id": "$source", "page_id": "$page", "revision": "$describe.revision",
                      "selection_ids": "$selection_ids", "register": True, "request_id": "$run.edc"}},
            {"id": "again", "action": "describe_page",
             "args": {"source_id": "$source", "page_id": "$edc.result_page_id"}},
            {"id": "csv", "action": "export_1d",
             "args": {"source_id": "$source", "page_id": "$edc.result_page_id",
                      "revision": "$again.revision", "kind": "data", "fmt": "csv",
                      "filename": "$csv_name", "request_id": "$run.csv"}},
        ],
    }


def typed_flow():
    """One parameter of every supported type, so the panel is generated from the declaration."""
    return {
        "schema": 1, "kind": "flow", "name": "类型样例", "description": "",
        "parameters": [
            {"name": "label", "type": "text", "unit": "", "required": True},
            {"name": "target", "type": "filename", "unit": "", "required": True, "default": "a.csv"},
            {"name": "count", "type": "integer", "unit": "", "required": True, "default": 3},
            {"name": "width", "type": "number", "unit": "", "required": True, "default": 1.5},
            {"name": "energy", "type": "quantity", "unit": "eV", "required": True, "default": 0.1},
            {"name": "flip", "type": "boolean", "unit": "", "required": True, "default": False},
            {"name": "ids", "type": "selection_ids", "unit": "", "required": True},
        ],
        "inputs": ["source", "page"], "writes": [], "outputs": [],
        "steps": [{"id": "describe", "action": "describe_page",
                   "args": {"source_id": "$source", "page_id": "$page"}}],
    }


def reference_calls(session, source_id, page_id):
    """The reference task's calls, kept exactly as a finished turn would record them."""
    target = {"source_id": source_id, "page_id": page_id}
    calls = []
    page = session.call("describe_page", target)
    calls.append({"name": "describe_page", "args": dict(target), "result": page})
    edc_args = dict(target, revision=page["revision"], register=True, request_id="edc-1",
                    selection_ids=["1", "2"])
    edc = session.call("run_selection_edc", edc_args)
    calls.append({"name": "run_selection_edc", "args": edc_args, "result": edc})
    result_target = {"source_id": source_id, "page_id": edc["result_page_id"]}
    described = session.call("describe_page", result_target)
    calls.append({"name": "describe_page", "args": result_target, "result": described})
    for fmt, kind in (("csv", "data"), ("pdf", "figure")):
        args = dict(result_target, revision=described["revision"], request_id="export-" + fmt,
                    kind=kind, fmt=fmt,
                    filename=("data.csv" if fmt == "csv" else "figure.pdf"))
        calls.append({"name": "export_1d", "args": args, "result": session.call("export_1d", args)})
    return calls


class FlowDraftDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.library = PersonalLibrary(Path(tmp.name) / "personal")

    def test_a_static_problem_blocks_publishing(self):
        flow = two_step_flow()
        flow["steps"][1]["args"]["source_id"] = "source-a"  # a literal target is refused
        dialog = FlowDraftDialog(flow, self.library)
        self.addCleanup(dialog.close)
        self.assertFalse(dialog.publish_button.isEnabled())
        self.assertIn("固定的来源", dialog.problems_view.text())
        self.assertIsNone(dialog.publish())
        self.assertEqual(self.library.entries(), ())
        # 改回引用后可以发布；标识不合法时同样被拦住。
        dialog.declaration["steps"][1]["args"]["source_id"] = "$source"
        dialog.plugin_id.setText("Bad ID")
        self.assertFalse(dialog.publish_button.isEnabled())  # 文本一变就重新检查
        self.assertIn("标识", dialog.problems_view.text())
        dialog.plugin_id.setText("dual-edc")
        self.assertTrue(dialog.publish_button.isEnabled(), dialog.problems)

    def test_saving_keeps_a_draft_and_publishing_makes_it_the_default(self):
        seen = []
        dialog = FlowDraftDialog(two_step_flow(), self.library, on_result=seen.append)
        self.addCleanup(dialog.close)
        self.assertEqual(dialog.plugin_id.text(), "edc")  # 名称里唯一可用的标识词
        self.assertEqual(dialog.steps.rowCount(), 4)
        self.assertEqual(dialog.parameters.rowCount(), 2)
        self.assertEqual([dialog.parameters.item(0, column).text() for column in range(5)],
                         ["selection_ids", "选区编号", "—", "—", "是"])
        self.assertIn("新建结果页", dialog.binding.text())

        saved = dialog.save_draft()
        self.assertEqual((saved["version"], saved["state"], saved["published"]), (1, "draft", False))
        entry = self.library.entry("edc")
        self.assertIsNone(entry.default_version)
        self.assertEqual(self.library.actions(), ())

        published = dialog.publish()
        self.assertEqual((published["version"], published["published"]), (1, True))
        self.assertEqual(self.library.entry("edc").default_version, 1)
        self.assertEqual(self.library.default("edc").state, "usable")
        self.assertEqual([item["plugin_id"] for item in self.library.actions()], ["edc"])
        self.assertEqual(seen, [saved, published])
        self.assertIn("已发布", dialog.status.text())


class FlowRunDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.seed = self.root / "seed"
        self.seed.mkdir()
        self.out = self.root / "out"
        self.out.mkdir()
        self.window = window = control_window()
        self.addCleanup(window.close)
        self.assertTrue(window.load_data(str(write_source(self.root / "source.npz", "A"))))
        window.core.source_identity.future.result(timeout=15)
        self.source_id = window.source_manager.active_id
        self.home = window.left_workspace.current_spec().page_id
        for bounds in SELECTIONS:
            window.selection_controller.page_selections.add(
                self.home, CropSelection("3d", ("X", "Y", "E"), bounds))
        self.library = PersonalLibrary(self.root / "personal")
        window._personal_library = self.library
        session = AgentSession(window, [self.source_id], self.seed, mode="always",
                               memory=TaskMemory(), extra_scopes={"draft"})
        draft = draft_from_calls(reference_calls(session, self.source_id, self.home), name="双选区 EDC")
        saved = session.call("save_draft", {"plugin_id": "dual-edc", "kind": "flow",
                                            "declaration": draft, "request_id": "save-1"})
        self.assertTrue(saved["ok"], saved)
        checked = session.call("validate_draft", {"plugin_id": "dual-edc", "version": saved["version"],
                                                  "request_id": "check-1"})
        self.assertTrue(checked["ok"], checked)

    # ------------------------------------------------------------------ 工具

    def dialog(self, action_id=None):
        dialog = FlowRunDialog(self.window, self.library, action_id=action_id or "library:dual-edc")
        self.addCleanup(dialog.close)
        return dialog

    def pages(self):
        return len(self.window.source_manager.get(self.source_id).page_ids)

    def prepare(self, dialog, *, csv="data.csv", pdf="figure.pdf"):
        dialog.directory_edit.setText(str(self.out))
        index = dialog.page.findData(self.home)
        self.assertGreaterEqual(index, 0)
        dialog.page.setCurrentIndex(index)
        dialog.param_widgets["selection_ids"][1].setText("1, 2")
        dialog.param_widgets["csv_name"][1].setText(csv)
        dialog.param_widgets["pdf_name"][1].setText(pdf)
        self.assertIsNotNone(dialog._prepare(), dialog.status.text())

    # ------------------------------------------------------------------ 控件

    def test_a_shown_panel_keeps_qwidget_methods_and_survives_deactivation(self):
        # An attribute named like a QWidget method (window, result) turns the host's
        # application-level event filter into a fatal error once the panel loses activation.
        dialog = self.dialog()
        for name in ("window", "result", "parentWidget", "close", "show", "isVisible", "actions"):
            self.assertTrue(callable(getattr(dialog, name)), name)
        dialog.show()
        self.app.processEvents()
        dialog.close()
        self.app.processEvents()
        self.assertFalse(dialog.isVisible())
        panel = PersonalPanel(None, window=self.window, library=self.library)
        self.addCleanup(panel.close)
        self.assertTrue(callable(panel.window))
        panel.show()
        self.app.processEvents()
        panel.close()
        self.app.processEvents()
        self.assertFalse(panel.isVisible())

    def test_a_widget_shadowing_window_does_not_abort_the_host_filter(self):
        class Shadowed(QWidget):
            def __init__(self):
                super().__init__()
                self.window = None

        widget = Shadowed()
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        widget.close()
        self.app.processEvents()
        self.assertFalse(widget.isVisible())
        self.assertIsNotNone(self.window.window())

    def test_controls_follow_the_declared_parameter_types(self):
        self.library.mark_usable("typed", self.library.save_draft("typed", "flow", typed_flow()).version, {})
        dialog = self.dialog("library:typed")
        kinds = {name: type(widget).__name__ for name, (_kind, widget) in dialog.param_widgets.items()}
        self.assertEqual(kinds, {"label": "QLineEdit", "target": "QLineEdit", "count": "QSpinBox",
                                 "width": "QDoubleSpinBox", "energy": "QDoubleSpinBox",
                                 "flip": "QCheckBox", "ids": "QLineEdit"})
        self.assertIsInstance(dialog.param_widgets["count"][1], QSpinBox)
        self.assertIsInstance(dialog.param_widgets["energy"][1], QDoubleSpinBox)
        self.assertIsInstance(dialog.param_widgets["flip"][1], QCheckBox)
        self.assertIsInstance(dialog.param_widgets["label"][1], QLineEdit)
        self.assertIn("energy（eV）", [label.text() for label in dialog.findChildren(QLabel)])
        dialog.param_widgets["ids"][1].setText("1，2")
        self.assertEqual(dialog.param_values()["energy"], 0.1)
        self.assertEqual(dialog.param_values()["count"], 3)
        self.assertEqual(dialog.param_values()["ids"], ["1", "2"])
        self.assertFalse(dialog.param_values()["flip"])

    # ------------------------------------------------------------------ 试算

    def test_a_trial_creates_no_page_and_writes_no_file(self):
        dialog = self.dialog()
        self.prepare(dialog)
        current = self.window.left_workspace.current_page_id
        before = self.pages()
        result = dialog.trial()
        self.assertTrue(result["ok"], result)
        self.assertTrue(result["trial"])
        self.assertEqual([step["status"] for step in result["steps"]],
                         ["succeeded", "succeeded", "skipped", "skipped", "skipped"])
        self.assertEqual(self.pages(), before)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.window.left_workspace.current_page_id, current)
        self.assertIn("试算", dialog.summary.text())
        self.assertFalse(dialog.retry_button.isEnabled())

    # ------------------------------------------------------------------ 运行

    def test_a_confirmed_run_creates_the_page_and_the_files(self):
        dialog = self.dialog()
        self.prepare(dialog)
        confirmed = []
        dialog.confirm = lambda text: confirmed.append(text) or True
        current = self.window.left_workspace.current_page_id
        before = self.pages()
        result = dialog.run()
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(confirmed), 1)
        self.assertIn("新建结果页", confirmed[0])
        self.assertIn("data.csv", confirmed[0])
        self.assertIn("figure.pdf", confirmed[0])
        self.assertIn(str(self.out), confirmed[0])
        self.assertEqual(self.pages(), before + 1)
        self.assertEqual(self.window.source_manager.owner_of(result["result_page_ids"][0]),
                         self.source_id)
        self.assertEqual(sorted(item.name for item in self.out.iterdir()), ["data.csv", "figure.pdf"])
        self.assertTrue((self.out / "figure.pdf").read_bytes().startswith(b"%PDF"))
        self.assertEqual(dialog.table.rowCount(), 5)
        self.assertEqual(dialog.table.item(0, 2).text(), "成功")
        self.assertIn("完成", dialog.summary.text())
        # 面板不切换用户当前页面。
        self.assertEqual(self.window.left_workspace.current_page_id, current)
        # 没有失败的步骤，补做按钮保持不可用。
        self.assertFalse(dialog.retry_button.isEnabled())

    def test_only_the_failed_step_is_redone(self):
        dialog = self.dialog()
        self.prepare(dialog)
        dialog.confirm = lambda _text: True
        (self.out / "figure.pdf").write_bytes(b"occupied")
        before = self.pages()
        first = dialog.run()
        self.assertFalse(first["ok"])
        self.assertEqual(first["failed_step"], "pdf")
        self.assertEqual(dialog.table.item(4, 2).text(), "失败")
        self.assertTrue(dialog.retry_button.isEnabled())
        self.assertIn("pdf", dialog.retry_button.toolTip())
        after_failure = self.pages()
        self.assertEqual(after_failure, before + 1)
        (self.out / "figure.pdf").unlink()
        redone = dialog.retry()
        self.assertTrue(redone["ok"], redone)
        self.assertEqual([step["id"] for step in redone["steps"]], ["pdf"])
        self.assertEqual(self.pages(), after_failure)
        self.assertTrue((self.out / "figure.pdf").read_bytes().startswith(b"%PDF"))
        self.assertFalse(dialog.retry_button.isEnabled())
        # 换了文件名后不能再按旧运行编号补做。
        (self.out / "figure.pdf").write_bytes(b"occupied")
        again = dialog.run()
        self.assertFalse(again["ok"])
        self.assertTrue(dialog.retry_button.isEnabled())
        dialog.param_widgets["pdf_name"][1].setText("other.pdf")
        self.assertFalse(dialog.retry_button.isEnabled())

    def test_an_algorithm_step_asks_before_it_reads_the_page(self):
        # The restricted process is stood in for here; what this checks is the panel's own
        # confirmation: what it shows, and that a refusal leaves the page unread.
        library = self.library
        revision = library.save_draft("bgsub", "algorithm", {
            "schema": 1, "kind": "algorithm", "name": "窗口积分", "description": "", "parameters": [],
            "inputs": ["source", "page"],
            "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}],
            "source": "def run(inputs, params):\n    return inputs"})
        library.mark_usable("bgsub", revision.version, {"checked": "static", "problems": 0}, publish=False)
        library.record_test("bgsub", revision.version, {"test": {"passed": True}})
        library.set_default("bgsub", revision.version)
        library.mark_usable("flow-alg", library.save_draft("flow-alg", "flow", {
            "schema": 1, "kind": "flow", "name": "算法流程", "description": "", "parameters": [],
            "inputs": ["source", "page"], "writes": ["page"], "outputs": [],
            "steps": [{"id": "sub", "action": f"library:bgsub@{revision.version}",
                       "digest": revision.digest,
                       "args": {"source_id": "$source", "page_id": "$page"}}]}).version, {})
        session = AgentSession(self.window, [self.source_id], self.out, mode="always", memory=TaskMemory())
        made = session.call("create_result", {"source_id": self.source_id, "page_id": self.home,
                                              "action": "slice_xy", "request_id": "slice"})
        self.assertTrue(made["ok"], made)
        calls = []

        class Runner:
            def __call__(self, declaration, revision, params, target, window=None):
                calls.append(target.spec.page_id)
                return [{"name": "curve", "kind": "curve_1d", "label": "窗口积分", "unit": "a.u.",
                         "axis_unit": "", "axis2_unit": "", "labels": ["窗口积分"], "x_label": "kx",
                         "y_label": "", "arrays": {"x": [0.0, 1.0], "y": [1.0, 2.0]},
                         "summary": {"x": {"shape": [2]}, "y": {"shape": [2]}}}]

        dialog = self.dialog("library:flow-alg")
        index = dialog.page.findData(made["page_id"])
        self.assertGreaterEqual(index, 0)
        dialog.page.setCurrentIndex(index)
        asked = []
        answers = iter([True, False])
        dialog.confirm = lambda text: asked.append(text) or next(answers)
        before = self.pages()
        with patch.object(agent_flows, "isolated_runner", return_value=Runner()):
            refused = dialog.run()
            self.assertFalse(refused["ok"])
            self.assertEqual(refused["steps"][0]["error_code"], "declined")
            self.assertEqual(calls, [])
            self.assertEqual(self.pages(), before)
            asked.clear()
            answers = iter([True, True])
            dialog.confirm = lambda text: asked.append(text) or next(answers)
            accepted = dialog.run()
        self.assertTrue(accepted["ok"], accepted)
        self.assertEqual(calls, [made["page_id"]])
        self.assertEqual(self.pages(), before + 1)
        self.assertEqual(len(asked), 2)
        for expected in ("合成测试：已通过", "计算定义", "kx（无单位）", "ky（无单位）", "a.u.", "XY 切片"):
            self.assertIn(expected, asked[1])

class _NoSources:
    """没有打开任何数据源：Agent 窗口只需要可迭代的列表与活动标识。"""

    active_id = None

    def __iter__(self):
        return iter(())


class _Host(QWidget):
    """Agent 窗口的宿主替身：只给配置、数据源列表和个人库。"""

    def __init__(self, config):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()


def fake_models(key, endpoint, timeout=30):
    return ["deepseek-flash"]


def feed_text(dialog):
    return "\n".join(label.text() for label in dialog.feed.findChildren(QLabel))


class AgentDraftEntryTests(unittest.TestCase):
    """对话里的制作入口：草稿授权开关与「保存为流程」。"""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        self.config = AgentConfig(store=store, sessions=SessionStore(self.root / "sessions"))
        self.host = _Host(self.config)
        self.addCleanup(self.host.close)
        models = patch("bandscope.ui.agent_dialog.list_models", fake_models)
        models.start()
        self.addCleanup(models.stop)
        self.panel = panel = AgentDialog(self.host)
        self.addCleanup(panel.close)
        self._spin(lambda: all(self.config.models.get(provider.id) is not None
                               for provider in self.config.providers))
        self.library = PersonalLibrary(self.root / "personal")

    def _spin(self, done, timeout=10):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            self.app.processEvents()
            time.sleep(0.01)
        self.assertTrue(done())

    def record_calls(self, turn=0):
        """最近一回合成功的工具调用：读取页面、建页、再读取、导出 CSV 与 PDF。"""
        target = {"source_id": "src-1", "page_id": "page-1"}
        calls = [
            ("describe_page", dict(target), {"ok": True, "revision": "a" * 24}),
            ("run_selection_edc", dict(target, revision="a" * 24, register=True, request_id="edc-1",
                                       selection_ids=["1", "2"]),
             {"ok": True, "result_page_id": "page-2"}),
            ("describe_page", {"source_id": "src-1", "page_id": "page-2"},
             {"ok": True, "revision": "b" * 24}),
        ]
        for fmt, kind, name in (("csv", "data", "data.csv"), ("pdf", "figure", "figure.pdf")):
            calls.append(("export_1d", {"source_id": "src-1", "page_id": "page-2",
                                        "revision": "b" * 24, "request_id": fmt + "-1",
                                        "kind": kind, "fmt": fmt, "filename": name},
                          {"ok": True, "filename": name}))
        for name, args, result in calls:
            self.panel.current.entries.append(
                tool_entry(name, args, result, "已执行", "agent", time.time(), turn=turn))

    def test_the_draft_grant_follows_the_checkbox(self):
        panel = self.panel
        self.assertFalse(panel.draft.isChecked())
        plain = panel._grant("Agent", settings=panel._settings())
        self.assertNotIn("draft", plain.scopes)
        self.assertNotIn("save_draft", plain.available())
        panel.draft.setChecked(True)
        granted = panel._grant("Agent", settings=panel._settings())
        self.assertIn("draft", granted.scopes)
        self.assertIn("save_draft", granted.available())
        self.assertIn("validate_draft", granted.available())
        panel.draft.setChecked(False)
        self.assertNotIn("save_draft", panel._grant("Agent", settings=panel._settings()).available())

    def test_saving_a_flow_opens_the_review_panel_with_parameters(self):
        self.host._personal_library = self.library
        self.record_calls()
        dialog = self.panel.save_flow()
        self.assertIsNotNone(dialog, feed_text(self.panel))
        self.assertIsInstance(dialog, FlowDraftDialog)
        draft = dialog.declaration
        self.assertEqual([item["name"] for item in draft["parameters"]],
                         ["selection_ids", "csv_name", "pdf_name"])
        self.assertEqual([step["id"] for step in draft["steps"]],
                         ["describe", "edc", "describe2", "csv", "pdf"])
        self.assertEqual([step["action"] for step in draft["steps"]],
                         ["describe_page", "run_selection_edc", "describe_page",
                          "export_1d", "export_1d"])
        outcome = dialog.publish()
        self.assertEqual((outcome["published"], outcome["version"]), (True, 1))
        self.assertEqual(self.library.default("flow").state, "usable")
        self.assertIn("已发布", feed_text(self.panel))
        self.assertEqual(self.panel.current.entries[-1]["kind"], "notice")

    def test_a_turn_without_successful_calls_explains_itself(self):
        self.host._personal_library = self.library
        self.panel.current.entries.append(
            tool_entry("describe_page", {}, {"ok": False, "error_code": "no_selections"},
                       "× 没有选区", "agent", time.time(), turn=0))
        self.assertIsNone(self.panel.save_flow())
        self.assertIn("没有成功的工具调用", feed_text(self.panel))

    def test_without_a_personal_library_saving_says_so(self):
        self.assertIsNone(self.panel.save_flow())
        self.assertIn("没有个人插件库", feed_text(self.panel))


if __name__ == "__main__":
    unittest.main()
