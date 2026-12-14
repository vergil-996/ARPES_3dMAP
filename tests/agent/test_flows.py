import copy
import unittest

from bandscope.agent.flows import (
    FlowError, bind_step, check_algorithm, check_flow, draft_from_calls, parameter_values,
)


def calls():
    """The reference task: describe, register two selections, describe, export CSV and PDF."""
    return [
        {"name": "describe_page", "args": {"source_id": "S", "page_id": "P"},
         "result": {"ok": True, "revision": "r1"}},
        {"name": "run_selection_edc",
         "args": {"source_id": "S", "page_id": "P", "revision": "r1", "register": True,
                  "request_id": "edc", "selection_ids": ["1", "2"]},
         "result": {"ok": True, "result_page_id": "R"}},
        {"name": "describe_page", "args": {"source_id": "S", "page_id": "R"},
         "result": {"ok": True, "revision": "r2"}},
        {"name": "export_1d",
         "args": {"source_id": "S", "page_id": "R", "revision": "r2", "kind": "data", "fmt": "csv",
                  "filename": "a.csv", "request_id": "csv"},
         "result": {"ok": True}},
        {"name": "export_1d",
         "args": {"source_id": "S", "page_id": "R", "revision": "r2", "kind": "figure", "fmt": "pdf",
                  "filename": "a.pdf", "request_id": "pdf"},
         "result": {"ok": True}},
    ]


def codes(payload, **kwargs):
    return {problem["code"] for problem in check_flow(payload, **kwargs)}


class DraftTests(unittest.TestCase):
    def test_a_finished_task_becomes_a_parameterized_draft(self):
        draft = draft_from_calls(calls(), name="双选区 EDC")
        self.assertEqual(check_flow(draft), [])
        self.assertEqual([step["id"] for step in draft["steps"]],
                         ["describe", "edc", "describe2", "csv", "pdf"])
        self.assertEqual([item["name"] for item in draft["parameters"]],
                         ["selection_ids", "csv_name", "pdf_name"])
        self.assertEqual((draft["inputs"], draft["writes"]),
                         (["source", "page", "directory"], ["page", "directory"]))
        self.assertEqual(draft["steps"][1]["args"],
                         {"source_id": "$source", "page_id": "$page", "revision": "$describe.revision",
                          "register": True, "request_id": "$run.edc", "selection_ids": "$selection_ids"})
        self.assertEqual(draft["steps"][4]["args"]["revision"], "$describe2.revision")
        self.assertEqual(draft["steps"][4]["args"]["page_id"], "$edc.result_page_id")

    def test_unsuitable_tasks_are_refused(self):
        with self.assertRaises(FlowError) as empty:
            draft_from_calls([{"name": "manage_view", "args": {}, "result": {"ok": True}}])
        self.assertEqual(empty.exception.code, "no_calls")
        mixed = calls() + [{"name": "describe_page", "args": {"source_id": "T", "page_id": "P"},
                            "result": {"ok": True}}]
        with self.assertRaises(FlowError) as sources:
            draft_from_calls(mixed)
        self.assertEqual(sources.exception.code, "mixed_sources")
        failed = calls()[:1] + [dict(calls()[1], result={"ok": False})]
        with self.assertRaises(FlowError) as page:
            draft_from_calls(failed + calls()[2:])
        self.assertEqual(page.exception.code, "unknown_page")
        with self.assertRaises(FlowError) as undescribed:
            draft_from_calls(calls()[:2] + calls()[3:])
        self.assertEqual(undescribed.exception.code, "undescribed_page")


class CheckFlowTests(unittest.TestCase):
    def setUp(self):
        self.draft = draft_from_calls(calls(), name="x")

    def changed(self, index, **changes):
        payload = copy.deepcopy(self.draft)
        payload["steps"][index]["args"].update(changes)
        return payload

    def test_unknown_actions_are_refused(self):
        payload = copy.deepcopy(self.draft)
        payload["steps"][1]["action"] = "operate_control"
        self.assertIn("unknown_action", codes(payload))
        bound = copy.deepcopy(self.draft)
        bound["steps"][1] = {"id": "sub", "action": "library:bgsub", "args": {}}
        self.assertIn("unbound_action", codes(bound))
        bound["steps"][1]["action"] = "library:bgsub@1"
        self.assertIn("unknown_action", codes(bound, resolve=lambda reference: None))
        self.assertNotIn("unknown_action", codes(
            bound, resolve=lambda reference: {"digest": "abc"}))
        bound["steps"][1]["digest"] = "other"
        self.assertIn("content_mismatch", codes(bound, resolve=lambda reference: {"digest": "abc"}))

    def test_references_must_point_backwards(self):
        self.assertIn("circular_reference", codes(self.changed(1, page_id="$edc.result_page_id")))
        self.assertIn("unknown_reference", codes(self.changed(0, page_id="$csv.page_id")))
        self.assertIn("unknown_reference", codes(self.changed(1, page_id="$missing.result_page_id")))

    def test_targets_are_never_literals(self):
        self.assertIn("literal_target", codes(self.changed(0, page_id="P")))
        self.assertIn("literal_target", codes(self.changed(1, revision="r1")))

    def test_units_are_required_where_they_matter(self):
        payload = copy.deepcopy(self.draft)
        payload["parameters"].append({"name": "window", "type": "quantity", "unit": ""})
        self.assertIn("missing_unit", codes(payload))
        payload["parameters"][-1]["unit"] = "eV"
        self.assertNotIn("missing_unit", codes(payload))
        measuring = copy.deepcopy(self.draft)
        measuring["parameters"].append({"name": "window", "type": "number", "unit": "eV"})
        measuring["steps"].append({"id": "stats", "action": "measure", "args": {
            "source_id": "$source", "page_id": "$page", "revision": "$describe.revision",
            "operation": "stats", "units": "physical", "ranges": {"E": ["$window", "$window"]}}})
        self.assertIn("missing_unit", codes(measuring))

    def test_writes_and_inputs_must_be_declared(self):
        payload = copy.deepcopy(self.draft)
        payload["writes"] = []
        self.assertEqual(codes(payload), {"undeclared_write"})
        payload = copy.deepcopy(self.draft)
        payload["inputs"] = ["source", "page"]
        self.assertIn("missing_input", codes(payload))
        payload = copy.deepcopy(self.draft)
        payload["steps"][3]["args"]["request_id"] = "fixed"
        self.assertIn("missing_request_id", codes(payload))
        payload = copy.deepcopy(self.draft)
        del payload["steps"][1]["args"]["register"]
        self.assertNotIn("undeclared_write", codes(payload))
        self.assertEqual(payload["writes"], ["page", "directory"])

    def test_malformed_declarations_are_refused(self):
        self.assertEqual(codes({"schema": 1, "kind": "algorithm"}), {"not_a_flow"})
        for change in ({"steps": []}, {"steps": "x"}, {"parameters": {}}, {"inputs": ["source", "page", "page"]},
                       {"name": ""}, {"writes": ["disk"]}):
            self.assertTrue(codes({**copy.deepcopy(self.draft), **change}), change)


class CheckAlgorithmTests(unittest.TestCase):
    def test_a_well_formed_declaration_passes(self):
        payload = {"schema": 1, "kind": "algorithm", "name": "背景扣除", "description": "",
                   "parameters": [{"name": "window", "type": "quantity", "unit": "eV", "required": True}],
                   "inputs": ["source", "page"],
                   "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "eV"}],
                   "source": "def run(data, params):\n    return data"}
        self.assertEqual(check_algorithm(payload), [])

    def test_source_is_parsed_but_never_run(self):
        base = {"schema": 1, "kind": "algorithm", "name": "a", "inputs": ["source", "page"],
                "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "eV"}]}
        self.assertEqual({item["code"] for item in check_algorithm({**base, "source": "def ("})},
                         {"source_syntax"})
        self.assertIn("invalid_source", {item["code"] for item in check_algorithm({**base, "source": 5})})
        self.assertIn("missing_unit", {item["code"] for item in check_algorithm(
            {**base, "source": "x = 1", "outputs": [{"name": "curve", "kind": "curve_1d"}]})})
        self.assertIn("invalid_output", {item["code"] for item in check_algorithm(
            {**base, "source": "x = 1", "outputs": [{"name": "curve", "kind": "script", "unit": ""}]})})

    def test_entry_point_imports_and_escape_names_are_read_without_running(self):
        base = {"schema": 1, "kind": "algorithm", "name": "a", "inputs": ["source", "page"],
                "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "eV"}]}

        def codes(source, **extra):
            return {item["code"] for item in check_algorithm({**base, "source": source, **extra})}

        self.assertEqual(codes("def run(data, params):\n    return data"), set())
        self.assertEqual(codes("def compute(data):\n    return data", entry="compute"), set())
        self.assertEqual(codes("x = 1"), {"missing_entry"})
        self.assertEqual(codes("def compute(data):\n    return data"), {"missing_entry"})
        self.assertEqual(codes("import numpy as np\ndef run(data, params):\n    return np.sum(data)"), set())
        self.assertEqual(codes("from scipy import ndimage\ndef run(data, params):\n    return data"), set())
        self.assertEqual(codes("import os\ndef run(data, params):\n    return os.getcwd()"), {"forbidden_import"})
        self.assertEqual(codes("from . import helper\ndef run(data, params):\n    return data"),
                         {"forbidden_import"})
        self.assertEqual(codes("def run(data, params):\n    return eval(params)"), {"forbidden_name"})
        self.assertEqual(codes("def run(data, params):\n    return data.__class__"),
                         {"forbidden_attribute"})
        self.assertIn("invalid_entry", codes("def run(data):\n    return data", entry="not an identifier"))

    def test_outputs_declare_their_labels_and_axis_units(self):
        base = {"schema": 1, "kind": "algorithm", "name": "a", "inputs": ["source", "page"],
                "source": "def run(data, params):\n    return data"}

        def codes(outputs):
            return {item["code"] for item in check_algorithm({**base, "outputs": outputs})}

        group = {"name": "curves", "kind": "curves_1d", "unit": "a.u.", "label": "强度",
                 "labels": ["原曲线", "拟合"], "axis_unit": "eV"}
        mapping = {"name": "map", "kind": "map_2d", "unit": "a.u.", "axis_unit": "1/Å", "axis2_unit": "eV"}
        self.assertEqual(codes([group, mapping]), set())
        self.assertEqual(codes([{**group, "labels": []}]), {"invalid_labels"})
        self.assertEqual(codes([{**group, "labels": ["a", 2]}]), {"invalid_labels"})
        self.assertEqual(codes([{**group, "labels": "a"}]), {"invalid_labels"})
        self.assertEqual(codes([{**mapping, "labels": ["a"]}]), {"invalid_labels"})
        self.assertEqual(codes([{**group, "axis_unit": 5}]), {"invalid_output"})
        self.assertEqual(codes([{**group, "label": ["x"]}]), {"invalid_output"})
        self.assertEqual(codes([group, dict(group)]), {"invalid_output_name"})

    def test_synthetic_samples_must_be_small_numeric_and_comparable(self):
        base = {"schema": 1, "kind": "algorithm", "name": "a", "inputs": ["source", "page"],
                "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "eV"}],
                "source": "def run(data, params):\n    return data"}
        sample = {"name": "2x2", "inputs": {"data": [[1, 2], [3, 4]], "x": [0, 1]},
                  "expected": {"y": [3, 7]}}

        def codes(samples):
            return {item["code"] for item in check_algorithm({**base, "samples": samples})}

        self.assertEqual(codes([sample]), set())
        self.assertEqual(codes([{**sample, "name": f"s{index}"} for index in range(8)]), set())
        self.assertEqual(codes([{**sample, "name": f"s{index}"} for index in range(9)]),
                         {"invalid_samples"})
        self.assertEqual(codes({}), {"invalid_samples"})
        self.assertEqual(codes(["sample"]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "expected": {}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "inputs": {}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "expected": {"y": ["a"]}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "inputs": {"data": [[1, None], [3, 4]]}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "inputs": {"data": [[1, True], [3, 4]]}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "inputs": {"data": []}}]), {"invalid_sample"})
        # Several outputs are expected by name; a mix of the two shapes is refused.
        self.assertEqual(codes([{**sample, "expected": {"curves": {"y": [3, 7]}, "map": {"z": [1]}}}]), set())
        self.assertEqual(codes([{**sample, "expected": {"curves": {"y": [3, "a"]}}}]), {"invalid_sample"})
        self.assertEqual(codes([{**sample, "expected": {"y": [3, 7], "curves": {"y": [3, 7]}}}]),
                         {"invalid_sample"})


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.draft = draft_from_calls(calls(), name="x")

    def test_parameters_are_checked_and_defaulted(self):
        values = parameter_values(self.draft, {"selection_ids": ["2"]})
        self.assertEqual(values, {"selection_ids": ["2"], "csv_name": "a.csv", "pdf_name": "a.pdf"})
        for given, code in (({}, "missing_parameter"), ({"selection_ids": ["2"], "extra": 1}, "unknown_parameter"),
                            ({"selection_ids": "2"}, "invalid_parameter"),
                            ({"selection_ids": ["2"], "csv_name": "../x.csv"}, "invalid_parameter")):
            with self.assertRaises(FlowError) as caught:
                parameter_values(self.draft, given)
            self.assertEqual(caught.exception.code, code)

    def test_a_step_output_can_be_reached_by_a_dotted_path(self):
        outputs = {"sub": {"ok": True, "result_page_id": "R", "pages": {"curves": "C", "map": "M"}}}
        step = {"id": "csv", "action": "export_1d",
                "args": {"page_id": "$sub.pages.map", "revision": "$sub.result_page_id"}}
        self.assertEqual(bind_step(step, inputs={}, params={}, outputs=outputs, run_id="r1",
                                   known={"sub", "csv"}), {"page_id": "M", "revision": "R"})
        for reference in ("$sub.pages.other", "$sub.pages.map.x", "$sub.missing"):
            with self.assertRaises(FlowError) as missing:
                bind_step({"id": "csv", "action": "export_1d", "args": {"page_id": reference}},
                          inputs={}, params={}, outputs=outputs, run_id="r1", known={"sub", "csv"})
            self.assertEqual(missing.exception.code, "missing_output")

    def test_steps_bind_to_inputs_parameters_and_receipts(self):
        outputs = {"describe": {"ok": True, "revision": "r1"},
                   "edc": {"ok": True, "result_page_id": "R"},
                   "describe2": {"ok": True, "revision": "r2"}}
        values = parameter_values(self.draft, {"selection_ids": ["1", "2"]})
        inputs = {"source": "S2", "page": "P2"}
        known = {step["id"] for step in self.draft["steps"]}
        self.assertEqual(bind_step(self.draft["steps"][1], inputs=inputs, params=values, outputs=outputs,
                                   run_id="run7", known=known),
                         {"source_id": "S2", "page_id": "P2", "revision": "r1", "register": True,
                          "request_id": "run7-edc", "selection_ids": ["1", "2"]})
        self.assertEqual(bind_step(self.draft["steps"][4], inputs=inputs, params=values, outputs=outputs,
                                   run_id="run7", known=known)["filename"], "a.pdf")
        with self.assertRaises(FlowError) as missing:
            bind_step(self.draft["steps"][4], inputs=inputs, params=values, known=known,
                      outputs={"describe": outputs["describe"], "edc": outputs["edc"]}, run_id="run7")
        self.assertEqual(missing.exception.code, "missing_output")


if __name__ == "__main__":
    unittest.main()
