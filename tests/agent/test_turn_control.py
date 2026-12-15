import json
import time
import unittest
from unittest.mock import Mock

from bandscope.agent.deepseek import DELIVERY, SCIENCE, SYSTEM, VISION, Settings, Turn
from bandscope.agent.recovery import fingerprint
from bandscope.agent.tools import Rejected, failure, toolset


def response(*calls):
    batch = [dict(id=str(index), type="function",
                  function=dict(name=name,
                                arguments=args if isinstance(args, str) else json.dumps(args)))
             for index, (name, args) in enumerate(calls)]
    return {"choices": [{"message": {"role": "assistant", "tool_calls": batch}}]}


def echo(settings, body, timeout, on_delta):
    return body


ASK_ARGS = {"questions": [{"id": "q1", "prompt": "选哪个？", "context": "背景",
                           "selection": "single", "allow_text": True,
                           "options": [{"id": "a", "label": "A", "reason": "理由",
                                        "recommended": True},
                                       {"id": "b", "label": "B", "reason": "理由",
                                        "recommended": False}]}]}


class InstructionTests(unittest.TestCase):
    def test_instruction_is_used_verbatim_with_initial_goal(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "hello",
                    instruction="自定义系统提示。", focus={"page": "p"})
        self.assertEqual(turn.instruction, "自定义系统提示。")
        self.assertEqual(turn.messages[0]["content"],
                         "自定义系统提示。 初始目标 " + json.dumps({"page": "p"}))
        for segment in (SYSTEM, SCIENCE, DELIVERY, VISION):
            self.assertNotIn(segment, turn.messages[0]["content"])
        report = turn.report()
        self.assertEqual(report["instruction"], "自定义系统提示。")
        self.assertEqual(report["prompt_fingerprint"], fingerprint("自定义系统提示。")[:16])

    def test_default_instruction_is_unchanged_without_override(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "hello")
        self.assertIn(SYSTEM, turn.instruction)
        self.assertIn(VISION, turn.instruction)
        self.assertEqual(turn.messages[0]["content"],
                         turn.instruction + " 初始目标 " + json.dumps(None))

    def test_invalid_instruction_is_rejected(self):
        for bad in ("", "   ", 123, ["x"]):
            with self.subTest(bad=bad):
                with self.assertRaises(Rejected):
                    Turn(Settings("fixture"), {}, "hello", instruction=bad)


class HoldSettleTests(unittest.TestCase):
    def test_hold_batch_and_settle_pair_every_call_id(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "继续")
        turn.receive(response(("ask_user", ASK_ARGS), ("get_workspace", {})))
        self.assertEqual(len(turn.pending), 2)
        held = turn.hold_batch()
        self.assertEqual(turn.pending, [])
        self.assertEqual([(item[0], item[1]) for item in held],
                         [("0", "ask_user"), ("1", "get_workspace")])
        self.assertEqual(held[0][2]["questions"][0]["id"], "q1")
        self.assertEqual(turn.last_call_id, "")
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.request(transport=echo)
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.receive(response(("get_workspace", {})))
        receipt = {"ok": True, "answers": {"q1": {"selection": ["a"], "text": ""}}}
        name, args, result = turn.settle("0", "ask_user", held[0][2], receipt)
        self.assertEqual((name, args, result), ("ask_user", held[0][2], receipt))
        self.assertEqual(turn.last_call_id, "0")
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.request(transport=echo)
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.settle("0", "ask_user", held[0][2], receipt)
        turn.settle("1", "get_workspace", held[1][2], {"ok": True, "sources": []})
        tool_messages = [m for m in turn.messages if m["role"] == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_messages], ["0", "1"])
        self.assertEqual(turn._outstanding, {})
        body = turn.request(transport=echo)
        self.assertEqual(body["messages"][-1]["tool_call_id"], "1")

    def test_settle_validates_call_id_name_and_receipt(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "继续")
        turn.receive(response(("get_workspace", {})))
        held = turn.hold_batch()
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.settle("missing", "get_workspace", {}, {"ok": True})
        with self.assertRaisesRegex(Rejected, "unpaired_calls"):
            turn.settle("0", "describe_page", {}, {"ok": True})
        with self.assertRaises(ValueError):
            turn.settle("0", "get_workspace", {}, {"nope": 1})
        with self.assertRaises(ValueError):
            turn.settle("0", "get_workspace", {}, {"ok": "yes"})
        turn.settle("0", "get_workspace", held[0][2], {"ok": True})
        self.assertEqual(len([m for m in turn.messages if m["role"] == "tool"]), 1)

    def test_settle_failure_wipes_arguments_and_updates_recovery(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "继续")
        turn.receive(response(("describe_page", {"source_id": "secret-source", "page_id": "p"})))
        held = turn.hold_batch()
        failed = failure("stale_target", field="page_id", reason="unverified_target")
        name, args, result = turn.settle("0", "describe_page", held[0][2], failed)
        self.assertEqual((name, args, result), ("describe_page", {}, failed))
        assistant = [m for m in turn.messages if m["role"] == "assistant"][-1]
        self.assertEqual(assistant["tool_calls"][0]["function"]["arguments"], "{}")
        tool_message = [m for m in turn.messages if m["role"] == "tool"][-1]
        self.assertEqual(json.loads(tool_message["content"])["error_code"], "stale_target")
        self.assertEqual(turn.summary, [])
        self.assertTrue(turn.recovery.failed)
        self.assertNotIn("secret-source", json.dumps(turn.messages[1:], ensure_ascii=False))
        body = turn.request(transport=echo)
        self.assertEqual(body["messages"][-1]["role"], "tool")

    def test_settle_success_appends_summary_and_last_batch_budget_fields(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "继续", steps=5, budget=1000)
        preview = {"source_id": "s", "page_id": "p", "revision": "r", "result_id": "res"}
        turn.receive(response(("preview", preview), ("preview", dict(preview, result_id="res2"))))
        held = turn.hold_batch()
        turn.settle("0", "preview", held[0][2], {"ok": True, "result_id": "res"})
        messages = [json.loads(m["content"]) for m in turn.messages if m["role"] == "tool"]
        self.assertNotIn("requests_left", messages[0])
        self.assertEqual(len(turn.summary), 1)
        turn.settle("1", "preview", held[1][2], {"ok": True, "result_id": "res2"})
        messages = [json.loads(m["content"]) for m in turn.messages if m["role"] == "tool"]
        self.assertEqual(messages[1]["requests_left"], 5)
        self.assertEqual(messages[1]["tokens_left_including_input"], 1000)
        self.assertEqual(len(turn.summary), 2)

    def test_settle_image_declined_disables_observe_plot(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "look")
        args = {"source_id": "s", "page_id": "p", "revision": "r"}
        turn.receive(response(("observe_plot", args), ("get_workspace", {})))
        held = turn.hold_batch()
        turn.settle("0", "observe_plot", held[0][2], failure("image_declined", executed=False))
        self.assertNotIn("observe_plot", turn.tools)
        turn.settle("1", "get_workspace", held[1][2], {"ok": True})
        self.assertFalse(turn.recovery.stop)

    def test_settle_image_bookkeeping_uses_known_session(self):
        session = Mock()
        session.call.return_value = {"ok": True}
        session.take_image.return_value = b"png"
        turn = Turn(Settings("fixture"), toolset("analysis"), "look")
        turn.receive(response(("get_workspace", {})))
        turn.execute_next(session)
        args = {"source_id": "s", "page_id": "p", "revision": "r"}
        turn.receive(response(("observe_plot", args)))
        held = turn.hold_batch()
        turn.settle("0", "observe_plot", held[0][2], {"ok": True, "image_id": "img1"})
        body = turn.request(transport=echo)
        content = body["messages"][-1]["content"]
        self.assertIsInstance(content, list)
        self.assertIn("image_url", content[1])

    def test_execute_next_still_pairs_and_allows_request(self):
        session = Mock()
        session.call.return_value = {"ok": True, "sources": []}
        turn = Turn(Settings("fixture"), toolset("analysis"), "继续")
        turn.receive(response(("get_workspace", {})))
        turn.execute_next(session)
        body = turn.request(transport=echo)
        self.assertEqual(body["messages"][-1]["tool_call_id"], "0")


class ShiftTests(unittest.TestCase):
    def test_shift_extends_deadline(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "x", seconds=5)
        before = turn.deadline
        after = turn.shift(30)
        self.assertAlmostEqual(turn.deadline, before + 30)
        self.assertEqual(after, turn.deadline)
        turn.deadline = time.monotonic() - 1
        with self.assertRaisesRegex(Rejected, "budget_exceeded"):
            turn.check()
        turn.shift(10)
        turn.check()

    def test_waiting_for_user_does_not_count(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "x", seconds=1)
        turn.receive(response(("ask_user", ASK_ARGS)))
        held = turn.hold_batch()
        turn.deadline = time.monotonic() - 5
        turn.settle("0", "ask_user", held[0][2], {"ok": True, "answers": {}})
        turn.shift(60)
        body = turn.request(transport=echo)
        self.assertTrue(body["tools"])

    def test_shift_rejects_negative_or_nonfinite(self):
        turn = Turn(Settings("fixture"), toolset("analysis"), "x")
        for bad in (-1, -0.5, True, float("nan"), float("inf"), "10"):
            with self.subTest(bad=bad):
                with self.assertRaises(Rejected):
                    turn.shift(bad)


if __name__ == "__main__":
    unittest.main()
