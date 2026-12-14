import ast
import hashlib
import json
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from bandscope.agent import export
from bandscope.agent.sessions import Session, tool_entry

REVISION = "a" * 24
SECRET = "sk-provider-key-0123456789abcdef"


def record():
    """One session with every kind of entry, a turn record and a system prompt."""
    return Session(
        title="找价带顶",
        created=1_700_000_000.0, updated=1_700_000_600.0, tokens=1234, context_tokens=56,
        entries=[
            {"kind": "user", "time": 1_700_000_001.0, "turn": 0,
             "text": f"帮我找价带顶，文件在 C:\\Users\\tester\\data\\WSe2.npz，密钥 {SECRET}"},
            {"kind": "reasoning", "text": "先看工作区", "time": 1_700_000_002.0, "turn": 0},
            tool_entry("describe_page", {"source_id": "s1", "page_id": "p1", "revision": REVISION},
                       {"ok": True, "kind": "3d", "selection_ids": ["1"], "revision": REVISION},
                       "3d · 1 个选区", "agent", 1_700_000_003.0, call_id="call_1", duration=0.25, turn=0),
            tool_entry("run_selection_edc", {"source_id": "s1", "page_id": "p1", "revision": REVISION},
                       {"ok": False, "error_code": "stale_target", "field": "revision", "reason": "unverified_target"},
                       "× revision · 请重新核对页面", "agent", 1_700_000_004.0, call_id="call_2", duration=0.5, turn=0),
            tool_entry("get_workspace", {}, {"ok": True, "sources": []}, "已读取 0 个数据源", "mcp",
                       1_700_000_005.0, client="测试客户端"),
            {"kind": "approval", "name": "observe_plot", "args": {}, "approved": True, "actor": "agent",
             "recipient": "https://api.deepseek.com · deepseek-flash", "time": 1_700_000_006.0, "turn": 0},
            {"kind": "notice", "text": "已停止 · 请核对目标", "code": "recovery_limit", "time": 1_700_000_007.0,
             "turn": 0},
            {"kind": "assistant", "text": "价带顶约在 52–56", "time": 1_700_000_008.0, "turn": 0},
        ],
        messages=[{"role": "user", "content": "帮我找价带顶"}, {"role": "assistant", "content": "价带顶约在 52–56"}],
        turns=[{
            "index": 0, "started": 1_700_000_001.0, "ended": 1_700_000_008.0, "actor": "agent",
            "endpoint_host": "api.deepseek.com", "model": "deepseek-flash", "effort": "high",
            "prompt_fingerprint": "0" * 16, "tools": ["describe_page", "run_selection_edc"],
            "tool_fingerprint": "1" * 16, "context_window": 1_000_000, "steps_limit": 0, "budget": 0,
            "chat_only": False, "grant_mode": "auto", "source_count": 1,
            "requests": [{"started": 1_700_000_001.5, "ended": 1_700_000_002.5, "prompt_tokens": 900,
                          "completion_tokens": 20, "total_tokens": 920, "finish_reason": "tool_calls",
                          "tool_calls": 2, "images": 0, "error": ""}],
            "compactions": [], "tool_calls": 2, "tool_failures": 1, "images_approved": 1,
            "stop_code": "recovery_limit", "recovery_rounds": 1, "tokens": 920, "context_tokens": 920,
        }],
        prompts={"0" * 16: "你是 BandScope Agent"},
    )


class RedactionTests(unittest.TestCase):
    def test_rules_mask_secrets_paths_and_mail(self):
        hits = {}
        text = (f"key {SECRET} bearer Bearer abcdefghijklmnopqrstuvwxyz "
                "api_key=ABCDEFGHIJKLMNOP url https://user:pass@example.com/x "
                "path C:\\Users\\tester\\data\\a.csv unc \\\\server\\share\\b.txt "
                "json {\"path\": \"D:\\\\work\\\\c.csv\"} mail tester@example.org")
        clean = export.redact_text(text, hits=hits)
        for gone in (SECRET, "abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOP", "user:pass", "tester@example.org",
                     "C:\\Users", "\\\\server", "D:\\\\work"):
            self.assertNotIn(gone, clean)
        for kept in ("a.csv", "b.txt", "c.csv", "api_key=", "example.com/x"):
            self.assertIn(kept, clean)
        self.assertEqual(set(hits), {"key_like", "bearer", "assigned", "url_credentials", "windows_path", "email"})

    def test_known_secrets_are_masked_and_identifiers_are_left_alone(self):
        hits = {}
        text = f"token {SECRET} rev {REVISION} id s1 p1 req-1 tool describe_page code stale_target n 12345"
        clean = export.redact_text(text, secrets=[SECRET, "short"], hits=hits)
        self.assertEqual(hits, {"known_secret": 1})
        self.assertNotIn(SECRET, clean)
        for kept in (REVISION, "s1", "p1", "req-1", "describe_page", "stale_target", "12345"):
            self.assertIn(kept, clean)

    def test_token_counts_are_not_secrets(self):
        clean = export.redact_text('{"context_tokens": 12345678, "tokens": 998189}')
        self.assertIn("12345678", clean)
        self.assertIn("998189", clean)


class BundleTests(unittest.TestCase):
    def test_bundle_holds_the_record_and_a_verified_manifest(self):
        bundle = export.build(record(), secrets=[SECRET], context={"qt": "5.15.2"}, generated_at=1_700_000_700.0)
        self.assertEqual(sorted(bundle.files),
                         ["README.txt", "manifest.json", "note.txt", "session.json", "session.md", "tools.json"])
        manifest = bundle.manifest
        self.assertEqual(manifest["export_version"], export.EXPORT_VERSION)
        self.assertEqual(manifest["generator"]["qt"], "5.15.2")
        self.assertEqual(manifest["session"]["entries"],
                         {"user": 1, "reasoning": 1, "tool": 3, "approval": 1, "notice": 1, "assistant": 1})
        self.assertEqual(manifest["session"]["tool_calls"],
                         {"describe_page": 1, "run_selection_edc": 1, "get_workspace": 1})
        self.assertEqual(manifest["session"]["failures"], {"stale_target": 1})
        self.assertEqual(manifest["session"]["turns"], 1)
        self.assertEqual((manifest["session"]["first_entry"], manifest["session"]["last_entry"]),
                         (1_700_000_001.0, 1_700_000_008.0))
        self.assertFalse(manifest["note"])
        self.assertEqual({item["name"] for item in manifest["files"]}, set(bundle.files) - {"manifest.json"})
        for item in manifest["files"]:
            self.assertEqual(len(bundle.files[item["name"]]), item["bytes"])
            self.assertEqual(hashlib.sha256(bundle.files[item["name"]]).hexdigest(), item["sha256"])
        text = bundle.text("session.json") + bundle.text("session.md")
        for gone in (SECRET, "C:\\Users", "tester"):
            self.assertNotIn(gone, text)
        self.assertIn("不会上传", bundle.text("README.txt"))
        session = json.loads(bundle.text("session.json"))
        failed = next(entry for entry in session["entries"]
                      if entry["kind"] == "tool" and entry["name"] == "run_selection_edc")
        self.assertEqual(failed["args"], {})
        markdown = bundle.text("session.md")
        for kept in ("describe_page", "call_1", "recovery_limit", "测试客户端", "第 1 轮"):
            self.assertIn(kept, markdown)

    def test_note_and_identical_output_for_identical_input(self):
        session = record()
        first = export.build(session, note="  第二次测量后选错了层  ", secrets=[SECRET], generated_at=1_700_000_700.0)
        second = export.build(session, note="第二次测量后选错了层", secrets=[SECRET], generated_at=1_700_000_700.0)
        self.assertEqual(first.files, second.files)
        self.assertEqual(first.text("note.txt"), "第二次测量后选错了层")
        self.assertTrue(first.manifest["note"])
        with tempfile.TemporaryDirectory() as tmp:
            one, two = Path(tmp) / "a.zip", Path(tmp) / "b.zip"
            export.write_bundle(one, first)
            export.write_bundle(two, second)
            self.assertEqual(one.read_bytes(), two.read_bytes())
            self.assertFalse((Path(tmp) / "a.zip.tmp").exists())
            with zipfile.ZipFile(one) as archive:
                self.assertEqual(archive.namelist(), sorted(first.files))
                self.assertEqual(archive.read("note.txt").decode("utf-8"), "第二次测量后选错了层")
                self.assertEqual(archive.infolist()[0].date_time, time.localtime(1_700_000_600.0)[:6])

    def test_sessions_saved_before_turn_records_export(self):
        old = Session(title="旧", entries=[
            {"kind": "user", "text": "问题"},
            {"kind": "tool", "name": "get_workspace", "args": {}, "result": {"ok": True}, "summary": "",
             "origin": "agent", "time": 0.0},
        ])
        bundle = export.build(old, generated_at=1.0)
        self.assertEqual(bundle.manifest["session"]["turns"], 0)
        self.assertIn("（无：", bundle.text("session.md"))
        self.assertEqual(json.loads(bundle.text("session.json"))["turns"], [])

    def test_oversized_fields_are_cut_and_reported(self):
        big = Session(title="大", entries=[{"kind": "assistant", "text": "长" * (export.MAX_FIELD // 3 + 10)}])
        bundle = export.build(big, generated_at=1.0)
        text = json.loads(bundle.text("session.json"))["entries"][0]["text"]
        self.assertIn("已截断", text)
        self.assertLessEqual(len(text.encode("utf-8")), export.MAX_FIELD + 64)
        self.assertEqual(bundle.manifest["truncation"]["fields"], 1)

    def test_bundle_limit_drops_the_largest_receipts_then_refuses(self):
        session = record()
        session.entries.append(tool_entry("inspect_controls", {}, {"ok": True, "controls": "x" * 300_000},
                                          "控件", "agent", 1_700_000_009.0))
        with patch.object(export, "MAX_BUNDLE", 100_000):
            bundle = export.build(session, generated_at=1.0)
        dropped = json.loads(bundle.text("session.json"))["entries"][-1]["result"]
        self.assertEqual((dropped["truncated"], dropped["reason"]), (True, "bundle_too_large"))
        self.assertGreaterEqual(bundle.manifest["truncation"]["fields"], 1)
        with patch.object(export, "MAX_BUNDLE", 5_000):
            with self.assertRaisesRegex(ValueError, "bundle_too_large"):
                export.build(session, generated_at=1.0)

    def test_default_filename_uses_the_id_not_the_title(self):
        session = record()
        name = export.default_filename(session)
        self.assertTrue(name.startswith("BandScope-agent-" + session.id[:8] + "-"))
        self.assertTrue(name.endswith(".zip"))
        self.assertNotIn("价带顶", name)

    def test_module_touches_no_credentials_settings_or_network(self):
        tree = ast.parse(Path(export.__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module or "")
        for forbidden in ("PyQt5", "bandscope.agent.credentials", "bandscope.ui.agent_config", "http", "socket",
                          "urllib.request", "requests"):
            self.assertNotIn(forbidden, imported)


if __name__ == "__main__":
    unittest.main()
