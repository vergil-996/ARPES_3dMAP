# -*- coding: utf-8 -*-
"""EDC 瀑布页型（edc_waterfall:waterfall）：参数校验、序列化与导出载荷。"""
from __future__ import annotations

import io
import json
import unittest
from types import SimpleNamespace

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode
from plugins.edc_waterfall import edc
from plugins.edc_waterfall.entry import build_waterfall_input
from plugins.edc_waterfall.waterfall_page import WaterfallPageProvider


def make_page(params, title="EDC瀑布图"):
    return SimpleNamespace(
        page_id="w-1",
        source_id="source-1",
        page_kind="edc_waterfall:waterfall",
        title=title,
        provenance={"params": dict(params)},
    )


def valid_params():
    result = edc.compute_waterfall(
        edc.Input2D(
            plugin_id="edc_waterfall",
            source=edc.Source2D("edc_waterfall", "create", "p1", "axis_integral", 0, 1, 2, 1, data_generation=1),
            params={"k_step_mode": "manual", "k_step": 0.5},
            data=np.array([[1.0, 2.0], [0.0, 0.0], [2.0, 1.0]]),
            k_axis=edc.AxisView("Y", "ky", np.array([0.0, 0.5, 1.0]), "1/Å", "file"),
            e_axis=edc.AxisView("E", "E", np.array([-1.0, 1.0]), "eV", "file"),
            k_axis_full=edc.AxisView("Y", "ky", np.array([0.0, 0.5, 1.0]), "1/Å", "file"),
            e_axis_full=edc.AxisView("E", "E", np.array([-1.0, 1.0]), "eV", "file"),
            integrated_axis=edc.AxisView("X", "X", np.array([0.0, 1.0, 2.0]), "1/Å", "file"),
            data_generation=1,
        )
    )
    return edc.result_to_page_params(result)


class WaterfallPageTests(unittest.TestCase):
    def test_provider_declares_formats_and_metadata(self):
        provider = WaterfallPageProvider()
        self.assertEqual(provider.page_kind, "edc_waterfall:waterfall")
        self.assertFalse(provider.requires_source)
        self.assertEqual(provider.surface_kind, "custom_widget")
        self.assertEqual(tuple(provider.export_formats), ("npz", "json"))
        self.assertEqual(provider.plugin_version, "2.0.2")
        self.assertEqual(provider.page_schema_version, 1)

    def test_create_initial_params_validates_and_keeps_round_trip(self):
        provider = WaterfallPageProvider()
        params = valid_params()
        created = provider.create_initial_params({"params": params, "page_kind": "edc_waterfall:waterfall"}, None)
        serialized = provider.serialize_page(make_page(created))
        deserialized = provider.deserialize_page(serialized, 1)
        self.assertEqual(deserialized, serialized)
        with self.assertRaises(ValueError):
            provider.create_initial_params({"params": {"k": [1.0]}}, None)

    def test_serialize_strips_internal_keys_and_compute_render_model_uses_updates(self):
        provider = WaterfallPageProvider()
        params = valid_params()
        params["__bandscope_page_envelope__"] = {"envelope": {}}
        page = make_page(params)
        serialized = provider.serialize_page(page)
        self.assertNotIn("__bandscope_page_envelope__", serialized)
        model = provider.compute_render_model(page, None, None)
        self.assertEqual(model.curves.shape[0], len(serialized["k"]))
        updated = dict(params, offset_step=1.8)
        model2 = provider.compute_render_model(make_page(updated), None, None)
        self.assertEqual(model2.offset_step, 1.8)

    def test_export_payload_npz_and_json_and_unsupported(self):
        provider = WaterfallPageProvider()
        page = make_page(valid_params())
        npz = provider.export_payload(page, "npz", None)
        self.assertEqual(npz.format_id, "npz")
        self.assertTrue(npz.suggested_filename.endswith(".npz"))
        with np.load(io.BytesIO(npz.data)) as archive:
            self.assertIn("curves", archive.files)
            self.assertEqual(archive["raw_curves"].shape, archive["curves"].shape)
        js = provider.export_payload(page, "json", None)
        self.assertEqual(js.format_id, "json")
        payload = json.loads(js.text)
        self.assertEqual(payload["page_kind"], "edc_waterfall:waterfall")
        self.assertEqual(len(payload["k"]), 3)
        with self.assertRaises(ContractError) as ctx:
            provider.export_payload(page, "png", None)
        self.assertEqual(ctx.exception.code, ErrorCode.UNSUPPORTED_FORMAT)

    def test_build_input_from_snapshot_transposes_to_k_by_energy(self):
        k_values = np.array([-0.5, 0.0, 0.5])
        e_values = np.array([-1.0, 0.0, 1.0])
        array = np.arange(9, dtype=np.float64).reshape(3, 3)  # (nE, nk)
        snapshot = DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.MAP_2D,
            source_id="source-1",
            array=array,
            axes=(
                AxisSpec("Y", "ky", "1/Å", k_values, True, True),
                AxisSpec("E", "E", "eV", e_values, True, True),
            ),
            data_generation=3,
            page_id="slice-1",
            metadata={"axis_index": 0, "low": 0, "up": 2, "mid": 1, "aggregation": "single_volume"},
        )
        page = SimpleNamespace(
            page_id="slice-1",
            page_kind="builtin:axis_integral",
            source_id="source-1",
            title="X-Integral",
            provenance={"params": {"source_page_id": "home-1", "axis_index": 0, "low": 0, "up": 2, "mid": 1}},
        )
        input2d = build_waterfall_input(snapshot, page, None, {"k_step_mode": "manual", "k_step": 0.5})
        np.testing.assert_array_equal(input2d.data, array.T)
        self.assertEqual(input2d.data.shape, (3, 3))
        self.assertEqual(input2d.k_axis.label, "ky")
        self.assertEqual(input2d.e_axis.unit, "eV")
        result = edc.compute_waterfall(input2d)
        self.assertEqual(result.curves.shape, (3, 3))
        self.assertEqual(result.k_label, "ky")
        self.assertEqual(result.integrated_label, "X")
        self.assertEqual(result.ylabel, "Energy (eV)")

    def test_build_input_rejects_non_map_or_non_xy_integral(self):
        k_values = np.array([0.0, 1.0])
        e_values = np.array([0.0, 1.0])
        page = SimpleNamespace(
            page_id="p", page_kind="builtin:home", source_id=None, title="t", provenance={"params": {"axis_index": 2}}
        )
        snapshot = DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.MAP_2D,
            source_id="",
            array=np.zeros((2, 2)),
            axes=(
                AxisSpec("X", "kx", "", k_values, True, True),
                AxisSpec("E", "E", "", e_values, True, True),
            ),
            data_generation=1,
        )
        with self.assertRaises(ValueError):
            build_waterfall_input(snapshot, page, None, {})
        with self.assertRaises(ValueError):
            build_waterfall_input(None, page, None, {})


if __name__ == "__main__":
    unittest.main()
