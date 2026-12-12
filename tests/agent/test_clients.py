import json
import unittest
from unittest.mock import Mock, patch

from bandscope.agent.deepseek import Settings, Turn, complete
from bandscope.agent.mcp import Protocol
from bandscope.agent.tools import TOOLS, Rejected


def tool_call():
    return {"choices": [{"message": {"role": "assistant", "reasoning_content": "fixture",
                "tool_calls": [{"id": "1", "function": {"name": "get_workspace",
                                                        "arguments": "{}"}}]}}]}


class DeepSeekTests(unittest.TestCase):
    def test_settings_not_in_request_body(self):
        settings = Settings("fixture-only-token")
        turn = Turn(settings, TOOLS, "hello")
        reply = turn.request(lambda config, body, timeout: body)
        self.assertNotIn(settings.key, repr(settings) + str(reply))
        self.assertEqual((reply["model"], reply["reasoning_effort"]), ("deepseek-flash", "max"))
        self.assertEqual(reply["thinking"]["type"], "enabled")
        turn.receive(tool_call())
        session = Mock()
        session.call.return_value = {"ok": True}
        turn.execute_next(session)
        followup = turn.request(lambda config, body, timeout: body)
        self.assertEqual(followup["messages"][-2]["reasoning_content"], "fixture")
        self.assertEqual(followup["messages"][-1]["role"], "tool")
        self.assertEqual(turn.receive({"choices": [{"message": {"content": "hi"}}]}), "hi")

    def test_no_redirect_or_echoed_error(self):
        with patch("http.client.HTTPSConnection") as connect:
            response = connect.return_value.getresponse.return_value
            response.status = 307
            with self.assertRaisesRegex(Rejected, "HTTP 307"):
                complete(Settings("test"), {}, 1)
            connect.assert_called_once()
            response.read.assert_not_called()
            connect.return_value.close.assert_called_once()

    def test_budget_and_invalid_service(self):
        for endpoint in ["http://somewhere.invalid", "https://user:x@localhost", "file:///tmp"]:
            with self.assertRaises(Rejected):
                Settings("test", endpoint).url()
        for opts in [dict(steps=0), dict(seconds=-1), dict(budget=0)]:
            with self.assertRaises(Rejected):
                Turn(Settings("test"), TOOLS, "test", **opts).request(Mock())
        turn = Turn(Settings("", "http://localhost:8211"), {}, "test")
        self.assertNotIn("tools", turn.request(lambda config, body, timeout: body))
        with self.assertRaises(Rejected):
            turn.receive(tool_call())

    def test_invalid_arguments(self):
        for args in [{"code": "example"}, {"source_id": "abc"}]:
            with self.assertRaises(Rejected):
                TOOLS["get_workspace"].validate(args)
        base = dict(source_id="s", page_id="p", request_id="i", revision="r")
        for extra in [dict(register=1), dict(selection_ids=["1", "1"]), dict(selection_ids=[{}])]:
            with self.assertRaises(Rejected):
                TOOLS["run_selection_edc"].validate(base | extra)


class MCPTests(unittest.TestCase):
    def test_no_tools_until_approved_and_initialized(self):
        session = Mock(active=True)
        session.available.return_value = {"get_workspace": TOOLS["get_workspace"]}
        session.call.return_value = {"ok": True, "sources": []}
        pair = Mock(side_effect=[None, session])
        server = Protocol(pair, Mock())

        def call(method, **params):
            return server.receive(dict(jsonrpc="2.0", id=4, method=method, params=params))

        self.assertIn("error", call("tools/list"))
        self.assertIn("error", call("initialize", clientInfo={}))
        self.assertIn("result", call("initialize", clientInfo={}))
        self.assertIn("error", call("tools/list"))
        self.assertIsNone(server.receive(dict(jsonrpc="2.0", method="notifications/initialized")))
        self.assertEqual(len(call("tools/list")["result"]["tools"]), 1)
        self.assertIn("error", call("tools/call", name="export_1d"))
        payload = call("tools/call", name="get_workspace")["result"]["content"][0]["text"]
        self.assertTrue(json.loads(payload)["ok"])
        session.active = False
        self.assertIn("error", call("tools/list"))
