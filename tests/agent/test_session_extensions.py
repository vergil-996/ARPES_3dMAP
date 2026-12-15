import json
import tempfile
import unittest
from pathlib import Path

from bandscope.agent import export
from bandscope.agent.sessions import Session, SessionStore, replayable, tool_entry
from bandscope.agent.task_state import Criterion, TaskRecord


def call(call_id, name):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": "{}"}}


def tool_result(call_id, ok=True):
    return {"role": "tool", "tool_call_id": call_id,
            "content": json.dumps({"ok": ok}, ensure_ascii=False)}


class ProjectBindingTests(unittest.TestCase):
    def test_project_id_round_trip_and_validation(self):
        session = Session(title="作品")
        session.project_id = "bg_subtract"
        data = session.to_dict()
        self.assertEqual(data["project_id"], "bg_subtract")
        self.assertEqual(Session.from_dict(data, session.id).project_id, "bg_subtract")
        old = dict(data)
        old.pop("project_id")
        self.assertEqual(Session.from_dict(old, session.id).project_id, "")
        for bad in ("../x", "A", "x", 5, None):
            self.assertEqual(Session.from_dict(dict(data, project_id=bad), session.id).project_id, "")


class NewEntryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root)

    def test_new_entry_kinds_round_trip(self):
        entries = [
            {"kind": "question", "id": "q1", "status": "answered",
             "questions": [{"id": "q1", "prompt": "选哪个？", "context": "背景",
                            "selection": "single", "allow_text": True,
                            "options": [{"id": "a", "label": "A", "reason": "理由",
                                         "recommended": True}]}],
             "answers": {"q1": {"selection": ["a"], "text": ""}}, "time": 1.0, "turn": 0},
            {"kind": "plan", "id": "p1", "version": 1, "status": "approved",
             "goal": "比较时间演化", "steps": [{"id": "s1", "text": "计算", "milestone": True}],
             "time": 2.0, "turn": 0},
            {"kind": "goal", "id": "g1", "goal": "比较时间演化", "state": "running",
             "criteria": [{"id": "c1", "text": "帧数=10", "state": "passed", "evidence": "r"}],
             "usage": {"tokens": 100}, "segments": 2, "time": 3.0},
            {"kind": "plugin", "id": "pl1", "project_id": "demo", "name": "背景扣除",
             "version": "1.0.0", "status": "loaded", "test": {"state": "passed", "detail": ""}},
            {"kind": "skill", "id": "s1", "skill_id": "a" * 32, "name": "EDC 积分",
             "status": "saved", "time": 4.0},
            {"kind": "choice", "id": "c2", "status": "open", "prompt": "继续吗？",
             "options": [{"id": "yes", "label": "是", "reason": "继续",
                          "recommended": True, "enabled": True, "disabled_reason": ""}]},
        ]
        task = TaskRecord(session_id="x", work_mode="authoring", builtin="goal",
                          goal="目标", criteria=[Criterion("c1", "条件", "passed", "r")],
                          state="running").to_dict()
        session = Session(title="新条目", entries=entries, work_mode="authoring", task=task,
                          messages=[{"role": "user", "content": "q"}])
        self.store.save(session)
        loaded = self.store.load(session.id)
        self.assertEqual(loaded.entries, entries)
        self.assertEqual(loaded.work_mode, "authoring")
        self.assertEqual(loaded.task, task)
        self.assertEqual(loaded.messages, session.messages)

    def test_old_sessions_without_new_fields_still_load(self):
        session = Session(title="旧", entries=[{"kind": "user", "text": "问题"}])
        data = session.to_dict()
        data.pop("task", None)
        data.pop("work_mode", None)
        self.store.save(session)
        path = self.root / (session.id + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual((loaded.work_mode, loaded.task), ("analysis", None))
        self.assertEqual(loaded.entries, [{"kind": "user", "text": "问题"}])
        data["work_mode"] = "bogus"
        data["task"] = "not a dict"
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual((loaded.work_mode, loaded.task), ("analysis", None))
        data["task"] = {"goal": "可加载", "unknown": 1}
        path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(self.store.load(session.id).task, {"goal": "可加载", "unknown": 1})

    def test_new_entries_are_sanitized_and_bounded(self):
        session = Session(title="脏卡片", entries=[
            {"kind": "goal", "id": "g1", "x": float("nan")},
            {"kind": "question", "id": "q1", "text": "ok", "time": "bad", "turn": -1},
            {"kind": "plan", "id": "p1", "body": "x" * 500_000},
        ])
        data = session.to_dict()
        (self.root / (session.id + ".json")).write_text(
            json.dumps(data, allow_nan=True), encoding="utf-8")
        loaded = self.store.load(session.id)
        self.assertEqual([entry["kind"] for entry in loaded.entries], ["question", "plan"])
        self.assertNotIn("time", loaded.entries[0])
        self.assertNotIn("turn", loaded.entries[0])
        self.assertEqual(loaded.entries[1]["truncated"], True)
        self.assertGreater(loaded.entries[1]["bytes"], 400_000)
        self.assertEqual(loaded.entries[1]["kind"], "plan")


class ReplayTests(unittest.TestCase):
    def test_replayable_drops_interaction_and_retired_calls(self):
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "",
             "tool_calls": [call("1", "get_workspace"), call("2", "ask_user"),
                            call("3", "save_draft")]},
            tool_result("1"), tool_result("2"), tool_result("3"),
            {"role": "assistant", "content": "继续"},
            {"role": "user", "content": "补充"},
            {"role": "assistant", "content": "", "tool_calls": [call("4", "present_plan")]},
            tool_result("4"),
            {"role": "assistant", "content": "已提交计划"},
        ]
        out = replayable(messages)
        self.assertEqual([m["role"] for m in out],
                         ["user", "assistant", "tool", "assistant", "user", "assistant"])
        self.assertEqual([item["id"] for item in out[1]["tool_calls"]], ["1"])
        self.assertEqual(out[2]["tool_call_id"], "1")
        self.assertEqual(out[3]["content"], "继续")
        self.assertEqual(out[5]["content"], "已提交计划")

    def test_replayable_drops_a_batch_with_only_interaction_calls(self):
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [call("1", "ask_user")]},
            tool_result("1"),
            {"role": "user", "content": "回答"},
            {"role": "assistant", "content": "谢谢"},
        ]
        out = replayable(messages)
        self.assertEqual([m["content"] for m in out], ["q", "回答", "谢谢"])

    def test_unpaired_interaction_batch_stops_replay(self):
        messages = [
            {"role": "user", "content": "q"},
            {"role": "assistant", "content": "", "tool_calls": [call("1", "ask_user")]},
        ]
        self.assertEqual(replayable(messages), messages[:1])

    def test_retired_and_interaction_tool_entries_stay_visible_in_session(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(Path(tmp))
            entries = [
                tool_entry("ask_user", {"questions": []}, {"ok": True, "answers": {}},
                           "已提问", "agent", 1.0, call_id="c1"),
                tool_entry("save_draft", {}, {"ok": False, "error_code": "retired"},
                           "已退役", "agent", 2.0, call_id="c2"),
            ]
            session = Session(title="历史", entries=entries)
            store.save(session)
            loaded = store.load(session.id)
            self.assertEqual([entry["name"] for entry in loaded.entries],
                             ["ask_user", "save_draft"])


class ExportExtensionTests(unittest.TestCase):
    SOURCE = "def build():\n    return " + "x" * 500
    ARRAY = list(range(80))
    PATH = "C:\\Users\\tester\\secret\\plugin.py"
    SECRET = "sk-abcdefghijklmnopqrstuvwx"

    def test_new_kinds_remove_paths_keys_images_source_and_raw_arrays(self):
        session = Session(
            title="卡片导出",
            work_mode="analysis",
            entries=[
                {"kind": "question", "id": "q1",
                 "text": "看 " + self.PATH + " 密钥 " + self.SECRET,
                 "image": "data:image/png;base64,AAAA",
                 "image_url": "https://example.test/a.png", "time": 1.0},
                {"kind": "plan", "id": "p1", "goal": "计划", "source": self.SOURCE,
                 "files": [self.PATH], "numbers": self.ARRAY, "time": 2.0},
                {"kind": "goal", "id": "g1", "goal": "目标",
                 "criteria": [{"id": "c1", "text": "条件", "state": "passed",
                               "evidence": self.PATH}],
                 "body": "正常执行说明"},
                {"kind": "plugin", "id": "pl1", "project_id": "demo", "code": self.SOURCE,
                 "source": self.SOURCE, "values": self.ARRAY, "status": "loaded"},
                {"kind": "skill", "id": "s1", "name": "Skill", "summary": "简介",
                 "body": "1. 检查\n2. 执行", "status": "saved"},
                {"kind": "choice", "id": "ch1", "prompt": "选",
                 "options": [{"id": "a", "label": "A", "reason": "r", "recommended": False,
                              "enabled": True, "data": self.ARRAY}]},
                tool_entry("write_project_file",
                           {"project_id": "demo", "path": "a.py", "content": self.SOURCE,
                            "baseline": "b"}, {"ok": True}, "已写入", "agent", 3.0),
            ],
            messages=[],
            task={"id": "t1", "goal": "目标",
                  "evidence": [{"kind": "result", "source": self.SOURCE,
                                "values": self.ARRAY}]},
        )
        bundle = export.build(session, secrets=[self.SECRET], generated_at=1.0)
        text = bundle.text("session.json")
        for gone in (self.SECRET, "C:\\Users", "tester", "def build", "x" * 100):
            self.assertNotIn(gone, text)
        self.assertIn("<路径>", text)
        record = json.loads(text)
        by_id = {entry["id"]: entry for entry in record["entries"] if "id" in entry}
        self.assertEqual(by_id["q1"]["image"], "<图片已省略>")
        self.assertEqual(by_id["q1"]["image_url"], "<图片已省略>")
        self.assertEqual(by_id["p1"]["source"], "<源码已省略>")
        self.assertEqual(by_id["p1"]["numbers"], {"omitted": "raw_array", "length": 80})
        self.assertTrue(by_id["p1"]["files"][0].startswith("<路径>"))
        self.assertEqual(by_id["pl1"]["code"], "<源码已省略>")
        self.assertEqual(by_id["pl1"]["source"], "<源码已省略>")
        self.assertEqual(by_id["pl1"]["values"], {"omitted": "raw_array", "length": 80})
        self.assertEqual(by_id["ch1"]["options"][0]["data"],
                         {"omitted": "raw_array", "length": 80})
        self.assertEqual(by_id["s1"]["body"], "1. 检查\n2. 执行")
        tool = next(entry for entry in record["entries"] if entry["kind"] == "tool")
        self.assertEqual(tool["args"]["content"], "<源码已省略>")
        self.assertEqual(record["task"]["evidence"][0]["source"], "<源码已省略>")
        self.assertEqual(record["task"]["evidence"][0]["values"],
                         {"omitted": "raw_array", "length": 80})
        kinds = bundle.manifest["session"]["entries"]
        for kind in ("question", "plan", "goal", "plugin", "skill", "choice", "tool"):
            self.assertEqual(kinds.get(kind), 1, kind)
        markdown = bundle.text("session.md")
        for label in ("提问", "计划", "目标", "插件", "Skill", "选择", "任务记录"):
            self.assertIn(label, markdown)
        self.assertNotIn(self.SECRET, markdown)
        self.assertNotIn("def build", markdown)


if __name__ == "__main__":
    unittest.main()
