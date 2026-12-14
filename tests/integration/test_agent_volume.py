"""Volume algorithms in the restricted process: chunks, coordinates, resources, cancel.

Every case starts a real AppContainer child through the production launcher with
synthetic arrays only. No experimental file, no saved plugin, no user verdict.
"""
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from bandscope.agent import sandbox
from bandscope.agent.tasks import TaskRegistry
from bandscope.agent.tools import Rejected
from bandscope.app.agent_volume import check_resources, estimate_resources, run_volume, volume_items
from bandscope.app.agent_worker import IsolatedRunner

#: The chunk's core inside the chunk's own array: global indices minus the chunk's origin.
CORE_SLICE = ("    out = part[tuple(slice(int(lo) - int(start), int(hi) - int(start) + 1)\n"
              "                   for (lo, hi), start in zip(core, origin))]\n")
MEAN_BODY = "    part = data - np.nanmean(data, axis=-1, keepdims=True)\n" + CORE_SLICE
SMOOTH_BODY = (
    "    lo, hi, start = int(core[2][0]), int(core[2][1]), int(origin[2])\n"
    "    out = np.empty(data.shape[:2] + (hi - lo + 1,), dtype=np.float64)\n"
    "    for offset in range(lo, hi + 1):\n"
    "        local = offset - start\n"
    "        out[..., offset - lo] = np.nanmean(data[..., max(0, local - 1):local + 2], axis=-1)\n")
FIT_BODY = (
    "    index = tuple(slice(int(lo) - int(start), int(hi) - int(start) + 1)\n"
    "                  for (lo, hi), start in zip(core, origin))\n"
    "    block, t = data[index], inputs[\"T\"]\n"
    "    y = np.log(np.where(block > 0, block, np.nan))\n"
    "    tm, ym = np.nanmean(t), np.nanmean(y, axis=-1)\n"
    "    slope = np.nansum((t - tm) * (y - ym[..., None]), axis=-1) / np.nansum((t - tm) ** 2)\n"
    "    out = np.where(np.isfinite(slope) & (slope < 0), -1.0 / slope, np.nan)\n")
REFERENCE_BODY = ("    part = data - np.nanmean(inputs[\"reference\"], axis=-1, keepdims=True)\n"
                 + CORE_SLICE)
#: Every frame on its own: the mean over energy removed inside each frame.
DENOISE_BODY = (
    "    index = tuple(slice(int(lo) - int(start), int(hi) - int(start) + 1)\n"
    "                  for (lo, hi), start in zip(core, origin))\n"
    "    out = data[index] - np.nanmean(data[index], axis=2, keepdims=True)\n")


def source(body, roles):
    """A run() that answers with the chunk's core as `out` and the coordinates of each output axis."""
    coords = ",\n".join(
        f"                        \"{role}\": inputs[\"{role}\"][core[{index}][0]:core[{index}][1] + 1]"
        for index, role in enumerate(roles))
    return ("import numpy as np\n\n\ndef run(inputs, params):\n"
            "    data, core, origin = inputs[\"data\"], inputs[\"core\"], inputs[\"origin\"]\n"
            + body + "    return {\"volume\": {\"data\": out,\n" + coords + "}}\n")


def volume(data, coordinates=None, **units):
    """A volume with one axis per dimension: X, Y, E and T, every other one descending."""
    data = np.asarray(data, dtype=np.float32)
    roles = ("X", "Y", "E", "T")[:data.ndim]
    axes = []
    for index, (role, size) in enumerate(zip(roles, data.shape)):
        values = (coordinates or {}).get(role)
        if values is None:
            values = np.linspace(-1.0, 1.0, size) * (-1.0 if index % 2 else 1.0)
        axes.append({"role": role, "values": np.asarray(values, dtype=np.float64),
                     "unit": units.get(role, ""), "label": role.lower()})
    return {"data": data, "axes": axes}


def declaration(body, axes, chunking, joint=False, **output):
    """One volume output on the given axes, with the axes the host may split."""
    return {"schema": 1, "kind": "algorithm", "name": "体积算法", "description": "",
            "parameters": [], "inputs": ["source"], "joint": joint,
            "outputs": [{"name": "volume",
                         "kind": "volume_3d" if len(axes) == 3 else "volume_4d",
                         "unit": "a.u.", "label": "结果", "axes": list(axes), **output}],
            "chunking": chunking, "source": source(body, axes)}


class StopAt:
    """A task that is stopped before its n-th chunk."""

    def __init__(self, at):
        self.at, self.calls = at, 0

    def check(self):
        self.calls += 1
        if self.calls >= self.at:
            raise Rejected("task_stopped", executed=None)

    def advance(self, progress, note=""):
        pass


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class VolumeRuns(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-volume-test-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        cls.runner = IsolatedRunner(root=cls.root / "worker", timeout=20.0)
        cls.addClassCleanup(cls.runner.close)
        try:
            cls.runner.run({"entry": "run",
                           "source": "def run(inputs, params):\n    return {\"x\": [0.0], \"y\": [0.0]}\n",
                           "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}]}, {}, {})
        except (OSError, Rejected) as error:  # no AppContainer on this machine: say so, do not fail
            raise unittest.SkipTest(f"restricted process unavailable: {error}") from error

    def leftovers(self):
        return list(self.root.glob("worker/session-*/work-*"))

    def test_a_volume_is_assembled_from_chunks_that_match_their_coordinates(self):
        data = np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5)
        given = volume(data)
        (result,) = run_volume(self.runner, declaration(MEAN_BODY, ("X", "Y", "E"),
                                                        {"axes": ["X", "Y"], "halo": {}}),
                               {}, given, budget=4 * 2 * 4 * 5)
        np.testing.assert_allclose(result["arrays"]["data"], data - data.mean(axis=-1, keepdims=True),
                                   rtol=1e-5, atol=1e-4)
        self.assertEqual([axis["role"] for axis in result["axes"]], ["X", "Y", "E"])
        for axis, expected in zip(result["axes"], given["axes"]):
            np.testing.assert_array_equal(axis["values"], expected["values"])
            self.assertEqual(axis["unit"], expected["unit"])
        self.assertEqual((result["kind"], result["summary"]["chunks"], result["summary"]["shape"]),
                         ("volume_3d", 2, [3, 4, 5]))
        self.assertEqual(self.leftovers(), [])

    def test_a_chunk_that_answers_with_other_coordinates_or_another_shape_is_refused(self):
        given = volume(np.arange(3 * 4 * 5, dtype=np.float32).reshape(3, 4, 5))

        def with_source(text, chunking):
            payload = declaration(MEAN_BODY, ("X", "Y", "E"), chunking)
            payload["source"] = text
            return payload

        good = source(MEAN_BODY, ("X", "Y", "E"))
        reversed_e = good.replace("inputs[\"E\"][core[2][0]:core[2][1] + 1]",
                                 "inputs[\"E\"][core[2][0]:core[2][1] + 1][::-1]")
        with self.assertRaises(Rejected) as caught:
            run_volume(self.runner, with_source(reversed_e, {"axes": ["X", "Y"], "halo": {}}),
                       {}, given, budget=4 * 2 * 4 * 5)
        self.assertEqual((caught.exception.code, caught.exception.details["axis"]),
                         ("coordinate_mismatch", "E"))
        # With a neighbourhood the chunk is larger than the core it must answer with.
        wide = good.replace(CORE_SLICE, "    out = part\n")
        long_volume = volume(np.arange(6 * 4 * 5, dtype=np.float32).reshape(6, 4, 5))
        with self.assertRaises(Rejected) as caught:
            run_volume(self.runner, with_source(wide, {"axes": ["X"], "halo": {"X": 1}}),
                       {}, long_volume, budget=4 * 3 * 4 * 5)
        self.assertEqual(caught.exception.code, "invalid_shape")
        self.assertEqual(self.leftovers(), [])

    def test_a_split_axis_is_passed_with_its_neighbourhood_and_only_the_core_comes_back(self):
        data = np.arange(2 * 3 * 6, dtype=np.float32).reshape(2, 3, 6)
        (result,) = run_volume(self.runner, declaration(SMOOTH_BODY, ("X", "Y", "E"),
                                                        {"axes": ["E"], "halo": {"E": 1}}),
                               {}, volume(data), budget=4 * 2 * 3 * 4)
        expected = np.empty(data.shape, dtype=np.float64)
        for index in range(data.shape[-1]):
            expected[..., index] = data[..., max(0, index - 1):index + 2].mean(axis=-1)
        np.testing.assert_allclose(result["arrays"]["data"], expected, rtol=1e-5, atol=1e-4)
        self.assertEqual(result["summary"]["chunks"], 3)

    def test_a_stop_ends_the_run_and_leaves_no_temporary_file(self):
        given = volume(np.ones((3, 4, 5), dtype=np.float32))
        with self.assertRaises(Rejected) as caught:
            run_volume(self.runner, declaration(MEAN_BODY, ("X", "Y", "E"), {"axes": ["X"], "halo": {}}),
                       {}, given, task=StopAt(2), budget=4 * 1 * 4 * 5)
        self.assertEqual(caught.exception.code, "task_stopped")
        self.assertEqual(self.leftovers(), [])
        # A stop that lands while a chunk runs terminates the child at once.
        slow = "    import time\n    time.sleep(2)\n" + MEAN_BODY
        registry = TaskRegistry()
        task = registry.start("slow", timeout=60)
        done = threading.Event()

        def watch():
            while not done.is_set():
                if task.stopped():
                    self.runner.abort()
                    return
                time.sleep(0.02)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            threading.Timer(0.4, lambda: registry.cancel("slow")).start()
            started = time.monotonic()
            with self.assertRaises(Rejected) as caught:
                run_volume(self.runner, declaration(slow, ("X", "Y", "E"), {"axes": ["X"], "halo": {}}),
                           {}, given, task=task, budget=4 * 1 * 4 * 5)
            self.assertEqual(caught.exception.code, "task_stopped")
            self.assertLess(time.monotonic() - started, 1.8)
        finally:
            done.set()
            watcher.join(timeout=2)
        self.assertEqual(self.leftovers(), [])

    def test_resources_are_estimated_and_a_run_that_cannot_fit_is_refused(self):
        given = volume(np.zeros((4, 5, 6), dtype=np.float32))
        items = volume_items(declaration(MEAN_BODY, ("X", "Y", "E"), {"axes": ["X"], "halo": {}}))
        estimate = estimate_resources(given, items, self.root)
        self.assertEqual((estimate["samples"], estimate["input_bytes"], estimate["output_bytes"]),
                         (120, 480, 480))
        self.assertGreater(estimate["free_bytes"], 0)
        check_resources(estimate)
        with patch("bandscope.app.agent_volume.MAX_VOLUME_INPUT", 100):
            with self.assertRaises(Rejected) as caught:
                check_resources(estimate)
            self.assertEqual((caught.exception.code, caught.exception.details["kind"]),
                             ("resource_limit", "input"))
            self.assertIn("采样点", caught.exception.details["next_action"])
        with patch("bandscope.app.agent_volume.MIN_FREE_BYTES", estimate["free_bytes"] + 1):
            with self.assertRaises(Rejected) as caught:
                check_resources(estimate)
            self.assertEqual(caught.exception.details["kind"], "disk")

    def test_a_joint_fit_over_the_scan_axis_agrees_whole_and_chunked(self):
        rng = np.random.default_rng(7)
        shape = (3, 2, 4, 6)
        t = np.array([-5.0, -2.0, 0.5, 3.0, 7.0, 11.0])  # not evenly spaced
        tau = rng.uniform(2.0, 9.0, size=shape[:3])
        amplitude = rng.uniform(0.5, 2.0, size=shape[:3])
        amplitude[0, 0, 0] = 0.0  # nothing to fit here
        data = (amplitude[..., None] * np.exp(-(t - t[0]) / tau[..., None])).astype(np.float32)
        fit = declaration(FIT_BODY, ("X", "Y", "E"), {"axes": ["X", "Y", "E"], "halo": {}},
                         joint=True, unit="fs", label="寿命")
        # A joint calculation may not split the scan axis: every position gets its whole sequence.
        with self.assertRaises(Rejected) as caught:
            run_volume(self.runner, declaration(FIT_BODY, ("X", "Y", "E"),
                                                {"axes": ["X", "Y", "E", "T"], "halo": {}}, joint=True),
                       {}, volume(data, coordinates={"T": t}), budget=4 * 3 * 2 * 4 * 6)
        self.assertEqual(caught.exception.code, "invalid_chunking")
        whole, = run_volume(self.runner, fit, {}, volume(data, coordinates={"T": t}),
                            budget=4 * 3 * 2 * 4 * 6)
        chunked, = run_volume(self.runner, fit, {}, volume(data, coordinates={"T": t}),
                              budget=4 * 2 * 2 * 1 * 6)
        self.assertEqual((whole["summary"]["chunks"], chunked["summary"]["chunks"]), (1, 8))
        np.testing.assert_allclose(whole["arrays"]["data"], chunked["arrays"]["data"],
                                   rtol=1e-6, equal_nan=True)
        # A position that cannot be fitted stays missing; it is not turned into zero.
        self.assertTrue(np.isnan(whole["arrays"]["data"][0, 0, 0]))
        np.testing.assert_allclose(whole["arrays"]["data"][1:], tau[1:], rtol=1e-4)
        self.assertEqual((whole["unit"], whole["label"]), ("fs", "寿命"))
        # What the run cost: the time it took, the most one chunk held, the temporary files it wrote.
        for summary in (whole["summary"], chunked["summary"]):
            self.assertGreater(summary["peak_bytes"], 0)
            self.assertGreater(summary["temp_bytes"], 0)
            self.assertGreaterEqual(summary["seconds"], 0.0)
        # The scan axis may come reversed and with frames missing: the fit uses the
        # coordinates it was given, never a frame index.
        for candidate in (volume(data[..., ::-1], coordinates={"T": t[::-1]}),
                          volume(data[..., [5, 1, 3]], coordinates={"T": t[[5, 1, 3]]})):
            result, = run_volume(self.runner, fit, {}, candidate, budget=4 * 3 * 2 * 4 * 3)
            self.assertTrue(np.isfinite(result["arrays"]["data"][1, 0, 0]))

    def test_a_four_dimensional_result_and_a_reference_frame_are_both_supported(self):
        data = np.arange(2 * 3 * 4 * 5, dtype=np.float32).reshape(2, 3, 4, 5)
        given = volume(data)
        given["reference"] = {"data": data[..., :2].copy(), "values": np.array([-5.0, -2.0])}
        (result,) = run_volume(self.runner, declaration(REFERENCE_BODY, ("X", "Y", "E", "T"),
                                                        {"axes": ["X", "Y"], "halo": {}}),
                               {}, given, budget=4 * 1 * 3 * 4 * 5)
        np.testing.assert_allclose(result["arrays"]["data"],
                                   data - data[..., :2].mean(axis=-1, keepdims=True), rtol=1e-5, atol=1e-3)
        self.assertEqual(result["kind"], "volume_4d")
        self.assertEqual([axis["role"] for axis in result["axes"]], ["X", "Y", "E", "T"])
        # Work done frame by frame may split the scan axis; the result is the same.
        (frames,) = run_volume(self.runner, declaration(DENOISE_BODY, ("X", "Y", "E", "T"),
                                                        {"axes": ["X", "Y", "T"], "halo": {}}),
                               {}, volume(data), budget=64)
        np.testing.assert_allclose(frames["arrays"]["data"],
                                   data - data.mean(axis=2, keepdims=True), rtol=1e-5, atol=1e-3)
        self.assertEqual(frames["summary"]["chunks"], 9)
        # A reference whose spatial shape does not match the volume is refused before anything runs.
        given["reference"] = {"data": data[:1, ..., :2], "values": np.array([-5.0, -2.0])}
        with self.assertRaises(Rejected) as caught:
            run_volume(self.runner, declaration(REFERENCE_BODY, ("X", "Y", "E", "T"),
                                                {"axes": ["X", "Y"], "halo": {}}),
                       {}, given, budget=4 * 1 * 3 * 4 * 5)
        self.assertEqual(caught.exception.code, "invalid_volume")


if __name__ == "__main__":
    unittest.main()
