"""从独立插件、常规打开和配方重开同一合成多组文件，按实际数值验收。"""
from __future__ import annotations

import json
import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.data import AxisSpec, DatasetCandidate, PreparedDatasetResult, ReaderProbeResult
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_DATA, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE, EXT_DATA_READERS
from bandscope.kernel.lifecycle import KernelRuntime


class _Reader(BandScopePlugin):
    def __init__(self, name="lab_instrument"):
        self.reader_id = name + ":scan"
        self.reads = []

    def activate(self, ctx):
        ctx.extensions.register(
            EXT_DATA_READERS, self.reader_id, self.read, version="1.0", accepts=">=1,<2", entry="scan",
            display_name="实验扫描", metadata={"extensions": [".sample"]},
        )

    def read(self, request):
        path = Path(request["path"])
        if request["action"] == "probe":
            return ReaderProbeResult(self.reader_id, "实验扫描", path.suffix == ".sample")
        records = json.loads(path.read_text(encoding="utf-8"))
        if request["action"] == "list_datasets":
            return [DatasetCandidate(key, key) for key in records]
        key = request["dataset_key"]
        gain = request["params"].get("gain", 1)
        self.reads.append((key, gain))
        if records[key] is None:
            raise ValueError("该组损坏")
        axes = tuple(
            AxisSpec(role, role, unit, np.array(coords), True, False)
            for role, unit, coords in (("X", "Å⁻¹", [1., 0., -0.5]), ("Y", "Å⁻¹", [-1., 1.]),
                                       ("E", "eV", [1., 0.5, 0., -0.2, -1.]))
        )
        return PreparedDatasetResult(
            np.full((3, 2, 5), records[key] * gain, dtype=np.float32), axes,
            dataset_key=key, display_name=key, reader_id=self.reader_id, reader_version="1.0",
        )


class _Client(BandScopePlugin):
    def activate(self, ctx):
        self.data = ctx.get_service(CORE_DATA)
        self.shell = ctx.get_service(CORE_SHELL)
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.persistence = ctx.get_service(CORE_PERSISTENCE)


class ReaderDispatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.file = self.root / "scan.sample"
        self.file.write_text(json.dumps({"A": 8.25, "bad": None, "B": 9.75}), encoding="utf-8")
        self.kernel = KernelRuntime(data_root=self.root / "data")
        self.addCleanup(self.kernel.shutdown)
        self.assertTrue(self.kernel.boot().ok)
        self.reader = _Reader()
        self.client = _Client()
        self.kernel.activate_plugin_object(self.reader, plugin_id="lab_instrument", version="1.0.0")
        self.kernel.activate_plugin_object(self.client, plugin_id="lab_consumer", version="1.0.0")
        self.ui = self.kernel.active_instance("builtin.data").plugin.ui_controller

    def command(self, **kwargs):
        receipt = self.client.shell.execute_command("builtin.data.load_source", path=str(self.file),
                                                    auto_open=False, **kwargs)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def assert_batch(self, report):
        self.assertFalse(report["ok"], report)
        self.assertTrue(report["partial"])
        self.assertEqual([r["dataset_key"] for r in report["results"]], ["A", "bad", "B"])
        self.assertEqual([r["ok"] for r in report["results"]], [True, False, True])
        self.assertIn("损坏", report["results"][1]["message"])
        self.assertEqual(len(report["source_ids"]), 2)
        self.assertEqual(report["source_ids"][0], self.client.workspace.active_source_id())
        for sid, key, mean in zip(report["source_ids"], ("A", "B"), (8.25, 9.75)):
            prov = self.client.data.source_provenance(sid)
            self.assertEqual((prov["reader_id"], prov["dataset_key"]), (self.reader.reader_id, key))
            page = self.client.workspace.create_page("builtin:home", source_id=sid, activate=False, open_view=False)
            self.assertTrue(page.ok, page)
            snapshot = self.client.data.capture_view_data(page_id=page.page_id, scope="source_raw")
            np.testing.assert_array_equal(snapshot.array, np.full((3, 2, 5), mean))
            np.testing.assert_array_equal(snapshot.axes[2].values, [1., 0.5, 0., -0.2, -1.])
            self.assertEqual(snapshot.axes[2].unit, "eV")

    def test_discovery_plugin_command_and_regular_open_have_same_partial_result(self):
        data = self.client.data
        self.assertIn("*.sample", self.ui.open_file_filter())
        self.assertEqual(data.probe_file(self.file)[0]["reader_id"], self.reader.reader_id)
        self.assertEqual([d["dataset_key"] for d in data.list_datasets(self.file)["datasets"]], ["A", "bad", "B"])
        self.assert_batch(data.load_datasets(self.file))
        self.assert_batch(self.command().to_dict())
        ordinary = self.ui.pick_and_open_source(picker=lambda parent: str(self.file))
        self.assert_batch(ordinary.receipt.to_dict())
        self.assertIn("bad", ordinary.message)
        self.assertEqual(self.ui.notices[-1][0], "warning")
        callbacks = queue.Queue()
        task = self.ui.begin_open_source_file(str(self.file), dispatch=callbacks.put)
        callback = callbacks.get(timeout=5)
        self.assertFalse(task.done())
        self.assertEqual(len(self.client.workspace.list_sources()), 6)
        callback()
        self.assertTrue(task.done())
        self.assert_batch(task.outcome.receipt.to_dict())
        self.assertEqual(self.reader.reads, [("A", 1), ("bad", 1), ("B", 1)] * 4)

    def test_command_reader_parameters_survive_recipe_restore_with_a_second_source(self):
        first = self.command(dataset_key="A", reader_params={"gain": 1})
        second = self.command(reader_id=self.reader.reader_id, dataset_keys=["A"], reader_params={"gain": 2})
        self.assertTrue(first.ok and second.ok)
        workspace = self.client.workspace
        page = workspace.create_page("builtin:home", source_id=second.source_id, open_view=False)
        recipe = self.root / "gain.bsview.json"
        self.assertTrue(self.client.persistence.save_recipe(str(recipe), page_id=page.page_id).ok)
        self.assertTrue(self.client.shell.execute_command(
            "builtin.data.unload_source", source_id=second.source_id).result.ok)
        self.assertTrue(self.ui.open_source_file(path=str(recipe)).receipt.ok)
        restored, = [p for p in workspace.list_pages() if p.source_id != first.source_id]
        raw = self.client.data.capture_view_data(page_id=restored.page_id, scope="source_raw")
        np.testing.assert_array_equal(raw.array, np.full((3, 2, 5), 16.5))
        self.assertEqual(self.reader.reads, [("A", 1), ("A", 2), ("A", 2)])

    def test_ambiguous_reader_requires_choice_and_replacement_blocks_late_write(self):
        second = _Reader("lab_second")
        self.kernel.activate_plugin_object(second, plugin_id="lab_second", version="1.0.0")
        ambiguous = self.command()
        self.assertEqual(ambiguous.code, "confirmation_required")
        self.assertFalse(self.client.workspace.list_sources())
        self.assertFalse(self.command(dataset_key="A", dataset_keys=["B"]).ok)
        callbacks = queue.Queue()
        pending = self.ui.begin_open_source_file(
            str(self.file), dispatch=callbacks.put, reader_id=self.reader.reader_id, dataset_keys=["A"],
        )
        callback = callbacks.get(timeout=5)
        self.assertTrue(self.kernel.deactivate_plugin("lab_instrument"))
        callback()
        self.assertFalse(pending.outcome.receipt.ok)
        self.assertEqual(pending.outcome.receipt.code, "stale_instance")
        self.assertFalse(self.client.workspace.list_sources())
        self.assertTrue(self.command(dataset_key="B").ok)
        self.assertEqual(second.reads, [("B", 1)])

    def test_async_reader_choice_cancel_and_superseded_request(self):
        second = _Reader("lab_second")
        self.kernel.activate_plugin_object(second, plugin_id="lab_second", version="1.0.0")
        callbacks = queue.Queue()
        picker = "PyQt5.QtWidgets.QInputDialog.getItem"
        with patch(picker, return_value=("", False)):
            cancelled = self.ui.open_source_file(path=str(self.file))
            self.assertTrue(cancelled.cancelled)
            request = self.ui.begin_open_source_file(str(self.file), dispatch=callbacks.put)
            callbacks.get(timeout=5)()
            self.assertTrue(request.cancelled and request.done())
            self.assertFalse(self.client.workspace.list_sources())

        def superseded(_parent, _title, _description, items, *_):
            self.ui.cancel_pending_load()
            return items[0], True

        with patch(picker, side_effect=superseded):
            stale = self.ui.begin_open_source_file(str(self.file), dispatch=callbacks.put)
            callbacks.get(timeout=5)()
            self.assertTrue(stale.stale and stale.done())
            self.assertFalse(self.client.workspace.list_sources())

        with patch(picker, side_effect=lambda _p, _t, _d, items, *_: (items[1], True)):
            chosen = self.ui.begin_open_source_file(
                str(self.file), dispatch=callbacks.put, dataset_keys=["B"], reader_params={"gain": 3},
            )
            callbacks.get(timeout=5)()
            self.assertFalse(chosen.done())
            callbacks.get(timeout=5)()
            self.assertTrue(chosen.done())
            self.assertTrue(chosen.outcome.receipt.ok, chosen.outcome)
            self.assertEqual(second.reads, [("B", 3)])
            self.assertEqual(self.reader.reads, [])
