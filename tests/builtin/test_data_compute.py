"""R4 data service tests: loading, axes/units, snapshots, blocks, transactions.

All inputs are synthetic files written to temporary directories; the plugin is
activated through the shared protocol-2.0 test harness (no kernel required).
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np

from bandscope.builtin.data.cancellation import CooperativeCancelToken
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.data.service import DataService
from bandscope.kernel.storage_paths import StoragePaths
from bandscope.contracts import plugin as plugin_contract
from bandscope.contracts.data import (
    DataKind,
    DataScope,
    NumericVolumeResult,
    Volume4D,
)
from bandscope.contracts.errors import (
    BandScopeError,
    ContractError,
    ErrorCode,
    StalePluginInstanceError,
    TaskCancelledError,
)
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_COMPUTE,
    CORE_DATA,
    CORE_WORKSPACE,
    PageRecord,
    ViewRecord,
    ViewState,
)
from bandscope.core.drawing_ratio import DrawingRatio
from tests.builtin import test_data_compute_support as support
from tests.support.plugin2_harness import HarnessKernel


def _source_record_paths(directory):
    return sorted(str(path.name) for path in Path(directory).glob("*.npz"))


class DataPluginManifestTests(unittest.TestCase):
    def test_plugin_json_matches_protocol_2(self):
        plugin_dir = Path(__file__).resolve().parents[2] / "bandscope" / "builtin" / "data"
        manifest_path = plugin_dir / "plugin.json"
        self.assertTrue(manifest_path.is_file())
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(data["manifest_version"], plugin_contract.MANIFEST_VERSION)
        self.assertEqual(data["api_version"], plugin_contract.API_VERSION)
        self.assertEqual(data["requires_app"], plugin_contract.REQUIRES_APP)
        self.assertEqual(data["id"], "builtin.data")
        self.assertEqual(plugin_contract.validate_plugin_id(data["id"], origin=plugin_contract.PluginOrigin.BUNDLED), [])
        self.assertIn(":", data["entry_point"])
        module_name, symbol = data["entry_point"].split(":", 1)
        self.assertEqual(module_name, "entry")
        self.assertTrue((plugin_dir / f"{module_name}.py").is_file())
        from bandscope.builtin.data import entry

        entry_class = getattr(entry, symbol)
        self.assertTrue(issubclass(entry_class, BandScopePlugin))
        declared = {item["service_id"]: item for item in data["provides_services"]}
        self.assertEqual(set(declared), {CORE_DATA, CORE_COMPUTE})
        for service_id in (CORE_DATA, CORE_COMPUTE):
            self.assertEqual(declared[service_id]["role"], "core_provider")
            self.assertEqual(declared[service_id]["version"], "2.0")
        self.assertIsInstance(data["contributes"], dict)
        self.assertIsInstance(data["permissions"], list)


class _ConflictPlugin(BandScopePlugin):
    def activate(self, ctx):
        ctx.register_service(CORE_COMPUTE, object(), version="2.0")


class DataPluginLifecycleTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r4-life-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_activation_registers_services_and_deactivation_releases(self):
        harness = HarnessKernel(data_root=self.root / "harness")
        self.addCleanup(harness.shutdown)
        plugin = DataComputePlugin(derived_root=self.root / "derived")
        instance = harness.activate(plugin, plugin_id="builtin.data", version="2.0.0")
        data = harness.service(CORE_DATA)
        compute = harness.service(CORE_COMPUTE)
        self.assertIsInstance(data, DataService)
        self.assertIsNotNone(compute)
        self.assertTrue(data.health_check())
        self.assertTrue(compute.health_check())
        state = plugin.export_state()
        self.assertEqual(state["schema_version"], 1)
        self.assertIn(state["backend_mode"], ("Auto", "CPU", "NVIDIA GPU"))
        plugin.restore_state({"schema_version": 1, "backend_mode": "CPU"})
        self.assertEqual(plugin.export_state()["backend_mode"], "CPU")
        plugin.restore_state({"schema_version": 99, "backend_mode": "bad"})
        self.assertEqual(plugin.export_state()["backend_mode"], "CPU")
        instance.deactivate()
        instance.deactivate()
        self.assertEqual(instance.deactivate_calls, 1)
        self.assertIsNone(harness.service(CORE_DATA))
        self.assertIsNone(harness.service(CORE_COMPUTE))
        self.assertFalse(data.health_check())
        self.assertFalse(compute.health_check())
        self.assertIsNone(plugin.data_service)
        self.assertIsNone(plugin.compute_service)
        with self.assertRaises(StalePluginInstanceError):
            data.capture_view_data(scope="source_raw")
        with self.assertRaises(StalePluginInstanceError):
            compute.submit_task(
                lambda inputs, params, cancel, progress: 1,
                inputs={},
                params={},
                owner_plugin_id="test.owner",
                data_generation=1,
            )

    def test_activation_failure_closes_services_without_residue(self):
        harness = HarnessKernel(data_root=self.root / "harness")
        self.addCleanup(harness.shutdown)
        conflict = harness.activate(_ConflictPlugin(), plugin_id="conflict.plugin", version="1.0.0")
        plugin = DataComputePlugin(derived_root=self.root / "derived")
        with self.assertRaises(ValueError):
            harness.activate(plugin, plugin_id="builtin.data", version="2.0.0")
        self.assertIsNone(harness.service(CORE_DATA))
        self.assertIsNone(plugin.data_service)
        self.assertIsNone(plugin.compute_service)
        conflict.deactivate()
        instance = harness.activate(plugin, plugin_id="builtin.data", version="2.0.0")
        self.assertIsInstance(harness.service(CORE_DATA), DataService)
        self.assertTrue(harness.service(CORE_DATA).health_check())
        self.assertTrue(harness.service(CORE_COMPUTE).health_check())
        instance.deactivate()


class _ServiceCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r4-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.harness = HarnessKernel(data_root=self.root / "harness")
        self.addCleanup(self.harness.shutdown)
        self.plugin = DataComputePlugin(derived_root=self.root / "derived")
        self.instance = self.harness.activate(self.plugin, plugin_id="builtin.data", version="2.0.0")
        self.data = self.harness.service(CORE_DATA)
        self.compute = self.harness.service(CORE_COMPUTE)
        self.assertIsInstance(self.data, DataService)

    def load(self, path, **kwargs):
        receipt = self.data.load_source(path, **kwargs)
        self.assertTrue(receipt.ok, receipt.message)
        return receipt.source_id


class DataLoadAndAxisTests(_ServiceCase):
    def test_load_4d_reports_roles_coordinates_units_and_monotonicity(self):
        fixture = support.write_4d_npz(self.root / "scan.npz", units=True)
        source_id = self.load(self.root / "scan.npz")
        sources = self.data.list_sources()
        self.assertEqual(len(sources), 1)
        record = sources[0]
        self.assertEqual(record.source_id, source_id)
        self.assertEqual(record.shape, fixture["shape"])
        self.assertEqual(record.dims, ("X", "Y", "E", "T"))
        self.assertTrue(record.is_active)
        self.assertEqual(record.data_generation, self.data.current_generation())

        axes = self.data.list_axes(source_id)
        self.assertEqual([axis.role for axis in axes], ["X", "Y", "E", "T"])
        self.assertEqual([axis.unit for axis in axes], ["Å⁻¹", "Å⁻¹", "eV", "fs"])
        np.testing.assert_array_equal(axes[0].values, fixture["kx"])
        np.testing.assert_array_equal(axes[1].values, fixture["ky"])
        np.testing.assert_array_equal(axes[2].values, fixture["E"])
        np.testing.assert_array_equal(axes[3].values, fixture["scan"])
        # Non-uniform kx and scan are reported honestly; descending uniform axes stay uniform.
        self.assertTrue(axes[0].is_monotonic)
        self.assertFalse(axes[0].is_uniform)
        self.assertTrue(axes[1].is_monotonic)
        self.assertTrue(axes[1].is_uniform)
        self.assertTrue(np.all(np.diff(fixture["ky"]) < 0))
        self.assertTrue(axes[2].is_uniform)
        self.assertTrue(axes[3].is_monotonic)
        self.assertFalse(axes[3].is_uniform)
        for axis in axes:
            self.assertFalse(axis.values.flags.writeable)
            with self.assertRaises(ValueError):
                axis.values[0] = 123.0

        scan = self.data.scan_axis(source_id)
        self.assertEqual(scan.scan_type, "time")
        self.assertEqual(scan.label, "Delay")
        self.assertEqual(scan.unit, "fs")
        self.assertEqual(scan.frame_count, fixture["shape"][3])
        self.assertTrue(scan.is_monotonic)
        self.assertFalse(scan.values.flags.writeable)

    def test_missing_units_stay_empty_except_time_scan_defaults_to_fs(self):
        plain = support.write_3d_npz(self.root / "plain.npz", units=False)
        source_id = self.load(self.root / "plain.npz")
        axes = self.data.list_axes(source_id)
        self.assertEqual([axis.role for axis in axes], ["X", "Y", "E"])
        self.assertEqual([axis.unit for axis in axes], ["", "", ""])
        np.testing.assert_array_equal(axes[2].values, plain["E"])
        self.assertTrue(np.all(np.diff(plain["E"]) < 0))
        self.assertIsNone(self.data.scan_axis(source_id))

        time_no_unit = support.write_4d_npz(
            self.root / "time.npz", units=False, scan_key="time", scan_type="time", scan_unit=None
        )
        time_id = self.load(self.root / "time.npz")
        time_axes = self.data.list_axes(time_id)
        self.assertEqual([axis.unit for axis in time_axes], ["", "", "", "fs"])
        self.assertEqual(self.data.scan_axis(time_id).unit, "fs")

        temperature = support.write_temperature_scan_npz(self.root / "temp.npz", with_unit=False)
        temp_id = self.load(self.root / "temp.npz")
        temp_axes = self.data.list_axes(temp_id)
        self.assertEqual([axis.role for axis in temp_axes], ["X", "Y", "E", "T"])
        self.assertEqual([axis.unit for axis in temp_axes], ["", "", "", ""])
        temp_scan = self.data.scan_axis(temp_id)
        self.assertEqual(temp_scan.scan_type, "temperature")
        self.assertEqual(temp_scan.unit, "")
        self.assertEqual(temp_scan.frame_count, temperature["shape"][2])
        np.testing.assert_array_equal(temp_scan.values, temperature["temperature"])
        temp_record = next(r for r in self.data.list_sources() if r.source_id == temp_id)
        self.assertEqual(temp_record.shape, (4, 3, 1, 3))
        self.assertEqual(temp_record.dims, ("X", "Y", "E", "T"))

        with_unit = support.write_temperature_scan_npz(self.root / "temp_k.npz", with_unit=True)
        unit_id = self.load(self.root / "temp_k.npz")
        self.assertEqual(self.data.scan_axis(unit_id).unit, "K")
        self.assertEqual(self.data.list_axes(unit_id)[3].unit, "K")

        declared_time_unit = support.write_4d_npz(
            self.root / "ps.npz", units=True, scan_unit="ps"
        )
        ps_id = self.load(self.root / "ps.npz")
        self.assertEqual(self.data.scan_axis(ps_id).unit, "ps")
        self.assertEqual(self.data.list_axes(ps_id)[3].unit, "ps")

    def test_failed_loads_return_structured_receipt_and_keep_state(self):
        good = support.write_3d_npz(self.root / "good.npz")
        source_id = self.load(self.root / "good.npz")
        before = self.data.list_sources()
        missing = self.data.load_source(self.root / "missing.npz")
        self.assertFalse(missing.ok)
        self.assertEqual(missing.code, "input_unavailable")
        bad_ext = self.root / "notes.txt"
        bad_ext.write_text("not data", encoding="utf-8")
        self.assertEqual(self.data.load_source(bad_ext).code, "input_unavailable")
        bad_npz = self.root / "bad.npz"
        np.savez(str(bad_npz), only2d=np.zeros((3, 4), dtype=np.float32))
        bad = self.data.load_source(bad_npz)
        self.assertFalse(bad.ok)
        self.assertEqual(bad.code, "input_unavailable")
        self.assertEqual(self.data.list_sources(), before)
        self.assertEqual(self.data.active_source_id(), source_id)
        np.testing.assert_array_equal(good["data"], self.data.capture_view_data(scope="source_raw").array)

    def test_mat_load_converts_and_cleans_temporary_directory(self):
        from scipy.io import savemat

        mat_path = self.root / "sample.mat"
        data = support.make_array((4, 3, 5))
        savemat(
            str(mat_path),
            {
                "sample": data,
                "kx": np.linspace(-1.0, 1.0, 4),
                "ky": np.linspace(2.0, -2.0, 3),
                "E": np.linspace(1.5, -1.5, 5),
                "kx_unit": "Å⁻¹",
                "E_unit": "eV",
            },
        )
        receipt = self.data.load_source(mat_path)
        self.assertTrue(receipt.ok, receipt.message)
        source_id = receipt.source_id
        snapshot = self.data.capture_view_data(scope="source_raw")
        self.assertEqual(snapshot.kind, DataKind.VOLUME_3D)
        np.testing.assert_array_equal(snapshot.array, data)
        axes = self.data.list_axes(source_id)
        self.assertEqual([axis.unit for axis in axes], ["Å⁻¹", "", "eV"])
        np.testing.assert_allclose(axes[0].values, np.linspace(-1.0, 1.0, 4))
        np.testing.assert_allclose(axes[2].values, np.linspace(1.5, -1.5, 5))
        entry = self.data._sources[source_id]
        temp_paths = list(entry.temp_paths)
        self.assertTrue(temp_paths)
        self.assertTrue(all(path.exists() for path in temp_paths))
        self.assertTrue(self.data.unload_source(source_id).ok)
        self.assertTrue(all(not path.exists() for path in temp_paths))
        self.assertIsNone(self.data.active_source_id())


class SnapshotCaptureTests(_ServiceCase):
    def setUp(self):
        super().setUp()
        self.fixture = support.write_4d_npz(self.root / "scan.npz", units=True)
        self.path = self.root / "scan.npz"
        self.source_id = self.load(self.path)

    def assert_read_only(self, array):
        self.assertFalse(array.flags.writeable)
        with self.assertRaises(ValueError):
            array[(0,) * array.ndim] = 99.0

    def test_three_scopes_explicitly_distinguish_frame_interval_and_raw(self):
        self.data.bind_view(
            "v1",
            source_id=self.source_id,
            page_id="p1",
            display_state={
                "frame_index": 1,
                "e_flipped": True,
                "z_rotated": True,
                "rotation_deg": 12.5,
            },
        )
        data = self.fixture["data"]
        displayed = self.data.capture_view_data(view_id="v1", scope="displayed_current")
        self.assertEqual(displayed.scope, DataScope.DISPLAYED_CURRENT)
        self.assertEqual(displayed.kind, DataKind.VOLUME_3D)
        self.assertEqual(displayed.source_id, self.source_id)
        self.assertEqual(displayed.page_id, "p1")
        self.assertEqual(displayed.view_id, "v1")
        self.assertEqual(displayed.frame_index, 1)
        self.assertIsNone(displayed.time_interval)
        self.assertTrue(displayed.e_flipped)
        self.assertTrue(displayed.z_rotated)
        self.assertEqual(displayed.rotation_deg, 12.5)
        np.testing.assert_array_equal(displayed.array, data[..., 1])
        self.assertEqual(displayed.array.shape, (4, 3, 5))
        self.assert_read_only(displayed.array)
        self.assertEqual([axis.role for axis in displayed.axes], ["X", "Y", "E"])
        self.assertEqual([axis.unit for axis in displayed.axes], ["Å⁻¹", "Å⁻¹", "eV"])
        self.assertFalse(displayed.axes[0].is_flipped_display)
        self.assertTrue(displayed.axes[2].is_flipped_display)
        self.assertEqual(displayed.scan.frame_count, 3)
        self.assertIsNone(displayed.block_source)
        self.assertEqual(displayed.metadata["aggregation"], "single_frame")
        self.assertEqual(displayed.metadata["frame_index"], 1)
        self.assertEqual(displayed.data_generation, self.data.list_sources()[0].data_generation)
        self.assertEqual(displayed.metadata["axes_roles"], ["X", "Y", "E"])

        page_raw = self.data.capture_view_data(view_id="v1", scope="page_raw")
        self.assertEqual(page_raw.scope, DataScope.PAGE_RAW)
        self.assertEqual(page_raw.kind, DataKind.VOLUME_3D)
        np.testing.assert_array_equal(page_raw.array, data[..., 1])
        self.assertFalse(page_raw.e_flipped)
        self.assertFalse(page_raw.z_rotated)
        self.assertEqual(page_raw.rotation_deg, 0.0)
        self.assertFalse(page_raw.axes[2].is_flipped_display)
        self.assertEqual(page_raw.frame_index, 1)
        self.assertTrue(page_raw.metadata["display_mapping_stripped"])
        self.assert_read_only(page_raw.array)

        raw = self.data.capture_view_data(view_id="v1", scope="source_raw")
        self.assertEqual(raw.scope, DataScope.SOURCE_RAW)
        self.assertEqual(raw.kind, DataKind.VOLUME_4D)
        self.assertTrue(raw.is_full_frame_sequence)
        self.assertEqual(tuple(raw.array.shape), data.shape)
        np.testing.assert_array_equal(raw.array, data)
        self.assert_read_only(raw.array)
        self.assertIsNotNone(raw.block_source)
        self.assertEqual(raw.scan.frame_count, 3)
        self.assertEqual(raw.metadata["scan_type"], "time")
        self.assertEqual(raw.metadata["block_axes"], ["X", "Y", "E"])
        self.assertTrue(raw.metadata["scan_axis_never_chunked"])
        # Explicit distinction: displayed frame is 3D, raw full sequence is 4D.
        self.assertNotEqual(displayed.array.shape, raw.array.shape)
        np.testing.assert_array_equal(raw.array[..., 1], displayed.array)


    def test_time_interval_sum_and_default_frame(self):
        self.data.bind_view("v-default", source_id=self.source_id, page_id="p-default")
        default = self.data.capture_view_data(view_id="v-default", scope="displayed_current")
        self.assertEqual(default.kind, DataKind.VOLUME_3D)
        self.assertEqual(default.frame_index, 0)
        np.testing.assert_array_equal(default.array, self.fixture["data"][..., 0])
        self.assertTrue(default.metadata["default_frame"])
        self.assert_read_only(default.array)

        self.data.bind_view(
            "v-interval",
            source_id=self.source_id,
            page_id="p-interval",
            display_state={"time_range": (0, 2), "e_flipped": True},
        )
        interval = self.data.capture_view_data(view_id="v-interval", scope="displayed_current")
        expected = np.sum(self.fixture["data"][..., 0:3], axis=3, dtype=np.float32)
        np.testing.assert_array_equal(interval.array, expected)
        self.assertEqual(interval.kind, DataKind.VOLUME_3D)
        self.assertIsNone(interval.frame_index)
        self.assertEqual(interval.time_interval, (-5.0, 8.0))
        self.assertEqual(interval.metadata["aggregation"], "time_interval_sum")
        self.assertEqual(interval.metadata["time_range"], [0, 2])
        self.assertTrue(interval.e_flipped)
        self.assert_read_only(interval.array)

        interval_raw = self.data.capture_view_data(view_id="v-interval", scope="page_raw")
        np.testing.assert_array_equal(interval_raw.array, expected)
        self.assertEqual(interval_raw.time_interval, (-5.0, 8.0))
        self.assertFalse(interval_raw.e_flipped)
        self.assertFalse(interval_raw.axes[2].is_flipped_display)

        raw = self.data.capture_view_data(view_id="v-interval", scope="source_raw")
        np.testing.assert_array_equal(
            np.sum(raw.array[..., 0:3], axis=3, dtype=np.float32), interval.array
        )

    def test_slice_crop_mask_and_display_mapping_split(self):
        data = self.fixture["data"]
        state = {
            "frame_index": 0,
            "slice_axis": "E",
            "slice_index": 1,
            "crop_bounds": [1, 2, 0, 1, 0, 4],
            "e_flipped": True,
            "z_rotated": True,
            "rotation_deg": 30.0,
            "applied_ops": ["crop"],
        }
        self.data.bind_view("v-slice", source_id=self.source_id, page_id="p-slice", display_state=state)
        snap = self.data.capture_view_data(view_id="v-slice", scope="displayed_current")
        self.assertEqual(snap.kind, DataKind.MAP_2D)
        self.assertEqual(snap.array.shape, (2, 2))
        np.testing.assert_array_equal(snap.array, data[1:3, 0:2, 1, 0])
        self.assertEqual([axis.role for axis in snap.axes], ["X", "Y"])
        np.testing.assert_array_equal(snap.axes[0].values, self.fixture["kx"][1:3])
        np.testing.assert_array_equal(snap.axes[1].values, self.fixture["ky"][0:2])
        self.assertEqual(snap.metadata["slice"], {"axis": "E", "index": 1})
        self.assertEqual(snap.metadata["crop_bounds"], [1, 2, 0, 1, 0, 4])
        self.assertEqual(snap.rotation_deg, 30.0)
        self.assertTrue(snap.z_rotated)
        self.assertEqual(snap.metadata["applied_ops"], ["crop"])
        self.assert_read_only(snap.array)

        self.data.bind_view(
            "v-x",
            source_id=self.source_id,
            page_id="p-x",
            display_state={
                "frame_index": 0,
                "slice_axis": "X",
                "slice_index": 2,
                "e_flipped": True,
                "rotation_deg": 45.0,
            },
        )
        along_x = self.data.capture_view_data(view_id="v-x", scope="displayed_current")
        self.assertEqual(along_x.kind, DataKind.MAP_2D)
        self.assertEqual([axis.role for axis in along_x.axes], ["Y", "E"])
        np.testing.assert_array_equal(along_x.array, data[2, :, :, 0])
        self.assertTrue(along_x.axes[1].is_flipped_display)
        self.assertEqual(along_x.rotation_deg, 45.0)

        raw_page = self.data.capture_view_data(view_id="v-x", scope="page_raw")
        np.testing.assert_array_equal(raw_page.array, data[2, :, :, 0])
        self.assertFalse(raw_page.axes[1].is_flipped_display)
        self.assertFalse(raw_page.e_flipped)
        self.assertEqual(raw_page.rotation_deg, 0.0)
        self.assert_read_only(raw_page.array)

        mask = np.ones((2, 2), dtype=bool)
        mask[0, 0] = False
        self.data.bind_view(
            "v-mask",
            source_id=self.source_id,
            page_id="p-mask",
            display_state={
                "frame_index": 0,
                "slice_axis": "E",
                "slice_index": 1,
                "crop_bounds": [1, 2, 0, 1, 0, 4],
                "mask": mask,
            },
        )
        masked = self.data.capture_view_data(view_id="v-mask", scope="page_raw")
        np.testing.assert_array_equal(masked.mask, mask)
        self.assert_read_only(masked.mask)

    def test_invalid_display_state_and_lookup_errors(self):
        self.data.bind_view("v-bad", source_id=self.source_id, page_id="p-bad")
        with self.assertRaises(ContractError) as ctx:
            self.data.capture_view_data(view_id="v-bad", scope="bogus")
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)
        with self.assertRaises(ContractError) as ctx:
            self.data.capture_view_data(view_id="no-such-view", scope="displayed_current")
        self.assertIs(ctx.exception.code, ErrorCode.VIEW_NOT_FOUND)
        with self.assertRaises(ContractError) as ctx:
            self.data.capture_view_data(page_id="no-such-page", scope="source_raw")
        self.assertIs(ctx.exception.code, ErrorCode.PAGE_NOT_FOUND)

        bad_states = [
            {"frame_index": 1, "time_range": (0, 1)},
            {"frame_index": 99},
            {"time_range": (0, 9)},
            {"slice_axis": "Q", "slice_index": 0},
            {"slice_axis": "E"},
            {"slice_index": 1},
            {"slice_axis": "E", "slice_index": 99},
            {"crop_bounds": [0, 1, 0, 1]},
            {"crop_bounds": [0, 99, 0, 1, 0, 4]},
            {"frame_index": 0, "slice_axis": "E", "slice_index": 1, "crop_bounds": [0, 3, 0, 2, 2, 4]},
            {"frame_index": 0, "rotation_deg": "fast"},
            {"frame_index": 0, "mask": np.ones((3, 3), dtype=bool)},
        ]
        for state in bad_states:
            with self.subTest(state=state):
                self.data.update_display_state("v-bad", {"frame_index": None, "time_range": None, "slice_axis": None, "slice_index": None, "crop_bounds": None, "rotation_deg": 0.0, "mask": None, "slice_info": None})
                self.data.update_display_state("v-bad", state)
                with self.assertRaises(ContractError) as ctx:
                    self.data.capture_view_data(view_id="v-bad", scope="displayed_current")
                self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

        static_path = self.root / "static.npz"
        support.write_3d_npz(static_path)
        static_id = self.load(static_path)
        self.data.bind_view(
            "v-static",
            source_id=static_id,
            page_id="p-static",
            display_state={"time_range": (0, 0)},
        )
        with self.assertRaises(ContractError) as ctx:
            self.data.capture_view_data(view_id="v-static", scope="displayed_current")
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)
        self.data.bind_view(
            "v-static-ok",
            source_id=static_id,
            page_id="p-static",
            display_state={"frame_index": 0},
        )
        snap = self.data.capture_view_data(view_id="v-static-ok", scope="displayed_current")
        self.assertEqual(snap.kind, DataKind.VOLUME_3D)
        self.assertIsNone(snap.frame_index)
        raw = self.data.capture_view_data(view_id="v-static-ok", scope="source_raw")
        self.assertEqual(raw.kind, DataKind.VOLUME_3D)
        self.assertFalse(raw.is_full_frame_sequence)
        self.assertEqual(raw.array.shape, (4, 3, 5))
        self.assertIsNotNone(raw.block_source)

        self.data.bind_view("v-reversed", source_id=self.source_id, page_id="p-reversed", display_state={"time_range": (2, 0)})
        reversed_interval = self.data.capture_view_data(view_id="v-reversed", scope="displayed_current")
        expected = np.sum(self.fixture["data"][..., 0:3], axis=3, dtype=np.float32)
        np.testing.assert_array_equal(reversed_interval.array, expected)
        self.assertEqual(reversed_interval.metadata["time_range"], [0, 2])
        self.assertEqual(reversed_interval.time_interval, (-5.0, 8.0))

        wrong_binding = self.data.bind_view("v-wrong-source", source_id="missing-source")
        self.assertFalse(wrong_binding.ok)
        self.assertEqual(wrong_binding.code, "source_not_found")

    def test_page_binding_alone_resolves_default_capture(self):
        self.data.bind_page(
            "p-only",
            source_id=self.source_id,
            display_state={"frame_index": 2, "z_rotated": True},
        )
        snap = self.data.capture_view_data(scope="displayed_current")
        self.assertEqual(snap.page_id, "p-only")
        self.assertEqual(snap.source_id, self.source_id)
        self.assertEqual(snap.frame_index, 2)
        self.assertTrue(snap.z_rotated)
        np.testing.assert_array_equal(snap.array, self.fixture["data"][..., 2])
        self.data.unbind_page("p-only")
        fallback = self.data.capture_view_data(scope="displayed_current")
        self.assertEqual(fallback.frame_index, 0)

    def test_capture_without_any_source_reports_input_unavailable(self):
        empty = DataService(derived_root=self.root / "empty-derived")
        self.addCleanup(empty.close)
        with self.assertRaises(ContractError) as ctx:
            empty.capture_view_data(scope="source_raw")
        self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)
        self.assertTrue(empty.health_check())

    def test_workspace_provider_resolution_for_active_view_and_page(self):
        class FakeWorkspace:
            def __init__(self, view, page):
                self._view = view
                self._page = page

            def list_views(self):
                return (self._view,)

            def active_view(self):
                return self._view

            def list_pages(self, source_id=None):
                return (self._page,)

            def get_page(self, page_id):
                return self._page if page_id == self._page.page_id else None

            def active_page(self):
                return self._page

        class WorkspacePlugin(BandScopePlugin):
            def __init__(self, service):
                self._service = service

            def activate(self, ctx):
                ctx.register_service(CORE_WORKSPACE, self._service, version="2.0")

        page = PageRecord(
            page_id="page-ws",
            source_id=self.source_id,
            parent_page_id=None,
            page_kind="builtin:home",
            owner_plugin_id="builtin.display_controls",
            title="主页",
            provenance={"source_id": self.source_id, "display_state": {"frame_index": 2}},
        )
        view = ViewRecord(
            view_id="view-ws",
            slot_index=0,
            view_state=ViewState.BOUND,
            page_id="page-ws",
            source_id=self.source_id,
            is_focused=True,
        )
        instance = self.harness.activate(
            WorkspacePlugin(FakeWorkspace(view, page)), plugin_id="fake.workspace", version="2.0.0"
        )
        self.addCleanup(instance.deactivate)
        snap = self.data.capture_view_data(scope="displayed_current")
        self.assertEqual(snap.view_id, "view-ws")
        self.assertEqual(snap.page_id, "page-ws")
        self.assertEqual(snap.source_id, self.source_id)
        self.assertEqual(snap.frame_index, 2)
        np.testing.assert_array_equal(snap.array, self.fixture["data"][..., 2])
        explicit = self.data.capture_view_data(view_id="view-ws", scope="page_raw")
        self.assertEqual(explicit.frame_index, 2)
        self.assertFalse(explicit.e_flipped)


class BlockReadingTests(_ServiceCase):
    def test_blocks_cover_axes_and_never_split_scan_axis(self):
        fixture = support.write_4d_npz(self.root / "scan.npz")
        self.load(self.root / "scan.npz")
        raw = self.data.capture_view_data(scope="source_raw")
        data = fixture["data"]  # (4, 3, 5, 3)

        blocks = raw.blocks("X", size=2)
        self.assertEqual(len(blocks), 2)
        self.assertEqual([(block.start, block.stop) for block in blocks], [(0, 1), (2, 3)])
        for block in blocks:
            self.assertEqual(block.axis, "X")
            np.testing.assert_array_equal(block.array, data[block.start:block.stop + 1])
            np.testing.assert_array_equal(block.coords, fixture["kx"][block.start:block.stop + 1])
            # The scan axis T is kept whole in every block.
            self.assertEqual(block.array.shape[3], 3)
            self.assertFalse(block.array.flags.writeable)
            self.assertFalse(block.coords.flags.writeable)

        overlap = raw.blocks("X", size=3, overlap=1)
        self.assertEqual([(block.start, block.stop) for block in overlap], [(0, 2), (2, 3)])
        np.testing.assert_array_equal(overlap[0].array, data[0:3])
        np.testing.assert_array_equal(overlap[1].array, data[2:4])
        self.assertEqual(list(iter(overlap))[1].start, 2)

        y_blocks = raw.blocks("Y", size=2)
        self.assertEqual([(block.start, block.stop) for block in y_blocks], [(0, 1), (2, 2)])
        self.assertEqual(y_blocks[0].array.shape, (4, 2, 5, 3))
        np.testing.assert_array_equal(y_blocks[0].array, data[:, 0:2])
        np.testing.assert_array_equal(y_blocks[1].array, data[:, 2:3])
        self.assertEqual(y_blocks[0].array.shape[3], 3)

        e_blocks = raw.blocks("E", size=4)
        self.assertEqual([(block.start, block.stop) for block in e_blocks], [(0, 3), (4, 4)])
        self.assertEqual(e_blocks[0].array.shape, (4, 3, 4, 3))
        np.testing.assert_array_equal(e_blocks[1].array, data[:, :, 4:5, :])

        for axis_name in ("T", "t", "delay", "time", "scan"):
            with self.assertRaises(ContractError) as ctx:
                raw.blocks(axis_name, size=1)
            self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)
        for args in (("X", 0), ("X", -1), ("X", 2, 2), ("X", 2, -1), ("Q", 2)):
            with self.assertRaises(ContractError) as ctx:
                raw.blocks(*args)
            self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

        token = CooperativeCancelToken()
        token.cancel()
        with self.assertRaises(TaskCancelledError):
            raw.blocks("X", size=2, cancel=token)
        token = CooperativeCancelToken()
        sequence = raw.blocks("X", size=1, cancel=token)
        iterator = iter(sequence)
        first = next(iterator)
        self.assertEqual((first.start, first.stop), (0, 0))
        token.cancel()
        with self.assertRaises(TaskCancelledError):
            next(iterator)

    def test_blocks_on_scoped_snapshot_is_unavailable_and_static_3d_supported(self):
        fixture = support.write_4d_npz(self.root / "scan.npz")
        self.load(self.root / "scan.npz")
        displayed = self.data.capture_view_data(scope="displayed_current")
        with self.assertRaises(ContractError) as ctx:
            displayed.blocks("X", size=2)
        self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)

        static = support.write_3d_npz(self.root / "static.npz")
        static_id = self.load(self.root / "static.npz")
        self.data.switch_source(static_id)
        raw = self.data.capture_view_data(scope="source_raw")
        self.assertEqual(raw.kind, DataKind.VOLUME_3D)
        blocks = raw.blocks("E", size=2)
        self.assertEqual([(block.start, block.stop) for block in blocks], [(0, 1), (2, 3), (4, 4)])
        np.testing.assert_array_equal(blocks[0].array, static["data"][:, :, 0:2])
        self.assertEqual(blocks[0].array.shape, (4, 3, 2))


class AxisTransactionTests(_ServiceCase):
    def setUp(self):
        super().setUp()
        self.fixture = support.write_4d_npz(self.root / "scan.npz")
        self.source_id = self.load(self.root / "scan.npz")
        self.original_data = self.fixture["data"]

    def swap_layout(self):
        return {
            "array_key": "sample",
            "original_shape": list(self.original_data.shape),
            "axis_roles": {"X": 1, "Y": 0, "E": 2, "T": 3},
            "role_order": ["X", "Y", "E", "T"],
            "coord_keys": {"X": "ky", "Y": "kx", "E": "E", "T": "time"},
            "coord_units": {"X": "Å⁻¹", "Y": "Å⁻¹", "E": "eV", "delay": "fs"},
            "scan_type": "time",
            "scan_name": "Delay",
        }

    def test_reassign_axes_swaps_roles_updates_generation_and_data(self):
        before = self.data.list_sources()[0]
        self.data.set_drawing_ratio(self.source_id, {"x": 2.0, "y": 1.5, "e": 0.5})
        receipt = self.data.reassign_axes(self.source_id, self.swap_layout())
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(receipt.source_id, self.source_id)
        after = self.data.list_sources()[0]
        self.assertNotEqual(after.data_generation, before.data_generation)
        self.assertFalse(self.data.is_generation_current(before.data_generation))
        self.assertTrue(self.data.is_generation_current(after.data_generation))
        self.assertEqual(after.shape, (3, 4, 5, 3))

        snapshot = self.data.capture_view_data(scope="source_raw")
        expected = np.transpose(self.original_data, (1, 0, 2, 3))
        np.testing.assert_array_equal(snapshot.array, expected)
        self.assertEqual(snapshot.data_generation, after.data_generation)
        axes = self.data.list_axes(self.source_id)
        self.assertEqual([axis.role for axis in axes], ["X", "Y", "E", "T"])
        np.testing.assert_array_equal(axes[0].values, self.fixture["ky"])
        np.testing.assert_array_equal(axes[1].values, self.fixture["kx"])
        self.assertEqual([axis.unit for axis in axes], ["Å⁻¹", "Å⁻¹", "eV", "fs"])
        self.assertEqual(self.data.drawing_ratio(self.source_id), DrawingRatio(2.0, 1.5, 0.5))

    def test_invalid_reassignment_rolls_back_without_mutation(self):
        before = self.data.list_sources()[0]
        bad_layouts = [
            {
                "array_key": "sample",
                "original_shape": list(self.original_data.shape),
                "axis_roles": {"X": 1, "Y": 1, "E": 2, "T": 3},
                "role_order": ["X", "Y", "E", "T"],
                "coord_keys": {"X": "ky", "Y": "kx", "E": "E", "T": "time"},
                "scan_type": "time",
            },
            {
                "array_key": "sample",
                "original_shape": list(self.original_data.shape),
                "axis_roles": {"X": 0, "Y": 1, "E": 2, "T": 3},
                "role_order": ["X", "Y", "E", "T"],
                "coord_keys": {"X": "missing", "Y": "ky", "E": "E", "T": "time"},
                "scan_type": "time",
            },
            {"not": "an assignment"},
            "bad",
        ]
        for layout in bad_layouts:
            with self.subTest(layout=layout):
                receipt = self.data.reassign_axes(self.source_id, layout)
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, "invalid_params")
                after = self.data.list_sources()[0]
                self.assertEqual(after.data_generation, before.data_generation)
                self.assertTrue(self.data.is_generation_current(before.data_generation))
                snapshot = self.data.capture_view_data(scope="source_raw")
                np.testing.assert_array_equal(snapshot.array, self.original_data)

    def test_reassign_as_new_source_and_reset_axes(self):
        before = self.data.list_sources()
        created = self.data.reassign_axes(self.source_id, self.swap_layout(), as_new_source=True)
        self.assertTrue(created.ok)
        self.assertNotEqual(created.source_id, self.source_id)
        sources = {record.source_id: record for record in self.data.list_sources()}
        self.assertEqual(len(sources), 2)
        self.assertEqual(self.data.active_source_id(), self.source_id)
        self.assertEqual(sources[self.source_id].data_generation, before[0].data_generation)
        self.assertTrue(self.data.is_generation_current(before[0].data_generation))
        self.assertTrue(self.data.capture_view_data(scope="source_raw").array.shape == self.original_data.shape)
        self.data.switch_source(created.source_id)
        swapped = self.data.capture_view_data(scope="source_raw")
        np.testing.assert_array_equal(
            swapped.array, np.transpose(self.original_data, (1, 0, 2, 3))
        )

        self.data.reassign_axes(self.source_id, self.swap_layout())
        reset = self.data.reset_axes(self.source_id)
        self.assertTrue(reset.ok, reset.message)
        self.data.switch_source(self.source_id)
        restored = self.data.capture_view_data(scope="source_raw")
        np.testing.assert_array_equal(restored.array, self.original_data)
        axes = self.data.list_axes(self.source_id)
        np.testing.assert_array_equal(axes[0].values, self.fixture["kx"])
        np.testing.assert_array_equal(axes[1].values, self.fixture["ky"])

    def test_reassignment_invalidates_running_compute_tasks(self):
        generation = self.data.list_sources()[0].data_generation
        started = threading.Event()

        def work(inputs, params, cancel, progress):
            started.set()
            for _ in range(300):
                if cancel.cancelled:
                    cancel.raise_if_cancelled()
                time.sleep(0.01)
            return "late"

        handle = self.compute.submit_task(
            work,
            inputs={"data": self.original_data},
            params={},
            title="waits",
            owner_plugin_id="test.plugin",
            data_generation=generation,
            timeout=10.0,
        )
        self.assertTrue(started.wait(3.0))
        self.assertTrue(self.data.reassign_axes(self.source_id, self.swap_layout()).ok)
        self.assertTrue(handle.wait(3.0))
        self.assertEqual(handle.state().value, "cancelled")
        self.assertEqual(handle.error_code, "data_generation_stale")
        with self.assertRaises(BandScopeError) as ctx:
            handle.result(timeout=1.0)
        self.assertIs(ctx.exception.code, ErrorCode.DATA_GENERATION_STALE)

        late_handle = self.compute.submit_task(
            lambda inputs, params, cancel, progress: "never",
            inputs={},
            params={},
            owner_plugin_id="test.plugin",
            data_generation=generation,
            timeout=5.0,
        )
        self.assertEqual(late_handle.state().value, "cancelled")
        self.assertEqual(late_handle.error_code, "data_generation_stale")
        with self.assertRaises(BandScopeError) as ctx:
            late_handle.result(timeout=1.0)
        self.assertIs(ctx.exception.code, ErrorCode.DATA_GENERATION_STALE)


class DrawingRatioTests(_ServiceCase):
    def test_drawing_ratio_management_and_validation(self):
        support.write_3d_npz(self.root / "plain.npz", units=False)
        source_id = self.load(self.root / "plain.npz")
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio())
        default = self.data.default_drawing_ratio(source_id)
        self.assertEqual(default.branch, "equal")
        self.assertEqual(set(default.lengths), {200.0})

        self.assertEqual(self.data.set_drawing_ratio(source_id, {"x": 2.0, "y": 1.5, "e": 0.5}).ok, True)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(2.0, 1.5, 0.5))
        self.assertTrue(self.data.set_drawing_ratio_axis(source_id, "E", 0.25).ok)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(2.0, 1.5, 0.25))
        self.assertTrue(self.data.set_drawing_ratio(source_id, DrawingRatio(1.25, 1.0, 2.0)).ok)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(1.25, 1.0, 2.0))

        for bad in ({"x": 0.0, "y": 1.0, "e": 1.0}, {"x": 1.0, "y": float("nan"), "e": 1.0}, {"x": 1e6, "y": 1.0, "e": 1.0}, "bad", (1.0, 2.0)):
            with self.subTest(bad=bad):
                receipt = self.data.set_drawing_ratio(source_id, bad)
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, "invalid_params")
                self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(1.25, 1.0, 2.0))
        # Mapping form follows DrawingRatio.from_mapping: omitted axes fall back to 1.0.
        self.assertTrue(self.data.set_drawing_ratio(source_id, {"x": 1.5}).ok)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio(1.5, 1.0, 1.0))
        bad_axis = self.data.set_drawing_ratio_axis(source_id, "Q", 1.0)
        self.assertFalse(bad_axis.ok)
        bad_value = self.data.set_drawing_ratio_axis(source_id, "X", -1.0)
        self.assertFalse(bad_value.ok)
        self.assertTrue(self.data.reset_drawing_ratio(source_id).ok)
        self.assertEqual(self.data.drawing_ratio(source_id), DrawingRatio())

    def test_default_ratio_uses_physical_units_when_present(self):
        support.write_3d_npz(self.root / "units.npz", units=True)
        source_id = self.load(self.root / "units.npz")
        default = self.data.default_drawing_ratio(source_id)
        self.assertIn(default.branch, ("same_unit", "pair_average", "equal"))
        self.assertEqual(max(default.lengths), 200.0)


class DerivedVolumeTests(_ServiceCase):
    def test_managed_root_and_explicit_override_keep_full_derived_data_after_close(self):
        locations = StoragePaths(self.root / "managed", self.root / "cache")
        self.addCleanup(locations.close)
        array = support.make_array((2, 2, 3, 3))
        result = NumericVolumeResult(volume=support.volume4d(array), title="定标")
        for override in (None, self.root / "custom"):
            with self.subTest(override=override):
                service = DataService(derived_root=override, storage=locations)
                self.addCleanup(service.close)
                receipt = service.register_derived_volume(result)
                self.assertTrue(receipt.ok, receipt.message)
                target = Path(receipt.file_path)
                self.assertEqual(target.parent, override or locations.data / "derived")
                provenance = service.source_provenance(receipt.source_id)
                self.assertEqual(provenance["reader_id"], "builtin.data:npz")
                service.close()
                self.assertTrue(target.is_file())
                with np.load(target) as saved:
                    np.testing.assert_array_equal(saved["sample"], array)
        self.assertFalse(locations.cache.exists())

    def test_derived_volume_is_saved_read_back_and_opened_independently(self):
        origin_path = self.root / "origin.npz"
        support.write_4d_npz(origin_path)
        origin = self.load(origin_path)
        origin_record = next(r for r in self.data.list_sources() if r.source_id == origin)
        origin_snapshot = self.data.capture_view_data(scope="source_raw")

        array = np.linspace(0.0, 6.0, 2 * 3 * 4, dtype=np.float32).reshape(2, 3, 4)
        array[0, 0, 0] = np.nan
        volume = support.volume3d(array, name="derived3d")
        result = NumericVolumeResult(
            volume=volume,
            title="Derived Test",
            provenance={
                "plugin_id": "test.plugin",
                "plugin_version": "1.2.3",
                "source_id": origin,
                "params": {"window": 3},
                "scan_points": [0.0, 1.5],
            },
        )
        receipt = self.data.register_derived_volume(result, activate=False)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(receipt.code, "ok")
        self.assertNotEqual(receipt.source_id, origin)
        self.assertTrue(Path(receipt.file_path).is_file())
        self.assertTrue(receipt.file_path.endswith(".npz"))
        self.assertEqual(self.data.active_source_id(), origin)

        records = {record.source_id: record for record in self.data.list_sources()}
        self.assertEqual(len(records), 2)
        self.assertNotEqual(records[receipt.source_id].data_generation, origin_record.data_generation)
        self.assertEqual(records[receipt.source_id].dims, ("X", "Y", "E"))
        self.assertEqual(records[receipt.source_id].shape, (2, 3, 4))

        self.data.switch_source(receipt.source_id)
        opened = self.data.capture_view_data(scope="source_raw")
        self.assertEqual(opened.kind, DataKind.VOLUME_3D)
        np.testing.assert_array_equal(opened.array, array)
        self.assertTrue(np.isnan(opened.array[0, 0, 0]))
        axes = self.data.list_axes(receipt.source_id)
        self.assertEqual([axis.unit for axis in axes], ["Å⁻¹", "Å⁻¹", "eV"])
        np.testing.assert_array_equal(axes[0].values, np.arange(2) * 1.5)
        np.testing.assert_array_equal(axes[1].values, np.arange(3) * -1.0 + 2.0)
        np.testing.assert_array_equal(axes[2].values, np.linspace(1.0, -1.0, 4))

        # Origin remains untouched.
        self.data.switch_source(origin)
        still = self.data.capture_view_data(scope="source_raw")
        np.testing.assert_array_equal(still.array, origin_snapshot.array)
        self.assertEqual(self.data.list_sources()[0].data_generation, origin_record.data_generation)

        again = self.data.register_derived_volume(result, activate=True)
        self.assertTrue(again.ok)
        self.assertNotEqual(again.file_path, receipt.file_path)
        self.assertTrue(Path(receipt.file_path).is_file())
        self.assertTrue(Path(again.file_path).is_file())
        self.assertEqual(Path(again.file_path).name, "Derived Test-2.npz")
        self.assertEqual(self.data.active_source_id(), again.source_id)

    def test_derived_4d_volume_preserves_scan_axis_label_unit_and_frames(self):
        origin_path = self.root / "origin.npz"
        support.write_4d_npz(origin_path)
        origin = self.load(origin_path)
        array = support.make_array((2, 2, 3, 3))
        volume = support.volume4d(
            array,
            scan_values=np.array([100.0, 200.0, 300.0]),
            scan_label="温度",
            scan_unit="K",
            name="derived4d",
        )
        result = NumericVolumeResult(volume=volume, title="Derived 4D", provenance={"source_id": origin})
        receipt = self.data.register_derived_volume(result)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertEqual(self.data.list_sources()[1].dims, ("X", "Y", "E", "T"))
        self.data.switch_source(receipt.source_id)
        raw = self.data.capture_view_data(scope="source_raw")
        self.assertEqual(raw.kind, DataKind.VOLUME_4D)
        self.assertTrue(raw.is_full_frame_sequence)
        np.testing.assert_array_equal(raw.array, array)
        scan = self.data.scan_axis(receipt.source_id)
        self.assertEqual(scan.label, "温度")
        self.assertEqual(scan.unit, "K")
        self.assertEqual(scan.frame_count, 3)
        np.testing.assert_array_equal(scan.values, np.array([100.0, 200.0, 300.0]))
        self.assertEqual(self.data.list_axes(receipt.source_id)[3].unit, "K")

    def test_invalid_derived_volumes_leave_no_file_and_no_source(self):
        support.write_3d_npz(self.root / "origin.npz")
        self.load(self.root / "origin.npz")
        derived_dir = self.root / "derived"

        good = support.volume3d(support.make_array((2, 3, 4)))
        not_result = {"volume": good, "title": "x"}
        receipt = self.data.register_derived_volume(not_result)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "invalid_params")

        shape_mismatch = support.volume3d(support.make_array((3, 3, 4)))
        shape_mismatch = type(shape_mismatch)(
            array=shape_mismatch.array,
            axes=(
                support.axis("X", [0.0, 1.0], "Å⁻¹", "Kx"),
                shape_mismatch.axes[1],
                shape_mismatch.axes[2],
            ),
            name="bad",
        )
        non_monotonic = support.volume3d(support.make_array((2, 3, 4)), e_values=[0.0, 1.0, 0.5, -1.0])
        non_finite = support.volume3d(support.make_array((2, 3, 4)))
        non_finite = type(non_finite)(
            array=non_finite.array,
            axes=(
                support.axis("X", [0.0, float("nan")], "Å⁻¹", "Kx"),
                non_finite.axes[1],
                non_finite.axes[2],
            ),
            name="nan",
        )
        wrong_roles = support.volume3d(support.make_array((2, 3, 4)))
        wrong_roles = type(wrong_roles)(
            array=wrong_roles.array,
            axes=(
                support.axis("X", [0.0, 1.0], "Å⁻¹", "Kx"),
                support.axis("X", [0.0, 1.0, 2.0], "Å⁻¹", "Kx"),
                support.axis("E", [0.0, 1.0, 2.0, 3.0], "eV", "E"),
            ),
            name="roles",
        )
        for bad in (shape_mismatch, non_monotonic, non_finite, wrong_roles):
            with self.subTest(name=bad.name):
                result = NumericVolumeResult(volume=bad, title="Bad")
                receipt = self.data.register_derived_volume(result)
                self.assertFalse(receipt.ok)
                self.assertEqual(receipt.code, "output_validation_failed")
        self.assertEqual(len(self.data.list_sources()), 1)
        self.assertEqual(_source_record_paths(derived_dir), [])

    def test_derived_root_must_be_a_directory(self):
        blocked = self.root / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        service = DataService(derived_root=blocked)
        self.addCleanup(service.close)
        result = NumericVolumeResult(
            volume=support.volume3d(support.make_array((2, 2, 2))), title="Blocked"
        )
        receipt = service.register_derived_volume(result)
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "output_validation_failed")
        self.assertEqual(len(service.list_sources()), 0)
        self.assertTrue(service.health_check())


if __name__ == "__main__":
    unittest.main()
