# -*- coding: utf-8 -*-
"""Phase 1 acceptance tests (A1-A7, N1-N3): project search/range-read/edit & model retry."""
from __future__ import annotations

import email.utils
import io
import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtWidgets

from bandscope.builtin.agent import export as export_module
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.deepseek import (
    Settings,
    Turn,
    parse_retry_after,
    stream,
)
from bandscope.builtin.agent.jobs import CancelToken
from bandscope.builtin.agent.mcp import McpSession, Protocol
from bandscope.builtin.agent.project_search import (
    MAX_RECEIPT_BYTES,
    RegexCancelled,
    RegexTimeout,
    compact_json_bytes,
    compile_line_matcher,
)
from bandscope.builtin.agent.recovery import _arguments, admit
from bandscope.builtin.agent.sessions import SessionStore
from bandscope.builtin.agent.tools import TOOLS, Rejected, toolset
from bandscope.kernel import projects as projects_module
from bandscope.kernel.lifecycle import KernelRuntime

from tests.builtin.test_agent_support import probe_manifest


def _make_app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


def _reply(content="", calls=None, finish=None, usage=None):
    message = {"role": "assistant", "content": content}
    if calls is not None:
        message["tool_calls"] = calls
    if finish is None:
        finish = "tool_calls" if calls else "stop"
    return {
        "choices": [{"message": message, "finish_reason": finish}],
        "usage": usage or {"prompt_tokens": 20, "completion_tokens": 8, "total_tokens": 28},
    }


def _call(call_id, name, args):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
    }


def _sha256(data: bytes) -> str:
    return projects_module.file_sha256(data)


class _AgentHarness:
    def __init__(self, tmpdir: str) -> None:
        self.root = Path(tmpdir)
        self.kernel = KernelRuntime(data_root=self.root / "data")
        receipt = self.kernel.boot()
        if not receipt.ok:
            raise RuntimeError(receipt.to_dict())
        self.agent = self.kernel.active_instance("builtin.agent").plugin.runtime
        self.agent.set_provider_store(SimpleNamespace(list=lambda: ([], None), get=lambda _k: None))
        self.agent.config.model_fetcher = lambda _k, _e: []
        self.agent.config.set_unsaved(Provider("0" * 16, "offline", "http://localhost", "deepseek-flash", ""))
        self.agent.set_authorization_level("auto")

    def create_project(self, pid: str = "probe.alpha", entry_text: str | None = None) -> tuple[str, Path]:
        manifest = probe_manifest(pid, version="0.1.0")
        self.agent.projects.store.create(pid, name="Alpha")
        pdir = self.agent.projects.project_dir(pid)
        self.agent.projects.store.write_file(pid, "plugin.json", json.dumps(manifest, indent=2) + "\n")
        if entry_text is not None:
            self.agent.projects.store.write_file(pid, "entry.py", entry_text.encode("utf-8"))
        return pid, pdir

    def new_authoring_session(self, pid: str = "", *, builtin: str | None = None):
        session = self.agent.create_session("authoring", work_mode="authoring", activate=True)
        ctrl = self.agent.controller(session.id)
        if pid:
            assert ctrl.set_project(pid)
        if builtin is not None:
            ctrl.set_builtin(builtin)
        return session, ctrl

    def close(self) -> None:
        self.kernel.shutdown()


class ProjectEditingAcceptanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = _make_app()

    def _harness(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        harness = _AgentHarness(tmp.name)
        self.addCleanup(harness.close)
        return harness, Path(tmp.name)

    # ------------------------------------------------------------------ A1
    def test_a1_boundaries_modes_mcp_and_auth(self):
        h, _tmp = self._harness()
        pid_a, pdir_a = h.create_project("probe.alpha", "def slot_a():\n    self.refresh()\n")
        pid_b, pdir_b = h.create_project("probe.beta", "def slot_b():\n    self.refresh()\n")
        digest_a = _sha256((pdir_a / "entry.py").read_bytes())
        digest_b = _sha256((pdir_b / "entry.py").read_bytes())

        # Toolset matrix
        authoring_default = toolset("authoring", None)
        authoring_goal = toolset("authoring", "goal")
        authoring_plan = toolset("authoring", "plan")
        analysis = toolset("analysis", None)
        chat_only = toolset("authoring", None, chat_only=True)
        for pool in (authoring_default, authoring_goal):
            self.assertIn("search_project_files", pool)
            self.assertIn("edit_project_file", pool)
        self.assertIn("search_project_files", authoring_plan)
        self.assertNotIn("edit_project_file", authoring_plan)
        for pool in (analysis, chat_only):
            self.assertNotIn("search_project_files", pool)
            self.assertNotIn("edit_project_file", pool)

        # Analysis session rejects authoring search/edit, while read-only read_project_file is allowed
        s_ana = h.agent.create_session("ana", work_mode="analysis", activate=False)
        for name, args in [
            ("search_project_files", {"project_id": pid_a, "query": "refresh"}),
            ("edit_project_file", {"project_id": pid_a, "path": "entry.py", "baseline": digest_a,
                                   "request_id": "r1", "edits": [{"old_text": "slot_a", "new_text": "slot_x"}]}),
        ]:
            res = h.agent.execute_tool(name, args, session_id=s_ana.id)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "not_authorized")
        ana_read = h.agent.execute_tool(
            "read_project_file",
            {"project_id": pid_a, "path": "entry.py", "start_line": 1, "end_line": 1},
            session_id=s_ana.id,
        )
        self.assertTrue(ana_read["ok"], ana_read)
        self.assertEqual(s_ana.project_id, "")

        # Chat-only rejected
        s_chat, _ = h.new_authoring_session(pid_a)
        h.agent.config.chat_only = True
        try:
            res = h.agent.execute_tool("search_project_files", {"project_id": pid_a, "query": "refresh"}, session_id=s_chat.id)
            self.assertFalse(res["ok"])
            self.assertEqual(res["error_code"], "not_authorized")
            res_read = h.agent.execute_tool(
                "read_project_file",
                {"project_id": pid_a, "path": "entry.py", "start_line": 1, "end_line": 1},
                session_id=s_chat.id,
            )
            self.assertFalse(res_read["ok"])
            self.assertEqual(res_read["error_code"], "not_authorized")
        finally:
            h.agent.config.chat_only = False

        # Unbound authoring session allows read-only reference search/read without binding,
        # while edit_project_file is strictly rejected.
        s_unbound, ctrl_unbound = h.new_authoring_session("")
        res = h.agent.execute_tool("search_project_files", {"project_id": pid_a, "query": "refresh"}, session_id=s_unbound.id)
        self.assertTrue(res["ok"], res)
        self.assertEqual(s_unbound.project_id, "")
        res_edit_unbound = h.agent.execute_tool("edit_project_file", {
            "project_id": pid_a, "path": "entry.py", "baseline": digest_a, "request_id": "r-unbound",
            "edits": [{"old_text": "slot_a", "new_text": "slot_x"}],
        }, session_id=s_unbound.id)
        self.assertFalse(res_edit_unbound["ok"])
        self.assertEqual(res_edit_unbound["error_code"], "not_authorized")
        self.assertEqual(res_edit_unbound["reason"], "project_not_bound")

        # Cross-project read/search allowed without switching target; cross-project edit rejected
        s_auth, ctrl_auth = h.new_authoring_session(pid_a)
        self.assertTrue(h.agent.execute_tool(
            "search_project_files", {"project_id": pid_b, "query": "refresh"}, session_id=s_auth.id
        )["ok"])
        self.assertTrue(h.agent.execute_tool(
            "read_project_file", {"project_id": pid_b, "path": "entry.py", "start_line": 1, "end_line": 2},
            session_id=s_auth.id,
        )["ok"])
        self.assertEqual(s_auth.project_id, pid_a)
        res = h.agent.execute_tool("edit_project_file", {
            "project_id": pid_b, "path": "entry.py", "baseline": digest_b, "request_id": "r-cross",
            "edits": [{"old_text": "slot_b", "new_text": "hacked"}],
        }, session_id=s_auth.id)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "not_authorized")
        self.assertEqual(res["reason"], "project_mismatch")
        self.assertEqual(_sha256((pdir_b / "entry.py").read_bytes()), digest_b)

        # Plan mode (and pending plan) blocks edit_project_file but allows search/range read
        s_plan, ctrl_plan = h.new_authoring_session(pid_a, builtin="plan")
        self.assertTrue(h.agent.execute_tool(
            "search_project_files", {"project_id": pid_a, "query": "refresh"}, session_id=s_plan.id
        )["ok"])
        res = h.agent.execute_tool("edit_project_file", {
            "project_id": pid_a, "path": "entry.py", "baseline": digest_a, "request_id": "r-plan",
            "edits": [{"old_text": "slot_a", "new_text": "slot_x"}],
        }, session_id=s_plan.id)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "not_authorized")
        self.assertEqual(res["reason"], "plan_mode")

        # External MCP filtered on catalog_for_mcp, tools/list, tools/call, and direct call
        mcp_cat = h.agent.catalog_for_mcp()
        self.assertNotIn("search_project_files", mcp_cat)
        self.assertNotIn("edit_project_file", mcp_cat)
        self.assertEqual(set(mcp_cat["read_project_file"]["inputSchema"]["properties"]), {"project_id", "path"})
        h.agent.switch_session(s_unbound.id)
        unbound = McpSession(h.agent, "unbound")
        unapproved = unbound.call("read_project_file", {"project_id": pid_a, "path": "entry.py"})
        self.assertFalse(unapproved["ok"])
        self.assertEqual(unapproved["error_code"], "not_authorized")
        h.agent.switch_session(s_auth.id)
        mcp_session = McpSession(h.agent, "ext-client")
        self.assertEqual(mcp_session.project_id, pid_a)
        denied = mcp_session.call("read_project_file", {"project_id": pid_b, "path": "entry.py"})
        self.assertFalse(denied["ok"])
        self.assertEqual(denied["error_code"], "not_authorized")
        proto = Protocol(lambda _c: mcp_session, lambda *_a: None)
        proto.receive({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "t"}}})
        proto.receive({"jsonrpc": "2.0", "method": "notifications/initialized"})
        listed = proto.receive({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]
        names = {item["name"] for item in listed}
        self.assertNotIn("search_project_files", names)
        self.assertNotIn("edit_project_file", names)
        # Direct MCP calls
        self.assertFalse(mcp_session.call("search_project_files", {"project_id": pid_a, "query": "refresh"})["ok"])
        self.assertFalse(mcp_session.call("edit_project_file", {"project_id": pid_a, "path": "entry.py",
                         "baseline": digest_a, "request_id": "rmcp", "edits": [{"old_text": "a", "new_text": "b"}]})["ok"])
        ranged_mcp = mcp_session.call("read_project_file", {"project_id": pid_a, "path": "entry.py", "start_line": 1, "end_line": 1})
        self.assertFalse(ranged_mcp["ok"])
        self.assertEqual(ranged_mcp["error_code"], "invalid_arguments")
        # Legacy 2-arg read still works on MCP
        legacy_mcp = mcp_session.call("read_project_file", {"project_id": pid_a, "path": "entry.py"})
        self.assertTrue(legacy_mcp["ok"])

        # ASK档: unbind during confirm callback prevents write
        h.agent.set_authorization_level("ask")

        def _unbind_then_yes(_prompt):
            s_auth.project_id = ""
            return True

        h.agent.confirm_callback = _unbind_then_yes
        res = h.agent.execute_tool("edit_project_file", {
            "project_id": pid_a, "path": "entry.py", "baseline": digest_a, "request_id": "r-unbind",
            "edits": [{"old_text": "slot_a", "new_text": "slot_y"}],
        }, session_id=s_auth.id)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_code"], "not_authorized")
        self.assertEqual(_sha256((pdir_a / "entry.py").read_bytes()), digest_a)

        # Create project via write_project_file still works and binds session
        h.agent.set_authorization_level("always")
        s_new, _ = h.new_authoring_session("")
        new_manifest = probe_manifest("probe.created", version="0.1.0")
        created = h.agent.execute_tool("write_project_file", {
            "project_id": "probe.created", "path": "plugin.json",
            "content": json.dumps(new_manifest, indent=2) + "\n",
            "baseline": "", "request_id": "r-create",
        }, session_id=s_new.id)
        self.assertTrue(created["ok"])
        self.assertEqual(s_new.project_id, "probe.created")

    # ------------------------------------------------------------------ A2
    def test_a2_paths_symlinks_encoding_and_limits(self):
        h, tmp = self._harness()
        sentinel = tmp / "outside_sentinel.txt"
        sentinel.write_text("TOP_SECRET_SENTINEL", encoding="utf-8")
        pid, pdir = h.create_project("probe.safe", "def hello():\n    return 1\n")
        s, _ = h.new_authoring_session(pid)

        # Hidden / reserved / traversal / drive paths rejected
        for bad_path in ("../outside_sentinel.txt", str(sentinel), "C:/x.py", ".hidden/a.py", "__pycache__/a.py", ".index.json", "a\\b.py"):
            r = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "SECRET", "path": bad_path}, session_id=s.id)
            self.assertFalse(r["ok"])
            self.assertNotIn("TOP_SECRET_SENTINEL", json.dumps(r))

        # Non-UTF-8 and NUL files skipped in project search, explicit path reports unsupported_text
        (pdir / "bad_utf8.bin").write_bytes(b"\xff\xfe\xfd")
        (pdir / "has_nul.txt").write_bytes(b"abc\x00def")
        # Oversized (> 2 MiB)
        (pdir / "big.txt").write_bytes(b"x" * (projects_module.MAX_TEXT_FILE_BYTES + 16))
        res = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "hello"}, session_id=s.id)
        self.assertTrue(res["ok"])
        self.assertEqual(res["skipped"]["non_text"], 2)
        self.assertEqual(res["skipped"]["oversized"], 1)
        self.assertEqual(len(res["matches"]), 1)

        r_bin = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "a", "path": "bad_utf8.bin"}, session_id=s.id)
        self.assertEqual(r_bin["error_code"], "unsupported_text")
        r_nul = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "has_nul.txt", "start_line": 1, "end_line": 1}, session_id=s.id)
        self.assertEqual(r_nul["error_code"], "unsupported_text")
        r_big = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "big.txt", "start_line": 1, "end_line": 1}, session_id=s.id)
        self.assertEqual(r_big["error_code"], "limit")

        # Simulated symlink/junction detection rejects rather than returning 0 matches
        (pdir / "link.py").write_text("TOP_SECRET_SENTINEL", encoding="utf-8")
        real_checker = projects_module._is_symlink_or_junction
        with mock.patch.object(projects_module, "_is_symlink_or_junction", side_effect=lambda p: p.name == "link.py" or real_checker(p)):
            r_link = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "hello"}, session_id=s.id)
            self.assertFalse(r_link["ok"])
            self.assertEqual(r_link["error_code"], "symlink")
            r_link_file = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "link.py", "start_line": 1, "end_line": 1}, session_id=s.id)
            self.assertFalse(r_link_file["ok"])
            self.assertEqual(r_link_file["error_code"], "symlink")
        (pdir / "link.py").unlink()
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "TOP_SECRET_SENTINEL")

        # Project file count > 512 reports limit error (not zero matches)
        many_dir = pdir / "many"
        many_dir.mkdir()
        for i in range(515):
            (many_dir / f"f{i:04d}.txt").write_bytes(b"ok")
        r_limit = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "nomatch"}, session_id=s.id)
        self.assertFalse(r_limit["ok"])
        self.assertEqual(r_limit["error_code"], "limit")

    # ------------------------------------------------------------------ A3
    def test_a3_search_unicode_regex_pagination_timeout_cancel(self):
        h, _tmp = self._harness()
        long_line = ("前" * 200) + "NEEDLE_HERE" + ("后" * 200)
        text = (
            "# 中文注释\n"
            "class Demo:\n"
            "    def slot_one(self):\n"
            "        self.refresh()\n"
            "    def slot_two(self):\n"
            "        self.refresh()\n"
            f"{long_line}\n"
        )
        pid, pdir = h.create_project("probe.search", text)
        extra_lines = "\n".join(f"hit_{i:02d} = {i}" for i in range(45)) + "\n"
        h.agent.projects.store.write_file(pid, "alpha.py", extra_lines)
        s, _ = h.new_authoring_session(pid)

        # Chinese + duplicate slot hits + column counting
        r_cn = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "中文注释"}, session_id=s.id)
        self.assertTrue(r_cn["ok"])
        self.assertEqual(r_cn["matches"][0]["line"], 1)
        self.assertEqual(r_cn["matches"][0]["column"], 3)

        # Regex search
        r_re = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": r"def\s+slot_\w+\(", "regex": True}, session_id=s.id)
        self.assertTrue(r_re["ok"])
        self.assertEqual([m["line"] for m in r_re["matches"]], [3, 5])

        # Invalid regex + multiline rejected
        r_bad = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": r"(unclosed", "regex": True}, session_id=s.id)
        self.assertEqual(r_bad["error_code"], "invalid_arguments")
        self.assertEqual(r_bad["reason"], "invalid_regex")
        r_ml = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "a\nb"}, session_id=s.id)
        self.assertEqual(r_ml["error_code"], "invalid_arguments")

        # Long line cropped around match
        r_long = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "NEEDLE_HERE", "context_lines": 0}, session_id=s.id)
        self.assertTrue(r_long["ok"])
        snip = r_long["matches"][0]["snippet"]
        self.assertIn("NEEDLE_HERE", snip)
        self.assertIn("…", snip)
        self.assertLessEqual(len(snip), 240)

        # Pagination consistency (no duplicates, no gaps)
        collected = []
        offset = 0
        digest = None
        while True:
            page = h.agent.execute_tool("search_project_files", {
                "project_id": pid, "query": "hit_", "path": "alpha.py",
                "context_lines": 0, "max_results": 10, "offset": offset,
            }, session_id=s.id)
            self.assertTrue(page["ok"])
            self.assertLessEqual(compact_json_bytes(page), MAX_RECEIPT_BYTES)
            digest = digest or page["project_digest"]
            self.assertEqual(page["project_digest"], digest)
            collected.extend(m["line"] for m in page["matches"])
            if not page["truncated"]:
                self.assertIsNone(page["next_offset"])
                break
            offset = page["next_offset"]
        self.assertEqual(collected, list(range(1, 46)))

        # Zero matches
        r_zero = h.agent.execute_tool("search_project_files", {"project_id": pid, "query": "DOES_NOT_EXIST_999"}, session_id=s.id)
        self.assertTrue(r_zero["ok"])
        self.assertEqual(r_zero["matches"], [])

        # Worst-case regex completes quickly and mid-match timeout/cancel abort cleanly
        t0 = time.perf_counter()
        self.assertIsNone(compile_line_matcher(r"(a+)+b", regex=True).search_line("a" * 1000 + "c"))
        self.assertLess(time.perf_counter() - t0, 1.0)

        ticks = [0]
        def _clock():
            ticks[0] += 1
            return ticks[0] * 0.5
        r_to = h.agent.projects.search_files(pid, r"(a+)+b", regex=True, deadline=1.0, clock=_clock)
        self.assertFalse(r_to["ok"])
        self.assertEqual(r_to["error_code"], "timeout")
        self.assertEqual(r_to["reason"], "regex_timeout")
        self.assertEqual(r_to["executed"], False)

        tok = CancelToken()
        tok.cancel()
        r_cancel = h.agent.projects.search_files(pid, r"hit_", cancel_token=tok)
        self.assertFalse(r_cancel["ok"])
        self.assertEqual(r_cancel["error_code"], "cancelled")

    # ------------------------------------------------------------------ A4
    def test_a4_ranged_read_boundaries_and_endings(self):
        h, _tmp = self._harness()
        pid, pdir = h.create_project("probe.read", "")
        s, _ = h.new_authoring_session(pid)

        # Empty file
        r_empty = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "entry.py", "start_line": 1, "end_line": 5}, session_id=s.id)
        self.assertEqual(r_empty["error_code"], "invalid_arguments")
        self.assertEqual(r_empty["reason"], "line_out_of_range")
        self.assertEqual(r_empty["total_lines"], 0)

        # BOM + CRLF + no trailing newline
        raw = b"\xef\xbb\xbfline1\r\nline2\r\nline3"
        (pdir / "crlf.txt").write_bytes(raw)
        expected_digest = _sha256(raw)
        p1 = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "crlf.txt", "start_line": 1, "end_line": 2}, session_id=s.id)
        p2 = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "crlf.txt", "start_line": 3, "end_line": 10}, session_id=s.id)
        self.assertTrue(p1["ok"] and p2["ok"])
        self.assertEqual(p1["file_digest"], expected_digest)
        self.assertEqual(p2["file_digest"], expected_digest)
        self.assertEqual(p1["baseline"], expected_digest)
        self.assertEqual(p1["total_lines"], 3)
        self.assertEqual(p1["next_line"], 3)
        self.assertFalse(p1["truncated"])
        self.assertIsNone(p2["next_line"])
        self.assertEqual(p1["content"] + p2["content"], "line1\r\nline2\r\nline3")

        # Trailing newline does NOT add extra line
        (pdir / "lf.txt").write_bytes(b"a\nb\n")
        rlf = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "lf.txt", "start_line": 1, "end_line": 10}, session_id=s.id)
        self.assertEqual(rlf["total_lines"], 2)
        self.assertEqual(rlf["end_line"], 2)

        # Parameter errors: single bound, reversed, > 200, bool
        for bad_args in [
            {"project_id": pid, "path": "lf.txt", "start_line": 1},
            {"project_id": pid, "path": "lf.txt", "start_line": 2, "end_line": 1},
            {"project_id": pid, "path": "lf.txt", "start_line": 1, "end_line": 201},
            {"project_id": pid, "path": "lf.txt", "start_line": True, "end_line": 2},
        ]:
            self.assertEqual(h.agent.execute_tool("read_project_file", bad_args, session_id=s.id)["error_code"], "invalid_arguments")

        # 32 KiB truncation + next_line reassembly
        chunk_lines = [f"L{i:04d}:" + ("x" * 900) + "\n" for i in range(1, 61)]
        big_raw = "".join(chunk_lines).encode("utf-8")
        (pdir / "paged.txt").write_bytes(big_raw)
        assembled = []
        cursor = 1
        saw_truncated = False
        while cursor is not None:
            pg = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "paged.txt", "start_line": cursor, "end_line": cursor + 199}, session_id=s.id)
            self.assertTrue(pg["ok"])
            self.assertLessEqual(compact_json_bytes(pg), MAX_RECEIPT_BYTES)
            self.assertEqual(pg["file_digest"], _sha256(big_raw))
            assembled.append(pg["content"])
            if pg["truncated"]:
                saw_truncated = True
            cursor = pg["next_line"]
        self.assertTrue(saw_truncated)
        self.assertEqual("".join(assembled), "".join(chunk_lines))

        # First line > 32 KiB -> limit / line_too_long
        (pdir / "huge_line.txt").write_bytes((b"z" * 40000) + b"\n")
        rh = h.agent.execute_tool("read_project_file", {"project_id": pid, "path": "huge_line.txt", "start_line": 1, "end_line": 1}, session_id=s.id)
        self.assertEqual(rh["error_code"], "limit")
        self.assertEqual(rh["reason"], "line_too_long")

    # ------------------------------------------------------------------ A5
    def test_a5_arguments_limit_and_large_file_e2e(self):
        # 65,536 boundary check
        prefix = '{"a":"'
        suffix = '"}'
        exact_raw = prefix + ("x" * (65536 - len(prefix) - len(suffix))) + suffix
        self.assertEqual(len(exact_raw), 65536)
        self.assertEqual(len(_arguments(exact_raw)["a"]), 65536 - len(prefix) - len(suffix))

        too_long_raw = exact_raw + " "
        self.assertEqual(len(too_long_raw), 65537)
        _clean, _pending, errors = admit(
            [{"id": "c1", "type": "function", "function": {"name": "read_project_file", "arguments": too_long_raw}}],
            {"read_project_file": TOOLS["read_project_file"]},
            context={"work_mode": "authoring", "project_id": "probe.alpha"},
        )
        self.assertEqual(errors["c1"]["error_code"], "invalid_arguments")
        self.assertEqual(errors["c1"]["reason"], "arguments_too_long")
        self.assertFalse(errors["c1"]["executed"])
        self.assertIn("edit_project_file", errors["c1"]["next_action"])

        # E2E large entry.py (> 65,536 chars) with two independent bugs + duplicate self.refresh()
        h, _tmp = self._harness()
        header = (
            "# -*- coding: utf-8 -*-\n"
            "from bandscope.contracts.plugin import BandScopePlugin\n\n"
            "class Plugin(BandScopePlugin):\n"
            "    def activate(self, ctx):\n"
            "        pass\n\n"
            "    def slot_one(self):\n"
            "        # BUG1_TARGET\n"
            "        self.refresh()\n\n"
            "    def slot_two(self):\n"
            "        # UNTOUCHED_SLOT\n"
            "        self.refresh()\n\n"
        )
        padding = "".join(f"# padding line {i:04d} " + ("p" * 60) + "\n" for i in range(950))
        footer = (
            "    def helper_calc(self, x):\n"
            "        # BUG2_TARGET\n"
            "        return x + 1\n"
        )
        source = header + padding + footer
        self.assertGreater(len(source), 65536)
        pid, pdir = h.create_project("probe.large", source)
        orig_bytes = (pdir / "entry.py").read_bytes()
        rev_before = len(h.agent.projects.store.revisions(pid))

        expected = (
            source
            .replace("    def slot_one(self):\n        # BUG1_TARGET\n        self.refresh()\n",
                     "    def slot_one(self):\n        # BUG1_TARGET\n        self.refresh(force=True)\n")
            .replace("    def helper_calc(self, x):\n        # BUG2_TARGET\n        return x + 1\n",
                     "    def helper_calc(self, x):\n        # BUG2_TARGET\n        return x * 2\n")
        ).encode("utf-8")

        s, ctrl = h.new_authoring_session(pid)
        step = [0]
        state = {"digest": "", "rev_edit": 0}
        tool_calls_seen = []

        def _transport(_settings, body, _timeout, on_delta=None):
            step[0] += 1
            n = step[0]
            last = body["messages"][-1]
            if last["role"] == "tool":
                receipt = json.loads(last["content"])
                if n == 3:
                    state["digest"] = receipt["file_digest"]
                if n == 4:
                    assert receipt["error_code"] == "invalid_arguments"
                    assert receipt["reason"] == "multiple_matches"
                if n == 5:
                    assert receipt["ok"]
                    state["rev_edit"] = receipt["revision"]
                if n == 6:
                    assert "self.refresh(force=True)" in receipt["content"]
            if n == 1:
                tool_calls_seen.append("search_project_files")
                return _reply(calls=[_call("t1", "search_project_files", {"project_id": pid, "query": "self.refresh()"})])
            if n == 2:
                tool_calls_seen.append("read_project_file_ranged")
                return _reply(calls=[_call("t2", "read_project_file", {"project_id": pid, "path": "entry.py", "start_line": 1, "end_line": 20})])
            if n == 3:
                # Ambiguous single-line edit -> multiple_matches
                tool_calls_seen.append("edit_ambiguous")
                return _reply(calls=[
                    _call("t3", "edit_project_file", {
                        "project_id": pid, "path": "entry.py", "baseline": state["digest"], "request_id": "e-amb",
                        "edits": [{"old_text": "self.refresh()", "new_text": "self.refresh(force=True)"}],
                    }),
                ])
            if n == 4:
                # Unique multi-edit fixing both bugs in ONE revision
                tool_calls_seen.append("edit_unique")
                return _reply(calls=[_call("t4", "edit_project_file", {
                    "project_id": pid, "path": "entry.py", "baseline": state["digest"], "request_id": "e-fix",
                    "edits": [
                        {
                            "old_text": "    def slot_one(self):\n        # BUG1_TARGET\n        self.refresh()\n",
                            "new_text": "    def slot_one(self):\n        # BUG1_TARGET\n        self.refresh(force=True)\n",
                        },
                        {
                            "old_text": "    def helper_calc(self, x):\n        # BUG2_TARGET\n        return x + 1\n",
                            "new_text": "    def helper_calc(self, x):\n        # BUG2_TARGET\n        return x * 2\n",
                        },
                    ],
                })])
            if n == 5:
                tool_calls_seen.append("read_back")
                return _reply(calls=[_call("t5", "read_project_file", {"project_id": pid, "path": "entry.py", "start_line": 7, "end_line": 15})])
            if n == 6:
                tool_calls_seen.append("check_project")
                return _reply(calls=[_call("t6", "check_project", {"project_id": pid})])
            return _reply("已修复并通过静态检查。")

        ctrl.transport = _transport
        ctrl.send("修复两个局部问题")
        self.assertEqual(ctrl.wait_idle(20), "idle", ctrl.last_error)
        self.assertEqual((pdir / "entry.py").read_bytes(), expected)
        self.assertEqual(len(h.agent.projects.store.revisions(pid)), rev_before + 1)
        self.assertNotIn("write_project_file", [e.get("name") for e in s.entries if e.get("kind") == "tool"])

        # Restore previous revision restores exact original bytes
        prev_rev = h.agent.projects.store.revisions(pid)[-2].revision
        h.agent.projects.store.restore(pid, prev_rev)
        self.assertEqual((pdir / "entry.py").read_bytes(), orig_bytes)

    # ------------------------------------------------------------------ A6
    def test_a6_edit_failures_conflicts_and_concurrency(self):
        h, _tmp = self._harness()
        source = "alpha\nbeta\nbeta\ngamma\n"
        pid, pdir = h.create_project("probe.edits", source)
        base_digest = _sha256((pdir / "entry.py").read_bytes())
        rev_count = len(h.agent.projects.store.revisions(pid))
        s, _ = h.new_authoring_session(pid)

        def _edit(edits, req, baseline=base_digest):
            return h.agent.execute_tool("edit_project_file", {
                "project_id": pid, "path": "entry.py", "baseline": baseline,
                "request_id": req, "edits": edits,
            }, session_id=s.id)

        # no_match, multiple_matches, overlap, no_change, second item fails -> zero write
        for edits, reason, exp_idx in [
            ([{"old_text": "missing", "new_text": "x"}], "no_match", 1),
            ([{"old_text": "beta", "new_text": "BETA"}], "multiple_matches", 1),
            ([{"old_text": "alpha\nbeta", "new_text": "x"}, {"old_text": "beta\nbeta", "new_text": "y"}], "overlap", 2),
            ([{"old_text": "alpha", "new_text": "alpha"}], "no_change", 1),
            ([{"old_text": "alpha", "new_text": "ALPHA"}, {"old_text": "nope", "new_text": "y"}], "no_match", 2),
        ]:
            r = _edit(edits, "req-" + reason + str(exp_idx))
            self.assertFalse(r["ok"])
            self.assertEqual(r["reason"], reason)
            self.assertEqual(r["edit_index"], exp_idx)
        self.assertEqual((pdir / "entry.py").read_text(encoding="utf-8"), source)
        self.assertEqual(len(h.agent.projects.store.revisions(pid)), rev_count)

        # Project digest MUST NOT be accepted as file baseline
        proj_digest = h.agent.projects.store.digest(pid)
        r_proj = _edit([{"old_text": "alpha", "new_text": "ALPHA"}], "req-proj-d", baseline=proj_digest)
        self.assertEqual(r_proj["error_code"], "conflict")

        # Unrelated sibling change does NOT cause file-baseline conflict
        (pdir / "other.txt").write_text("unrelated\n", encoding="utf-8")
        r_ok = _edit([{"old_text": "alpha", "new_text": "ALPHA"}], "req-ok-unrelated", baseline=base_digest)
        self.assertTrue(r_ok["ok"])
        new_digest = r_ok["file_digest"]

        # Concurrent writes against same baseline: at most one succeeds
        results = []
        barrier = threading.Barrier(2)

        def _worker(tag: str):
            barrier.wait()
            try:
                res = h.agent.projects.store.replace_file_with_baseline(
                    pid, "entry.py", expected_baseline=new_digest,
                    transform=lambda b: b.replace(b"gamma", tag.encode("utf-8")),
                )
                results.append(("ok", res.revision))
            except projects_module.ProjectError as exc:
                results.append((exc.code, None))

        t1 = threading.Thread(target=_worker, args=("G1",))
        t2 = threading.Thread(target=_worker, args=("G2",))
        t1.start(); t2.start(); t1.join(); t2.join()
        statuses = sorted(item[0] for item in results)
        self.assertEqual(statuses, ["conflict", "ok"])

    # ------------------------------------------------------------------ A7
    def test_a7_idempotency_write_unknown_and_export_redaction(self):
        h, _tmp = self._harness()
        secret_old = "SUPER_SECRET_OLD_MARKER_731"
        secret_new = "SUPER_SECRET_NEW_MARKER_942"
        pid, pdir = h.create_project("probe.idem", f"def fn():\n    return '{secret_old}'\n")
        base_digest = _sha256((pdir / "entry.py").read_bytes())
        s, ctrl = h.new_authoring_session(pid)
        revs_before = len(h.agent.projects.store.revisions(pid))

        args = {
            "project_id": pid, "path": "entry.py", "baseline": base_digest, "request_id": "idem-1",
            "edits": [{"old_text": secret_old, "new_text": secret_new}],
        }
        r1 = h.agent.execute_tool("edit_project_file", args, session_id=s.id)
        self.assertTrue(r1["ok"])
        self.assertEqual(len(h.agent.projects.store.revisions(pid)), revs_before + 1)

        # Same request_id + same params -> replayed=True, no new revision
        r2 = h.agent.execute_tool("edit_project_file", args, session_id=s.id)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("replayed"))
        self.assertEqual(r2["revision"], r1["revision"])
        self.assertEqual(len(h.agent.projects.store.revisions(pid)), revs_before + 1)

        # Same request_id + different params -> request_conflict
        diff_args = dict(args, edits=[{"old_text": secret_new, "new_text": "OTHER"}])
        r3 = h.agent.execute_tool("edit_project_file", diff_args, session_id=s.id)
        self.assertFalse(r3["ok"])
        self.assertEqual(r3["error_code"], "request_conflict")

        # Snapshot failure after atomic write -> write_unknown (NO executed=False!)
        cur_digest = _sha256((pdir / "entry.py").read_bytes())
        with mock.patch.object(h.agent.projects.store, "_snapshot", side_effect=OSError("disk full")):
            r_unk = h.agent.execute_tool("edit_project_file", {
                "project_id": pid, "path": "entry.py", "baseline": cur_digest, "request_id": "unk-1",
                "edits": [{"old_text": secret_new, "new_text": "UPDATED_UNK"}],
            }, session_id=s.id)
        self.assertFalse(r_unk["ok"])
        self.assertEqual(r_unk["error_code"], "write_unknown")
        self.assertNotIn("executed", r_unk)
        expected_new = r_unk["expected_new_digest"]
        # Live file matches, snapshot does NOT -> MUST NOT confirm!
        v = h.agent.verify_pending_project_edit(pid, "entry.py", expected_new)
        self.assertFalse(v["confirmed"])
        self.assertTrue(v["file_matches"])
        self.assertFalse(v["revision_matches"])

        # Export bundle redacts snippet, content, old_text, new_text, diff (including serialized messages)
        s.messages.append({
            "role": "assistant", "content": "",
            "tool_calls": [_call("c-exp", "edit_project_file", args)],
        })
        s.messages.append({
            "role": "tool", "tool_call_id": "c-exp",
            "content": json.dumps({"ok": True, "content": secret_new, "snippet": secret_old, "diff": f"-{secret_old}\n+{secret_new}"}),
        })
        s.entries.append({
            "kind": "tool", "name": "search_project_files", "args": {"project_id": pid, "query": "fn"},
            "result": {"ok": True, "matches": [{"path": "entry.py", "line": 2, "column": 1, "snippet": secret_old, "file_digest": base_digest}]},
            "summary": "search", "origin": "agent", "time": time.time(),
        })
        bundle = export_module.build(s, generated_at=time.time())
        for name in bundle.files:
            text = bundle.text(name)
            self.assertNotIn(secret_old, text, f"leaked secret_old in {name}")
            self.assertNotIn(secret_new, text, f"leaked secret_new in {name}")


class ModelRetryAcceptanceTests(unittest.TestCase):
    settings = Settings(key="", endpoint="http://localhost", model="deepseek-flash", timeout=30)

    def _turn(self, *, clock=None, waits=None, cancel_token=None, seconds=0, guard=None):
        waits = [] if waits is None else waits
        now = [0.0]

        def _clock():
            return clock() if clock else now[0]

        def _sleep(wait_s, tok):
            waits.append(wait_s)
            now[0] += wait_s
            return bool(tok and tok.cancelled)

        return Turn(
            self.settings,
            {},
            "hello",
            steps=5,
            seconds=seconds,
            clock=_clock,
            rand=lambda: 0.5,
            sleep_wait=_sleep,
            cancel_token=cancel_token,
            guard=guard,
        ), waits, now

    # ------------------------------------------------------------------ N1
    def test_n1_retry_policy_backoff_retry_after_and_budget(self):
        # 429 then success
        turn, waits, _ = self._turn()
        attempts = [0]

        def _t429(_s, _b, _to, _cb):
            attempts[0] += 1
            if attempts[0] == 1:
                raise Rejected("HTTP 429", status=429, stage="response")
            return _reply("ok")

        resp = turn.request(transport=_t429)
        self.assertEqual(turn.receive(resp), "ok")
        self.assertEqual(attempts[0], 2)
        self.assertEqual(waits, [0.625])  # 0.5 + 0.5*0.25
        self.assertEqual(turn.remaining, 4)  # only 1 logical step consumed!
        rec = turn.requests[-1]
        self.assertEqual(rec["attempt_count"], 2)
        self.assertEqual(rec["retry_wait_ms"], 625)
        self.assertEqual(rec["last_retry_reason"], "http_429")

        # 503 x3 -> stops after 3 attempts
        turn, waits, _ = self._turn()
        attempts = [0]

        def _t503(_s, _b, _to, _cb):
            attempts[0] += 1
            raise Rejected("HTTP 503", status=503, stage="response")

        with self.assertRaises(Rejected):
            turn.request(transport=_t503)
        self.assertEqual(attempts[0], 3)
        self.assertEqual(waits, [0.625, 1.125])
        rec = turn.requests[-1]
        self.assertEqual(rec["attempt_count"], 3)
        self.assertEqual(rec["http_status"], 503)
        self.assertEqual(rec["last_retry_reason"], "http_503")

        # Pre-send connect failure retries
        turn, waits, _ = self._turn()
        attempts = [0]

        def _tconn(_s, _b, _to, _cb):
            attempts[0] += 1
            if attempts[0] == 1:
                raise Rejected("connection_refused", stage="connect", pre_send=True)
            return _reply("connected")

        self.assertEqual(turn.receive(turn.request(transport=_tconn)), "connected")
        self.assertEqual(attempts[0], 2)

        # Retry-After parsing: numeric, HTTP-date, invalid, > 5s cap
        self.assertEqual(parse_retry_after("2.5"), 2.5)
        http_date = email.utils.formatdate(time.time() + 3, usegmt=True)
        ra_date = parse_retry_after(http_date)
        self.assertIsNotNone(ra_date)
        self.assertTrue(1.0 <= ra_date <= 4.0)
        self.assertIsNone(parse_retry_after("invalid"))
        self.assertIsNone(parse_retry_after("-2"))

        turn, waits, _ = self._turn()
        attempts = [0]

        def _t_ra_big(_s, _b, _to, _cb):
            attempts[0] += 1
            raise Rejected("HTTP 429", status=429, retry_after=10.0, stage="response")

        with self.assertRaises(Rejected):
            turn.request(transport=_t_ra_big)
        self.assertEqual(attempts[0], 1)  # > 5s cap, no retry

        # Insufficient remaining deadline -> no early retry
        turn, waits, _ = self._turn(seconds=0.4)
        attempts = [0]

        def _t_short(_s, _b, _to, _cb):
            attempts[0] += 1
            raise Rejected("HTTP 502", status=502, stage="response")

        with self.assertRaises(Rejected):
            turn.request(transport=_t_short)
        self.assertEqual(attempts[0], 1)

        # Persistence through SessionStore keeps retry diagnostic fields
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(tmp)
            from bandscope.builtin.agent.sessions import Session

            session = Session(title="retry-diag")
            session.turns.append(turn.report())
            store.save(session)
            loaded = store.load(session.id)
            req = loaded.turns[0]["requests"][0]
            self.assertEqual(req["attempt_count"], 1)
            self.assertEqual(req["http_status"], 502)

    # ------------------------------------------------------------------ N2
    def test_n2_non_retryable_and_stream_completeness(self):
        # 400, 401, TLS, unknown post-send -> single attempt only
        for exc in [
            Rejected("HTTP 400", status=400, stage="response"),
            Rejected("HTTP 401", status=401, stage="response"),
            Rejected("tls_error", stage="connect", pre_send=False),
            Rejected("connect_error", stage="connect", pre_send=False),
        ]:
            turn, waits, _ = self._turn()
            attempts = [0]

            def _t(_s, _b, _to, _cb, _e=exc):
                attempts[0] += 1
                raise _e

            with self.assertRaises(Rejected):
                turn.request(transport=_t)
            self.assertEqual(attempts[0], 1, exc.code)
            self.assertEqual(waits, [])

        # Image attached (vision explicitly enabled) -> no retry even on 503
        from bandscope.builtin.agent.model_capabilities import resolve_capabilities
        vis_caps = resolve_capabilities("p", "http://localhost", "deepseek-flash", {
            "preset": "generic", "fields": {"vision": True, "image_role": "tool"},
        })
        turn = Turn(
            Settings(key="", endpoint="http://localhost", model="deepseek-flash", timeout=30, capabilities=vis_caps),
            {}, "go", sleep_wait=lambda _w, _tok: False, rand=lambda: 0.5,
        )
        turn.messages.append({"role": "tool", "tool_call_id": "i1", "content": "{}"})
        turn._images[id(turn.messages[-1])] = (SimpleNamespace(take_image=lambda _id: b"\x89PNG"), "img1", "i1")
        attempts = [0]

        def _t_img(_s, _b, _to, _cb):
            attempts[0] += 1
            raise Rejected("HTTP 503", status=503, stage="response")

        with self.assertRaises(Rejected):
            turn.request(transport=_t_img)
        self.assertEqual(attempts[0], 1)

        # Delta emitted before failure -> no retry
        turn, waits, _ = self._turn()
        attempts = [0]

        def _t_delta(_s, _b, _to, cb):
            attempts[0] += 1
            cb("content", "partial")
            raise Rejected("HTTP 503", status=503, stage="stream", has_output=True)

        with self.assertRaises(Rejected):
            turn.request(on_delta=lambda *_a: None, transport=_t_delta)
        self.assertEqual(attempts[0], 1)

        # stream() EOF without [DONE] and without finish_reason -> incomplete_response
        class _FakeResp:
            status = 200
            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","function":{"name":"edit","arguments":"{\\"x\\":"}}]}}]}\n'
            def getheader(self, _k):
                return None

        class _FakeConn:
            def __init__(self, *_a, **_kw): pass
            def connect(self): pass
            def request(self, *_a, **_kw): pass
            def getresponse(self): return _FakeResp()
            def close(self): pass

        with mock.patch("http.client.HTTPConnection", _FakeConn):
            with self.assertRaises(Rejected) as ctx:
                stream(self.settings, {"messages": []}, 10)
            self.assertEqual(ctx.exception.code, "incomplete_response")

    # ------------------------------------------------------------------ N3
    def test_n3_controller_retry_recovery_and_cancel_isolation(self):
        app = _make_app()
        with tempfile.TemporaryDirectory() as tmp:
            h = _AgentHarness(tmp)
            try:
                pid, pdir = h.create_project("probe.n3", "def fn():\n    return 1\n")
                digest = _sha256((pdir / "entry.py").read_bytes())
                _s, ctrl = h.new_authoring_session(pid)
                edit_calls = [0]
                req_calls = [0]

                def _transport(_s, body, _to, _cb):
                    req_calls[0] += 1
                    if req_calls[0] == 1:
                        return _reply(calls=[
                            _call("e1", "edit_project_file", {
                                "project_id": pid, "path": "entry.py", "baseline": digest, "request_id": "n3-edit",
                                "edits": [{"old_text": "return 1", "new_text": "return 2"}],
                            }),
                        ])
                    if req_calls[0] == 2:
                        # Transient 502 right after successful edit!
                        raise Rejected("HTTP 502", status=502, stage="response")
                    return _reply("完成")

                ctrl.transport = _transport
                ctrl.send("修改并返回")
                self.assertEqual(ctrl.wait_idle(10), "idle", ctrl.last_error)
                self.assertEqual((pdir / "entry.py").read_text(encoding="utf-8"), "def fn():\n    return 2\n")
                # Initial + retry on 2nd logical request = 3 transport calls, but only 1 edit revision added!
                self.assertEqual(req_calls[0], 3)
                edit_entries = [e for e in ctrl.session.entries if e.get("kind") == "tool" and e.get("name") == "edit_project_file"]
                self.assertEqual(len(edit_entries), 1)

                # Stop during retry wait wakes immediately and sends no extra request
                entered = threading.Event()
                second_sent = threading.Event()

                def _slow_503(_s, _b, _to, _cb):
                    if entered.is_set():
                        second_sent.set()
                        return _reply("should not happen")
                    entered.set()
                    raise Rejected("HTTP 503", status=503, retry_after=4.0, stage="response")

                ctrl.transport = _slow_503
                ctrl.send("触发等待后停止")
                self.assertTrue(entered.wait(2.0))
                time.sleep(0.05)
                t0 = time.monotonic()
                ctrl.stop()
                self.assertLess(time.monotonic() - t0, 0.5)
                time.sleep(0.1)
                self.assertFalse(second_sent.is_set())
                self.assertEqual(ctrl.state, "idle")
            finally:
                h.close()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
