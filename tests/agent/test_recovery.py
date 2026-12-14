import json
import unittest
from dataclasses import replace
from unittest.mock import Mock

from bandscope.agent.deepseek import Settings, Turn
from bandscope.agent.sessions import clean_history, tool_entry
from bandscope.agent.tools import Rejected, TOOLS, failure


TARGET = dict(source_id="s", page_id="p", revision="a" * 24)


def response(*calls):
    batch = [dict(id=str(index), function=dict(name=name,
             arguments=args if isinstance(args, str) else json.dumps(args)))
             for index, (name, args) in enumerate(calls)]
    return {"choices": [{"message": {"role": "assistant", "tool_calls": batch}}]}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.turn = Turn(Settings("fixture"), TOOLS, "继续")
        self.host = Mock()
        self.host.call.return_value = dict(ok=True)

    def execute(self, *calls):
        self.turn.receive(response(*calls))
        return [self.turn.execute_next(self.host)[2] for _ in calls]

    def test_split_seven_layers_after_three_successes_without_replaying(self):
        self.host.call.side_effect = lambda n, a: dict(ok=True, image_id=str(self.host.call.call_count))
        self.execute(*[("observe_plot", dict(TARGET, plane=p, indices=[0])) for p in ("xy", "xz", "yz")])
        error, = self.execute(("observe_plot", dict(TARGET, indices=list(range(7)))))
        self.assertEqual((error["reason"], error["field"], error["executed"]), ("too_many_items", "indices", False))
        self.assertIn("6", error["next_action"])
        self.execute(("observe_plot", dict(TARGET, indices=list(range(6)))),
                     ("observe_plot", dict(TARGET, indices=[6])))
        self.assertEqual(self.host.call.call_count, 5)
        self.assertEqual(len(self.turn.summary), 5)
        self.assertEqual(self.turn.recovery.rounds, 1)

    def test_mixed_batch_bad_json_sanitized_and_no_write(self):
        args = dict(source_id="s", page_id="p", request_id="write", action="energy_dos")
        results = self.execute(("get_workspace", {}), ("describe_page", '{"secret":'),
                               ("get_workspace", {}), ("create_result", args))
        self.assertEqual(results[1]["reason"], "invalid_json")
        self.assertEqual(results[-1]["error_code"], "not_executed")
        self.assertEqual(self.host.call.call_count, 2)
        history = clean_history(self.turn.messages[1:])
        self.assertEqual([m["tool_call_id"] for m in history[2:]], list("0123"))
        self.assertNotIn("secret", str(history) + str(tool_entry("describe_page", {"secret": "x"}, results[1])))
        self.assertEqual(len(clean_history(history[:-1])[1]["tool_calls"]), 3)
        self.execute(("create_result", args))
        self.assertEqual(self.host.call.call_count, 3)

    def test_missing_duplicate_ids_rejected_before_batch(self):
        for bad in (None, "0", "", " "):
            data = response(("get_workspace", {}), ("get_workspace", {}))
            data["choices"][0]["message"]["tool_calls"][1]["id"] = bad
            with self.assertRaisesRegex(Rejected, "unpaired_calls"):
                self.turn.receive(data)
            self.assertFalse(self.turn.pending)
            self.assertEqual(len(self.turn.messages), 2)

    def test_no_progress_even_with_new_request_id(self):
        for rid in ("first", "second"):
            self.execute(("run_selection_edc", dict(TARGET, request_id=rid, register=1)))
        self.assertEqual(self.turn.recovery.stop, "recovery_limit")
        self.host.call.assert_not_called()
        with self.assertRaisesRegex(Rejected, "recovery_limit"):
            self.turn.request()

    def test_two_corrections_and_five_requests_bound(self):
        for n in range(3):
            self.execute(("observe_plot", dict(TARGET, indices=[-1-n])))
        self.assertEqual(self.turn.recovery.stop, "recovery_limit")
        self.turn = Turn(Settings("fixture"), TOOLS, "继续")
        for n in range(6):
            self.execute(("describe_page", {"page_id": str(n)}))
        self.assertEqual(self.turn.recovery.rounds, 5)
        self.assertEqual(self.turn.recovery.stop, "recovery_limit")

    def test_failure_before_mutation_and_unknown_after_mutation(self):
        args = dict(TARGET, request_id="write", register=True)
        self.host.call.side_effect = [failure("invalid_selection"), failure("write_unknown")]
        self.execute(("run_selection_edc", args))
        results = self.execute(("run_selection_edc", args), ("get_workspace", {}))
        self.assertEqual(self.host.call.call_count, 2)
        self.assertEqual(results[1]["error_code"], "not_executed")
        self.assertEqual(self.turn.recovery.stop, "write_unknown")

    def test_image_decline_disables_all_queued_images_only(self):
        self.host.call.side_effect = [failure("image_declined"), dict(ok=True)]
        results = self.execute(("observe_plot", TARGET), ("observe_plot", TARGET), ("get_workspace", {}))
        self.assertEqual(self.host.call.call_count, 2)
        self.assertEqual(results[1]["error_code"], "image_declined")
        self.assertTrue(results[2]["ok"])
        self.assertNotIn("observe_plot", self.turn.tools)
        self.assertFalse(self.turn.recovery.stop)

    def test_server_failure_redacts_old_arguments_and_keeps_successful_prefix(self):
        self.host.call.side_effect = [dict(ok=True), failure("declined")]
        output = self.execute(("get_workspace", {}), ("describe_page", dict(source_id="s", page_id="p")),
                              ("get_workspace", {}))
        self.assertEqual(self.host.call.call_count, 2)
        self.assertEqual(output[2], failure("not_executed", reason="declined", executed=False))
        history = self.turn.messages[1:]
        history[1]["tool_calls"][1]["function"]["arguments"] = '{"token":"private"}'
        clean = clean_history(history)
        self.assertNotIn("private", str(clean))
        self.assertEqual(len(clean), 5)
        self.assertEqual(len(clean_history(history[:-2])), 3)

    def test_duplicate_json_key_and_nonfinite_literals_are_recoverable(self):
        for raw in ('{"x":1,"x":2}', '{"x":NaN}', '{"x":Infinity}'):
            self.turn = Turn(Settings("fixture"), TOOLS, "继续")
            result, = self.execute(("get_workspace", raw))
            self.assertEqual(result["reason"], "invalid_json")
            self.assertNotIn(raw, str(self.turn.messages))
        self.host.call.assert_not_called()

    def test_independent_reads_and_same_id_retry_but_no_second_write(self):
        create = dict(source_id="s", page_id="p", request_id="1", action="energy_dos")
        self.execute(("create_result", create))
        self.execute(("create_result", create))
        duplicate, = self.execute(("create_result", dict(create, request_id="2")))
        self.assertEqual(self.host.call.call_count, 2)
        self.assertEqual(duplicate["error_code"], "repeated_operation")
        self.assertFalse(duplicate["executed"])

    def test_preview_without_vision_cannot_attach_images(self):
        self.turn = Turn(Settings("fixture", model="other"), TOOLS, "本机预览")
        result, = self.execute(("preview", dict(TARGET, result_id="r", image=True)))
        self.assertEqual(result["error_code"], "image_declined")
        self.host.call.assert_not_called()

    def test_nonfinite_or_malformed_ranges_do_not_pass_validation(self):
        for bad in ([0, True], [1], [1, float("inf")], ["0", 1]):
            with self.assertRaises(Rejected):
                TOOLS["measure"].validate(dict(TARGET, operation="scan", ranges={"E": bad}))

    def test_default_prompt_does_not_prescribe_a_scientific_strategy(self):
        tools = {k: TOOLS[k] for k in ("get_workspace", "describe_page", "measure", "preview", "commit_result")}
        general = Turn(Settings("fixture"), tools, "分析").messages[0]["content"]
        for phrase in ("K 点", "带顶", "VBM", "operation=", "axis=", "border=", "trace_peak_extremes"):
            self.assertNotIn(phrase, general)
            self.assertNotIn(phrase, Turn(Settings("fixture"), TOOLS, "分析").messages[0]["content"])
        spec = tools["measure"]
        tools["measure"] = replace(spec, properties=dict(spec.properties, operation={
            "type": "string", "enum": ["map", "scan"]}))
        instruction = Turn(Settings("fixture"), tools, "分析").messages[0]["content"]
        self.assertEqual(general, instruction)
        self.assertNotIn("profile", instruction)
        self.assertNotIn("peaks", instruction)
        self.assertIn("5 次请求", instruction)
        self.assertIn("result_page_id", instruction)

    def test_measurement_receipts_keep_spatial_evidence_and_one_budget_per_batch(self):
        self.turn = Turn(Settings("fixture"), TOOLS, "试算", steps=8, budget=50000)
        point = dict(indices={"X": 2, "Y": 3}, coordinates={"X": .2, "Y": -.6}, value=83.)
        locations = dict(X=[2, 2], Y=[3, 3], E=[2, 8])
        peaks = dict(operation="peaks", indices=locations, axes=["X", "Y"],
                     candidates=[dict(layer=4, points=[point])])
        profile = dict(operation="profile", indices=locations, axis="E", peak_index=4, peak_value=83.,
                       half_max=dict(indices=[3, 5], threshold=41.5, neighbors=[point]),
                       checks=[{}], boxes=[[2, 2, 3, 3]])
        self.host.call.side_effect = [dict(ok=True, result_id=rid, measured=data, axes={"E": {}})
                                      for rid, data in (("a", peaks), ("b", profile))]
        self.execute(("measure", dict(TARGET, operation="peaks", layers=[4])),
                     ("measure", dict(TARGET, operation="profile", ranges=locations)))
        first, last = [json.loads(message["content"]) for message in self.turn.messages[-2:]]
        self.assertNotIn("requests_left", first)
        self.assertEqual(first["measured"]["columns"], ["X_index", "Y_index", "X", "Y", "value"])
        self.assertEqual(first["measured"]["candidates"][0]["points"], [[2, 3, .2, -.6, 83.]])
        self.assertEqual(last["requests_left"], 8)
        self.assertEqual(last["tokens_left_including_input"], 50000)
        self.assertEqual(last["result_id"], "b")
        self.assertEqual(last["measured"]["indices"], locations)
        self.assertEqual(last["measured"]["peak_index"], 4)
        self.assertNotIn("checks", last["measured"])
        self.assertIn("checks", profile)
        self.assertEqual(peaks["candidates"][0]["points"], [point])
