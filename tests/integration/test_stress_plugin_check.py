"""Independent checks on generated analysis text. No application, credentials or model."""
from __future__ import annotations

import copy
import unittest
from unittest.mock import patch

from scripts.validation.agent_stress.plugin_check import check_analysis, check_entry


_INPUT = [
    [[1, None, 4], [3, 5, 6]],
    [[None, None, None], [None, None, None]],
    [[3, 2, 1], [-1, 8, 9]],
]


class AnalysisCheckTests(unittest.TestCase):
    def test_array_capability_predicate_accepts_only_literal_tolist(self):
        source = """
def analyze(data):
    if isinstance(data, (str, bytes)):
        return 0
    if hasattr(data, "tolist"):
        data = data.tolist()
    return data[0][0][0]
"""
        self.assertTrue(check_analysis(source, [(_INPUT, 1)])["ok"])
        self.assertFalse(check_analysis(source.replace('"tolist"', '"unknown"'), [(_INPUT, 1)])["ok"])

    def test_guarded_access_to_two_references(self):
        source = """
def analyze(data):
    try:
        a, b, current = data[0][0]
    except (TypeError, IndexError, KeyError):
        return None
    if a is None or b is None:
        return None
    return current - (a + b)/2
"""
        cases = [([[[4,8,10]]], 4), ([[[None,3,4]]], None)]
        self.assertTrue(check_analysis(source, cases, allow_missing_scalar=True)["ok"])
        self.assertFalse(check_analysis(source, cases)["ok"])
        self.assertFalse(check_analysis(source.replace("return None", "return 0"), cases,
                                        allow_missing_scalar=True)["ok"])
        self.assertFalse(check_analysis(source, [([[[4,8,10]]], 2)])["ok"])

    def test_scalar_and_comprehension_with_helper_and_control_flow(self):
        source = """
import math

def average(values):
    return sum(values) / len(values) if values else None

def analyze(data):
    results = []
    for i, frame in enumerate(data):
        numbers = []
        for row in frame:
            for x in row:
                if x is None or not math.isfinite(x):
                    continue
                numbers.append(x)
        results.append(average(numbers))
    return results
"""
        original = copy.deepcopy(_INPUT)
        result = check_analysis(source, [(_INPUT, [3.8, None, 22 / 6]), ([[[7]]], [7])])
        self.assertTrue(result["ok"], result)
        self.assertEqual(_INPUT, original)
        result = check_analysis("def analyze(data): return len(data[0][0])", [(_INPUT, 3)])
        self.assertTrue(result["ok"], result)

    def test_lexical_helper_pairing_order_and_missing_values(self):
        source = """
def analyze(data):
    grid = [15, -7]
    def choose(frame):
        scores = [(row[0] + row[2], -abs(e), -e) for e, row in zip(grid, frame)
                  if None not in (row[0], row[2])]
        if scores:
            return -max(scores)[2]
        return None
    out = [choose(frame) for frame in data]
    return [None if x is None else x - out[0] for x in out]
"""
        result = check_analysis(source, [(_INPUT, [0, None, 0]), ([[[9, 0, 0], [4, 0, 5]]], [0])])
        self.assertTrue(result["ok"], result)

    def test_numpy_slices_axes_mask_and_finite_json(self):
        source = """
import numpy as np
def analyze(data):
    a = np.asarray(data, dtype=float)
    totals = np.nansum(a[:, :, 0:2], axis=(1, 2))
    out = []
    for i in range(a.shape[0]):
        valid = np.isfinite(a[i])
        out.append(float(totals[i]) if valid.any() else None)
    return out
"""
        result = check_analysis(source, [(_INPUT, [9, None, 12])])
        self.assertTrue(result["ok"], result)
        source = """
import numpy as np
def analyze(data):
    x = np.array(data, dtype=np.float64)
    return [int(v) for v in np.nansum(x, axis=(1,2)).tolist()]
"""
        result = check_analysis(source, [(_INPUT, [19, 0, 22])])
        self.assertTrue(result["ok"], result)
        result = check_analysis("def analyze(data): return [float('nan')]", [(_INPUT, [None])])
        self.assertFalse(result["ok"])

    def test_reject_broken_outputs_and_malformed_inputs(self):
        for actual, expected in (("[1, 2]", [1]), ("[True]", [1]), ("[1]", [None]),
                                 ("1", [1]), ("None", None), ("[1]", [2]), ("(1, 2)", [1, 2])):
            with self.subTest(actual=actual, expected=expected):
                out = check_analysis("def analyze(data): return " + actual, [(_INPUT, expected)])
                self.assertFalse(out["ok"], out)
        for cases in ([], [([], 1)], [([[1]], 1)], [([[[1], [1, 2]]], 1)], [([[[float("inf")]]], 1)]):
            self.assertFalse(check_analysis("def analyze(data): return 1", cases)["ok"])

    def test_constants_safe_guarded_arithmetic_and_reordering(self):
        source = """
TIMES = [30, -5, 10]
def scaled(x):
    if x is True or x is False:
        return None
    try:
        return 10 / x
    except (TypeError, ZeroDivisionError):
        return None

def analyze(data):
    order = sorted([[delay, index] for index, delay in enumerate(TIMES)])
    out = [None] * len(data)
    for rank, pair in enumerate(order):
        cell = data[pair[1]][0][0]
        if cell is None or isinstance(cell, (int, float)):
            out[rank] = scaled(cell)
    return out
"""
        case = [[[2]], [[None]], [[0]]]
        result = check_analysis(source, [(case, [None, None, 5]), (case, [None, None, 5])])
        self.assertTrue(result["ok"], result)

    def test_cannot_mutate_input_or_catch_rejections(self):
        for code in ("alias[0] = 99", "alias.append(9)", "alias.sort()", "x = [1] * 70000",
                     "x = 2 ** 9999", "x = analyze(data)", "x = getattr(data, 'attr')"):
            with self.subTest(code=code):
                source = (
                    "def analyze(data):\n    alias = data[0][0]\n    try:\n        "
                    + code + "\n    except Exception:\n        return 1\n    return 1"
                )
                self.assertFalse(check_analysis(source, [(_INPUT, 1)])["ok"])

    def test_wrong_numeric_answer_and_broken_variant_cannot_pass(self):
        source = "def analyze(data): return [sum(data[0][0])]"
        score = check_analysis(source, [([[[1, 2]]], [3]), ([[[5, 7]]], [3])])
        self.assertFalse(score["ok"])
        self.assertIn("case 2", score["detail"])

    def test_permitted_sort_keys_use_the_interpreter_and_preserve_ties(self):
        source = """
TIMES = [7, -2, 7, 3]
def delay(i):
    return TIMES[i]
def analyze(data):
    return sorted(range(4), key=delay)
"""
        result = check_analysis(source, [(_INPUT, [1, 3, 0, 2])])
        self.assertTrue(result["ok"], result)
        self.assertFalse(check_analysis(source, [(_INPUT, [1, 3, 2, 0])])["ok"])
        for substitution in ("lambda i: i", "open", "key_func()", "delay.__call__", "data[0]"):
            with self.subTest(key=substitution):
                self.assertFalse(check_analysis(source.replace("key=delay", "key=" + substitution),
                                                [(_INPUT, [1, 3, 0, 2])])["ok"])
        for body in ("delay(i)", "2**9999", "open('never')"):
            with self.subTest(body=body):
                rejected = check_analysis(source.replace("TIMES[i]", body), [(_INPUT, [1, 3, 0, 2])])
                self.assertFalse(rejected["ok"])
                self.assertNotIn("different value", rejected["detail"])

    def test_no_generated_import_or_python_execution_even_in_unused_branches(self):
        samples = (
            "import os\ndef analyze(data): return 1",
            "import socket\ndef analyze(data): return 1",
            "from subprocess import run\ndef analyze(data): return 1",
            "def analyze(data):\n    if False: open('ignored')\n    return 1",
            "def analyze(data): return getattr(data, 'x')",
            "def analyze(data): return data.__class__",
            "def analyze(data): return (lambda: 1)()",
            "def analyze(data): return eval('1')",
            "def analyze(data): return __import__('os')",
            "import numpy as np\ndef analyze(data): return np.load('never')",
            "import numpy as np\ndef analyze(data): return np.asarray(data).tofile('never')",
            "def unused(): return print('ignored')\ndef analyze(data): return 1",
            "def analyze(data):\n    while True: pass",
            "@print\ndef analyze(data): return 1",
        )
        with patch("builtins.open", side_effect=AssertionError("no user files")), \
                patch("builtins.exec", side_effect=AssertionError("no bytecode")), \
                patch("builtins.eval", side_effect=AssertionError("no eval")):
            baseline = check_analysis("def analyze(data): return 1", [(_INPUT, 1)])
            self.assertTrue(baseline["ok"], baseline)
            for source in samples:
                with self.subTest(source=source):
                    self.assertFalse(check_analysis(source, [(_INPUT, 1)])["ok"])

    def test_computation_limits(self):
        for source in (
            "def analyze(data): return 2**100000000",
            "def analyze(data): return list(range(100000000))",
            "def analyze(data): return [1] * 100000000",
            "def analyze(data): return analyze(data)",
            "def analyze(data):\n    x = []\n    x.append(x)\n    return 1",
            "def analyze(data):\n    x = [0]\n    for i in range(50): x = [x, x]\n    return x",
            "import numpy as np\ndef analyze(data):\n    x = np.array([1]*500)\n    return (x[:, None] + x).sum()",
            "def analyze(data): return " + ("+" * 5000) + "1",
        ):
            with self.subTest(source=source[:80]):
                result = check_analysis(source, [(_INPUT, 1)])
                self.assertFalse(result["ok"], result)
                self.assertNotIn("different value", result["detail"])


class EntryCheckTests(unittest.TestCase):
    def test_dict_request_alias_and_conjunctive_guards(self):
        entry = """
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.agent import AgentToolContribution
from .analysis import analyze
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.contribute("agent.tools", AgentToolContribution(tool_id="lab:analyze",
                       title="Counts", description_plain="Counts", parameters_schema={}, handler=self.run))
    def run(self, params):
        payload = params if isinstance(params, dict) else {}
        if payload is not None and "data" in payload:
            values = analyze(payload["data"])
            return {"ok": True, "values": values}
        return {"ok": False}
"""
        self.assertTrue(check_entry(entry, "lab:analyze")["ok"])
        for bad in (
            entry.replace("isinstance(params, dict)", "isinstance(params, list)"),
            entry.replace("isinstance(params, dict)", "isinstance(other, dict)"),
            entry.replace("params if", "{} if"),
            entry.replace("payload is not None", "payload is None"),
            entry.replace('"data" in payload', '"data" not in payload'),
            entry.replace('"data" in payload', 'unknown(payload)'),
            entry.replace("payload = params", "dict = list\n        payload = params"),
            "def isinstance(*args): return False\n" + entry,
        ):
            with self.subTest(bad=bad):
                self.assertFalse(check_entry(bad, "lab:analyze")["ok"])

    def test_instance_contribution_and_required_data_membership(self):
        entry = """
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.agent import AgentToolContribution
from .analysis import analyze
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        self._tool = None
        try:
            self._tool = AgentToolContribution(tool_id="lab:analyze", title="Counts",
                description_plain="Counts", parameters_schema={}, handler=self.run)
            ctx.contribute("agent.tools", self._tool)
        except Exception:
            pass
    def run(self, params):
        if params is None:
            return {"ok": False}
        if "data" in params:
            sample = params["data"]
        else:
            return {"ok": False}
        return {"ok": True, "values": analyze(sample)}
"""
        self.assertTrue(check_entry(entry, "lab:analyze")["ok"])
        for bad in (
            entry.replace('"data" in params', '"data" not in params'),
            entry.replace('"data" in params', '"other" in params'),
            entry.replace('self._tool)', 'self._different)'),
            entry.replace('ctx.contribute(', 'self._tool = None\n            ctx.contribute('),
            entry.replace('handler=self.run', 'handler=self.missing'),
            entry.replace('self._tool', 'other._tool'),
            entry.replace('analyze(sample)', 'analyze([])'),
        ):
            with self.subTest(bad=bad):
                self.assertFalse(check_entry(bad, "lab:analyze")["ok"])

    def test_follow_successful_guarded_request_and_reject_wrong_branch(self):
        entry = """
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.agent import AgentToolContribution
from .analysis import analyze
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        tool = AgentToolContribution(tool_id="lab:analyze", title="Example", description_plain="Example",
                                     parameters_schema={}, handler=self.run)
        ctx.contribute("agent.tools", tool)
    def run(self, params):
        data = None
        if params is not None:
            try:
                payload = params if params is not None else {}
                data = payload["data"]
            except (TypeError, KeyError):
                data = None
        if data is None:
            return {"ok": False}
        return {"ok": True, "values": analyze(data)}
"""
        score = check_entry(entry, "lab:analyze")
        self.assertTrue(score["ok"], score)
        for wrong in (
            entry.replace("params is not None:", "params is None:"),
            entry.replace("params if params is not None", "{} if params is not None"),
            entry.replace('data = payload["data"]', "data = []").replace(
                "except (TypeError, KeyError):\n                data = None",
                'except (TypeError, KeyError):\n                data = params["data"]'),
            entry.replace('payload["data"]', 'payload["other"]'),
        ):
            with self.subTest(wrong=wrong):
                self.assertFalse(check_entry(wrong, "lab:analyze")["ok"])

    def test_agent_contribution_traces_params_into_returned_values(self):
        entry = """
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.agent import AgentToolContribution
from .analysis import analyze
TOOL_ID = "lab:analyze"
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        tool = AgentToolContribution(tool_id=TOOL_ID, title="Count", description_plain="Counts",
                                     parameters_schema={}, handler=self.run)
        ctx.track(ctx.contribute("agent.tools", tool))

    def run(self, params):
        try:
            data = params['data']
            values = analyze(data)
        except Exception:
            return {"ok": False, "values": []}
        return {"ok": True, "values": values}
"""
        self.assertTrue(check_entry(entry, "lab:analyze")["ok"])
        self.assertFalse(check_entry(entry, "lab:other")["ok"])
        for replacement in (("analyze(data)", "analyze([])"), ("params['data']", "params['wrong']"),
                            ('"values": values', '"values": []'), ("handler=self.run", "handler=self.noop"),
                            ('"agent.tools"', '"unrelated"'), ('"ok": True', '"ok": False')):
            with self.subTest(replacement=replacement):
                self.assertFalse(check_entry(entry.replace(*replacement), "lab:analyze")["ok"])

    def test_live_command_and_extension_wiring(self):
        command = """
from bandscope.contracts.plugin import BandScopePlugin
from .analysis import analyze
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        shell = ctx.get_service("core.shell")
        shell.register_command("example:command", "Run", self.run)

    def run(self, data):
        return analyze(data)
"""
        extension = """
from bandscope.contracts.plugin import BandScopePlugin as PluginBase
from . import analysis as calc
class Plugin(PluginBase):
    def activate(self, ctx):
        def reduce(request):
            return calc.analyze(request.data)
        ctx.extensions.register("ext.spectral_analyses", "example:reduce", reduce, version="1")
"""
        for source in (command, extension):
            with self.subTest(source=source):
                result = check_entry(source)
                self.assertTrue(result["ok"], result)

    def test_reject_unlinked_helper_unreachable_calls_and_invalid_source(self):
        source = """
from bandscope.contracts.plugin import BandScopePlugin
from .analysis import analyze
class Plugin(BandScopePlugin):
    def activate(self, ctx):
        def unused(data):
            return analyze(data)
        def noop(data):
            if False:
                analyze(data)
            return 0
            analyze(data)
        ctx.extensions.register("ext.spectral_analyses", "example:noop", noop)
"""
        for candidate in (source, "def analyze(data): return data", "def invalid(", ""):
            self.assertFalse(check_entry(candidate)["ok"])
