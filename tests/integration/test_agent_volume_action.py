"""Volume actions through the session: background run, save, open, frames, stop.

Every case starts real restricted processes on synthetic data, through the same session
entry the model and MCP use. No experimental file, no saved plugin, no user verdict.
"""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent import sandbox
from bandscope.agent.personal import PersonalLibrary
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.app.agent_worker import IsolatedRunner
from bandscope.app.analysis_operations import EdcAnalysisRequest, resolve_target
from bandscope.app.volume_source import authorized_volume
from bandscope.rendering.render_core import VisualEngine
from tests.support.agent_reference import write_source
from tests.support.view_recipe import control_window

CORE = ("    index = tuple(slice(int(lo) - int(start), int(hi) - int(start) + 1)\n"
        "                  for (lo, hi), start in zip(core, origin))\n")
#: Mean over the scan axis, then the mean over energy removed at every momentum position.
BACKGROUND = (
    "import numpy as np\n\n\ndef run(inputs, params):\n"
    "    data, core, origin = inputs[\"data\"], inputs[\"core\"], inputs[\"origin\"]\n"
    + CORE +
    "    part = data[index].mean(axis=-1)\n"
    "    out = part - part.mean(axis=-1, keepdims=True)\n"
    "    return {\"volume\": {\"data\": out,\n"
    "                        \"X\": inputs[\"X\"][core[0][0]:core[0][1] + 1],\n"
    "                        \"Y\": inputs[\"Y\"][core[1][0]:core[1][1] + 1],\n"
    "                        \"E\": inputs[\"E\"][core[2][0]:core[2][1] + 1]}}\n")
#: Every approved frame minus the mean of the reference frames, as a four-dimensional result.
REFERENCE = (
    "import numpy as np\n\n\ndef run(inputs, params):\n"
    "    data, core, origin = inputs[\"data\"], inputs[\"core\"], inputs[\"origin\"]\n"
    + CORE +
    "    out = data[index] - np.nanmean(inputs[\"reference\"], axis=-1, keepdims=True)\n"
    "    return {\"volume\": {\"data\": out,\n"
    "                        \"X\": inputs[\"X\"][core[0][0]:core[0][1] + 1],\n"
    "                        \"Y\": inputs[\"Y\"][core[1][0]:core[1][1] + 1],\n"
    "                        \"E\": inputs[\"E\"][core[2][0]:core[2][1] + 1],\n"
    "                        \"T\": inputs[\"T\"][core[3][0]:core[3][1] + 1]}}\n")
#: The same calculation behind a few seconds of work, so a stop can land inside a chunk.
SLOW = BACKGROUND.replace(
    "    part = data[index].mean(axis=-1)\n",
    "    for _ in range(150):\n"
    "        np.linalg.eigvals(np.eye(100) + 0.01 * np.arange(10000).reshape(100, 100))\n"
    "    part = data[index].mean(axis=-1)\n")


def volume_algorithm(source, kind, axes, expected, sample_data, reference=None):
    """A volume algorithm with one small synthetic sample on four axes."""
    return {"schema": 1, "kind": "algorithm", "name": "体积算法", "description": "",
            "parameters": [], "inputs": ["source"],
            "outputs": [{"name": "volume", "kind": kind, "unit": "a.u.", "label": "扣背景",
                         "axes": list(axes)}],
            "chunking": {"axes": ["X", "Y"], "halo": {}},
            "samples": [{"name": "small", "params": {}, "axes": ["X", "Y", "E", "T"],
                         "inputs": {"data": sample_data.tolist(), "X": [0, 1], "Y": [0, 1],
                                    "E": [0, 1, 2], "T": [0, 1],
                                    **({"reference": reference.tolist(), "reference_T": [0]}
                                       if reference is not None else {})},
                         "expected": {"volume": {"data": expected.tolist()}}}],
            "source": source}


def background_of(data):
    """The host's own reference for BACKGROUND: mean over the scan axis, energy mean removed."""
    part = np.asarray(data, dtype=np.float64).mean(axis=-1)
    return part - part.mean(axis=-1, keepdims=True)


@unittest.skipUnless(sandbox.available(), "the restricted process launcher needs Windows")
class VolumeActions(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-volume-action-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        cls.runner = IsolatedRunner(root=cls.root / "worker", timeout=20.0)
        cls.addClassCleanup(cls.runner.close)
        try:
            cls.runner.run({"entry": "run",
                           "source": "def run(inputs, params):\n    return {\"x\": [0.0], \"y\": [0.0]}\n",
                           "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}]}, {}, {})
        except (OSError, Exception) as error:  # no AppContainer on this machine: say so, do not fail
            if type(error).__name__ not in {"OSError", "Rejected"}:
                raise
            raise unittest.SkipTest(f"restricted process unavailable: {error}") from error

    def setUp(self):
        self.case = self.root / self.id()
        self.out = self.case / "out"
        self.out.mkdir(parents=True)
        self.window = window = control_window()
        self.addCleanup(window.close)
        self.assertTrue(window.load_data(str(write_source(self.case / "source_A.npz", "A"))))
        window.core.source_identity.future.result(timeout=15)
        self.source_id = window.source_manager.active_id
        window._personal_library = self.library = PersonalLibrary(self.case / "personal")
        self.addCleanup(agent_flows.close_isolated_runner)
        patcher = patch.object(agent_flows, "isolated_runner", return_value=self.runner)
        patcher.start()
        self.addCleanup(patcher.stop)

    def session(self, confirm=None):
        return AgentSession(self.window, [self.source_id], self.out, mode="always", memory=TaskMemory(),
                            extra_scopes=("draft", "synthetic"), confirm=confirm)

    def publish(self, session, source, kind, axes, plugin_id="bgsub"):
        """Save, check and test one volume algorithm; returns its usable revision."""
        sample = np.arange(2 * 2 * 3 * 2, dtype=np.float64).reshape(2, 2, 3, 2)
        reference = None if kind == "volume_3d" else sample[..., :1]
        expected = background_of(sample) if kind == "volume_3d" else sample - reference
        saved = session.call("save_draft", {
            "plugin_id": plugin_id, "kind": "algorithm", "name": "体积算法",
            "declaration": volume_algorithm(source, kind, axes, expected, sample, reference),
            "request_id": "save-1"})
        self.assertTrue(saved["ok"], saved)
        self.assertEqual(saved["problems"], [])
        checked = session.call("validate_draft", {"plugin_id": plugin_id, "version": saved["version"],
                                                    "request_id": "check-1"})
        self.assertTrue(checked["ok"], checked)
        tested = session.call("test_algorithm", {"action_id": f"library:{plugin_id}@{saved['version']}",
                                                "request_id": "test-1"})
        self.assertTrue(tested["ok"], tested)
        return self.library.default(plugin_id)

    def wait(self, session, task_id, limit=60.0):
        """Poll one task while the GUI thread keeps processing the queued open."""
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            self.app.processEvents()
            status = session.call("task_status", {"task_id": task_id})
            self.assertTrue(status["ok"], status)
            if status["state"] != "running":
                return status
            time.sleep(0.05)
        self.fail("task did not finish: " + str(status))

    def sources(self):
        return set(self.window.source_manager.session_ids())

    def test_a_volume_result_is_saved_and_opened_as_an_independent_source(self):
        asked = []

        def confirm(name, detail):
            asked.append((name, detail))
            return True

        # One session owns the task from the first call to the last status.
        session = self.session(confirm=confirm)
        revision = self.publish(session, BACKGROUND, "volume_3d", ("X", "Y", "E"))
        before = self.sources()
        pages = len(self.window.source_manager.get(self.source_id).page_ids)
        started = session.call(
            "run_volume_action", {"action_id": f"library:bgsub@{revision.version}",
                                  "source_id": self.source_id, "filename": "bg.npz", "request_id": "run-1"})
        self.assertTrue(started["ok"], started)
        self.assertEqual([name for name, _ in asked], ["run_volume"])
        self.assertEqual(asked[0][1]["digest"], revision.digest)
        self.assertTrue(asked[0][1]["test"]["passed"])
        self.assertEqual([axis.split()[0] for axis in asked[0][1]["axes"]], ["X", "Y", "E", "T"])
        status = self.wait(session, started["task_id"])
        self.assertEqual((status["state"], status["error_code"]), ("succeeded", ""))
        outcome = status["result"]
        self.assertEqual(Path(outcome["path"]).resolve(), (self.out / "bg.npz").resolve())
        self.assertNotIn(outcome["source_id"], before)
        self.assertEqual(self.sources() - before, {outcome["source_id"]})
        # The original source keeps its pages; the new one holds the computed volume.
        self.assertEqual(len(self.window.source_manager.get(self.source_id).page_ids), pages)
        given = authorized_volume(self.window, self.source_id)
        reopened = authorized_volume(self.window, outcome["source_id"])
        np.testing.assert_allclose(reopened["data"], background_of(given["data"]), rtol=1e-5, atol=1e-4)
        self.assertEqual([axis["role"] for axis in reopened["axes"]], ["X", "Y", "E"])
        for axis, expected in zip(reopened["axes"], given["axes"]):
            np.testing.assert_array_equal(axis["values"], expected["values"])
        # The colour scale of the new source shows its quantity; the old one is back to intensity.
        self.window._compute_render_context(self.window.left_workspace.current_spec())
        self.assertEqual(VisualEngine.COLORBAR_LABEL, "扣背景（a.u.）")
        home = self.window.source_manager.get(self.source_id).page_ids[0]
        self.window._compute_render_context(resolve_target(
            self.window, EdcAnalysisRequest(self.source_id, home)).spec)
        self.assertEqual(VisualEngine.COLORBAR_LABEL, "Intensity")
        with np.load(self.out / "bg.npz", allow_pickle=False) as archive:
            self.assertEqual(str(archive["quantity"][0]), "扣背景")
            self.assertEqual(str(archive["plugin_version"][0]), str(revision.version))
            self.assertEqual([float(value) for value in archive["scan_points"][0].strip("[]").split(",")],
                             [-5.0, -2.0, 3.0])
        # A second run with the same name neither overwrites nor registers.
        again = session.call(
            "run_volume_action", {"action_id": f"library:bgsub@{revision.version}",
                                  "source_id": self.source_id, "filename": "bg.npz", "request_id": "run-2"})
        self.assertEqual((again["ok"], again["error_code"]), (False, "exists"))
        self.assertNotIn("task_id", again)
        self.assertEqual(self.sources() - before, {outcome["source_id"]})

    def test_approved_frames_and_a_reference_frame_reach_the_algorithm_in_order(self):
        session = self.session(confirm=lambda name, detail: True)
        revision = self.publish(session, REFERENCE, "volume_4d", ("X", "Y", "E", "T"))
        started = session.call(
            "run_volume_action", {"action_id": f"library:bgsub@{revision.version}",
                                  "source_id": self.source_id, "filename": "ref.npz", "request_id": "run-1",
                                  "frames": [2, 0], "reference": [1]})
        self.assertTrue(started["ok"], started)
        status = self.wait(session, started["task_id"])
        self.assertEqual(status["state"], "succeeded", status)
        given = authorized_volume(self.window, self.source_id)
        expected = given["data"][..., [2, 0]] - given["data"][..., 1][..., None]
        reopened = authorized_volume(self.window, status["result"]["source_id"])
        np.testing.assert_allclose(reopened["data"], expected, rtol=1e-5, atol=1e-4)
        np.testing.assert_array_equal(reopened["axes"][3]["values"], [3.0, -5.0])
        with np.load(self.out / "ref.npz", allow_pickle=False) as archive:
            self.assertEqual(str(archive["scan_points"][0]), "[3.0, -5.0]")

    def test_a_declined_untested_or_oversized_run_starts_nothing(self):
        session = self.session()
        revision = self.publish(session, BACKGROUND, "volume_3d", ("X", "Y", "E"))
        target = {"action_id": f"library:bgsub@{revision.version}", "source_id": self.source_id,
                  "filename": "none.npz"}
        before = self.sources()
        declined = self.session(confirm=lambda name, detail: False).call(
            "run_volume_action", dict(target, request_id="run-1"))
        self.assertEqual(declined["error_code"], "declined")
        # A revision that passed only the static check cannot run.
        self.library.set_revision_enabled("bgsub", revision.version, False)
        disabled = self.session(confirm=lambda name, detail: True).call(
            "run_volume_action", dict(target, request_id="run-2"))
        self.assertEqual((disabled["error_code"], disabled["reason"]), ("action_unavailable", "not_usable"))
        self.library.set_revision_enabled("bgsub", revision.version, True)
        asked = []
        with patch("bandscope.app.agent_volume.MAX_VOLUME_INPUT", 10):
            limited = self.session(confirm=lambda name, detail: asked.append(name) or True).call(
                "run_volume_action", dict(target, request_id="run-3"))
        self.assertEqual((limited["error_code"], limited["kind"]), ("resource_limit", "input"))
        self.assertEqual(asked, [])
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.sources(), before)

    def test_a_stopped_run_leaves_no_file_and_no_source(self):
        session = self.session(confirm=lambda name, detail: True)
        revision = self.publish(session, SLOW, "volume_3d", ("X", "Y", "E"))
        before = self.sources()
        started = session.call(
            "run_volume_action", {"action_id": f"library:bgsub@{revision.version}",
                                  "source_id": self.source_id, "filename": "slow.npz", "request_id": "run-1"})
        self.assertTrue(started["ok"], started)
        time.sleep(0.3)
        self.assertTrue(session.call("task_stop", {"task_id": started["task_id"]})["ok"])
        status = self.wait(session, started["task_id"])
        self.assertEqual(status["state"], "cancelled")
        self.assertIsNone(status["result"])
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertEqual(self.sources(), before)
        self.assertEqual(self.window.source_manager.active_id, self.source_id)


if __name__ == "__main__":
    unittest.main()
