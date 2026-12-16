# -*- coding: utf-8 -*-
"""Result1DModel 纯契约：零 Qt、零主窗口。"""
import json
import subprocess
import sys
import unittest
from types import SimpleNamespace

import numpy as np

from bandscope.core.crop_model import apply_crop_regions
from bandscope.core.result_1d import (
    LAYOUT_CURVES,
    LAYOUT_INDEXED,
    LAYOUT_SINGLE,
    LAYOUT_UNSUPPORTED,
    Result1DPageDeclaration,
    ascending_xy,
    build_1d_data_export_payload,
    build_1d_publication_payload,
    build_result_1d_model,
    curves_export_layout,
    resolve_1d_axis_key,
    resolve_1d_xlabel,
    should_flip_1d_x,
)

#: 旧版共享表的等价声明（页型提供者 / 调用方声明在 2.0 侧提供）。
LEGACY_AXIS_KEYS = {"edc_curve": "E", "energy_dos": "E", "slice_dos": "delay"}


def _spec(page_kind, params=None, page_id="page", title="Page"):
    return SimpleNamespace(
        page_id=page_id, title=title, page_kind=page_kind, params=dict(params or {})
    )


def _curve(curve_id, x, y, **extra):
    curve = {
        "curve_kind": "edc_curve",
        "curve_id": curve_id,
        "title": curve_id,
        "source_title": "frozen source",
        "label": curve_id,
        "xlabel": "Energy (eV)",
        "x_data": list(x),
        "y_data": list(y),
        "palette_slot": 0,
        "is_base": False,
    }
    curve.update(extra)
    return curve


def _single_context(**extra):
    context = {
        "view": "1d",
        "x_data": np.asarray([0.0, -1.0, -2.0]),
        "y_data": np.asarray([1.0, np.nan, 3.0]),
        "title": "EDC",
        "xlabel": "Energy (eV)",
        "ylabel": "Intensity (a.u.)",
    }
    context.update(extra)
    return context


def _comparison_context(curves, **extra):
    context = {
        "view": "1d_comparison",
        "title": "EDC comparison",
        "xlabel": "Energy (eV)",
        "ylabel": "Intensity (a.u.)",
        "comparison_kind": "edc_curve",
        "x_match_policy": "per_curve",
        "curves": list(curves),
    }
    context.update(extra)
    return context


class AxisKeyTests(unittest.TestCase):
    def test_explicit_key_wins(self):
        self.assertEqual(
            resolve_1d_axis_key({"x_axis_key": "delay", "xlabel": "Energy (eV)"}),
            "delay",
        )

    def test_page_kinds_map_to_their_axis(self):
        declaration = Result1DPageDeclaration(source_axis_keys=LEGACY_AXIS_KEYS)
        for kind, expected in (("edc_curve", "E"), ("energy_dos", "E"), ("slice_dos", "delay")):
            with self.subTest(kind=kind):
                self.assertEqual(
                    resolve_1d_axis_key(
                        {"source_curve_kind": kind},
                        spec=_spec(kind),
                        declaration=declaration,
                    ),
                    expected,
                )

    def test_log_and_comparison_keep_source_kind(self):
        declaration = Result1DPageDeclaration(source_axis_keys=LEGACY_AXIS_KEYS)
        log_spec = _spec("log_curve", {"comparison_kind": "edc_curve"})
        self.assertEqual(
            resolve_1d_axis_key(
                {"comparison_kind": "log_curve"}, spec=log_spec, declaration=declaration
            ),
            "E",
        )
        self.assertEqual(
            resolve_1d_axis_key(
                {"comparison_kind": "slice_dos"},
                spec=_spec("curve_comparison_1d", {"comparison_kind": "slice_dos"}),
                declaration=declaration,
            ),
            "delay",
        )

    def test_label_semantics_only_as_fallback(self):
        self.assertEqual(resolve_1d_axis_key({"xlabel": "Energy (eV)"}), "E")
        self.assertEqual(resolve_1d_axis_key({"xlabel": "E"}), "E")
        self.assertEqual(resolve_1d_axis_key({"xlabel": "E (index)"}), "E")
        self.assertEqual(resolve_1d_axis_key({"xlabel": "Delay (ps)"}), "delay")
        self.assertEqual(resolve_1d_axis_key({"xlabel": "kx (Å⁻¹)"}), "X")
        self.assertEqual(resolve_1d_axis_key({"xlabel": "ky"}), "Y")
        self.assertIsNone(resolve_1d_axis_key({"xlabel": "Momentum transfer"}))


class XlabelTests(unittest.TestCase):
    def test_explicit_units_are_transcribed(self):
        self.assertEqual(
            resolve_1d_xlabel(
                "E", "Energy (eV)", coord_sources={"E": "file"}, coord_units={"E": "eV"}
            ),
            "E (eV)",
        )
        self.assertEqual(
            resolve_1d_xlabel(
                "delay",
                "Delay",
                coord_sources={"delay": "file"},
                coord_units={"delay": "ps"},
            ),
            "Delay (ps)",
        )

    def test_file_coordinates_without_unit_invent_nothing(self):
        self.assertEqual(
            resolve_1d_xlabel(
                "E", "Energy (eV)", coord_sources={"E": "file"}, coord_units={"E": None}
            ),
            "E",
        )

    def test_index_fallback_is_marked(self):
        self.assertEqual(
            resolve_1d_xlabel(
                "E", "Energy (eV)", coord_sources={"E": "index"}, coord_units={}
            ),
            "E (index)",
        )

    def test_time_axis_defaults_to_fs(self):
        assignment = SimpleNamespace(
            has_scan=True, is_time=True, display_scan_name="时间"
        )
        self.assertEqual(
            resolve_1d_xlabel(
                "delay",
                "Delay",
                coord_sources={"delay": "file"},
                coord_units={"delay": None},
                axis_assignment=assignment,
            ),
            "Delay (fs)",
        )

    def test_non_time_scan_axis_uses_its_own_name_and_no_fs(self):
        assignment = SimpleNamespace(
            has_scan=True, is_time=False, display_scan_name="温度"
        )
        self.assertEqual(
            resolve_1d_xlabel(
                "delay",
                "Delay",
                coord_sources={"delay": "file"},
                coord_units={"delay": None},
                axis_assignment=assignment,
            ),
            "温度",
        )
        self.assertEqual(
            resolve_1d_xlabel(
                "delay",
                "Delay",
                coord_sources={"delay": "file"},
                coord_units={"delay": "K"},
                axis_assignment=assignment,
            ),
            "温度 (K)",
        )

    def test_missing_coordinate_metadata_falls_back_to_raw_label(self):
        self.assertEqual(resolve_1d_xlabel("E", "Energy (eV)"), "Energy (eV)")
        self.assertEqual(
            resolve_1d_xlabel("E", "Energy (eV)", coord_sources={}), "Energy (eV)"
        )


class FlipTests(unittest.TestCase):
    def test_only_energy_axis_flips(self):
        self.assertTrue(should_flip_1d_x("E", display_e_flip=True))
        self.assertFalse(should_flip_1d_x("E", display_e_flip=False))
        self.assertFalse(should_flip_1d_x("delay", display_e_flip=True))
        self.assertFalse(should_flip_1d_x("X", display_e_flip=True))
        self.assertFalse(should_flip_1d_x(None, display_e_flip=True))

    def test_all_energy_pages_flip_consistently(self):
        cases = {
            "single edc": (_spec("edc_curve"), _single_context()),
            "multi edc": (
                _spec("curve_comparison_1d", {"comparison_kind": "edc_curve"}),
                _comparison_context(
                    [
                        _curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True),
                        _curve("b", [0.0, -1.0], [3.0, 4.0]),
                    ]
                ),
            ),
            "single edc log": (
                _spec("log_curve", {"comparison_kind": "edc_curve"}),
                {
                    "view": "1d",
                    "x_data": np.asarray([0.0, -1.0]),
                    "y_data": np.asarray([0.0, 0.3]),
                    "title": "log",
                    "xlabel": "Energy (eV)",
                },
            ),
            "multi edc log": (
                _spec("log_curve", {"comparison_kind": "edc_curve"}),
                _comparison_context(
                    [
                        _curve("a", [0.0, -1.0], [0.0, 0.3], is_base=True),
                        _curve("b", [0.0, -1.0], [0.5, 0.6]),
                    ],
                    comparison_kind="log_curve",
                ),
            ),
            "energy dos": (
                _spec("energy_dos"),
                {
                    "view": "1d",
                    "x_data": np.asarray([0.0, -1.0]),
                    "y_data": np.asarray([1.0, 2.0]),
                    "title": "DOS",
                    "xlabel": "Energy (eV)",
                },
            ),
        }
        for name, (spec, context) in cases.items():
            with self.subTest(page=name):
                model = build_result_1d_model(spec, context, display_e_flip=True)
                self.assertEqual(model.x_axis_key, "E")
                self.assertTrue(model.flip_x)

    def test_non_energy_pages_never_flip(self):
        slice_model = build_result_1d_model(
            _spec("slice_dos"),
            {
                "view": "1d",
                "x_data": np.asarray([0.0, 1.0]),
                "y_data": np.asarray([1.0, 2.0]),
                "title": "Slice DOS",
                "xlabel": "Delay (fs)",
            },
            display_e_flip=True,
        )
        self.assertFalse(slice_model.flip_x)

        plugin_model = build_result_1d_model(
            _spec("plugin_curve"),
            {
                "view": "1d",
                "x_data": np.asarray([-1.0, 1.0]),
                "y_data": np.asarray([1.0, 2.0]),
                "title": "Plugin",
                "xlabel": "kx (Å⁻¹)",
            },
            display_e_flip=True,
        )
        self.assertFalse(plugin_model.flip_x)


class AscendingTests(unittest.TestCase):
    def test_descending_energy_keeps_raw_order_for_export(self):
        spec = _spec("edc_curve")
        context = _single_context()
        model = build_result_1d_model(spec, context, display_e_flip=True)

        export_data, primary = build_1d_data_export_payload(model)
        self.assertEqual(primary, "E")
        np.testing.assert_array_equal(export_data["E"], [0.0, -1.0, -2.0])
        np.testing.assert_array_equal(export_data["intensity"][0], 1.0)
        self.assertTrue(np.isnan(export_data["intensity"][1]))

        payload = build_1d_publication_payload(model)
        np.testing.assert_array_equal(payload["curve"]["x"], [-2.0, -1.0, 0.0])
        np.testing.assert_array_equal(payload["curve"]["y"][[0, 2]], [3.0, 1.0])
        self.assertTrue(np.isnan(payload["curve"]["y"][1]))
        self.assertEqual(payload["flip_axis"], "x")

    def test_ascending_xy_is_a_paired_flip(self):
        x, y = ascending_xy([3.0, 2.0, 1.0], [10.0, 20.0, 30.0])
        np.testing.assert_array_equal(x, [1.0, 2.0, 3.0])
        np.testing.assert_array_equal(y, [30.0, 20.0, 10.0])
        x, y = ascending_xy([1.0, 2.0], [10.0, 20.0])
        np.testing.assert_array_equal(x, [1.0, 2.0])
        np.testing.assert_array_equal(y, [10.0, 20.0])


class ModelTests(unittest.TestCase):
    def test_all_six_page_kinds_build(self):
        contexts = {
            "edc_curve": _single_context(),
            "energy_dos": _single_context(title="Energy DOS"),
            "slice_dos": {
                "view": "1d",
                "x_data": np.asarray([0.0, 1.0]),
                "y_data": np.asarray([1.0, 2.0]),
                "title": "Slice DOS",
                "xlabel": "Delay (fs)",
            },
            "plugin_curve": {
                "view": "1d",
                "x_data": np.asarray([-1.0, 1.0]),
                "y_data": np.asarray([1.0, 2.0]),
                "title": "Plugin",
                "xlabel": "kx (Å⁻¹)",
            },
            "curve_comparison_1d": _comparison_context(
                [_curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True)]
            ),
            "log_curve": _comparison_context(
                [
                    _curve("a", [0.0, -1.0], [0.0, 0.3], is_base=True),
                    _curve("b", [0.0, -1.0], [0.5, 0.6]),
                ],
                comparison_kind="log_curve",
            ),
        }
        for page_kind, context in contexts.items():
            with self.subTest(page_kind=page_kind):
                params = (
                    {"comparison_kind": "edc_curve"}
                    if page_kind in {"curve_comparison_1d", "log_curve"}
                    else None
                )
                model = build_result_1d_model(_spec(page_kind, params), context)
                self.assertEqual(model.page_kind, page_kind)
                self.assertTrue(model.curves)
                json.dumps(model.to_summary_dict())

    def test_summary_dict_is_json_serializable(self):
        model = build_result_1d_model(_spec("edc_curve"), _single_context())
        summary = model.to_summary_dict()
        json.dumps(summary)
        self.assertEqual(summary["curves"][0]["point_count"], 3)
        self.assertEqual(summary["curves"][0]["finite_count"], 2)
        self.assertEqual(summary["curves"][0]["x_range"], [-2.0, 0.0])
        self.assertEqual(summary["curves"][0]["y_range"], [1.0, 3.0])

    def test_indexed_layout_keeps_frozen_metadata(self):
        spec = _spec(
            "curve_comparison_1d",
            {
                "comparison_kind": "edc_curve",
                "x_match_policy": "per_curve",
                "source_rotation_angle": -8.5,
                "source_scope_metadata": {"data_scope_id": np.asarray(["roi:frozen"])},
                "curve_metadata": [
                    {
                        "curve_id": "a",
                        "index_bounds": (0, 1, 2, 3, 4, 5),
                        "kx_range": (-0.3, 0.2),
                        "energy_range": (-1.0, 0.5),
                        "crop_rect": {"x_low": 0, "x_up": 1, "y_low": 2, "y_up": 3},
                    },
                    {"curve_id": "b", "index_bounds": (3, 4, 5, 6, 7, 9)},
                ],
            },
        )
        context = _comparison_context(
            [
                _curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True),
                _curve("b", [10.0, 20.0, 30.0], [4.0, 5.0, 6.0]),
            ]
        )
        declaration = Result1DPageDeclaration(
            source_axis_keys=LEGACY_AXIS_KEYS, layout_role="edc_comparison"
        )
        model = build_result_1d_model(spec, context, declaration=declaration)
        self.assertEqual(model.export_layout, LAYOUT_INDEXED)
        self.assertFalse(model.allow_tabular)

        export_data, primary = build_1d_data_export_payload(model)
        self.assertIsNone(primary)
        np.testing.assert_array_equal(export_data["E_1"], [0.0, -1.0])
        np.testing.assert_array_equal(export_data["intensity_2"], [4.0, 5.0, 6.0])
        np.testing.assert_array_equal(export_data["index_bounds_1"], [0, 1, 2, 3, 4, 5])
        np.testing.assert_array_equal(export_data["index_bounds_2"], [3, 4, 5, 6, 7, 9])
        np.testing.assert_allclose(export_data["kx_range_1"], [-0.3, 0.2])
        np.testing.assert_allclose(export_data["energy_range_1"], [-1.0, 0.5])
        np.testing.assert_array_equal(export_data["crop_rect_1"], [0, 1, 2, 3])
        np.testing.assert_allclose(export_data["source_rotation_angle"], [-8.5])
        self.assertEqual(str(export_data["data_scope_id"].reshape(-1)[0]), "roi:frozen")

    def test_curve_comparison_shared_edc_uses_curves_layout(self):
        curves = [
            _curve("a", [0.0, -1.0, -2.0], [1.0, 2.0, 3.0], is_base=True),
            _curve("b", [0.0, -1.0, -2.0], [3.0, 4.0, 5.0]),
        ]
        spec = _spec(
            "curve_comparison_1d",
            {"comparison_kind": "edc_curve", "x_match_policy": "shared"},
        )
        context = _comparison_context(curves, x_match_policy="shared")
        declaration = Result1DPageDeclaration(
            source_axis_keys=LEGACY_AXIS_KEYS, layout_role="edc_comparison"
        )
        model = build_result_1d_model(spec, context, declaration=declaration)
        self.assertEqual(model.source_curve_kind, "edc_curve")
        self.assertEqual(model.export_layout, LAYOUT_CURVES)
        self.assertTrue(model.exportable_data)
        self.assertTrue(model.allow_tabular)
        export_data, primary = build_1d_data_export_payload(model)
        self.assertEqual(primary, "E")
        np.testing.assert_array_equal(export_data["E"], [0.0, -1.0, -2.0])
        np.testing.assert_array_equal(export_data["curves"], [[1.0, 2.0, 3.0], [3.0, 4.0, 5.0]])
        # 上下文声明与模型布局同口径（通用导出器据此判断页面模型布局）。
        self.assertEqual(curves_export_layout(context), LAYOUT_CURVES)
        self.assertEqual(
            curves_export_layout(_comparison_context(curves, x_match_policy="per_curve")),
            LAYOUT_INDEXED,
        )

    def test_curve_comparison_shared_requires_identical_x(self):
        curves = [
            _curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True),
            _curve("b", [0.0, 1.0], [3.0, 4.0]),
        ]
        spec = _spec(
            "curve_comparison_1d",
            {"comparison_kind": "edc_curve", "x_match_policy": "shared"},
        )
        context = _comparison_context(curves, x_match_policy="shared")
        declaration = Result1DPageDeclaration(
            source_axis_keys=LEGACY_AXIS_KEYS, layout_role="edc_comparison"
        )
        model = build_result_1d_model(spec, context, declaration=declaration)
        self.assertEqual(model.export_layout, LAYOUT_UNSUPPORTED)
        self.assertFalse(model.exportable_data)
        self.assertEqual(curves_export_layout(context), LAYOUT_UNSUPPORTED)

    def test_curves_export_layout_matches_declared_page_roles(self):
        log_context = {
            "view": "1d_comparison",
            "comparison_kind": "builtin:edc_curve",
            "source_curve_kind": "builtin:edc_curve",
            "x_match_policy": "shared",
            "curves": [
                {"x_data": [0.0, 1.0], "y_data": [0.0, 0.3], "curve_kind": "builtin:log_curve"},
                {"x_data": [0.0, 1.0], "y_data": [0.5, 0.6], "curve_kind": "builtin:log_curve"},
            ],
        }
        self.assertEqual(curves_export_layout(log_context), LAYOUT_INDEXED)
        group_context = {
            "view": "1d_comparison",
            "curve_group": True,
            "curves": [
                {"x_data": [0.0, 1.0], "y_data": [1.0, 2.0], "label": "a"},
                {"x_data": [0.0, 1.0], "y_data": [3.0, 4.0], "label": "b"},
            ],
        }
        self.assertEqual(curves_export_layout(group_context), LAYOUT_CURVES)
        self.assertEqual(curves_export_layout({"view": "1d"}), LAYOUT_SINGLE)
        self.assertEqual(curves_export_layout({"view": "2d"}), LAYOUT_UNSUPPORTED)
    def test_coordinates_are_float64_and_index_metadata_stays_int32(self):
        spec = _spec("edc_curve", {"curve_metadata": [{"curve_id": "main"}]})
        context = _single_context(index_bounds=(1, 2, 3, 4, 5, 6))
        model = build_result_1d_model(spec, context)
        export_data, _ = build_1d_data_export_payload(model)
        self.assertEqual(export_data["E"].dtype, np.float64)
        self.assertEqual(export_data["intensity"].dtype, np.float64)
        self.assertEqual(export_data["index_bounds"].dtype, np.int32)

    def test_non_edc_overlay_comparison_stays_unexportable(self):
        spec = _spec("curve_comparison_1d", {"comparison_kind": "energy_dos"})
        context = _comparison_context(
            [_curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True)],
            comparison_kind="energy_dos",
            x_match_policy="shared",
        )
        model = build_result_1d_model(spec, context)
        self.assertEqual(model.export_layout, LAYOUT_UNSUPPORTED)
        self.assertFalse(model.exportable_data)
        with self.assertRaises(ValueError):
            build_1d_data_export_payload(model)

    def test_single_curve_non_edc_log_page_exports_log_values(self):
        spec = _spec("log_curve", {"comparison_kind": "energy_dos"})
        context = {
            "view": "1d",
            "x_data": np.asarray([0.0, -1.0]),
            "y_data": np.asarray([0.301, 0.602]),
            "title": "log10 - DOS",
            "xlabel": "Energy (eV)",
        }
        model = build_result_1d_model(spec, context)
        self.assertEqual(model.export_layout, LAYOUT_SINGLE)
        export_data, primary = build_1d_data_export_payload(model)
        self.assertEqual(primary, "E")
        np.testing.assert_allclose(export_data["intensity"], [0.301, 0.602])

    def test_cropped_and_erased_contexts_carry_ranges(self):
        base = _single_context(
            x_data=np.linspace(-2.0, 2.0, 41), y_data=np.linspace(0.0, 10.0, 41)
        )
        cropped = apply_crop_regions(
            base, [{"view": "1d", "axes": ["x", "y"], "bounds": (-1.0, 1.0, 0.0, 100.0)}]
        )
        model = build_result_1d_model(_spec("edc_curve"), cropped)
        export_data, _ = build_1d_data_export_payload(model)
        self.assertIn("crop_range", export_data)
        np.testing.assert_allclose(export_data["crop_range"], [-1.0, 1.0, 0.0, 100.0])
        self.assertTrue(np.all(export_data["E"] >= -1.0))
        self.assertTrue(np.all(export_data["E"] <= 1.0))

        erased = apply_crop_regions(
            base,
            [
                {
                    "view": "1d",
                    "axes": ["x", "y"],
                    "bounds": (-0.5, 0.5, -1.0, 100.0),
                    "operation": "erase",
                }
            ],
        )
        erased_model = build_result_1d_model(_spec("edc_curve"), erased)
        erased_data, _ = build_1d_data_export_payload(erased_model)
        self.assertIn("erase_range", erased_data)
        self.assertTrue(np.any(np.isnan(erased_data["intensity"])))
        payload = build_1d_publication_payload(erased_model)
        self.assertTrue(np.any(np.isnan(payload["curve"]["y"])))

    def test_publication_payload_shapes(self):
        single = build_1d_publication_payload(
            build_result_1d_model(_spec("edc_curve"), _single_context())
        )
        self.assertEqual(
            set(single), {"curve", "title", "xlabel", "ylabel", "flip_axis"}
        )
        self.assertIsNone(single["curve"]["label"])

        comparison = build_1d_publication_payload(
            build_result_1d_model(
                _spec("curve_comparison_1d", {"comparison_kind": "edc_curve"}),
                _comparison_context(
                    [
                        _curve("a", [0.0, -1.0], [1.0, 2.0], is_base=True),
                        _curve("b", [0.0, -1.0], [3.0, 4.0]),
                    ]
                ),
            )
        )
        self.assertEqual(
            set(comparison),
            {"curves", "title", "xlabel", "ylabel", "comparison_kind", "flip_axis"},
        )
        self.assertEqual(len(comparison["curves"]), 2)
        self.assertEqual(comparison["curves"][0]["label"], "a")

    def test_empty_curve_is_rejected_for_publication(self):
        model = build_result_1d_model(
            _spec("edc_curve"),
            {
                "view": "1d",
                "x_data": np.asarray([0.0, 1.0]),
                "y_data": np.asarray([np.nan, np.nan]),
                "title": "EDC",
                "xlabel": "Energy (eV)",
            },
        )
        with self.assertRaises(ValueError):
            build_1d_publication_payload(model)


class NoQtTests(unittest.TestCase):
    def test_model_module_does_not_import_qt_or_vtk(self):
        code = (
            "import sys; import bandscope.core.result_1d; "
            "assert 'PyQt5' not in sys.modules and 'vtk' not in sys.modules, "
            "sorted(m for m in sys.modules if m.startswith(('PyQt5','vtk')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
