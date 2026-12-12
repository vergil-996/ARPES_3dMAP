import json
import tempfile
import unittest
from pathlib import Path

from bandscope.agent.sessions import (
    Session, SessionStore, auto_title, clean_history, clean_message, default_root, replayable,
    tool_entry,
)


def call(call_id="1"):
    return {"id": call_id, "type": "function",
            "function": {"name": "get_workspace", "arguments": "{}"}}


class HistoryTests(unittest.TestCase):
    def test_clean_message_keeps_only_replayable_fields(self):
        self.assertEqual(clean_message({"role": "user", "content": "hi", "reasoning_content": "x"}),
                         {"role": "user", "content": "hi"})
        self.assertEqual(clean_message({"role": "assistant", "content": None, "tool_calls": [call()],
                                        "reasoning_content": "x"}),
                         {"role": "assistant", "content": "", "tool_calls": [call()]})
        self.assertEqual(clean_message({"role": "tool", "tool_call_id": "1", "content": "{}"}),
                         {"role": "tool", "tool_call_id": "1", "content": "{}"})
        for bad in ({"role": "system", "content": "x"}, {"role": "user", "content": 3},
                    {"role": "tool", "content": "{}"}, {"role": "assistant", "content": "x",
                                                        "tool_calls": [{"id": "1"}]}, "text", None):
            self.assertIsNone(clean_message(bad), bad)

    def test_replayable_drops_unanswered_tool_calls(self):
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [call("1")]},
            {"role": "tool", "tool_call_id": "1", "content": "{}"},
            {"role": "assistant", "content": "done"},
            {"role": "user", "content": "q2"},
            {"role": "assistant", "content": "", "tool_calls": [call("2")]},
        ]
        self.assertEqual(replayable(messages), messages[:5])
        orphan = [{"role": "user", "content": "q"}, {"role": "tool", "tool_call_id": "9", "content": "{}"}]
        self.assertEqual(replayable(orphan), orphan[:1])
        empty = [{"role": "user", "content": "q"}, {"role": "assistant", "content": "  "}]
        self.assertEqual(replayable(empty), empty[:1])

    def test_clean_history_skips_unusable_messages(self):
        cleaned = clean_history([{"role": "user", "content": "q"}, {"role": "system", "content": "x"},
                                 {"role": "assistant", "content": "a", "reasoning_content": "r"}])
        self.assertEqual(cleaned, [{"role": "user", "content": "q"}, {"role": "assistant", "content": "a"}])

    def test_auto_title(self):
        self.assertEqual(auto_title("  给当前页   新建一个\n独立视图 "), "给当前页 新建一个 独立视图")
        self.assertEqual(auto_title("x" * 30), "x" * 24 + "…")
        self.assertEqual(auto_title("   "), "新对话")


class SessionStoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root)

    def test_round_trip_order_and_search(self):
        first = Session(title="色带", entries=[{"kind": "user", "text": "把色带改成 inferno"}],
                        messages=[{"role": "user", "content": "把色带改成 inferno"}], tokens=12)
        second = Session(title="EDC", entries=[{"kind": "tool", "name": "run_selection_edc", "args": {"a": 1},
                                                "result": {"ok": True}, "summary": "2 条曲线"}],
                         messages=[], tokens=30, updated=first.updated + 10)
        self.store.save(first)
        self.store.save(second)
        self.assertEqual([s.id for s in self.store.list()], [second.id, first.id])
        loaded = self.store.load(first.id)
        self.assertEqual((loaded.title, loaded.tokens, loaded.saved), ("色带", 12, True))
        self.assertEqual(loaded.entries, [{"kind": "user", "text": "把色带改成 inferno"}])
        self.assertEqual([s.id for s in self.store.search("inferno")], [first.id])
        self.assertEqual([s.id for s in self.store.search("EDC")], [second.id])
        self.assertEqual([s.id for s in self.store.search("没有")], [])
        self.assertEqual(len(self.store.search("")), 2)
        self.store.delete(first.id)
        self.assertIsNone(self.store.load(first.id))
        self.store.delete(first.id)

    def test_unreadable_files_are_left_alone(self):
        good = Session(title="好", entries=[{"kind": "notice", "text": "x"}])
        self.store.save(good)
        (self.root / ("0" * 32 + ".json")).write_text("{not json", encoding="utf-8")
        other = Session(title="别的")
        (self.root / (other.id + ".json")).write_text(json.dumps(other.to_dict() | {"id": "f" * 32}),
                                                      encoding="utf-8")
        (self.root / "notes.txt").write_text("x", encoding="utf-8")
        self.assertEqual([s.id for s in self.store.list()], [good.id])
        self.assertEqual(len(list(self.root.iterdir())), 4)
        with self.assertRaises(ValueError):
            self.store.load("../../etc/passwd")

    def test_load_sanitizes_entries_and_history(self):
        session = Session(title="脏", messages=[
            {"role": "user", "content": "q"}, {"role": "assistant", "content": "", "tool_calls": [call()]},
            {"role": "tool", "tool_call_id": "1", "content": "{}"}, {"role": "assistant", "content": "a"}],
            entries=[{"kind": "user", "text": "q"}, {"kind": "image", "text": "x"},
                     {"kind": "tool", "name": "export_1d", "args": {}, "result": {"ok": True},
                      "summary": "已保存", "origin": "mcp", "time": 5.0},
                     {"kind": "approval", "name": "export_1d", "args": {}, "approved": True},
                     {"kind": "tool", "name": "x", "args": {"a": float("nan")}},
                     {"kind": "assistant", "text": 7}])
        # Hand-edited files may hold values a normal save refuses.
        (self.root / (session.id + ".json")).write_text(json.dumps(session.to_dict(), allow_nan=True),
                                                         encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual([m["role"] for m in loaded.messages], ["user", "assistant", "tool", "assistant"])
        self.assertEqual([e["kind"] for e in loaded.entries], ["user", "tool", "approval"])
        self.assertEqual(loaded.entries[1]["origin"], "mcp")

    def test_tool_entry_tames_values_a_strict_json_file_refuses(self):
        import numpy as np

        entry = tool_entry("run_selection_edc", {"a": float("nan")},
                           {"ok": True, "x": np.float64(1.5), "y": np.array([1, 2]),
                            "z": float("inf"), "n": np.int64(3)}, "完成", "mcp", 1.0)
        self.assertEqual(entry["args"], {"a": None})
        self.assertEqual(entry["result"], {"ok": True, "x": 1.5, "y": [1, 2], "z": None, "n": 3})
        self.assertEqual((entry["origin"], entry["time"]), ("mcp", 1.0))
        self.assertEqual(tool_entry("x", {}, {}, origin="other")["origin"], "agent")
        huge = tool_entry("inspect_controls", {}, {"controls": "x" * 500_000})
        self.assertEqual(huge["result"]["truncated"], True)
        self.store.save(Session(title="工具", entries=[entry, huge]))
        loaded = self.store.load(next(s.id for s in self.store.list()))
        self.assertEqual(loaded.entries, [entry, huge])

    def test_huge_tool_result_is_replaced_by_a_marker(self):
        session = Session(title="大", entries=[{"kind": "tool", "name": "inspect_controls", "args": {},
                                                "result": {"controls": "x" * 500_000}}])
        self.store.save(session)
        result = self.store.load(session.id).entries[0]["result"]
        self.assertEqual(result["truncated"], True)
        self.assertGreater(result["bytes"], 400_000)

    def test_default_root_follows_the_environment(self):
        import os
        from unittest.mock import patch

        with patch.dict(os.environ, {"BANDSCOPE_AGENT_HOME": str(self.root)}):
            self.assertEqual(default_root(), self.root / "sessions")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(self.root)}, clear=False):
            os.environ.pop("BANDSCOPE_AGENT_HOME", None)
            self.assertEqual(default_root(), self.root / "BandScope" / "agent" / "sessions")


if __name__ == "__main__":
    unittest.main()
