import base64
import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from bandscope.agent.deepseek import Settings, Turn
from bandscope.agent.mcp import Protocol
from bandscope.agent.sessions import clean_history, tool_entry
from bandscope.agent.tools import Rejected, TOOLS


TARGET = dict(source_id="sample", page_id="home", revision="rev")


def echo(settings, body, timeout, on_delta):
    return body


class PlotTransport(unittest.TestCase):
    def setUp(self):
        self.session = Mock(active=True)
        self.session.available.return_value = TOOLS
        self.session.call.side_effect = lambda name, args: dict(ok=True, image_id=str(args["indices"][0]))
        self.session.take_image.side_effect = lambda image_id: ("png-" + image_id).encode()
        self.turn = Turn(Settings("fixture"), TOOLS, "look")

    def compose(self, indices):
        calls = [dict(id=f"call_{index}", type="function", function=dict(
            name="observe_plot", arguments=json.dumps(dict(TARGET, indices=[index])))) for index in indices]
        self.turn.receive(dict(choices=[dict(message=dict(role="assistant", content="", tool_calls=calls))]))
        return [self.turn.execute_next(self.session) for index in indices]

    def test_attachments_are_ordered_and_only_sent_once(self):
        entries = [tool_entry(*items) for items in self.compose([3, 1])]
        outbound = self.turn.request(transport=echo)
        for message, index in zip(outbound["messages"][-2:], (3, 1)):
            self.assertEqual(message["tool_call_id"], f"call_{index}")
            caption, image = message["content"]
            self.assertEqual(json.loads(caption["text"])["image_id"], str(index))
            self.assertEqual(image["type"], "image_url")
            self.assertEqual(base64.b64decode(image["image_url"]["url"].split(",")[1]),
                             f"png-{index}".encode())
        replay = self.turn.request(transport=echo)
        history = clean_history(self.turn.messages[1:])
        self.assertEqual(len(history), 4)
        self.assertNotIn("data:image", json.dumps([history, self.turn.summary, entries, replay]))
        self.assertEqual(self.session.take_image.call_count, 2)

    def test_provider_and_grant_changes_fail_closed(self):
        self.compose([1])
        self.turn.settings = replace(self.turn.settings, model="other")
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.turn.request(transport=echo)
        self.session.take_image.assert_not_called()
        for settings in (self.turn.settings, Settings("fixture", endpoint="https://example.invalid")):
            self.assertNotIn("observe_plot", Turn(settings, TOOLS, "look").tools)
        self.turn.settings = Settings("fixture")
        self.session.take_image.side_effect = Rejected("revoked")
        with self.assertRaisesRegex(Rejected, "revoked"):
            self.turn.request(transport=echo)

    def test_compaction_and_history_never_include_images(self):
        self.turn = Turn(Settings("fixture"), TOOLS, "look", context=8000,
                         history=[{"role": "user", "content": "old text " * 3500}])
        self.compose([2])
        bodies = []

        def capture(settings, body, timeout, on_delta):
            bodies.append(body)
            return {"choices": [{"message": {"content": "summary"}}]}

        self.turn.request(transport=capture)
        self.assertEqual(len(bodies), 2)
        self.assertNotIn("data:image", json.dumps(bodies[0]))
        self.assertIn("data:image", json.dumps(bodies[1]))

    def test_mcp_report_is_text_only_and_client_receives_png_block(self):
        report = Mock()
        protocol = Protocol(lambda client: self.session, report)
        protocol.receive(dict(jsonrpc="2.0", id=1, method="initialize", params=dict(clientInfo={})))
        protocol.receive(dict(jsonrpc="2.0", method="notifications/initialized"))
        response = protocol.receive(dict(jsonrpc="2.0", id=2, method="tools/call",
                                         params=dict(name="observe_plot", arguments=dict(TARGET, indices=[2]))))
        caption, image = response["result"]["content"]
        self.assertEqual(caption["type"], "text")
        self.assertEqual(image["mimeType"], "image/png")
        self.assertEqual(base64.b64decode(image["data"]), b"png-2")
        self.assertNotIn(image["data"], str(report.call_args))

    def test_reject_invalid_or_ambiguous_pointing(self):
        for extra in (dict(indices=[True]), dict(indices=[-1]), dict(indices=[1, 1]),
                      dict(indices=list(range(7))), dict(panel=1), dict(region=[.2, .3]),
                      dict(image_id="old", indices=[1], region=[.2, .3]),
                      dict(image_id="old", region=[float("nan"), .3]),
                      dict(image_id="old", region=[.2, .3, 1.2, .4]),
                      dict(image_id="old", region=[.2, .7, .3, .4]),
                      dict(image_id="old", region=[.2, .7, .3])):
            with self.subTest(extra=extra), self.assertRaises(Rejected):
                TOOLS["observe_plot"].validate(dict(TARGET, **extra))
