# -*- coding: utf-8 -*-
"""edc_waterfall 数值自测入口（tests/selftest.json schema=1）。"""
from __future__ import annotations

import numpy as np

import edc as edc_module


def _axis(key, label, values, unit=""):
    return edc_module.AxisView(
        key=key,
        label=label,
        values=np.asarray(values, dtype=np.float64),
        unit=unit,
        source="file" if unit else "index",
    )


def run(inputs, params):
    k_values = np.asarray(inputs["k_axis"], dtype=np.float64)
    energy = np.asarray(inputs["energy"], dtype=np.float64)
    data = np.asarray(inputs["data"], dtype=np.float64)
    k_full = np.asarray(inputs.get("k_full", k_values), dtype=np.float64)
    integrated = np.asarray(inputs.get("integrated", np.arange(5, dtype=np.float64)), dtype=np.float64)
    source = edc_module.Source2D(
        plugin_id="edc_waterfall",
        action_id="create",
        source_page_id="selftest-page",
        source_page_kind="axis_integral",
        axis_index=int(params.get("axis_index", 0)),
        integral_low=int(params.get("integral_low", 1)),
        integral_up=int(params.get("integral_up", 3)),
        integral_mid=int(params.get("integral_mid", 2)),
        source_title="selftest",
        data_generation=1,
    )
    input2d = edc_module.Input2D(
        plugin_id="edc_waterfall",
        source=source,
        params={
            "k_step_mode": str(params.get("k_step_mode", "manual")),
            "k_step": params.get("k_step", 0.5),
        },
        data=data,
        k_axis=_axis("Y", "ky", k_values, "1/Å"),
        e_axis=_axis("E", "E", energy, "eV"),
        k_axis_full=_axis("Y", "ky", k_full, "1/Å"),
        e_axis_full=_axis("E", "E", energy, "eV"),
        integrated_axis=_axis("X", "X", integrated, "1/Å"),
        source_title="selftest",
        data_generation=1,
    )
    result = edc_module.compute_waterfall(input2d)
    return {
        "k": np.asarray(result.k, dtype=np.float64),
        "curves": np.asarray(result.curves, dtype=np.float64),
        "raw_curves": np.asarray(result.raw_curves, dtype=np.float64),
        "sample_indices": np.asarray(result.sample_indices, dtype=np.float64),
    }
