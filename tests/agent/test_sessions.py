import json
import tempfile
import unittest
from pathlib import Path

from bandscope.agent.sessions import (
    MAX_PROMPT_TEXT, Session, SessionStore, auto_title, clean_history, clean_message, default_root, replayable,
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

    def test_optional_observation_fields_round_trip(self):
        turn = {"index": 0, "started": 1.0, "ended": 2.0, "actor": "agent", "endpoint_host": "api.deepseek.com",
                "model": "deepseek-flash", "effort": "high", "prompt_fingerprint": "0" * 16,
                "tools": ["describe_page"], "tool_fingerprint": "1" * 16, "context_window": 1_000_000,
                "steps_limit": 0, "budget": 0, "chat_only": False, "grant_mode": "auto", "source_count": 2,
                "requests": [{"started": 1.0, "ended": 1.5, "prompt_tokens": 10, "completion_tokens": 2,
                              "total_tokens": 12, "finish_reason": "tool_calls", "tool_calls": 1, "images": 0,
                              "error": ""}],
                "compactions": [{"time": 1.2, "replaced": 3, "summarized": True, "summary_tokens": 5}],
                "tool_calls": 1, "tool_failures": 0, "images_approved": 1, "stop_code": "", "recovery_rounds": 0,
                "tokens": 12, "context_tokens": 12}
        session = Session(title="观察", entries=[
            {"kind": "user", "text": "问题", "time": 5.0, "turn": 0},
            {"kind": "notice", "text": "已停止", "code": "HTTP 429", "time": 6.0, "turn": 1},
            {"kind": "approval", "name": "observe_plot", "args": {}, "approved": True, "actor": "agent",
             "recipient": "https://api.deepseek.com · deepseek-flash", "time": 7.0, "turn": 1},
            tool_entry("describe_page", {"page_id": "p"}, {"ok": True, "kind": "3d"}, "3d", "agent", 8.0,
                       call_id="call_1", duration=0.1234, turn=1),
            tool_entry("get_workspace", {}, {"ok": True, "sources": []}, "0 个数据源", "mcp", 9.0, client="测试客户端"),
        ], turns=[turn], prompts={"0" * 16: "系统提示"})
        self.store.save(session)
        loaded = self.store.load(session.id)
        self.assertEqual(loaded.entries, session.entries)
        self.assertEqual(loaded.turns, [turn])
        self.assertEqual(loaded.prompts, {"0" * 16: "系统提示"})
        self.assertEqual(loaded.entries[3]["duration"], 0.123)
        self.assertNotIn("turn", loaded.entries[4])

    def test_ill_formed_optional_fields_are_dropped_not_the_entry(self):
        session = Session(title="脏字段", entries=[
            {"kind": "user", "text": "问题", "time": "now", "turn": -1},
            {"kind": "notice", "text": "通知", "code": 7, "time": float("nan")},
            {"kind": "tool", "name": "get_workspace", "args": {}, "result": {"ok": True}, "summary": "",
             "origin": "mcp", "time": 1.0, "call_id": 5, "duration": -1, "turn": True, "client": "x" * 200},
            {"kind": "approval", "name": "export_1d", "args": {}, "approved": False, "actor": "root",
             "recipient": "r" * 500, "time": 1.0, "turn": 1.5},
        ], turns=[{"index": -1, "model": 5, "tools": "x", "requests": "y", "unknown": 1}, "text",
                  {"index": 0, "model": "m", "requests": [{"total_tokens": 3, "bogus": 1}, 5], "budget": None}],
            prompts={"0" * 16: "提示", "zz": "坏键", "1" * 16: "x" * (MAX_PROMPT_TEXT + 1)})
        # A hand-edited file may hold values a normal save refuses.
        (self.root / (session.id + ".json")).write_text(json.dumps(session.to_dict(), allow_nan=True),
                                                       encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual(loaded.entries, [
            {"kind": "user", "text": "问题"},
            {"kind": "notice", "text": "通知"},
            {"kind": "tool", "name": "get_workspace", "args": {}, "result": {"ok": True}, "summary": "",
             "origin": "mcp", "time": 1.0},
            {"kind": "approval", "name": "export_1d", "args": {}, "approved": False, "time": 1.0},
        ])
        self.assertEqual(loaded.turns, [{"index": 0, "model": "m", "requests": [{"total_tokens": 3}], "budget": None}])
        self.assertEqual(loaded.prompts, {"0" * 16: "提示"})

    def test_only_a_few_prompts_are_kept(self):
        session = Session(title="多提示")
        data = session.to_dict()
        data["prompts"] = {f"{index:016x}": f"提示{index}" for index in range(12)}
        (self.root / (session.id + ".json")).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(len(self.store.load(session.id).prompts), 8)

    def test_files_written_before_turn_records_still_load(self):
        session = Session(title="旧", entries=[{"kind": "user", "text": "问题"}])
        data = session.to_dict()
        del data["turns"], data["prompts"]
        (self.root / (session.id + ".json")).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual((loaded.turns, loaded.prompts, loaded.entries), ([], {}, session.entries))

    def test_target_round_trip_and_old_session_compatibility(self):
        target = {"source_id": "s" * 32, "page_id": "p" * 32, "page_title": "XY 切片",
                  "sample_alias": "样品 A", "data_scope_id": "full", "pinned_at": 12.5}
        session = Session(title="目标", target=target, entries=[
            {"kind": "notice", "text": "任务已完成", "code": "result_ready",
             "result_page_id": "r" * 32, "result_title": "XY 切片"}])
        self.store.save(session)
        loaded = self.store.load(session.id)
        self.assertEqual(loaded.target, target)
        self.assertEqual(loaded.entries[0]["result_page_id"], "r" * 32)
        self.assertEqual(loaded.entries[0]["result_title"], "XY 切片")
        # Old files without target load with None; malformed targets are dropped, never guessed.
        data = session.to_dict()
        data.pop("target")
        path = self.root / (session.id + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertIsNone(self.store.load(session.id).target)
        for bad in ("x", [], {"source_id": "s"}, dict(target, pinned_at="now"),
                    dict(target, page_title=5), dict(target, data_scope_id=3),
                    dict(target, source_id=""), dict(target, pinned_at=True)):
            path.write_text(json.dumps(dict(data, target=bad), ensure_ascii=False), encoding="utf-8")
            self.assertIsNone(self.store.load(session.id).target, bad)
        data["target"] = dict(target, unknown="x")
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.store.load(session.id).target, target)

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
