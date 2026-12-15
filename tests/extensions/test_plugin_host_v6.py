# -*- coding: utf-8 -*-
"""API 6 host tests: declarations, dispatch, validation, tasks and compatibility.

Every plugin package is built into a temporary directory from the synthetic
sources in tests/support/plugin_v6.py; no user registry or installed plugin is used.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.app_metadata import APP_VERSION
from bandscope.app.plugin_result_pages import normalize_curves, normalize_map
from bandscope.extensions.api import (
    ACTION_KIND_CURVE,
    ACTION_KIND_CURVES,
    ACTION_KIND_MAP2D,
    ACTION_KIND_VOLUME3D,
    ACTION_KIND_VOLUME4D,
    ActionDeclarationError,
    ActionParameter,
    AnalysisCurve1D,
    ERROR_INVALID_ACTION_ID,
    ERROR_INVALID_DECLARATION,
    ERROR_INVALID_PARAMS,
    ERROR_PLUGIN_NOT_LOADED,
    ERROR_STALE_INSTANCE,
    ERROR_TASK_BUSY,
    ERROR_UNDECLARED_CAPABILITY,
    ERROR_UNKNOWN_ACTION,
    ERROR_UNKNOWN_PLUGIN,
    ERROR_WRONG_INPUT_KIND,
    NumericAxis,
    NumericCurveSeries,
    NumericCurvesResult,
    NumericMap2D,
    NumericOutputError,
    NumericVolumeResult,
    NumericTaskError,
    NumericTaskHandle,
    PluginAction,
    PluginHostV6,
    PluginManifest,
    PluginRecord,
    action_parameters_digest,
    describe_numeric_result,
    format_action_id,
    parse_action_id,
    validate_action_declaration,
    validate_action_parameters,
    validate_numeric_output,
)
from bandscope.extensions.packaging import verify_archive
from bandscope.extensions.plugin_host import PluginSession
from bandscope.extensions.plugin_manager import PluginManager, install_package
from tests.support.plugin_v6 import (
    LEGACY_V2_ID,
    LEGACY_V3_ID,
    LEGACY_V5_ID,
    V6_ENTRY_SOURCE,
    V6_PLUGIN_ID,
    V6_PLUGIN_VERSION,
    api_v6_accepted,
    install_legacy_v2,
    install_legacy_v3,
    install_legacy_v5,
    install_v6,
)
from tests.support.plugins import (
    make_plugin_archive,
    manifest_payload,
    synthetic_source,
)


CURVE_X = np.array([-0.6, -0.2, 0.2, 0.6])
CURVE_Y = np.array([1.0, 2.0, 3.0, 4.0])
CURVES_X = np.array([0.0, 0.5, 1.0])
CURVES_Y = np.array([[1.0, 2.0, 3.0], [2.0, 4.0, 6.0]])
MAP_X = np.array([-1.0, 0.0, 1.0])
MAP_Y = np.array([2.0, 1.0, 0.0, -1.0])
MAP_DATA = np.arange(12.0).reshape(3, 4) + 1.0


def _simple_page(page_id, title, kind, params=None, scope="full"):
    return SimpleNamespace(
        page_id=page_id,
        title=title,
        page_kind=kind,
        data_scope_id=scope,
        params=dict(params or {}),
    )


class _WorkspaceStub:
    def __init__(self, specs):
        self.page_specs = {spec.page_id: spec for spec in specs}
        self.current = specs[0]

    def current_spec(self):
        return self.current

    def home_spec(self):
        return next(iter(self.page_specs.values()))

    def page_by_id(self, page_id):
        return self.page_specs.get(str(page_id))

    def set_current(self, page_id):
        self.current = self.page_specs[page_id]


class _SourceSessionStub:
    def __init__(self, session_id, alias, page_ids):
        self.session_id = session_id
        self.alias = alias
        self.page_ids = list(page_ids)
        self.home_page_id = page_ids[0] if page_ids else ""
        self.state = {}


class _SourceManagerStub:
    def __init__(self, pages):
        self.active_id = "src-1"
        self._sessions = {
            "src-1": _SourceSessionStub("src-1", "合成数据", pages),
        }
        self._owners = {page: "src-1" for page in pages}

    def get(self, session_id):
        return self._sessions.get(str(session_id))

    def is_active(self, session_id):
        return str(session_id) == self.active_id

    def is_closing(self, session_id):
        return False

    def owner_of(self, page_id):
        return self._owners.get(str(page_id))

    def session_for_page(self, page_id):
        owner = self.owner_of(page_id)
        return self.get(owner) if owner else None

    def session_ids(self):
        return list(self._sessions)

    def has_session(self, session_id):
        return str(session_id) in self._sessions


def make_stub_window():
    specs = [
        _simple_page("curve-page", "一维曲线页", "plugin_curve", {
            "base_curve": {
                "curve_kind": "plugin_curve",
                "title": "一维曲线页",
                "source_title": "一维曲线页",
                "label": "曲线",
                "xlabel": "Energy (eV)",
                "x_data": CURVE_X.tolist(),
                "y_data": CURVE_Y.tolist(),
            }
        }),
        _simple_page("curves-page", "曲线组页", "plugin_curves", {
            "curves": {
                "xlabel": "Energy (eV)",
                "ylabel": "强度（counts）",
                "series": [
                    {"label": "原曲线", "x_data": CURVES_X.tolist(), "y_data": CURVES_Y[0].tolist()},
                    {"label": "加倍曲线", "x_data": CURVES_X.tolist(), "y_data": CURVES_Y[1].tolist()},
                ],
            }
        }),
        _simple_page("map-page", "二维图页", "plugin_map", {
            "map": {
                "x": MAP_X.tolist(),
                "y": MAP_Y.tolist(),
                "data": MAP_DATA.tolist(),
                "xlabel": "动量 k (1/Å)",
                "ylabel": "能量 E (eV)",
                "value_label": "强度",
                "value_unit": "counts",
                "x_unit": "1/Å",
                "y_unit": "eV",
            }
        }),
        _simple_page("data-page", "二维结果", "axis_integral", {
            "data_scope_label": "完整数据",
        }),
    ]
    workspace = _WorkspaceStub(specs)
    workspace.set_current("data-page")
    created = []

    def add_page(page_kind, **kwargs):
        params = dict(kwargs.get("params") or {})
        if page_kind == "plugin_curves" and normalize_curves(params) is None:
            return None
        if page_kind == "plugin_map" and normalize_map(params) is None:
            return None
        page = SimpleNamespace(
            page_id=f"result-{len(created) + 1}",
            title=kwargs.get("title", ""),
            page_kind=page_kind,
            source_page_id=kwargs.get("source_page_id", ""),
            source_title=kwargs.get("source_title", ""),
            data_scope_id=kwargs.get("data_scope_id", "full"),
            params=params,
        )
        created.append(page)
        return page

    context = {
        "view": "2d",
        "data": np.arange(12.0).reshape(3, 4),
        "slice_info": {"axis": 0, "mode": "integral", "range": (0, 2)},
        "coords": {"X": np.array([0.0, 1.0, 2.0]), "Y": np.array([10.0, 20.0, 30.0, 40.0])},
        "plot_axes": {"x_key": "X", "y_key": "Y", "x_label": "kx", "y_label": "ky"},
        "plot_logical_bounds": {"x_low": 0, "x_up": 2, "y_low": 0, "y_up": 3},
    }
    window = SimpleNamespace(
        left_workspace=workspace,
        current_render_context=context,
        _render_exact_ready=True,
        shared_denoise_version=4,
        core=SimpleNamespace(
            coord_sources={"X": "file", "Y": "file"},
            coord_units={"X": "1/Å", "Y": "eV"},
            quantity_label="强度",
            quantity_unit="counts",
        ),
        timeline_bar=SimpleNamespace(slider_time=SimpleNamespace(value=lambda: 2)),
        _current_delay_text=lambda index: f"{index} fs",
        source_manager=_SourceManagerStub(["curve-page", "curves-page", "map-page", "data-page"]),
        _session_denoise_generation=lambda owner: 4,
        add_plugin_result_page=lambda **kwargs: add_page("plugin_curve", **kwargs),
        add_plugin_curves_page=lambda **kwargs: add_page("plugin_curves", **kwargs),
        add_plugin_map_page=lambda **kwargs: add_page("plugin_map", **kwargs),
        page_render=None,
        settings=None,
    )
    window.created_pages = created
    return window


class DeclarationTests(unittest.TestCase):
    def test_valid_declaration_is_normalized(self):
        declaration = validate_action_declaration({
            "action_id": "smooth_map",
            "inputs": ["map2d"],
            "params": [
                {"name": "gain", "type": "number", "unit": "a.u.", "default": 1.0,
                 "minimum": 0.0, "maximum": 5.0},
                {"name": "mode", "type": "choice", "choices": ["mean", "median"], "default": "mean"},
                {"name": "enabled", "type": "boolean", "default": True},
                {"name": "label", "type": "string", "default": "x"},
                {"name": "steps", "type": "integer", "default": 2, "min": 1, "max": 8},
            ],
            "output": "map2d",
            "side_effect": "creates_page",
            "title": "二维平滑",
        }, plugin_id="numeric_demo")
        self.assertEqual(declaration.action_id, "smooth_map")
        self.assertEqual(declaration.inputs, ("map2d",))
        self.assertEqual(declaration.output, "map2d")
        self.assertEqual(declaration.side_effect, "creates_page")
        self.assertEqual([p.name for p in declaration.params], ["gain", "mode", "enabled", "label", "steps"])
        self.assertEqual(declaration.params[0].to_mapping()["unit"], "a.u.")
        self.assertEqual(declaration.params[3].to_mapping()["default"], "x")
        self.assertEqual(format_action_id("numeric_demo", "smooth_map"), "plugin:numeric_demo:smooth_map")
        self.assertEqual(parse_action_id("plugin:numeric_demo:smooth_map"), ("numeric_demo", "smooth_map"))

    def test_invalid_declarations_are_rejected(self):
        base = {
            "action_id": "valid_name",
            "inputs": ["curve"],
            "params": [],
            "output": "curve",
            "side_effect": "creates_page",
        }
        bad_cases = [
            ({**base, "action_id": "Bad-Name"}, ERROR_INVALID_ACTION_ID),
            ({**base, "action_id": "bad:name"}, ERROR_INVALID_ACTION_ID),
            ({**base, "inputs": []}, ERROR_INVALID_DECLARATION),
            ({**base, "inputs": ["nope"]}, ERROR_INVALID_DECLARATION),
            ({**base, "output": "nope"}, ERROR_INVALID_DECLARATION),
            ({**base, "side_effect": "nope"}, ERROR_INVALID_DECLARATION),
            ({**base, "output": "volume3d", "side_effect": "creates_page"}, ERROR_INVALID_DECLARATION),
            ({**base, "output": "volume4d", "side_effect": "read_only"}, ERROR_INVALID_DECLARATION),
            ({**base, "output": "map2d", "side_effect": "writes_file"}, ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number", "default": 1.0},
                                  {"name": "gain", "type": "number", "default": 2.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "Gain", "type": "number", "default": 1.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "weird", "default": 1.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "mode", "type": "choice", "default": "a"}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "mode", "type": "string", "choices": ["a"], "default": "a"}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number", "default": "x"}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number", "default": 9.0,
                                  "minimum": 0.0, "maximum": 5.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number", "default": 1.0,
                                  "minimum": 5.0, "maximum": 1.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number", "required": True,
                                  "default": 1.0}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "gain", "type": "number"}]}, ERROR_INVALID_DECLARATION),
            ({**base, "params": [{"name": "flag", "type": "boolean", "default": 1}]},
             ERROR_INVALID_DECLARATION),
            ({**base, "unknown_field": 1}, ERROR_INVALID_DECLARATION),
        ]
        for declaration, expected in bad_cases:
            with self.subTest(declaration=declaration):
                with self.assertRaises(ActionDeclarationError) as context:
                    validate_action_declaration(declaration, plugin_id="numeric_demo")
                self.assertEqual(context.exception.code, expected)

    def test_action_id_format(self):
        for value in ("plugin:numeric_demo:shift_curve", "plugin:ab:a", "plugin:my-plugin:do_it_1"):
            plugin_id, action_id = parse_action_id(value)
            self.assertEqual(format_action_id(plugin_id, action_id), value)
        for value in ("numeric_demo:shift_curve", "plugin:numeric_demo:Bad", "plugin:NUMERIC:shift",
                      "plugin:n:s", "plugin:numeric_demo:shift:curve", "", None):
            with self.subTest(value=value):
                with self.assertRaises(Exception) as context:
                    parse_action_id(value)
                self.assertEqual(getattr(context.exception, "code", ""), ERROR_INVALID_ACTION_ID)

    def test_parameters_validate_defaults_unknown_range_type_and_choice(self):
        declaration = validate_action_declaration(PluginAction(
            action_id="demo",
            inputs=("curve",),
            params=(
                ActionParameter("gain", type="number", default=2.0, minimum=0.0, maximum=5.0),
                ActionParameter("mode", type="choice", choices=("a", "b"), default="a"),
                ActionParameter("required_value", type="integer", required=True),
            ),
            output="curve",
            side_effect="creates_page",
        ))
        resolved = validate_action_parameters(declaration, {"required_value": 3})
        self.assertEqual(resolved, {"gain": 2.0, "mode": "a", "required_value": 3})
        digest_one = action_parameters_digest(resolved)
        digest_two = action_parameters_digest(validate_action_parameters(
            declaration, {"gain": 2.0, "mode": "a", "required_value": 3}
        ))
        self.assertEqual(digest_one, digest_two)
        self.assertNotEqual(digest_one, action_parameters_digest({**resolved, "gain": 3.0}))
        cases = [
            ({}, "missing"),
            ({"required_value": 3, "extra": 1}, "unknown"),
            ({"required_value": 3, "gain": "x"}, "wrong_type"),
            ({"required_value": 3, "gain": 9}, "out_of_range"),
            ({"required_value": 3.5}, "wrong_type"),
            ({"required_value": 3, "mode": "c"}, "not_in_choices"),
            ({"required_value": True}, "wrong_type"),
        ]
        for params, reason in cases:
            with self.subTest(params=params):
                with self.assertRaises(Exception) as context:
                    validate_action_parameters(declaration, params)
                self.assertEqual(context.exception.code, ERROR_INVALID_PARAMS)
                if reason == "unknown":
                    self.assertIn("extra", context.exception.message)
                else:
                    self.assertEqual(context.exception.details.get("reason"), reason)
        with self.assertRaises(Exception) as context:
            validate_action_parameters(declaration, [] )
        self.assertEqual(context.exception.code, ERROR_INVALID_PARAMS)


class OutputValidationTests(unittest.TestCase):
    def test_valid_results_are_frozen_and_summarized(self):
        curve = validate_numeric_output(
            AnalysisCurve1D(x=CURVE_X, y=CURVE_Y, x_label="E", x_unit="eV", y_label="I", y_unit="a.u."),
            ACTION_KIND_CURVE,
        )
        self.assertFalse(curve.x.flags.writeable)
        summary = describe_numeric_result(ACTION_KIND_CURVE, curve)
        self.assertEqual(summary["kind"], "curve")
        self.assertEqual(summary["shape"], [4])
        self.assertEqual(summary["axes"][0]["role"], "x")
        self.assertEqual(summary["unit"], "a.u.")
        self.assertEqual(summary["finite"], 4)
        self.assertEqual(summary["total"], 4)

        curves = validate_numeric_output(
            NumericCurvesResult(
                x=CURVES_X,
                series=(NumericCurveSeries("a", CURVES_Y[0]), NumericCurveSeries("b", CURVES_Y[1])),
                x_label="E", x_unit="eV", y_label="I",
            ),
            ACTION_KIND_CURVES,
        )
        curves_summary = describe_numeric_result(ACTION_KIND_CURVES, curves)
        self.assertEqual(curves_summary["shape"], [2, 3])
        self.assertEqual(curves_summary["series_labels"], ["a", "b"])

        mapped = validate_numeric_output(
            NumericMap2D(x=MAP_X, y=MAP_Y, data=MAP_DATA, x_label="kx", x_unit="1/Å",
                         y_label="ky", y_unit="eV", value_label="强度", value_unit="counts"),
            ACTION_KIND_MAP2D,
        )
        self.assertFalse(mapped.data.flags.writeable)
        map_summary = describe_numeric_result(ACTION_KIND_MAP2D, mapped)
        self.assertEqual(map_summary["shape"], [3, 4])
        self.assertEqual([axis["role"] for axis in map_summary["axes"]], ["x", "y"])

        volume = validate_numeric_output(
            NumericVolumeResult(
                data=np.arange(4 * 5 * 3, dtype=float).reshape(4, 5, 3),
                axes=(
                    NumericAxis("X", np.linspace(-1, 1, 4), "kx", "1/Å"),
                    NumericAxis("Y", np.linspace(2, -2, 5), "ky", "1/Å"),
                    NumericAxis("E", np.linspace(1, -1, 3), "E", "eV"),
                ),
                label="过滤", unit="a.u.",
            ),
            ACTION_KIND_VOLUME3D,
        )
        self.assertEqual(volume.kind, "volume3d")
        volume_summary = describe_numeric_result(ACTION_KIND_VOLUME3D, volume)
        self.assertEqual(volume_summary["shape"], [4, 5, 3])
        self.assertEqual([axis["unit"] for axis in volume_summary["axes"]], ["1/Å", "1/Å", "eV"])

        four_d = validate_numeric_output(
            NumericVolumeResult(
                data=np.arange(4 * 5 * 3 * 2, dtype=float).reshape(4, 5, 3, 2),
                axes=(
                    NumericAxis("X", np.linspace(-1, 1, 4)),
                    NumericAxis("Y", np.linspace(2, -2, 5)),
                    NumericAxis("E", np.linspace(1, -1, 3)),
                    NumericAxis("T", np.array([-5.0, 3.0])),
                ),
                label="四维", unit="a.u.",
            ),
            ACTION_KIND_VOLUME4D,
        )
        self.assertEqual(four_d.kind, "volume4d")
        self.assertEqual(describe_numeric_result(ACTION_KIND_VOLUME4D, four_d)["shape"], [4, 5, 3, 2])

    def _map(self, *, x=None, y=None, data=None, value_label="强度", x_unit="1/Å"):
        return NumericMap2D(
            x=MAP_X if x is None else x,
            y=MAP_Y if y is None else y,
            data=MAP_DATA if data is None else data,
            x_label="kx", y_label="ky", x_unit=x_unit, y_unit="eV",
            value_label=value_label, value_unit="counts",
        )

    def test_output_gaps_have_specific_codes(self):
        cases = [
            (self._map(data=MAP_DATA.T), "output_wrong_shape"),
            (self._map(data=MAP_DATA[:-1]), "output_wrong_shape"),
            (self._map(x=np.array([-1.0, -1.0, 1.0])), "output_non_monotonic_coordinates"),
            (self._map(y=np.array([1.0, 2.0, 1.5, 0.0])), "output_non_monotonic_coordinates"),
            (self._map(data=np.where(MAP_DATA == 1.0, np.nan, MAP_DATA)), "output_non_finite_values"),
            (self._map(data=np.where(MAP_DATA == 1.0, np.inf, MAP_DATA)), "output_non_finite_values"),
            (self._map(x=np.array([-1.0, np.nan, 1.0])), "output_non_finite_coordinates"),
            (self._map(value_label=""), "output_invalid_label"),
            (self._map(x_unit=1), "output_invalid_unit"),
            ("not-a-map", "output_wrong_kind"),
        ]
        for output, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(NumericOutputError) as context:
                    validate_numeric_output(output, ACTION_KIND_MAP2D)
                self.assertEqual(context.exception.code, expected)

        # Curve gaps.
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(AnalysisCurve1D(x=CURVE_X, y=CURVE_Y[:-1]), ACTION_KIND_CURVE)
        self.assertEqual(context.exception.code, "output_wrong_shape")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                AnalysisCurve1D(x=CURVE_X, y=np.array([1.0, np.nan, 3.0, 4.0])), ACTION_KIND_CURVE
            )
        self.assertEqual(context.exception.code, "output_non_finite_values")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                AnalysisCurve1D(x=np.array([0.0, 1.0, 1.0, 2.0]), y=CURVE_Y), ACTION_KIND_CURVE
            )
        self.assertEqual(context.exception.code, "output_non_monotonic_coordinates")

        # Volume gaps.
        good_axes = (
            NumericAxis("X", np.linspace(-1, 1, 4)),
            NumericAxis("Y", np.linspace(2, -2, 5)),
            NumericAxis("E", np.linspace(1, -1, 3)),
        )
        volume = NumericVolumeResult(data=np.zeros((4, 5, 3)), axes=good_axes, label="v", unit="a.u.")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(volume, ACTION_KIND_VOLUME4D)
        self.assertEqual(context.exception.code, "output_invalid_axes")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                NumericVolumeResult(
                    data=np.zeros((4, 5, 3)),
                    axes=(good_axes[0], good_axes[1], NumericAxis("Z", np.linspace(0, 1, 3))),
                    label="v",
                ),
                ACTION_KIND_VOLUME3D,
            )
        self.assertEqual(context.exception.code, "output_invalid_axes")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                NumericVolumeResult(data=np.zeros((4, 5, 2)), axes=good_axes, label="v"),
                ACTION_KIND_VOLUME3D,
            )
        self.assertEqual(context.exception.code, "output_wrong_shape")
        bad_data = np.zeros((4, 5, 3))
        bad_data[0, 0, 0] = np.inf
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                NumericVolumeResult(data=bad_data, axes=good_axes, label="v"), ACTION_KIND_VOLUME3D
            )
        self.assertEqual(context.exception.code, "output_non_finite_values")
        with self.assertRaises(NumericOutputError) as context:
            validate_numeric_output(
                NumericVolumeResult(
                    data=np.zeros((4, 5, 3)),
                    axes=(good_axes[0], good_axes[1], NumericAxis("E", np.array([1.0, 1.0, 0.0]))),
                    label="v",
                ),
                ACTION_KIND_VOLUME3D,
            )
        self.assertEqual(context.exception.code, "output_non_monotonic_coordinates")


class HostFacadeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name) / "extensions"
        install_v6(self.root)
        install_legacy_v5(self.root)
        install_legacy_v2(self.root)
        install_legacy_v3(self.root)
        self.manager = PluginManager(root=self.root)
        self.addCleanup(self.manager.shutdown)
        with api_v6_accepted():
            self.manager.startup()
        self.window = make_stub_window()
        self.session = PluginSession(self.window, manager=self.manager)
        self.addCleanup(self.session.shutdown)
        self.record = self.manager.record(V6_PLUGIN_ID)
        self.assertTrue(self.record.ready, self.record.load_error)

    def wait_for(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if predicate():
                return True
            time.sleep(0.005)
        QApplication.processEvents()
        return bool(predicate())

    def v6_bridge(self):
        bridge = self.session.host_for(V6_PLUGIN_ID)
        self.assertIsInstance(bridge, PluginHostV6)
        self.assertTrue(self.session._token_is_live(V6_PLUGIN_ID, bridge.instance_token))
        return bridge

    # -- 声明列表与描述 --------------------------------------------------
    def test_list_and_describe_actions_are_json_safe_and_loaded_only(self):
        actions = self.session.list_actions()
        self.assertEqual(len(actions), 12)
        ids = [item["action_id"] for item in actions]
        self.assertEqual(ids, sorted(ids))
        self.assertIn(f"plugin:{V6_PLUGIN_ID}:shift_curve", ids)
        shift = next(item for item in actions if item["action_id"] == f"plugin:{V6_PLUGIN_ID}:shift_curve")
        self.assertEqual(shift["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(shift["plugin_version"], V6_PLUGIN_VERSION)
        self.assertEqual(shift["input_kinds"], ["curve"])
        self.assertEqual(shift["output_kind"], "curve")
        self.assertEqual(shift["side_effect"], "creates_page")
        self.assertEqual([p["name"] for p in shift["parameters"]], ["offset", "scale", "method"])
        json.dumps(actions)
        for legacy in (LEGACY_V5_ID, LEGACY_V2_ID, LEGACY_V3_ID):
            self.assertFalse(any(item["plugin_id"] == legacy for item in actions))
        described = self.session.describe_action(f"plugin:{V6_PLUGIN_ID}:map_gain")
        self.assertTrue(described["ok"], described)
        self.assertEqual(described["action"]["output_kind"], "map2d")
        self.assertEqual(described["action"]["parameters"][0]["default"], 2.0)

    def test_describe_action_reports_specific_gaps(self):
        cases = [
            ("plugin:nope:do", ERROR_UNKNOWN_PLUGIN),
            (f"plugin:{LEGACY_V5_ID}:anything", ERROR_UNDECLARED_CAPABILITY),
            (f"plugin:{LEGACY_V3_ID}:anything", ERROR_UNDECLARED_CAPABILITY),
            (f"plugin:{V6_PLUGIN_ID}:not_declared", ERROR_UNKNOWN_ACTION),
            ("not-an-action-id", ERROR_INVALID_ACTION_ID),
            (f"plugin:{V6_PLUGIN_ID}:Bad", ERROR_INVALID_ACTION_ID),
        ]
        for action_id, expected in cases:
            with self.subTest(action_id=action_id):
                result = self.session.describe_action(action_id)
                self.assertFalse(result["ok"])
                self.assertEqual(result["code"], expected)
        manifest = PluginManifest.from_mapping(
            __import__("tests.support.plugins", fromlist=["manifest_payload"]).manifest_payload(
                "dormant_demo", api_version=6
            )
        )
        self.manager.records["dormant_demo"] = PluginRecord(
            plugin_id="dormant_demo", manifest=manifest, running=False, load_error="尚未加载"
        )
        self.addCleanup(self.manager.records.pop, "dormant_demo", None)
        result = self.session.describe_action("plugin:dormant_demo:anything")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], ERROR_PLUGIN_NOT_LOADED)

    def test_invalid_declaration_is_not_listed_or_dispatched(self):
        instance = self.record.instance
        original = instance.numeric_actions

        def broken_actions():
            return (
                PluginAction(
                    action_id="broken",
                    inputs=("not_a_kind",),
                    output="curve",
                    side_effect="creates_page",
                ),
                original()[0],
            )

        instance.numeric_actions = broken_actions
        self.addCleanup(setattr, instance, "numeric_actions", original)
        listed = self.session.list_actions()
        self.assertFalse(any(item["plugin_action_id"] == "broken" for item in listed))
        result = self.session.describe_action(f"plugin:{V6_PLUGIN_ID}:broken")
        self.assertFalse(result["ok"])
        self.assertEqual(result["code"], ERROR_INVALID_DECLARATION)
        receipt = self.session.run_action(f"plugin:{V6_PLUGIN_ID}:broken", "src-1", "curve-page", {})
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], ERROR_INVALID_DECLARATION)

    # -- 分派：一维、曲线组、二维 ---------------------------------------
    def test_curve_action_validates_and_registers_page_with_provenance(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:shift_curve"
        receipt = self.session.run_action(
            action_id, "src-1", "curve-page",
            {"offset": 2.0, "scale": 3.0},
            request_id="req-curve",
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["status"], "succeeded")
        self.assertEqual(receipt["request_id"], "req-curve")
        self.assertEqual(receipt["action_id"], action_id)
        self.assertEqual(receipt["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(receipt["plugin_version"], V6_PLUGIN_VERSION)
        self.assertTrue(receipt["task_id"])
        binding = receipt["binding"]
        self.assertEqual(binding["source_id"], "src-1")
        self.assertEqual(binding["page_id"], "curve-page")
        self.assertEqual(binding["input_kind"], "curve")
        self.assertEqual(binding["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(binding["plugin_version"], V6_PLUGIN_VERSION)
        self.assertEqual(binding["action_id"], action_id)
        self.assertTrue(binding["instance_token"])
        self.assertTrue(binding["snapshot_id"])
        provenance = receipt["provenance"]
        self.assertEqual(provenance["method"], "plugin_action")
        self.assertEqual(provenance["plugin_id"], V6_PLUGIN_ID)
        self.assertEqual(provenance["plugin_version"], V6_PLUGIN_VERSION)
        self.assertEqual(provenance["action_id"], action_id)
        self.assertEqual(provenance["source_id"], "src-1")
        self.assertEqual(provenance["page_id"], "curve-page")
        resolved = {"offset": 2.0, "scale": 3.0, "method": "add"}
        self.assertEqual(provenance["parameters"], resolved)
        self.assertEqual(provenance["parameters_digest"], action_parameters_digest(resolved))
        self.assertEqual(receipt["validation"]["kind"], "curve")
        self.assertEqual(receipt["validation"]["shape"], [4])
        self.assertEqual(receipt["validation"]["axes"][0]["unit"], "")
        self.assertEqual(receipt["validation"]["axes"][0]["label"], "Energy (eV)")
        self.assertTrue(receipt["result"]["registered"])
        self.assertEqual(receipt["result"]["kind"], "curve")
        self.assertEqual(receipt["result"]["page_id"], "result-1")
        self.assertEqual(len(self.window.created_pages), 1)
        created = self.window.created_pages[0]
        self.assertEqual(created.source_page_id, "curve-page")
        self.assertEqual(created.params["plugin_analysis"]["action_id"], action_id)
        self.assertEqual(created.params["plugin_analysis"]["parameters_digest"], provenance["parameters_digest"])
        expected_y = CURVE_Y * 3.0 + 2.0
        base = created.params["base_curve"]
        np.testing.assert_allclose(base["y_data"], expected_y)
        np.testing.assert_allclose(base["x_data"], CURVE_X)
        self.assertEqual(base["xlabel"], "Energy (eV)")
        # 原始页面参数不被改写。
        self.assertIn("base_curve", self.window.left_workspace.page_by_id("curve-page").params)
        json.dumps(receipt)

    def test_curve_group_action_registers_shared_x_series(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:curve_group_average"
        receipt = self.session.run_action(
            action_id, "src-1", "curves-page", {"gain": 0.5}, request_id="req-curves"
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["validation"]["kind"], "curves")
        self.assertEqual(receipt["validation"]["series_labels"], ["原曲线", "加倍曲线", "mean"])
        created = self.window.created_pages[-1]
        self.assertEqual(created.page_kind, "plugin_curves")
        snapshot = normalize_curves(created.params)
        self.assertIsNotNone(snapshot)
        self.assertEqual([item["label"] for item in snapshot["series"]], ["原曲线", "加倍曲线", "mean"])
        np.testing.assert_allclose(snapshot["x"], CURVES_X)
        np.testing.assert_allclose(snapshot["series"][2]["y_data"], CURVES_Y.mean(axis=0) * 0.5)
        self.assertEqual(created.params["plugin_analysis"]["parameters_digest"],
                         receipt["provenance"]["parameters_digest"])
        self.assertEqual(receipt["result"]["page_kind"], "plugin_curves")

    def test_map_action_registers_map_and_respects_read_only_and_trial(self):
        action_id = f"plugin:{V6_PLUGIN_ID}:map_gain"
        receipt = self.session.run_action(action_id, "src-1", "map-page", {"gain": 3.5, "tag": "x"})
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["validation"]["kind"], "map2d")
        self.assertEqual(receipt["validation"]["shape"], [3, 4])
        self.assertEqual([axis["role"] for axis in receipt["validation"]["axes"]], ["x", "y"])
        created = self.window.created_pages[-1]
        self.assertEqual(created.page_kind, "plugin_map")
        snapshot = normalize_map(created.params)
        self.assertIsNotNone(snapshot)
        np.testing.assert_allclose(snapshot["data"], MAP_DATA * 3.5)
        np.testing.assert_allclose(snapshot["x"], MAP_X)
        np.testing.assert_allclose(snapshot["y"], MAP_Y)
        self.assertEqual(snapshot["value_label"], "Gained")
        self.assertEqual(snapshot["value_unit"], "counts")
        self.assertEqual(created.params["plugin_analysis"]["provenance"]["plugin_id"], V6_PLUGIN_ID)

        before = len(self.window.created_pages)
        read_only = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:read_only_map", "src-1", "map-page", {}
        )
        self.assertTrue(read_only["ok"], read_only)
        self.assertFalse(read_only["result"]["registered"])
        self.assertEqual(read_only["result"]["page_id"], "")
        self.assertEqual(len(self.window.created_pages), before)

        trial = self.session.run_action(
            action_id, "src-1", "map-page", {"gain": 2.0}, trial=True
        )
        self.assertTrue(trial["ok"], trial)
        self.assertTrue(trial["trial"])
        self.assertTrue(trial["result"]["trial"])
        self.assertFalse(trial["result"]["registered"])
        self.assertEqual(trial["result"]["page_id"], "")
        self.assertEqual(len(self.window.created_pages), before)
        self.assertEqual(trial["binding"]["page_id"], "map-page")
        self.assertEqual(trial["provenance"]["trial"], True)

    def test_source_page_mismatch_is_rejected_at_host_layer(self):
        manager = self.window.source_manager
        original = manager._owners.get("map-page")
        self.addCleanup(lambda: manager._owners.__setitem__("map-page", original))
        manager._owners["map-page"] = "src-other"
        receipt = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:map_gain", "src-1", "map-page", {"gain": 2.0}
        )
        self.assertFalse(receipt["ok"])
        self.assertEqual(receipt["code"], "input_unavailable")
        self.assertEqual(receipt.get("details", {}).get("reason"), "source_page_mismatch")
        bridge = self.v6_bridge()
        from bandscope.extensions.api import PluginActionError
        with self.assertRaises(PluginActionError) as context:
            bridge.capture_numeric_input("map2d", source_id="src-1", page_id="map-page")
        self.assertEqual(context.exception.code, "input_unavailable")
        self.assertEqual(context.exception.details.get("reason"), "source_page_mismatch")
        # The plugin's own panel fallback (no source/page pair) keeps working.
        manager._owners["map-page"] = "src-1"
        item = bridge.capture_numeric_input("map2d", page_id="map-page")
        self.assertEqual(item.source_id, "src-1")
        self.assertEqual(item.page_id, "map-page")

    # -- 错误码、参数与输入类型 -----------------------------------------
    def test_dispatch_gap_codes(self):
        cases = [
            ("plugin:missing_plugin:do", "src-1", "curve-page", {}, ERROR_UNKNOWN_PLUGIN),
            (f"plugin:{LEGACY_V5_ID}:do", "src-1", "curve-page", {}, ERROR_UNDECLARED_CAPABILITY),
            (f"plugin:{LEGACY_V2_ID}:do", "src-1", "curve-page", {}, ERROR_UNDECLARED_CAPABILITY),
            (f"plugin:{V6_PLUGIN_ID}:nope", "src-1", "curve-page", {}, ERROR_UNKNOWN_ACTION),
            ("bad id", "src-1", "curve-page", {}, ERROR_INVALID_ACTION_ID),
            (f"plugin:{V6_PLUGIN_ID}:map_gain", "src-1", "curve-page", {}, ERROR_WRONG_INPUT_KIND),
            (f"plugin:{V6_PLUGIN_ID}:shift_curve", "src-1", "map-page", {}, ERROR_WRONG_INPUT_KIND),
            (f"plugin:{V6_PLUGIN_ID}:shift_curve", "src-1", "curve-page", {"offset": 999}, ERROR_INVALID_PARAMS),
            (f"plugin:{V6_PLUGIN_ID}:shift_curve", "src-1", "curve-page", {"unknown": 1}, ERROR_INVALID_PARAMS),
            (f"plugin:{V6_PLUGIN_ID}:shift_curve", "src-1", "curve-page", {"offset": "bad"}, ERROR_INVALID_PARAMS),
            (f"plugin:{V6_PLUGIN_ID}:shift_curve", "src-1", "missing-page", {}, "input_unavailable"),
        ]
        for action_id, source_id, page_id, params, expected in cases:
            with self.subTest(action_id=action_id, page_id=page_id, params=params):
                receipt = self.session.run_action(action_id, source_id, page_id, params)
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["code"], expected)
        self.assertEqual(self.window.created_pages, [])

    def test_bad_outputs_are_rejected_with_specific_gaps_and_no_page(self):
        cases = [
            ("bad_shape_map", {}, "output_wrong_shape"),
            ("bad_coords_map", {}, "output_non_monotonic_coordinates"),
            ("bad_values_map", {"mode": "nan"}, "output_non_finite_values"),
            ("bad_values_map", {"mode": "inf"}, "output_non_finite_values"),
        ]
        for local_id, params, expected in cases:
            with self.subTest(local_id=local_id, expected=expected):
                receipt = self.session.run_action(
                    f"plugin:{V6_PLUGIN_ID}:{local_id}", "src-1", "map-page", params
                )
                self.assertFalse(receipt["ok"])
                self.assertEqual(receipt["code"], expected)
                self.assertEqual(receipt["status"], "failed")
                self.assertIn("validation", receipt)
                self.assertIsNone(receipt["validation"])
        self.assertEqual(self.window.created_pages, [])

    # -- 插件句柄：数值任务、进度、取消、超时、失效 ---------------------
    def test_plugin_host_bridge_is_v6_only_for_api6(self):
        bridge = self.v6_bridge()
        self.assertTrue(hasattr(bridge, "capture_numeric_input"))
        self.assertTrue(hasattr(bridge, "submit_numeric_task"))
        legacy = self.session.host_for(LEGACY_V5_ID)
        self.assertNotIsInstance(legacy, PluginHostV6)
        self.assertTrue(hasattr(legacy, "context"))
        self.assertTrue(hasattr(legacy, "request_refresh"))
        self.assertTrue(hasattr(legacy, "notify"))
        v3 = self.session.host_for(LEGACY_V3_ID)
        self.assertNotIsInstance(v3, PluginHostV6)
        self.assertTrue(hasattr(v3, "defaults"))
        self.assertTrue(hasattr(v3, "current_derived_page"))
        actions = self.session.integration_actions()
        self.assertIn((f"{LEGACY_V3_ID}:demo", "演示动作", 50.0), actions)

    def test_legacy_api2_analysis_still_works(self):
        self.window.left_workspace.set_current("data-page")
        legacy = self.session.host_for(LEGACY_V2_ID)
        self.assertNotIsInstance(legacy, PluginHostV6)
        snapshot = legacy.capture_analysis_input()
        self.assertEqual(snapshot.page_id, "data-page")
        handle = legacy.submit_analysis(
            snapshot,
            lambda snap, params, cancel: AnalysisCurve1D(
                x=snap.y, y=np.asarray(snap.data).sum(axis=0), x_label="E", x_unit="eV", title="旧版"
            ),
            title="旧版分析",
            params={"kind": "sum"},
        )
        self.assertIsNotNone(handle)
        self.assertTrue(self.wait_for(lambda: self.window.created_pages))
        created = self.window.created_pages[0]
        self.assertEqual(created.params["plugin_analysis"]["plugin_id"], LEGACY_V2_ID)
        np.testing.assert_allclose(created.params["base_curve"]["y_data"], np.arange(12.0).reshape(3, 4).sum(axis=0))

    def test_numeric_task_progress_future_and_result(self):
        bridge = self.v6_bridge()
        item = bridge.capture_numeric_input("curve", source_id="src-1", page_id="curve-page")
        self.assertEqual(item.kind, "curve")
        self.assertFalse(item.data.flags.writeable)
        self.assertEqual(item.source_id, "src-1")
        self.assertEqual(item.page_id, "curve-page")
        before = len(self.window.created_pages)
        handle = bridge.submit_numeric_task(
            "progress_curve",
            item,
            {"steps": 5, "sleep": 0.02, "cancel_check": True},
            title="进度任务",
            timeout=5.0,
        )
        self.assertIsInstance(handle, NumericTaskHandle)
        self.assertTrue(handle.task_id)
        self.assertEqual(handle.action_id, f"plugin:{V6_PLUGIN_ID}:progress_curve")
        observed = []
        deadline = time.monotonic() + 5.0
        while not handle.done() and time.monotonic() < deadline:
            QApplication.processEvents()
            observed.append(handle.progress)
            time.sleep(0.002)
        QApplication.processEvents()
        self.assertTrue(handle.done())
        self.assertEqual(handle.status, "succeeded")
        self.assertEqual(handle.progress, 1.0)
        self.assertTrue(observed)
        self.assertTrue(any(0.0 < value < 1.0 for value in observed) or handle.progress == 1.0)
        outcome = handle.result(timeout=1.0)
        self.assertTrue(outcome.ok)
        self.assertTrue(outcome.receipt["ok"])
        self.assertIsInstance(outcome.result, AnalysisCurve1D)
        np.testing.assert_allclose(outcome.result.y, CURVE_Y + 1.0)
        self.assertEqual(outcome.receipt["binding"]["page_id"], "curve-page")
        self.assertEqual(outcome.receipt["provenance"]["parameters_digest"],
                         action_parameters_digest({"steps": 5, "sleep": 0.02, "cancel_check": True}))
        status = self.session.numeric_task_status(handle)
        self.assertEqual(status["status"], "succeeded")
        self.assertTrue(status["done"])
        self.assertEqual(status["progress"], 1.0)
        self.assertEqual(len(self.window.created_pages), before + 1)

    def test_numeric_task_cancellation_discards_late_result(self):
        bridge = self.v6_bridge()
        item = bridge.capture_numeric_input("curve", source_id="src-1", page_id="curve-page")
        before = len(self.window.created_pages)
        handle = bridge.submit_numeric_task(
            "progress_curve",
            item,
            {"steps": 8, "sleep": 0.04, "cancel_check": False},
            title="取消任务",
            timeout=5.0,
        )
        deadline = time.monotonic() + 2.0
        while handle.progress < 0.2 and time.monotonic() < deadline and not handle.done():
            QApplication.processEvents()
            time.sleep(0.002)
        self.assertFalse(handle.done())
        self.assertTrue(bridge.cancel_numeric_task(handle))
        self.assertTrue(handle.cancelled)
        deadline = time.monotonic() + 3.0
        while not handle.done() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)
        self.assertTrue(handle.done())
        self.assertEqual(handle.status, "cancelled")
        self.assertEqual(handle.receipt["code"], "cancelled")
        self.assertFalse(handle.receipt["ok"])
        with self.assertRaises(NumericTaskError) as context:
            handle.result(timeout=0.1)
        self.assertEqual(context.exception.code, "cancelled")
        self.assertEqual(context.exception.status, "cancelled")
        # 给晚到的工作线程足够时间结束：结果必须被丢弃，不建页。
        end = time.monotonic() + 0.6
        while time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(self.window.created_pages), before)

    def test_numeric_task_timeout_discards_late_result(self):
        bridge = self.v6_bridge()
        item = bridge.capture_numeric_input("curve", source_id="src-1", page_id="curve-page")
        before = len(self.window.created_pages)
        handle = bridge.submit_numeric_task(
            "progress_curve",
            item,
            {"steps": 8, "sleep": 0.04, "cancel_check": False},
            title="超时任务",
            timeout=0.05,
        )
        deadline = time.monotonic() + 2.0
        while not handle.done() and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.002)
        self.assertTrue(handle.done())
        self.assertEqual(handle.status, "timeout")
        self.assertEqual(handle.receipt["code"], "timeout")
        self.assertEqual(handle.receipt["details"]["timeout"], 0.05)
        # 工作函数不检查取消，稍后才返回：迟到结果同样丢弃。
        end = time.monotonic() + 0.7
        while time.monotonic() < end:
            QApplication.processEvents()
            time.sleep(0.01)
        self.assertEqual(len(self.window.created_pages), before)
        self.assertTrue(self.wait_for(lambda: not self.session._numeric_runner.owner_active(
            bridge.instance_token
        ), timeout=2.0))

    def test_stale_instance_is_reported_and_old_bridge_is_sealed(self):
        old_bridge = self.v6_bridge()
        old_instance = self.record.instance
        new_instance = type(old_instance)()
        replacement = self.session.replace_instance(V6_PLUGIN_ID, new_instance)
        deadline = time.monotonic() + 2.0
        while replacement.state == "pending" and time.monotonic() < deadline:
            QApplication.processEvents()
            self.session.poll_replacements()
            time.sleep(0.005)
        self.assertEqual(replacement.state, "completed")
        with self.assertRaises(Exception) as context:
            old_bridge.capture_numeric_input("curve", page_id="curve-page")
        self.assertEqual(context.exception.code, ERROR_STALE_INSTANCE)
        with self.assertRaises(Exception) as context:
            old_bridge.submit_numeric_task("progress_curve", [], {})
        self.assertEqual(context.exception.code, ERROR_STALE_INSTANCE)
        self.assertFalse(old_bridge.cancel_numeric_task(None))
        fresh = self.v6_bridge()
        self.assertIsNot(fresh, old_bridge)
        receipt = self.session.run_action(
            f"plugin:{V6_PLUGIN_ID}:read_only_map", "src-1", "map-page", {}
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertNotEqual(receipt["binding"]["instance_token"], old_bridge.instance_token)

    def test_inflight_task_is_discarded_as_stale_when_instance_is_replaced(self):
        bridge = self.v6_bridge()
        item = bridge.capture_numeric_input("curve", source_id="src-1", page_id="curve-page")
        before = len(self.window.created_pages)
        handle = bridge.submit_numeric_task(
            "progress_curve",
            item,
            {"steps": 8, "sleep": 0.04, "cancel_check": False},
            title="将被替换",
            timeout=5.0,
        )
        deadline = time.monotonic() + 2.0
        while handle.progress < 0.2 and time.monotonic() < deadline and not handle.done():
            QApplication.processEvents()
            time.sleep(0.002)
        old_instance = self.record.instance
        replacement = self.session.replace_instance(V6_PLUGIN_ID, type(old_instance)())
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            self.session.poll_replacements()
            if replacement.state != "pending" and handle.done():
                break
            time.sleep(0.005)
        self.assertEqual(replacement.state, "completed")
        self.assertTrue(handle.done())
        self.assertEqual(handle.status, "failed")
        self.assertEqual(handle.receipt["code"], ERROR_STALE_INSTANCE)
        self.assertEqual(len(self.window.created_pages), before)
        with self.assertRaises(NumericTaskError) as context:
            handle.result(timeout=0.1)
        self.assertEqual(context.exception.code, ERROR_STALE_INSTANCE)



class ProductionApi6CompatibilityTests(unittest.TestCase):
    """API 6 must install, verify, load and expose V6 through the normal path with no shim."""

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.root = Path(self._temp.name) / "extensions"

    def test_api6_manifest_is_compatible_and_archive_passes_verification(self):
        manifest = PluginManifest.from_mapping(
            manifest_payload(
                "real_v6_demo", name="真实 API 6 插件", version="1.0.0",
                api_version=6, capabilities=["opacity_multiplier"],
            )
        )
        manifest.check_compatibility(APP_VERSION)
        self.assertEqual(manifest.api_version, 6)
        archive = make_plugin_archive(
            self.root / "staging" / "real_v6_demo.bsplugin",
            manifest=manifest_payload(
                "real_v6_demo", name="真实 API 6 插件", version="1.0.0",
                api_version=6, capabilities=["opacity_multiplier"],
            ),
            entry_source=V6_ENTRY_SOURCE,
        )
        verified = verify_archive(archive, app_version=APP_VERSION)
        self.assertEqual(verified.api_version, 6)
        outcome = install_package(archive, root=self.root, source=synthetic_source())
        self.assertEqual(outcome.manifest.api_version, 6)
        manager = PluginManager(root=self.root)
        self.addCleanup(manager.shutdown)
        manager.startup()
        record = manager.record("real_v6_demo")
        self.assertTrue(record.ready, record.load_error)
        self.assertEqual(record.manifest.api_version, 6)
        session = PluginSession(make_stub_window(), manager=manager)
        self.addCleanup(session.shutdown)
        bridge = session.host_for("real_v6_demo")
        self.assertIsInstance(bridge, PluginHostV6)
        actions = session.list_actions()
        self.assertIn("plugin:real_v6_demo:shift_curve", [item["action_id"] for item in actions])
        receipt = session.run_action(
            "plugin:real_v6_demo:read_only_map", "src-1", "map-page", {}
        )
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(receipt["plugin_id"], "real_v6_demo")

    def test_api6_rejected_reason_when_version_is_not_supported(self):
        # The production supported set now includes 6; 4 stays rejected as before.
        payload = manifest_payload("old_v4", api_version=4, capabilities=["opacity_multiplier"])
        manifest = PluginManifest.from_mapping(payload)
        with self.assertRaises(Exception) as context:
            manifest.check_compatibility(APP_VERSION)
        self.assertIn("4", str(context.exception))


if __name__ == "__main__":
    unittest.main()
