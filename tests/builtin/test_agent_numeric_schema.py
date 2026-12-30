"""Authoring can produce JSON arrays containing missing spectroscopy samples."""
import unittest

from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.builtin.agent.tools import Rejected
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass


def tool_for(array):
    item = AgentToolContribution(
        "test_schema:analyze", "Analysis", "analysis", handler=lambda values: values,
        parameters_schema={"type": "object", "properties": {"data": array},
                           "required": ["data"], "additionalProperties": False},
    )
    return AgentRuntime._tool_from_contribution(None, item)


class NumericSchemaTests(unittest.TestCase):
    def test_text_authorization_round_trips_and_unknown_class_fails(self):
        def contribution(level):
            return AgentToolContribution("probe:read", "Read", "Read data",
                                         handler=lambda values: values, op_class=level)

        for role in AuthorizationClass:
            item = contribution(role.value)
            self.assertIs(item.op_class, role)
            self.assertEqual(item.to_dict()["op_class"], role.value)
        with self.assertRaises(ValueError):
            contribution("unknown")

    def test_nullable_numeric_grid_preserves_limits(self):
        sample = {"type": ["number", "null"], "minimum": -10}
        grid = {"type": "array", "items": {"type": "array", "items": {"type": "array", "items": sample}}}
        tool = tool_for(grid)
        tool.validate({"data": [[[2, None, -10, 1.5]]]})
        for bad in (True, "3", [], {}, -11, float("inf"), float("nan")):
            with self.subTest(value=bad), self.assertRaises(Rejected):
                tool.validate({"data": [[[bad]]]})
        self.assertEqual(tool.schema()["properties"]["data"], grid)

    def test_untyped_items_use_bounded_json(self):
        tool = tool_for({"type": "array"})
        tool.validate({"data": [[[1, None], [-2, 0.4]]]})
        for bad in ([object()], [float("nan")], [[0] * 257], [0] * 257):
            with self.assertRaises(Rejected):
                tool.validate({"data": bad})
        with self.assertRaises(Rejected):
            tool.validate({"data": [], "unlisted": 1})

    def test_non_nullable_number_and_malformed_items_still_fail_closed(self):
        for rule in ({"type": "number"}, {"type": ["number", "unsupported"]}, False, None):
            with self.subTest(rule=rule), self.assertRaises(Rejected):
                tool_for({"type": "array", "items": rule}).validate({"data": [None]})
