"""Write boundaries for the built-in agent. No network, real input files or user settings."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np

from bandscope.builtin.agent import one_shot
from bandscope.builtin.agent.jobs import CancelToken
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.tools import Rejected, chat_toolset
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot


class WriteBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        ctx = SimpleNamespace(data_dir=self.root / "agent", settings_store=lambda: None,
                              publish=lambda *args: None, contributions=lambda *_: ())
        source = SimpleNamespace(source_id="s", display_name="sample")
        page = SimpleNamespace(source_id="s", page_id="p", title="curve", provenance={}, state_version=1)
        workspace = SimpleNamespace(
            list_sources=lambda: [source], list_views=lambda: [], list_pages=lambda *args: [page],
            active_view=lambda: None, active_page=lambda: page, get_page=lambda pid: page if pid == "p" else None)
        self.exporter = SimpleNamespace(list_formats=lambda _: ["csv"], export_page=Mock())
        self.rt = AgentRuntime(ctx, workspace=workspace, export=self.exporter, export_dir=self.root,
                               provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.rt.close)
        self.rt.set_authorization_level("always")
        self.rt.toggle_source(self.rt.active_session_id, "s", True)
        curve = DataSnapshot(DataScope.DISPLAYED_CURRENT, DataKind.CURVE_1D, "s", np.array([1., 3.]),
                             (AxisSpec("E", "energy", "eV", np.array([0., 2.]), True, True),), 1, page_id="p")
        self.rt._snapshot_for_page = lambda pid: (curve, None)
        self.args = dict(page_id="p", fmt="csv", filename="values.csv", request_id="export")
        self.token = CancelToken()

    def export(self, **changes):
        return self.rt.execute_tool("export_1d", dict(self.args, **changes), cancel_token=self.token)

    def test_cancel_between_validation_and_write(self):
        self.exporter.list_formats = lambda _: self.token.cancel()
        receipt = self.export()
        self.assertEqual(receipt["error_code"], "cancelled")
        self.assertFalse(receipt["executed"])
        self.exporter.export_page.assert_not_called()
        self.assertFalse((self.root / "values.csv").exists())

    def test_export_reply_lost_after_file_exists_and_same_request_not_repeated(self):
        def write_then_timeout(page, fmt, path, overwrite):
            Path(path).write_bytes(b"energy,signal\n0,33\n")
            raise TimeoutError("lost confirmation")

        self.exporter.export_page.side_effect = write_then_timeout
        result = self.export()
        self.assertEqual(result["error_code"], "write_unknown")
        self.assertTrue(result["executed"])
        self.assertEqual(result["filename"], "values.csv")
        self.assertEqual((self.root / result["filename"]).read_bytes(), b"energy,signal\n0,33\n")
        self.assertEqual(self.export()["error_code"], "write_unknown")
        self.assertEqual(self.export(filename="other.csv")["error_code"], "request_conflict")
        self.exporter.export_page.assert_called_once()

    def test_export_after_cancel_keeps_file_receipt_and_session_scoped_retry(self):
        def write(page, fmt, path, overwrite):
            with Path(path).open("xb") as stream:
                stream.write(b"0,33\n")
            self.token.cancel()
            return {"ok": True}

        self.exporter.export_page.side_effect = write
        result = self.export()
        self.assertTrue(result["ok"] and result["executed"])
        self.assertEqual(result["bytes_written"], 5)
        self.token = CancelToken()
        self.assertEqual(self.export(), result)
        self.exporter.export_page.assert_called_once()
        self.rt.create_session("another", persist=False)
        self.assertTrue(self.export(filename="second.csv")["ok"])
        self.assertEqual(self.exporter.export_page.call_count, 2)

    def test_uncertain_handler_and_command_writes_are_not_retried(self):
        from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
        from bandscope.contracts.services import EXT_AGENT_TOOLS

        writes = []

        def lost(_params):
            writes.append("handler")
            raise RuntimeError("reply lost after commit")

        def command(_name, **_params):
            writes.append("command")
            return SimpleNamespace(ok=False, code="command_failed", message="reply lost after commit")

        def rejected(_params):
            return {"ok": False, "error_code": "invalid_arguments", "executed": False}

        self.rt.shell = SimpleNamespace(execute_command=command)
        actions = [
            AgentToolContribution("lab:save", "Save", "Save", handler=lost, op_class=AuthorizationClass.SENSITIVE),
            AgentToolContribution("lab:command", "Save", "Save", command_id="lab:save_command",
                                  op_class=AuthorizationClass.SENSITIVE),
            AgentToolContribution("lab:read", "Read", "Read", handler=lost),
            AgentToolContribution("lab:reject", "Preflight", "Preflight", handler=rejected,
                                  op_class=AuthorizationClass.SENSITIVE),
        ]
        self.rt.ctx.contributions = lambda point: actions if point == EXT_AGENT_TOOLS else ()
        grant = self.rt.pair_mcp_session("lab")
        for key in ("lab:save", "lab:command"):
            with self.subTest(key=key):
                first = grant.call(key, {}, request_id=key)
                retry = grant.call("run_plugin_action", {"tool_id": key, "params": {}, "request_id": key})
                for result in (first, retry):
                    self.assertEqual(result["error_code"], "write_unknown")
                    self.assertFalse(result["retryable"])
                    self.assertIsNot(result.get("executed"), False)
        self.assertEqual(writes, ["handler", "command"])
        self.assertEqual(grant.call("lab:read", {})["error_code"], "action_failed")
        rejected_result = grant.call("lab:reject", {}, request_id="preflight")
        self.assertEqual(rejected_result["error_code"], "invalid_arguments")
        self.assertFalse(rejected_result["executed"])
        again = grant.call("lab:save", {}, request_id="another")
        self.assertEqual(again["error_code"], "write_unknown")
        self.assertEqual(writes, ["handler", "command", "handler", "handler"])

    def test_mode_restrictions_and_normal_view(self):
        read = chat_toolset("analysis", "plan")["run_selection_edc"]
        read.validate(dict(request_id="preview", register=False))
        with self.assertRaises(Rejected):
            read.validate(dict(request_id="blocked", register=True))
        normal = chat_toolset("analysis")
        normal["run_selection_edc"].validate(dict(request_id="allowed", register=True))
        self.assertNotIn("run_oneshot_code", normal)
        self.assertIn("run_oneshot_code", chat_toolset("analysis", oneshot=True))
        self.assertNotIn("run_oneshot_code", chat_toolset("analysis", "plan", oneshot=True))
        self.rt.config.chat_only = True
        self.assertIn("ask_user", chat_toolset("analysis", chat_only=True))
        self.assertEqual(self.export()["error_code"], "not_authorized")
        self.exporter.export_page.assert_not_called()

    def _run_outputs(self, child, request="outputs"):
        spec = dict(request_id=request, inputs=[dict(name="line", kind="curve", page_id="p")],
                    code="def compute(inputs, params):\n    return {}\n",
                    outputs=[dict(name=name, kind="curve", filename=f"{name}.npz", axes=["E"])
                             for name in ("a", "b")])
        self.rt.oneshot_runner_factory = lambda *_: one_shot.FakeRunner(execute=child)
        with patch.object(one_shot, "isolation_status", return_value={"ok": True}):
            return self.rt.execute_tool("run_oneshot_code", spec, cancel_token=self.token)

    @staticmethod
    def _calculate(work, *, arrays, **_kwargs):
        work.mkdir()
        y = arrays["0_data"]
        np.savez(work / "result.npz", out_0=2 * y, out_1=2 * y + 1)
        return 0, {"state": "exited"}

    def test_cancel_before_and_after_calculation_before_any_disk_output(self):
        def cancel_after_compute(*args, **kwargs):
            result = self._calculate(*args, **kwargs)
            self.token.cancel()
            return result

        child = Mock(side_effect=cancel_after_compute)
        self.token.cancel()
        self.assertFalse(self._run_outputs(child)["executed"])
        child.assert_not_called()
        self.token = CancelToken()
        result = self._run_outputs(child)
        self.assertEqual(result["error_code"], "cancelled")
        self.assertEqual(result["saved_files"], [])
        self.assertFalse((self.root / "a.npz").exists())
        child.assert_called_once()

    def test_second_output_preflight_and_partial_replay(self):
        a, b = self.root / "a.npz", self.root / "b.npz"
        b.write_bytes(b"original")
        child = Mock(side_effect=self._calculate)
        collision = self._run_outputs(child)
        self.assertEqual(collision["error_code"], "file_exists")
        self.assertFalse(collision["executed"])
        self.assertFalse(a.exists())
        self.assertEqual(b.read_bytes(), b"original")
        child.assert_not_called()
        b.unlink()
        save = np.savez

        def competing_writer(stream, *args, **kwargs):
            save(stream, *args, **kwargs)
            if getattr(stream, "name", "") == str(a):
                b.write_bytes(b"new owner")

        with patch.object(one_shot.np, "savez", side_effect=competing_writer):
            partial = self._run_outputs(child)
        self.assertEqual(partial["error_code"], "file_exists")
        self.assertTrue(partial["executed"] and partial["partial"])
        self.assertEqual(partial["saved_files"], [str(a)])
        self.assertEqual(partial["artifacts"][0]["ref"], "a.npz")
        with np.load(a, allow_pickle=False) as result:
            np.testing.assert_array_equal(result["output"], [2., 6.])
        self.assertEqual(b.read_bytes(), b"new owner")
        self.assertEqual(self._run_outputs(child), partial)
        child.assert_called_once()
