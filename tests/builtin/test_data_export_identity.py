"""检查读取身份、同页输入边界和定标事务，不依赖真实数据或窗口。"""
from __future__ import annotations

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from bandscope.builtin.data.service import DataService
from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import BandScopeError
from bandscope.contracts.services import PageRecord
from bandscope.core.data_scope import page_input_scope


class DataIdentityTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.path = self.root / "signal.npz"
        self.values = np.arange(60, dtype=np.float32).reshape(3, 4, 5)
        np.savez(self.path, data=self.values, kx=[-1., 0., 1.], ky=[0., 0.5, 1., 2.],
                 E=[1., 0.5, 0., -0.3, -1.], kx_unit=["Å⁻¹"], ky_unit=["Å⁻¹"], E_unit=["eV"])

    def service(self, **kwargs):
        data = DataService(derived_root=self.root / "derived", **kwargs)
        self.addCleanup(data.close)
        return data

    def test_reader_identity_is_frozen_and_version_checked_before_reuse_or_read(self):
        data = self.service()
        params = {"calibration": {"offset": 1}}
        opened = data.load_datasets(self.path, reader_params=params)
        self.assertTrue(opened["ok"], opened)
        sid, = opened["source_ids"]
        params["calibration"]["offset"] = 7
        opened["results"][0]["provenance"]["reader_params"]["calibration"]["offset"] = 8
        data.source_provenance(sid)["reader_params"]["calibration"]["offset"] = 9
        prov = data.source_provenance(sid)
        self.assertEqual(prov["reader_params"]["calibration"]["offset"], 1)
        self.assertEqual(data.reopen_source_from_provenance(prov).source_id, sid)
        for wrong in ({"reader_version": "99.0"}, {"dataset_key": "B"}, {"file_digest": "changed"}):
            with self.subTest(wrong=wrong):
                result = data.reopen_source_from_provenance(dict(prov, **wrong))
                self.assertFalse(result.ok, result)
                self.assertEqual(len(data.list_sources()), 1)
        legacy = dict(prov)
        legacy.pop("reader_version")
        reopened = data.reopen_source_from_provenance(legacy)
        self.assertTrue(reopened.ok, reopened)
        self.assertNotEqual(reopened.source_id, sid)
        self.assertEqual(data.active_source_id(), sid)

    def test_page_input_only_affects_the_requested_page_and_preserves_mask(self):
        pages = {}
        workspace = SimpleNamespace(get_page=pages.get)

        def compute(page, inputs, cancel):
            source = inputs.capture_view_data(page_id=page.page_id)
            self.assertEqual(source.kind, DataKind.VOLUME_3D)
            return DataSnapshot(DataScope.DISPLAYED_CURRENT, DataKind.VOLUME_3D, page.source_id,
                                source.array + 70, source.axes, source.data_generation,
                                page_id=page.page_id, mask=source.array > 12)

        provider = SimpleNamespace(page_kind="lab:derived", compute_render_model=compute)
        data = self.service(workspace_provider=lambda: workspace, page_types_provider=lambda: [provider],
                            data_proxy=lambda: data)
        sid = data.load_source(self.path).source_id
        for key in ("one", "two"):
            pages[key] = PageRecord(key, sid, None, "lab:derived", "lab", key)
        with page_input_scope("one"):
            np.testing.assert_array_equal(data.capture_view_data(page_id="one").array, self.values)
            other = data.capture_view_data(page_id="two")
            np.testing.assert_array_equal(other.array, self.values + 70)
            np.testing.assert_array_equal(other.mask, self.values > 12)
        snap = data.capture_view_data(page_id="one", scope="page_raw")
        np.testing.assert_array_equal(snap.array, self.values + 70)
        self.assertEqual(snap.scope, DataScope.PAGE_RAW)
        self.assertFalse(snap.mask.flags.writeable)
        provider.compute_render_model = lambda page, data, cancel: {"unsupported": True}
        with self.assertRaises(BandScopeError):
            data.capture_view_data(page_id="one")

    def test_source_transform_keeps_masks_in_the_same_frame_slice_and_crop(self):
        transform = SimpleNamespace(
            transform_id="lab:mask", matches=lambda sid, generation: True,
            transform=lambda snap: replace(snap, array=snap.array + 100, mask=snap.array != 27),
        )
        data = self.service(transforms_provider=lambda: [transform])
        sid = data.load_source(self.path).source_id
        data.bind_page("plane", source_id=sid, display_state={
            "slice_axis": "E", "slice_index": 2, "crop_bounds": [0, 1, 1, 3, 0, 4],
            "mask": [[True, True, True], [True, True, False]],
        })
        snap = data.capture_view_data(page_id="plane", scope="page_raw")
        np.testing.assert_allclose(snap.array, self.values[:2, 1:, 2] + 100)
        np.testing.assert_array_equal(snap.mask, [[True, True, True], [False, True, False]])
        self.assertEqual(snap.metadata["applied_transforms"], ["lab:mask"])
        transform.transform = lambda snap: replace(snap, array=snap.array[:1])
        with self.assertRaises(BandScopeError):
            data.capture_view_data(page_id="plane", scope="page_raw")
        raw = data.capture_view_data(page_id="plane", scope="source_raw", include_source_transforms=False)
        np.testing.assert_array_equal(raw.array, self.values)

    def test_calibration_checks_target_generation_and_prevents_reentrant_remap(self):
        pages = []
        calls = []
        workspace = SimpleNamespace(list_pages=lambda source_id: [p for p in pages if p.source_id == source_id])

        def execute(name, **kwargs):
            calls.append((name, kwargs))
            nested = data.apply_calibration(b, x=[10., 20., 30.])
            self.assertEqual(nested.code, "revision_conflict")
            return SimpleNamespace(ok=True, result={"ok": True})

        data = self.service(workspace_provider=lambda: workspace, command_executor=execute)
        a = data.load_source(self.path).source_id
        b = data.load_source(self.path, activate=False).source_id
        pages.extend([PageRecord("A", a, None, "lab:page", "lab", "A"),
                      PageRecord("B", b, None, "lab:page", "lab", "B")])
        generation = next(s.data_generation for s in data.list_sources() if s.source_id == b)
        e = np.array([2., 1., 0., -0.6, -2.])
        for bad in (True, generation + 0.1, "invalid"):
            refused = data.apply_calibration(b, e=e, expected_data_generation=bad)
            self.assertEqual(refused.code, "invalid_params")
        self.assertEqual(calls, [])
        submitted = data.apply_calibration(b, e=e, expected_data_generation=generation)
        self.assertTrue(submitted.ok, submitted)
        previous = e.copy()
        e[:] = 0.
        axis = data.list_axes(b)[2]
        np.testing.assert_allclose(axis.values, previous)
        self.assertEqual(axis.unit, "eV")
        self.assertEqual(data.active_source_id(), a)
        np.testing.assert_allclose(data.list_axes(a)[2].values, previous / 2)
        stale = data.apply_calibration(b, e=previous + 1., expected_data_generation=generation)
        self.assertEqual(stale.code, "revision_conflict")
        self.assertEqual(len(calls), 1)
        command, payload = calls[0]
        self.assertEqual(command, "builtin.crop_selection:remap_selections")
        self.assertEqual(payload["page_ids"], ["B"])
        for role in ("X", "Y", "E"):
            self.assertIn(role, payload["old_coords"])
            self.assertIn(role, payload["new_coords"])
        np.testing.assert_allclose(payload["new_coords"]["E"], previous)
        np.testing.assert_allclose(data.list_axes(b)[2].values, previous)
