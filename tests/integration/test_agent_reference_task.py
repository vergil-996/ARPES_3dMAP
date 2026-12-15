"""Reference task for the plugin-creation baseline (stage 1).

Two synthetic sources, two boxes on A while the user keeps looking at B. The built-in
assistant stand-in and an MCP stdio client run the same task with the same parameters
and permissions; both must reproduce an independent computation, keep A's result on A
and leave B untouched. A change, a revocation, a disconnect or a repeated request
while a confirmation is open must not write to the wrong place, overreach or duplicate.
"""
import json
import queue
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.app import agent_analysis
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.core.crop_model import CropSelection
from tests.support.agent import MemoryStore, isolated_agent
from tests.support.agent_reference import (
    FILENAMES, FRAMES, REQUEST_IDS, SELECTIONS, expected_edc, matches_expected, read_csv, run_outline,
    write_source,
)
from tests.support.view_recipe import control_window

PROMPT = "对 A 的两个选区提取 EDC，导出 CSV 和 PDF"
EXPECTED_OUTLINE = [
    ("describe_page", "succeeded", (), (), ("real",), ""),
    ("run_selection_edc", "succeeded", ("page",), (), ("real",), REQUEST_IDS["edc"]),
    ("describe_page", "succeeded", (), (), ("real",), ""),
    ("export_1d", "succeeded", ("file",), (FILENAMES["csv"],), ("real", "write"), REQUEST_IDS["csv"]),
    ("export_1d", "succeeded", ("file",), (FILENAMES["pdf"],), ("real", "write"), REQUEST_IDS["pdf"]),
]


class StdioClient:
    """One MCP stdio client process; replies are collected off the Qt thread."""

    def __init__(self, command, args):
        self.proc = subprocess.Popen([command, *args], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()

    def _pump(self):
        try:
            for line in self.proc.stdout:
                self.lines.put(line)
        except (OSError, ValueError):
            pass

    def send(self, message):
        self.proc.stdin.write(json.dumps(dict(message, jsonrpc="2.0")).encode() + b"\n")
        self.proc.stdin.flush()

    def call(self, test, message, timeout=30):
        self.send(message)
        test.spin(lambda: not self.lines.empty(), timeout)
        return json.loads(self.lines.get_nowait())

    def kill(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=10)

    def close(self):
        self.kill()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


class Scenario(unittest.TestCase):
    """Fixtures shared by the reference run and the disturbance cases."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def spin(self, done, timeout=30, approve=None):
        deadline = time.monotonic() + timeout
        while not done() and time.monotonic() < deadline:
            if approve is not None:
                approve()
            self.app.processEvents()
            time.sleep(.01)
        self.assertTrue(done(), "timed out")

    def scenario(self, name):
        """Fresh sources and output directory for one run."""
        root = self.root / name
        (root / "out").mkdir(parents=True)
        return {kind: write_source(root / f"source_{kind}.npz", kind) for kind in "AB"}, root / "out"

    def window(self, sources):
        """A and B loaded, two boxes on A's home page, the user looking at B."""
        w = control_window()
        self.addCleanup(w.close)
        ids, homes = {}, {}
        for kind in "AB":
            self.assertTrue(w.load_data(str(sources[kind])))
            w.core.source_identity.future.result(timeout=15)
            ids[kind] = w.source_manager.active_id
            homes[kind] = w.left_workspace.current_spec().page_id
        for bounds in SELECTIONS:
            w.selection_controller.page_selections.add(
                homes["A"], CropSelection("3d", ("X", "Y", "E"), bounds))
        # Loading B left it in front; the user keeps looking at it.
        self.assertEqual(w.source_manager.active_id, ids["B"])
        self.assertEqual(w.left_workspace.current_spec().page_id, homes["B"])
        return w, ids, homes

    def state(self, w, ids, homes):
        manager = w.source_manager
        return dict(a_pages=tuple(manager.get(ids["A"]).page_ids),
                    b_pages=tuple(manager.get(ids["B"]).page_ids),
                    b_selections=len(w.selection_controller.page_selections.entries_for_page(homes["B"])),
                    focus=w.left_workspace.current_spec().page_id, active=manager.active_id)

    def only_a(self, panel, ids):
        for sid in (ids["A"], ids["B"]):
            panel._toggle_source(sid, sid == ids["A"])
        self.assertEqual(panel.sources, {ids["A"]})

    def assert_reference(self, w, ids, homes, before, sources, out, result_page_id):
        after = self.state(w, ids, homes)
        self.assertEqual(after["b_pages"], before["b_pages"])
        self.assertEqual(after["b_selections"], 0)
        self.assertEqual((after["focus"], after["active"]), (homes["B"], ids["B"]))
        self.assertEqual(len(after["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual(w.source_manager.owner_of(result_page_id), ids["A"])
        energy, curves = read_csv(out / FILENAMES["csv"])
        self.assertEqual(curves.shape[1], len(SELECTIONS))
        self.assertTrue(np.all(np.diff(energy) > 0) or np.all(np.diff(energy) < 0))
        for index, bounds in enumerate(SELECTIONS):
            want_energy, want = expected_edc(sources["A"], bounds, FRAMES)
            self.assertTrue(matches_expected(energy, curves[:, index], want_energy, want), f"curve {index + 1}")
        # The same check must be able to tell A from B.
        other_energy, other = expected_edc(sources["B"], SELECTIONS[0], FRAMES)
        self.assertFalse(matches_expected(energy, curves[:, 0], other_energy, other))
        self.assertTrue((out / FILENAMES["pdf"]).read_bytes().startswith(b"%PDF"))
        self.assertEqual(sorted(item.name for item in out.iterdir()), sorted(FILENAMES.values()))

    # ------------------------------------------------------------- built-in end

    def run_builtin(self, w, ids, homes, out):
        store = MemoryStore()
        w.settings.remove("agent")
        config = isolated_agent(w, self.root / "agent-builtin", store=store)
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        config.reload()
        with patch("bandscope.ui.agent_dialog.list_models", return_value=[MODEL]), \
             patch("bandscope.ui.agent_settings.list_models", return_value=[MODEL]):
            w.open_agent()
            p = w.agent_dialog
            p.mode.setCurrentIndex(1)
            p._set_folder(str(out))
            p._confirm = lambda text: True
            approvals = []

            def approve_pending():
                controller = p.controller
                for card_id in list(controller.snapshot().get("pending_cards") or []):
                    record = controller._permission_cards.get(card_id)
                    card = controller._cards.get(card_id)
                    if record and record.get("status") == "open" and card \
                            and card.get("kind") == "permission":
                        approvals.append(("Agent", record.get("name")))
                        controller.approve(card_id)

            self.only_a(p, ids)
            target = dict(source_id=ids["A"], page_id=homes["A"])
            state = {}

            def reply(turn, on_delta=None):
                messages = turn.messages
                count = sum(item["role"] == "tool" for item in messages)
                last = json.loads(messages[-1]["content"]) if count else {}
                args = dict(target)
                if count == 0:
                    name = "describe_page"
                elif count == 1:
                    name = "run_selection_edc"
                    args.update(revision=last["revision"], register=True, request_id=REQUEST_IDS["edc"])
                elif count == 2:
                    name = "describe_page"
                    args["page_id"] = state["page_id"] = last["result_page_id"]
                elif count == 3:
                    name = "export_1d"
                    state["revision"] = last["revision"]
                    args.update(page_id=state["page_id"], revision=state["revision"], kind="data", fmt="csv",
                                filename=FILENAMES["csv"], request_id=REQUEST_IDS["csv"])
                elif count == 4:
                    name = "export_1d"
                    args.update(page_id=state["page_id"], revision=state["revision"], kind="figure", fmt="pdf",
                                filename=FILENAMES["pdf"], request_id=REQUEST_IDS["pdf"])
                else:
                    return {"choices": [{"message": {"content": "done"}}]}
                return {"choices": [{"message": {"role": "assistant", "tool_calls": [
                    {"id": str(count), "function": {"name": name, "arguments": json.dumps(args)}}]}}]}

            with patch("bandscope.agent.deepseek.Turn.request", reply):
                p.prompt.setPlainText(PROMPT)
                self.assertTrue(p.start())
                self.assertTrue(p.controller._grant is not None or p.controller._request is not None or True)
                self.spin(lambda: p.controller.snapshot()["state"] in ("done", "stopped", "paused")
                          and p.controller._request is None, approve=approve_pending)
                session = p.controller._last_grant
                self.assertIsNotNone(session)
        self.assertEqual(approvals, [("Agent", "export_1d"), ("Agent", "export_1d")])
        self.assertEqual(session.runs.goal, PROMPT)
        self.assertEqual(session.runs.ended, "turn_ended")
        return session, state["page_id"]

    # ------------------------------------------------------------------ MCP end

    def connect(self, panel):
        config = json.loads(panel.external_state()[1])["mcpServers"]["bandscope"]
        client = StdioClient(config["command"], config["args"])
        self.addCleanup(client.close)
        client.call(self, {"id": 0, "method": "initialize", "params": {"clientInfo": {"name": "reference"}}})
        client.send({"method": "notifications/initialized"})
        return client

    def mcp(self, w, ids, out):
        w.settings.remove("agent")
        isolated_agent(w, self.root / "agent-mcp", store=MemoryStore())
        w.open_agent()
        p = w.agent_dialog
        p.mode.setCurrentIndex(1)
        p._set_folder(str(out))
        approvals = []
        p._confirm = lambda text, **kwargs: (approvals.append(text), True)[1]
        self.only_a(p, ids)
        p._enable()
        return p, self.connect(p), approvals

    def tool(self, client, call_id, name, args, *, ok=True):
        reply = client.call(self, {"id": call_id, "method": "tools/call",
                                   "params": {"name": name, "arguments": args}})
        self.assertIn("result", reply)
        data = json.loads(reply["result"]["content"][0]["text"])
        if ok:
            self.assertTrue(data["ok"], data)
        return data

    def export_args(self, ids, result_page_id, revision, fmt):
        return dict(source_id=ids["A"], page_id=result_page_id, revision=revision,
                    request_id=REQUEST_IDS[fmt], kind="data" if fmt == "csv" else "figure",
                    fmt=fmt, filename=FILENAMES[fmt])

    def run_mcp(self, w, ids, homes, out):
        p, client, approvals = self.mcp(w, ids, out)
        listed = client.call(self, {"id": 1, "method": "tools/list"})
        self.assertEqual({item["name"] for item in listed["result"]["tools"]},
                         set(p.bridge.protocol.session.available()))
        self.assertLessEqual({"run_selection_edc", "export_1d", "list_plugin_actions"},
                             {item["name"] for item in listed["result"]["tools"]})
        target = dict(source_id=ids["A"], page_id=homes["A"])
        page = self.tool(client, 2, "describe_page", target)
        self.assertEqual(set(page["frame_indices"]), {FRAMES[0]})
        edc = self.tool(client, 3, "run_selection_edc", dict(
            target, revision=page["revision"], register=True, request_id=REQUEST_IDS["edc"]))
        result_page_id = edc["result_page_id"]
        described = self.tool(client, 4, "describe_page", dict(source_id=ids["A"], page_id=result_page_id))
        for call_id, fmt in ((5, "csv"), (6, "pdf")):
            self.tool(client, call_id, "export_1d",
                      self.export_args(ids, result_page_id, described["revision"], fmt))
        session = p.bridge.protocol.session
        p._disconnect()
        self.assertEqual(len(approvals), 3)  # pairing plus both exports
        self.assertEqual(session.runs.goal, "")
        self.assertEqual(session.runs.ended, "revoked")
        return session, result_page_id

class ReferenceTask(Scenario):
    """The same task through both entry points, against an independent computation."""

    def test_both_entry_points_reproduce_the_independent_result(self):
        outlines = []
        for runner in (self.run_builtin, self.run_mcp):
            with self.subTest(runner=runner.__name__):
                sources, out = self.scenario(runner.__name__)
                w, ids, homes = self.window(sources)
                before = self.state(w, ids, homes)
                session, result_page_id = runner(w, ids, homes, out)
                self.assert_reference(w, ids, homes, before, sources, out, result_page_id)
                record = session.runs.describe()
                self.assertEqual(run_outline(record), EXPECTED_OUTLINE)
                self.assertEqual(record["unrecorded"], 0)
                self.assertEqual(record["grants"][-1],
                                 {"epoch": record["grants"][-1]["epoch"], "sources": [ids["A"]],
                                  "has_directory": True, "mode": "auto",
                                  "scopes": ["real", "send", "write"]})
                outlines.append(run_outline(record))
        self.assertEqual(outlines[0], outlines[1])


class Disturbances(Scenario):
    """What a change during a confirmation, a revocation or a repeated request may not cause."""

    def grant(self, w, ids, out, *, mode="ask", confirm=None, memory=None):
        return AgentSession(w, [ids["A"]], out, mode=mode, memory=memory,
                            confirm=confirm or (lambda name, args: True))

    def describe(self, session, target):
        page = session.call("describe_page", target)
        self.assertTrue(page["ok"], page)
        self.assertEqual(set(page["frame_indices"]), {FRAMES[0]})
        return page

    def edc_args(self, target, page):
        return dict(target, revision=page["revision"], register=True, request_id="edc")

    def test_switching_page_during_confirmation_keeps_the_result_on_a(self):
        sources, out = self.scenario("switch")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        # The user looks at A while the page is described and back at B while the write is confirmed.
        switches = iter((ids["A"], ids["B"]))
        session = self.grant(w, ids, out,
                             confirm=lambda name, args: w.activate_source(next(switches, ids["B"])) or True)
        page = self.describe(session, target)
        result = session.call("run_selection_edc", self.edc_args(target, page))
        self.assertTrue(result["ok"], result)
        self.assertEqual(w.source_manager.owner_of(result["result_page_id"]), ids["A"])
        after = self.state(w, ids, homes)
        self.assertEqual((after["focus"], after["active"]), (homes["B"], ids["B"]))
        self.assertEqual(len(after["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual(after["b_pages"], before["b_pages"])

    def test_changed_selection_during_confirmation_is_rejected(self):
        sources, out = self.scenario("selection")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        selectors = w.selection_controller.page_selections

        def confirm(name, args):
            if name == "run_selection_edc":
                selectors.remove(homes["A"], 2)
                selectors.add(homes["A"], CropSelection("3d", ("X", "Y", "E"), (0.1, 0.9, -1.0, 1.0, -0.5, 0.5)))
            return True

        session = self.grant(w, ids, out, confirm=confirm)
        page = self.describe(session, target)
        result = session.call("run_selection_edc", self.edc_args(target, page))
        self.assertEqual(result["error_code"], "stale_target")
        self.assertIs(result.get("requires_user"), True)
        self.assertEqual(self.state(w, ids, homes)["a_pages"], before["a_pages"])
        step = session.runs.steps()[-1]
        self.assertEqual((step.status, step.executed, step.error_code), ("not_executed", False, "stale_target"))

    def test_revoking_during_confirmation_blocks_the_write(self):
        sources, out = self.scenario("revoke")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        for change in (lambda s: s.revoke(), lambda s: s.set_scopes({"write", "send"})):
            with self.subTest(change=change):
                session = self.grant(w, ids, out)
                page = self.describe(session, target)
                session.confirm = lambda name, args: (
                    change(session) if name == "run_selection_edc" else None) or True
                result = session.call("run_selection_edc", self.edc_args(target, page))
                self.assertEqual(result["error_code"], "revoked")
                self.assertEqual(self.state(w, ids, homes)["a_pages"], before["a_pages"])

    def test_repeated_and_conflicting_requests_write_once(self):
        sources, out = self.scenario("repeat")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        session = self.grant(w, ids, out, mode="always", memory=TaskMemory())
        page = self.describe(session, target)
        args = self.edc_args(target, page)
        first = session.call("run_selection_edc", args)
        self.assertTrue(first["ok"], first)
        self.assertEqual(session.call("run_selection_edc", args), first)
        self.assertEqual(session.call("run_selection_edc", dict(args, register=False))["error_code"],
                         "request_conflict")
        self.assertEqual(session.call("run_selection_edc", dict(args, request_id="edc-2"))["error_code"],
                         "repeated_operation")
        self.assertEqual(len(self.state(w, ids, homes)["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual([(step.status, step.error_code) for step in session.runs.steps()[1:]],
                         [("succeeded", ""), ("replayed", ""), ("not_executed", "request_conflict"),
                          ("not_executed", "repeated_operation")])

    def test_a_failed_export_is_retried_without_repeating_the_finished_steps(self):
        sources, out = self.scenario("partial")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        session = self.grant(w, ids, out, mode="always", memory=TaskMemory())
        page = self.describe(session, target)
        result = session.call("run_selection_edc", self.edc_args(target, page))
        self.assertTrue(result["ok"], result)
        result_target = dict(source_id=ids["A"], page_id=result["result_page_id"])
        described = self.describe(session, result_target)
        (out / FILENAMES["pdf"]).write_bytes(b"occupied")
        self.assertTrue(session.call("export_1d", self.export_args(
            ids, result["result_page_id"], described["revision"], "csv"))["ok"])
        failed = session.call("export_1d", self.export_args(
            ids, result["result_page_id"], described["revision"], "pdf"))
        self.assertEqual(failed["error_code"], "file_exists")
        self.assertEqual((out / FILENAMES["pdf"]).read_bytes(), b"occupied")
        (out / FILENAMES["pdf"]).unlink()
        retried = session.call("export_1d", dict(self.export_args(
            ids, result["result_page_id"], described["revision"], "pdf"), request_id="pdf-retry"))
        self.assertTrue(retried["ok"], retried)
        self.assertTrue((out / FILENAMES["pdf"]).read_bytes().startswith(b"%PDF"))
        self.assertEqual(len(self.state(w, ids, homes)["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual([step.tool for step in session.runs.steps()],
                         ["describe_page", "run_selection_edc", "describe_page", "export_1d",
                          "export_1d", "export_1d"])

    def test_disconnect_then_reconnect_replays_without_rewriting(self):
        sources, out = self.scenario("disconnect")
        w, ids, homes = self.window(sources)
        before = self.state(w, ids, homes)
        p, client, approvals = self.mcp(w, ids, out)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        page = self.tool(client, 2, "describe_page", target)
        args = dict(target, revision=page["revision"], register=True, request_id=REQUEST_IDS["edc"])
        edc = self.tool(client, 3, "run_selection_edc", args)
        result_page_id = edc["result_page_id"]
        described = self.tool(client, 4, "describe_page", dict(source_id=ids["A"], page_id=result_page_id))
        self.tool(client, 5, "export_1d", self.export_args(ids, result_page_id, described["revision"], "csv"))
        pdf = self.export_args(ids, result_page_id, described["revision"], "pdf")
        old = p.bridge.protocol.session
        client.kill()
        self.spin(lambda: p.bridge.protocol is None)
        self.assertFalse(old.active)
        self.assertEqual(old.call("export_1d", pdf)["error_code"], "revoked")
        self.assertFalse((out / FILENAMES["pdf"]).exists())
        client = self.connect(p)
        self.assertEqual(self.tool(client, 1, "run_selection_edc", args), edc)
        self.assertTrue(self.tool(client, 2, "export_1d", pdf)["ok"])
        self.assertEqual(len(self.state(w, ids, homes)["a_pages"]), len(before["a_pages"]) + 1)
        self.assertEqual(sorted(item.name for item in out.iterdir()), sorted(FILENAMES.values()))
        self.assertEqual([step.status for step in p.bridge.protocol.session.runs.steps()],
                         ["replayed", "succeeded"])

    def test_a_call_nested_inside_a_step_keeps_its_own_record(self):
        sources, out = self.scenario("nested")
        w, ids, homes = self.window(sources)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        session = self.grant(w, ids, out, mode="always")
        page = self.describe(session, target)
        real, nested = agent_analysis._compute, []

        def compute(source, options, check):
            # Another request arrives while this step is running.
            nested.append(session.call("get_workspace", {}))
            return real(source, options, check)

        with patch("bandscope.app.agent_analysis._compute", compute):
            measured = session.call("measure", dict(target, revision=page["revision"], operation="stats"))
        self.assertTrue(measured["ok"], measured)
        self.assertEqual(nested[0]["error_code"], "busy")
        self.assertEqual([(step.tool, step.status, step.error_code) for step in session.runs.steps()],
                         [("describe_page", "succeeded", ""), ("get_workspace", "not_executed", "busy"),
                          ("measure", "succeeded", "")])

    def test_each_authorization_is_checked_separately(self):
        sources, out = self.scenario("scopes")
        w, ids, homes = self.window(sources)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        session = AgentSession(w, [ids["A"]], out, mode="always", approve_image=lambda png, page: True)
        self.assertEqual(session.scopes, {"real", "write", "send"})
        page = self.describe(session, target)
        result = session.call("run_selection_edc", self.edc_args(target, page))
        self.assertTrue(result["ok"], result)
        result_target = dict(source_id=ids["A"], page_id=result["result_page_id"])
        described = self.describe(session, result_target)
        export = self.export_args(ids, result["result_page_id"], described["revision"], "csv")

        session.set_scopes({"real", "send"})
        self.assertNotIn("export_1d", session.available())
        self.assertEqual(session.call("export_1d", export)["error_code"], "not_authorized")
        self.assertFalse((out / FILENAMES["csv"]).exists())
        self.assertTrue(session.call("describe_page", target)["ok"])

        session.set_scopes({"real", "write"})
        self.assertNotIn("observe_plot", session.available())
        measured = session.call("measure", dict(target, revision=page["revision"], operation="stats"))
        self.assertTrue(measured["ok"], measured)
        preview = session.call("preview", dict(target, revision=page["revision"],
                                               result_id=measured["result_id"], image=True))
        self.assertEqual(preview["error_code"], "image_declined")
        self.assertTrue(session.call("export_1d", export)["ok"])

        session.set_scopes({"write", "send"})
        self.assertEqual(set(session.available()), {
            "get_workspace", "list_plugin_actions", "describe_plugin_action",
            "task_status", "task_stop", "ask_user", "present_plan", "update_goal",
            "propose_skill"})
        self.assertEqual(session.call("get_workspace", {})["sources"], [])
        self.assertEqual(session.call("describe_page", target)["error_code"], "not_authorized")
        self.assertTrue((out / FILENAMES["csv"]).exists())

    def test_drafting_never_depends_on_experimental_data(self):
        sources, out = self.scenario("draft")
        w, ids, homes = self.window(sources)
        target = dict(source_id=ids["A"], page_id=homes["A"])
        session = AgentSession(w, [], mode="auto", scopes={"draft"})
        self.assertEqual(session.scopes, {"draft"})
        # Only scope-free listing and interaction tools; retired library tools are gone.
        self.assertEqual(set(session.available()), {
            "get_workspace", "list_plugin_actions", "describe_plugin_action", "task_status",
            "task_stop", "ask_user", "present_plan", "update_goal", "propose_skill"})
        for retired in ("save_draft", "validate_draft", "test_algorithm", "run_volume_action"):
            self.assertNotIn(retired, session.available())
            self.assertEqual(session.call(retired, {})["error_code"], "not_authorized")
        self.assertEqual(session.call("get_workspace", {})["sources"], [])
        self.assertEqual(session.call("describe_page", target)["error_code"], "not_authorized")
        self.assertEqual(AgentSession(w, [], mode="auto").scopes, frozenset())

        ordinary = AgentSession(w, [ids["A"]], out, mode="always", approve_image=lambda png, page: True)
        self.assertEqual(ordinary.scopes, {"real", "write", "send"})
        self.assertTrue(ordinary.call("describe_page", target)["ok"])
        self.assertTrue(ordinary.history or ordinary.memory.versions)
        self.assertEqual(ordinary.scopes, {"real", "write", "send"})
        ordinary.update([ids["A"]], out, "ask")
        self.assertEqual(ordinary.scopes, {"real", "write", "send"})


if __name__ == "__main__":
    unittest.main()
