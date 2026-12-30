"""制作模式切换和长上下文的离线请求对照。"""
import json
import unittest

from bandscope.builtin.agent.deepseek import Settings, Turn
from bandscope.builtin.agent.tools import Tool


class AuthoringTurnTests(unittest.TestCase):
    def test_tool_table_counted_once_with_or_without_reported_usage(self):
        for usage in ({}, {"total_tokens": 3400}, {"prompt_tokens": 3350, "completion_tokens": 50}):
            with self.subTest(usage=usage):
                turn = Turn(
                    Settings("", endpoint="http://localhost"), {"probe": Tool("x" * 13000, {}, ())},
                    "测试", instruction="只读。", context=8000,
                )
                requests = []

                def replay(settings, body, timeout, on_delta=None):
                    requests.append(body)
                    if len(requests) == 1:
                        call = {"id": "r", "type": "function", "function": {"name": "probe", "arguments": "{}"}}
                        msg = {"role": "assistant", "content": "", "tool_calls": [call]}
                        return {"choices": [{"message": msg, "finish_reason": "tool_calls"}], "usage": usage}
                    return {"choices": [{"message": {"role": "assistant", "content": "收到。"}}]}

                turn.receive(turn.request(transport=replay))
                turn.settle("r", "probe", {}, {"ok": True})
                self.assertEqual(turn.receive(turn.request(transport=replay)), "收到。")
                self.assertEqual(len(requests), 2)
                self.assertFalse(turn.compactions)
                self.assertEqual(requests[0]["tools"], requests[1]["tools"])

    def test_work_mode_and_user_limit_survive_compaction_without_old_project(self):
        turn = Turn(
            Settings("", endpoint="http://localhost"), {}, "请继续修改",
            focus={"work_mode": "analysis", "project_id": "lab_old"},
            instruction="说明", context=24000,
        )
        chosen = {"work_mode": "authoring", "project_id": "lab_current"}
        turn.reconfigure("用户要求只读甲区域，不许导出。", {"read": Tool("读取", {}, ())}, focus=chosen)
        self.assertEqual(turn._admission_context(), chosen)
        turn.messages.extend([
            {"role": "assistant", "content": "x" * 96000},
            {"role": "assistant", "content": "已检查。"},
        ])
        sent = []

        def replay(settings, body, timeout, on_delta=None):
            sent.append(body)
            return {"choices": [{"message": {"role": "assistant", "content": "收到。"}}]}

        turn.receive(turn.request(transport=replay))
        self.assertEqual(len(turn.compactions), 1)
        system = sent[-1]["messages"][0]["content"]
        self.assertIn("只读甲区域，不许导出", system)
        self.assertIn(json.dumps(chosen), system)
        self.assertNotIn("lab_old", system)
        self.assertNotIn("analysis", system)
        self.assertEqual([item["function"]["name"] for item in sent[-1]["tools"]], ["read"])
        turn.reconfigure("继续", {})
        self.assertEqual(turn._admission_context(), chosen)
