# -*- coding: utf-8 -*-
"""Synthetic API 6 plugin and isolated helpers for host numeric-action tests.

Only temporary directories and synthetic arrays are used. The compatibility shim
wraps PluginManifest.check_compatibility to accept api_version 6 until compat.py
includes 6 in SUPPORTED_API_VERSIONS; once it does, the shim is a no-op.
"""
from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

from bandscope.extensions import compat
from bandscope.extensions.api import PluginManifest
from bandscope.extensions.plugin_manager import install_package
from tests.support.plugins import make_plugin_archive, manifest_payload, synthetic_source

V6_PLUGIN_ID = "numeric_demo"
V6_PLUGIN_VERSION = "1.0.0"
LEGACY_V5_ID = "legacy_v5_demo"
LEGACY_V2_ID = "legacy_v2_demo"
LEGACY_V3_ID = "legacy_v3_demo"


@contextlib.contextmanager
def api_v6_accepted():
    """Let compatibility checks accept API 6 while compat still lists {1,2,3,5}."""
    if 6 in compat.SUPPORTED_API_VERSIONS:
        yield
        return
    original = PluginManifest.check_compatibility

    def check(self, app_version, *, supported_apis=None, supported_capabilities=None):
        apis = set(supported_apis or compat.SUPPORTED_API_VERSIONS)
        apis.add(6)
        caps = (
            supported_capabilities
            if supported_capabilities is not None
            else compat.SUPPORTED_CAPABILITIES
        )
        return original(
            self,
            app_version,
            supported_apis=apis,
            supported_capabilities=caps,
        )

    with patch.object(PluginManifest, "check_compatibility", check):
        yield


V6_ENTRY_SOURCE = '''# -*- coding: utf-8 -*-
import time

import numpy as np

from bandscope.extensions.api import (
    ActionParameter,
    AnalysisCurve1D,
    NumericCurveSeries,
    NumericCurvesResult,
    NumericMap2D,
    NumericVolumeResult,
    Plugin,
    PluginAction,
)


def _axis_label(axis, fallback=""):
    label = str(axis.label or fallback or axis.role)
    unit = str(axis.unit or "")
    return f"{label} ({unit})" if unit else label


ACTIONS = (
    PluginAction(
        action_id="shift_curve",
        inputs=("curve",),
        params=(
            ActionParameter("offset", type="number", unit="a.u.", default=0.5, minimum=-5.0, maximum=5.0),
            ActionParameter("scale", type="number", default=1.0, minimum=-10.0, maximum=10.0),
            ActionParameter("method", type="choice", choices=("add", "subtract"), default="add"),
        ),
        output="curve",
        side_effect="creates_page",
        title="平移曲线",
        description="对一维曲线做线性缩放和偏移",
    ),
    PluginAction(
        action_id="curve_group_average",
        inputs=("curves",),
        params=(ActionParameter("gain", type="number", default=1.0, minimum=0.0, maximum=100.0),),
        output="curves",
        side_effect="creates_page",
        title="曲线组平均",
    ),
    PluginAction(
        action_id="map_gain",
        inputs=("map2d",),
        params=(
            ActionParameter("gain", type="number", default=2.0, minimum=0.0, maximum=100.0),
            ActionParameter("tag", type="string", default="demo"),
        ),
        output="map2d",
        side_effect="creates_page",
        title="二维增益",
    ),
    PluginAction(
        action_id="volume_filter",
        inputs=("volume3d",),
        params=(
            ActionParameter("scale", type="number", default=1.5, minimum=0.0, maximum=10.0),
            ActionParameter("bias", type="number", default=0.25, minimum=-5.0, maximum=5.0),
        ),
        output="volume3d",
        side_effect="writes_file",
        title="三维处理",
    ),
    PluginAction(
        action_id="volume4d_reference",
        inputs=("volume4d",),
        params=(ActionParameter("factor", type="number", default=1.0, minimum=-10.0, maximum=10.0),),
        output="volume4d",
        side_effect="writes_file",
        title="四维参考帧扣除",
    ),
    PluginAction(
        action_id="volume_filter_chunked",
        inputs=("volume3d",),
        params=(
            ActionParameter("scale", type="number", default=1.5, minimum=0.0, maximum=10.0),
            ActionParameter("bias", type="number", default=0.25, minimum=-5.0, maximum=5.0),
            ActionParameter("block_size", type="integer", default=2, minimum=1, maximum=64),
        ),
        output="volume3d",
        side_effect="writes_file",
        title="三维分块处理",
    ),
    PluginAction(
        action_id="volume4d_reference_chunked",
        inputs=("volume4d",),
        params=(
            ActionParameter("factor", type="number", default=1.0, minimum=-10.0, maximum=10.0),
            ActionParameter("block_size", type="integer", default=2, minimum=1, maximum=64),
        ),
        output="volume4d",
        side_effect="writes_file",
        title="四维参考帧分块处理",
    ),
    PluginAction(
        action_id="progress_curve",
        inputs=("curve",),
        params=(
            ActionParameter("steps", type="integer", default=4, minimum=1, maximum=50),
            ActionParameter("sleep", type="number", default=0.02, minimum=0.0, maximum=2.0),
            ActionParameter("cancel_check", type="boolean", default=True),
        ),
        output="curve",
        side_effect="creates_page",
        title="分步曲线",
    ),
    PluginAction(
        action_id="bad_shape_map",
        inputs=("map2d",),
        params=(),
        output="map2d",
        side_effect="creates_page",
        title="错误形状",
    ),
    PluginAction(
        action_id="bad_coords_map",
        inputs=("map2d",),
        params=(),
        output="map2d",
        side_effect="creates_page",
        title="非单调坐标",
    ),
    PluginAction(
        action_id="bad_values_map",
        inputs=("map2d",),
        params=(
            ActionParameter("mode", type="choice", choices=("nan", "inf"), default="nan"),
        ),
        output="map2d",
        side_effect="creates_page",
        title="非有限数值",
    ),
    PluginAction(
        action_id="read_only_map",
        inputs=("map2d",),
        params=(),
        output="map2d",
        side_effect="read_only",
        title="只读二维计算",
    ),
)


class Plugin(Plugin):
    def create_panel(self, host):
        return None

    def numeric_actions(self):
        return ACTIONS

    def compute_numeric_action(self, action_id, inputs, params, cancel, progress):
        handler = getattr(self, "_run_" + action_id, None)
        if handler is None:
            raise RuntimeError(f"unknown action: {action_id}")
        return handler(inputs[0], params, cancel, progress)

    def _run_shift_curve(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        axis = inp.axis("x")
        x = np.asarray(axis.values, dtype=np.float64)
        y = np.asarray(inp.data, dtype=np.float64) * float(params["scale"])
        if params["method"] == "add":
            y = y + float(params["offset"])
        else:
            y = y - float(params["offset"])
        progress(1.0, "done")
        return AnalysisCurve1D(
            x=x,
            y=y,
            x_label=axis.label or "E",
            x_unit=axis.unit or "",
            y_label="Shifted",
            y_unit="a.u.",
            title=str(inp.page_title or "曲线") + " shifted",
            params=dict(params),
        )

    def _run_curve_group_average(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        data = np.asarray(inp.data, dtype=np.float64)
        gain = float(params["gain"])
        series = [
            NumericCurveSeries(label=str(label), y=data[index].copy())
            for index, label in enumerate(inp.series_labels)
        ]
        series.append(NumericCurveSeries(label="mean", y=data.mean(axis=0) * gain))
        axis = inp.axis("x")
        progress(1.0, "done")
        return NumericCurvesResult(
            x=np.asarray(axis.values, dtype=np.float64),
            series=series,
            x_label=axis.label or "E",
            x_unit=axis.unit or "",
            y_label="Intensity",
            y_unit="a.u.",
            title="曲线组结果",
            params=dict(params),
        )

    def _run_map_gain(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        axis_x = inp.axis("x")
        axis_y = inp.axis("y")
        data = np.asarray(inp.data, dtype=np.float64) * float(params["gain"])
        progress(1.0, "done")
        return NumericMap2D(
            x=np.asarray(axis_x.values, dtype=np.float64),
            y=np.asarray(axis_y.values, dtype=np.float64),
            data=data,
            x_label=axis_x.label,
            x_unit=axis_x.unit,
            y_label=axis_y.label,
            y_unit=axis_y.unit,
            value_label="Gained",
            value_unit=inp.value_unit or "counts",
            title="二维结果",
            params=dict(params),
        )

    def _run_volume_filter(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        data = np.asarray(inp.data, dtype=np.float64) * float(params["scale"]) + float(params["bias"])
        progress(0.5, "filtered")
        return NumericVolumeResult(
            data=data,
            axes=tuple(inp.axes),
            label="Filtered",
            unit=inp.value_unit or "a.u.",
            name="过滤体",
            title=str(inp.page_title or "三维结果"),
            params=dict(params),
        )

    def _run_volume4d_reference(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        data = np.asarray(inp.data, dtype=np.float64)
        positions = list(inp.reference_positions) or [0]
        reference = data[..., positions].mean(axis=-1, keepdims=True)
        out = (data - reference) * float(params["factor"])
        progress(1.0, "done")
        return NumericVolumeResult(
            data=out,
            axes=tuple(inp.axes),
            label="Reference subtracted",
            unit=inp.value_unit or "a.u.",
            name="参考扣除体",
            title=str(inp.page_title or "四维结果"),
            params=dict(params),
        )

    def _run_volume_filter_chunked(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        scale = float(params["scale"])
        bias = float(params["bias"])
        block_size = int(params["block_size"])
        out = np.empty(inp.shape, dtype=np.float64)
        total = max(1, (int(inp.shape[0]) + block_size - 1) // block_size)
        for index, block in enumerate(inp.blocks("X", block_size, cancel=cancel)):
            progress((index + 1) / total, f"block {index + 1}/{total}")
            out[block.start : block.stop + 1, :, :] = (
                np.asarray(block.data, dtype=np.float64) * scale + bias
            )
        return NumericVolumeResult(
            data=out,
            axes=tuple(inp.axes),
            label="Chunked Filtered",
            unit=inp.value_unit or "a.u.",
            name="分块过滤体",
            title="分块三维结果",
            params=dict(params),
        )

    def _run_volume4d_reference_chunked(self, inp, params, cancel, progress):
        cancel.raise_if_cancelled()
        factor = float(params["factor"])
        block_size = int(params["block_size"])
        positions = list(inp.reference_positions) or [0]
        out = np.empty(inp.shape, dtype=np.float64)
        total = max(1, (int(inp.shape[1]) + block_size - 1) // block_size)
        for index, block in enumerate(inp.blocks("Y", block_size, cancel=cancel)):
            progress((index + 1) / total, f"block {index + 1}/{total}")
            part = np.asarray(block.data, dtype=np.float64)
            reference = part[..., positions].mean(axis=-1, keepdims=True)
            out[:, block.start : block.stop + 1, :, :] = (part - reference) * factor
        return NumericVolumeResult(
            data=out,
            axes=tuple(inp.axes),
            label="Chunked Reference subtracted",
            unit=inp.value_unit or "a.u.",
            name="分块参考扣除体",
            title="分块四维结果",
            params=dict(params),
        )

    def _run_progress_curve(self, inp, params, cancel, progress):
        steps = int(params["steps"])
        sleep = float(params["sleep"])
        check = bool(params["cancel_check"])
        axis = inp.axis("x")
        y = np.asarray(inp.data, dtype=np.float64).copy()
        for index in range(steps):
            if check:
                cancel.raise_if_cancelled()
            if sleep > 0:
                time.sleep(sleep)
            progress((index + 1) / max(1, steps), f"step {index + 1}/{steps}")
        if check:
            cancel.raise_if_cancelled()
        return AnalysisCurve1D(
            x=np.asarray(axis.values, dtype=np.float64),
            y=y + 1.0,
            x_label=axis.label or "x",
            x_unit=axis.unit or "",
            y_label="Slow",
            y_unit="a.u.",
            title="分步结果",
            params=dict(params),
        )

    def _run_bad_shape_map(self, inp, params, cancel, progress):
        axis_x = inp.axis("x")
        axis_y = inp.axis("y")
        data = np.asarray(inp.data, dtype=np.float64).T
        return NumericMap2D(
            x=axis_x.values, y=axis_y.values, data=data,
            x_label=axis_x.label, y_label=axis_y.label,
            value_label="Bad", value_unit="", title="错误形状",
        )

    def _run_bad_coords_map(self, inp, params, cancel, progress):
        axis_x = inp.axis("x")
        axis_y = inp.axis("y")
        x = np.asarray(axis_x.values, dtype=np.float64).copy()
        x[1] = x[0]
        return NumericMap2D(
            x=x, y=axis_y.values, data=np.asarray(inp.data, dtype=np.float64),
            x_label=axis_x.label, y_label=axis_y.label,
            value_label="Bad", value_unit="", title="非单调",
        )

    def _run_bad_values_map(self, inp, params, cancel, progress):
        axis_x = inp.axis("x")
        axis_y = inp.axis("y")
        data = np.asarray(inp.data, dtype=np.float64).copy()
        data[0, 0] = np.nan if params["mode"] == "nan" else np.inf
        return NumericMap2D(
            x=axis_x.values, y=axis_y.values, data=data,
            x_label=axis_x.label, y_label=axis_y.label,
            value_label="Bad", value_unit="", title="非有限",
        )

    def _run_read_only_map(self, inp, params, cancel, progress):
        axis_x = inp.axis("x")
        axis_y = inp.axis("y")
        data = np.asarray(inp.data, dtype=np.float64) * 3.0
        return NumericMap2D(
            x=axis_x.values, y=axis_y.values, data=data,
            x_label=axis_x.label, x_unit=axis_x.unit,
            y_label=axis_y.label, y_unit=axis_y.unit,
            value_label="Tripled", value_unit=inp.value_unit or "counts",
            title="只读结果",
        )
'''

LEGACY_V5_ENTRY_SOURCE = '''from plugin_api import Plugin


class Plugin(Plugin):
    def create_panel(self, host):
        return None

    def opacity_multiplier(self, context):
        return None
'''

LEGACY_V2_ENTRY_SOURCE = '''from plugin_api import Plugin


class Plugin(Plugin):
    def create_panel(self, host):
        return None
'''

LEGACY_V3_ENTRY_SOURCE = '''from plugin_api import IntegrationAction, Plugin


class Plugin(Plugin):
    def create_panel(self, host):
        return None

    def integration_actions(self):
        return (IntegrationAction("demo", "演示动作"),)
'''


def install_v6(root, plugin_id=V6_PLUGIN_ID, *, version=V6_PLUGIN_VERSION):
    root = Path(root)
    manifest = manifest_payload(
        plugin_id,
        name="数值动作演示",
        version=version,
        api_version=6,
        capabilities=["opacity_multiplier"],
    )
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=V6_ENTRY_SOURCE,
    )
    with api_v6_accepted():
        return install_package(archive, root=root, source=synthetic_source())


def install_legacy_v5(root, plugin_id=LEGACY_V5_ID):
    root = Path(root)
    manifest = manifest_payload(
        plugin_id,
        name="旧版渲染插件",
        version="1.0.0",
        api_version=5,
        capabilities=["opacity_multiplier"],
    )
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=LEGACY_V5_ENTRY_SOURCE,
    )
    return install_package(archive, root=root, source=synthetic_source())


def install_legacy_v2(root, plugin_id=LEGACY_V2_ID):
    root = Path(root)
    manifest = manifest_payload(
        plugin_id,
        name="旧版分析插件",
        version="1.0.0",
        api_version=2,
        capabilities=["data_snapshot_2d", "analysis_task", "result_curve_1d"],
    )
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=LEGACY_V2_ENTRY_SOURCE,
    )
    return install_package(archive, root=root, source=synthetic_source())


def install_legacy_v3(root, plugin_id=LEGACY_V3_ID):
    root = Path(root)
    manifest = manifest_payload(
        plugin_id,
        name="旧版派生插件",
        version="1.0.0",
        api_version=3,
        capabilities=["integration_action", "derived_result", "plugin_settings"],
    )
    archive = make_plugin_archive(
        root / "staging" / f"{plugin_id}.bsplugin",
        manifest=manifest,
        entry_source=LEGACY_V3_ENTRY_SOURCE,
    )
    return install_package(archive, root=root, source=synthetic_source())


def write_static_source(path, *, shape=(4, 5, 3), seed=11):
    data = np.random.default_rng(seed).random(shape, dtype=np.float32)
    np.savez(
        path,
        sample=data,
        kx=np.linspace(-1.0, 1.0, shape[0]),
        ky=np.linspace(2.0, -2.0, shape[1]),
        E=np.linspace(1.0, -1.0, shape[2]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        axis_order=np.asarray(["X", "Y", "E"]),
        axis_mapping_version=1,
    )
    return data


def write_four_d_source(path, *, shape=(4, 5, 3), delays=(-5.0, -2.0, 3.0), seed=12):
    data = np.random.default_rng(seed).random((*shape, len(delays)), dtype=np.float32)
    np.savez(
        path,
        sample=data,
        kx=np.linspace(-1.0, 1.0, shape[0]),
        ky=np.linspace(2.0, -2.0, shape[1]),
        E=np.linspace(1.0, -1.0, shape[2]),
        time=np.asarray(delays, dtype=np.float64),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        axis_mapping_version=1,
    )
    return data
