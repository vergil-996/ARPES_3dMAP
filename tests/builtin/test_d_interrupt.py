"""4C. Compare saved task records with real files across background export interruptions."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.jobs import JobRunner
from bandscope.builtin.agent.runtime import AgentRuntime


class DeferredExportTests(unittest.TestCase):
    CSV = b"energy,intensity\n1,7\n"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.output = root / "exports"
        self.output.mkdir()
        self.path = self.output / "curve.csv"
        self.args = {"page_id": "curve", "filename": self.path.name, "fmt": "csv", "request_id": "save_curve"}
        self.clock = 1.0
        self.requests = 0
        self.offered = []
        self.exports = []
        self.release = threading.Event()
        self.boundary = threading.Event()
        self.pause_before_write = False
        self.fail_after_write = False
        source = SimpleNamespace(source_id="s", display_name="合成数据")
        page = SimpleNamespace(page_id="curve", source_id="s", title="曲线", page_kind="builtin:home",
                               state_version=1, provenance={})
        view = SimpleNamespace(page_id="curve", source_id="s", view_id="v", is_focused=True, view_state="active")
        workspace = SimpleNamespace(
            list_sources=lambda: [source], list_views=lambda: [view],
            list_pages=lambda source_id=None: [page] if source_id in (None, "s") else [],
            active_view=lambda: view, active_page=lambda: page,
            get_page=lambda pid: page if pid == "curve" else None,
        )
        ctx = SimpleNamespace(data_dir=root / "agent", plugin_id="builtin.agent", settings_store=lambda: None,
                              publish=lambda *a, **kw: None, contributions=lambda ext: ())
        self.rt = AgentRuntime(ctx, workspace=workspace, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.rt.close)
        self.rt.jobs.close()
        self.jobs = self.rt.jobs = JobRunner(max_heavy=1, clock=lambda: self.clock)
        self.addCleanup(self._release_worker)
        self.rt.config.set_unsaved(Provider("1" * 16, "fixture", "http://localhost", "offline", ""))
        self.rt.config.set_limits(steps=4)
        self.rt.auth.set_level("always")
        self.rt.export = SimpleNamespace(list_formats=lambda pid: ["csv"], export_page=self._export)
        self.rt.set_export_directory(self.output)
        self.ctrl = self.rt.controller()
        self.rt.toggle_source(self.ctrl.session_id, "s", True)
        self.ctrl.transport = self._transport

    def _transport(self, settings, body, timeout, on_delta=None):
        self.requests += 1
        self.offered.append({item["function"]["name"] for item in body.get("tools", ())})
        msg = {"role": "assistant", "content": "本次请求结束。"}
        if self.requests == 1:
            msg.update(content="", tool_calls=[{
                "id": "csv", "type": "function",
                "function": {"name": "export_1d", "arguments": json.dumps(self.args)},
            }])
        return {"choices": [{"message": msg, "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}]}

    def _export(self, page_id, fmt, path, overwrite=False):
        self.exports.append((page_id, fmt, Path(path), overwrite))
        if self.pause_before_write:
            self._wait_at_boundary()
        with Path(path).open("xb") as stream:
            stream.write(self.CSV)
        if not self.pause_before_write:
            self._wait_at_boundary()
        if self.fail_after_write:
            raise OSError("simulated disconnect after file close")
        return {"ok": True, "path": str(path), "bytes_written": len(self.CSV)}

    def _wait_at_boundary(self):
        self.boundary.set()
        if not self.release.wait(10):
            raise TimeoutError("export was not released")

    def _release_worker(self):
        self.release.set()
        deadline = time.monotonic() + 5
        while self.jobs.stats()["running_heavy"] and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(self.jobs.stats()["running_heavy"], "export worker did not exit")

    def _send_until(self, ready):
        self.assertTrue(self.ctrl.send("把当前曲线导出为表格。")["ok"])
        deadline = time.monotonic() + 5
        while not ready() and time.monotonic() < deadline:
            self.ctrl.tick()
            if self.ctrl.state in ("idle", "error", "waiting_permission"):
                break
            time.sleep(.005)
        self.assertTrue(ready(), (self.ctrl.state, self.ctrl.last_error))

    def _saved_operation(self):
        saved = self.rt.sessions_store.load(self.ctrl.session_id)
        ops = [op for op in saved.task.get("operations", ()) if op["tool"] == "export_1d"]
        self.assertEqual(len(ops), 1, ops)
        op = ops[0]
        self.assertEqual(op["request_id"], self.args["request_id"])
        self.assertEqual(op["target"]["filename"], self.path.name)
        self.assertEqual(op["target"]["page_id"], self.args["page_id"])
        self.assertTrue(op["target"].get("directory_digest"))
        return op

    def _receipt(self):
        saved = self.rt.sessions_store.load(self.ctrl.session_id)
        entries = [e for e in saved.entries if e["kind"] == "tool" and e["name"] == "export_1d"]
        self.assertEqual(len(entries), 1, entries)
        return entries[0]["result"]

    def _assert_written_once(self):
        self.assertEqual(self.exports, [("curve", "csv", self.path, False)])
        self.assertEqual(list(self.output.iterdir()), [self.path])
        self.assertEqual(self.path.read_bytes(), self.CSV)

    def test_durable_intent_before_write_and_single_successful_settlement(self):
        self.pause_before_write = True
        self._send_until(self.boundary.is_set)
        self.assertFalse(self.path.exists())
        started = self._saved_operation()
        self.assertEqual(started["state"], "in_progress")
        self._release_worker()
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self._assert_written_once()
        self.assertTrue(self._receipt()["ok"])
        op = self._saved_operation()
        self.assertEqual(op["op_id"], started["op_id"])
        self.assertEqual(op["state"], "applied")
        self.assertIn(self.path.name, op["artifacts"])
        replay = self.rt.execute_tool("export_1d", self.args, session_id=self.ctrl.session_id,
                                      task_id=self.ctrl.task.id, record_call=False)
        self.assertTrue(replay["ok"], replay)
        self._assert_written_once()

    def _interrupt(self, action):
        self._send_until(self.boundary.is_set)
        self.assertEqual(self.path.exists(), not self.pause_before_write)
        if action == "timeout":
            self.clock += 600
            self.ctrl.tick()
        elif action == "close":
            self.ctrl.close()
        elif action == "revoke":
            self.rt.toggle_source(self.ctrl.session_id, "s", False)
        elif action == "service_error":
            self.fail_after_write = True
        else:
            self.ctrl.stop()
        self._release_worker()
        if action != "close":
            self.assertIn(self.ctrl.wait_idle(), ("idle", "error"))
        self._assert_written_once()
        result = self._receipt()
        self.assertIsNot(result.get("executed"), False, result)
        op = self._saved_operation()
        self.assertIn(op["state"], ("applied", "partial", "unknown"), op)
        if op["state"] == "unknown":
            self.assertEqual(result.get("error_code"), "write_unknown", result)
            self.assertEqual(op["error_code"], "write_unknown")
        else:
            self.assertIn(self.path.name, op["artifacts"])
        if action in ("stop", "close"):
            self.assertEqual(self.requests, 1)
        else:
            self.assertLessEqual(self.requests, 2)

    def test_stop_after_file_creation(self):
        self._interrupt("stop")

    def test_timeout_after_file_creation(self):
        self._interrupt("timeout")

    def test_service_disconnect_after_file_creation(self):
        self._interrupt("service_error")

    def test_source_revoked_before_result_delivery(self):
        self._interrupt("revoke")
        self.assertFalse(self._receipt()["ok"])

    def test_inflight_export_can_finish_after_stop(self):
        # The service has the target already. Cancelling the scheduler cannot
        # prove that this non-cooperative writer has not changed it.
        self.pause_before_write = True
        self._interrupt("stop")

    def test_close_and_reopen_do_not_reissue_the_write(self):
        self._interrupt("close")
        reopened = ChatController(self.rt, session_id=self.ctrl.session_id, transport=self._transport)
        self.addCleanup(reopened.close)
        reopened.tick()
        self.assertEqual(self.requests, 1)
        self._assert_written_once()

    def test_stop_while_still_queued_never_dispatches(self):
        self.jobs.submit(lambda token, progress: self.release.wait(10), kind="occupied", heavy=True)
        self._send_until(lambda: self.jobs.pending_count() == 1)
        self.ctrl.stop()
        self._release_worker()
        self.assertEqual(self.jobs.pending_count(), 0)
        self.assertEqual(self.exports, [])
        self.assertFalse(self.path.exists())
        self.assertIs(self._receipt()["executed"], False)
        self.assertEqual(self._saved_operation()["state"], "not_executed")
        self.assertEqual(self.requests, 1)

    def test_stop_during_format_lookup_prevents_exporter_entry(self):
        def formats(page_id):
            self._wait_at_boundary()
            return ["csv"]

        self.rt.export.list_formats = formats
        self._send_until(self.boundary.is_set)
        self.ctrl.stop()
        self._release_worker()
        self.assertEqual(self.exports, [])
        self.assertFalse(self.path.exists())
        self.assertFalse(self._receipt()["ok"])
        # The controller may lose a running job's final cancellation receipt.
        self.assertIn(self._saved_operation()["state"], ("not_executed", "unknown"))

    def _assert_unoffered_export_is_rejected(self):
        self.release.set()
        self.ctrl.send("导出当前曲线。", wait=True)
        self.assertNotIn("export_1d", self.offered[0])
        self.assertEqual(self.exports, [])
        self.assertFalse(self.path.exists())
        self.assertTrue(all(op["state"] == "not_executed" for op in self.ctrl.task.operations))

    def test_unapproved_plan_does_not_write(self):
        self.ctrl.set_builtin("plan")
        self._assert_unoffered_export_is_rejected()

    def test_chat_only_does_not_write(self):
        self.rt.config.set_limits(chat_only=True)
        self._assert_unoffered_export_is_rejected()

    def test_existing_file_cannot_be_claimed_as_this_export(self):
        self.path.write_bytes(b"unrelated")
        self.ctrl.send("导出当前曲线。", wait=True)
        self.assertEqual(self.exports, [])
        self.assertEqual(self.path.read_bytes(), b"unrelated")
        self.assertEqual(self._receipt()["error_code"], "file_exists")
        self.assertIs(self._receipt()["executed"], False)
        self.assertTrue(all(op["state"] == "not_executed" for op in self.ctrl.task.operations))

    def test_declining_permission_does_not_dispatch_or_leave_an_unknown_write(self):
        self.rt.auth.set_level("ask")
        self.release.set()
        self.ctrl.send("导出当前曲线。", wait=True)
        self.assertEqual(self.ctrl.state, "waiting_permission")
        card, = (c for c in self.ctrl.cards.values() if c["kind"] == "permission")
        self.ctrl.decline_permission(card["card_id"])
        self.assertEqual(self.ctrl.wait_idle(), "idle")
        self.assertFalse(self._receipt()["ok"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.exports, [])
        self.assertTrue(all(op["state"] == "not_executed" for op in self.ctrl.task.operations))

    def test_failure_to_persist_intent_blocks_export(self):
        original_save = self.rt.sessions_store.save

        def save(session):
            if any(op.get("state") == "in_progress" for op in (session.task or {}).get("operations", ())):
                raise OSError("synthetic storage failure")
            return original_save(session)

        self.release.set()
        with patch.object(self.rt.sessions_store, "save", side_effect=save):
            self.ctrl.send("导出当前曲线。", wait=True)
        self.assertEqual(self.exports, [])
        self.assertFalse(self.path.exists())
        self.assertEqual(self._receipt()["error_code"], "intent_persist_failed")
        self.assertIs(self._receipt()["executed"], False)
        self.assertTrue(all(op["state"] == "not_executed" for op in self.ctrl.task.operations))

    def test_storage_error_settles_batch_and_only_a_new_turn_can_try_another_write(self):
        original_save = self.rt.sessions_store.save
        attempts = []
        requests = []

        def fail_first_intent(session):
            if any(op.get("state") == "in_progress" for op in (session.task or {}).get("operations", ())):
                attempts.append(session.id)
                if len(attempts) == 1:
                    raise ValueError("non-finite field in private-session.json")
            return original_save(session)

        def transport(settings, body, timeout, on_delta=None):
            requests.append(body)
            message = {"role": "assistant", "content": "本轮结束。"}
            if len(requests) == 1:
                calls = [("export_1d", self.args), ("list_page_types", {}),
                         ("export_1d", dict(self.args, request_id="save_again"))]
                message.update(content="", tool_calls=[
                    {"id": f"call{i}", "type": "function",
                     "function": {"name": name, "arguments": json.dumps(args)}}
                    for i, (name, args) in enumerate(calls)])
            return {"choices": [{"message": message, "finish_reason": "tool_calls" if "tool_calls" in message else "stop"}]}

        self.release.set()
        self.ctrl.transport = transport
        with patch.object(self.rt.sessions_store, "save", side_effect=fail_first_intent):
            self.ctrl.send("导出当前曲线。", wait=True)
        self.assertEqual(self.ctrl.state, "idle")
        self.assertEqual(attempts, [self.ctrl.session_id])
        self.assertEqual(self.exports, [])
        self.assertFalse(self.path.exists())
        self.assertEqual(len(requests), 2)
        self.assertNotIn("private-session.json", str(requests))
        entries = [e for e in self.ctrl.session.entries if e["kind"] == "tool"]
        self.assertEqual([e["name"] for e in entries], ["export_1d", "list_page_types", "export_1d"])
        self.assertTrue(entries[1]["result"]["ok"], entries[1]["result"])
        for item in (entries[0], entries[2]):
            receipt = item["result"]
            self.assertEqual(receipt["error_code"], "intent_persist_failed")
            self.assertFalse(receipt["executed"])
            self.assertIn("格式", receipt["message"])
            self.assertNotIn("权限", str(receipt))

        original_save(self.ctrl.session)
        self.assertEqual(self.exports, [])
        self.ctrl.transport = self._transport
        self.ctrl.send("已重试保存，请重新导出刚才未执行的曲线。", wait=True)
        self.assertEqual(self.ctrl.state, "idle")
        self._assert_written_once()
