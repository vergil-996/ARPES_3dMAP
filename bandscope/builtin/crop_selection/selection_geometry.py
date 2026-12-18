# -*- coding: utf-8 -*-
"""框选几何在定标 / 改轴时的物理坐标换算（纯数据，无 Qt 依赖）。

口径与 `bandscope.builtin.data.page_geometry` 一致：旧物理坐标 → 逻辑索引 →
新物理坐标；降序轴与外推由 `bandscope.core.axis_mapping.interpolate_axis` 处理。
本模块放在框选插件内，避免插件之间直接互相导入。
"""
from __future__ import annotations

import math
from dataclasses import replace
from typing import Any, Mapping

import numpy as np

from bandscope.core.axis_mapping import interpolate_axis
from bandscope.core.crop_model import CropSelection


def _axis_values(values: Any) -> np.ndarray:
    return np.asarray(values, dtype=np.float64).reshape(-1)


def physical_to_logical(values: Any, physical: float) -> float:
    """物理坐标 → 逻辑索引（含降序轴与外推，口径同 page_geometry）。"""
    coords = _axis_values(values)
    if coords.size <= 1:
        return 0.0
    target = float(physical)
    logical_axis = np.arange(coords.size, dtype=np.float64)
    diffs = np.diff(coords)
    if np.all(diffs >= 0):
        x_axis, y_axis = coords, logical_axis
    elif np.all(diffs <= 0):
        x_axis, y_axis = coords[::-1], logical_axis[::-1]
    else:
        return float(int(np.argmin(np.abs(coords - target))))
    return float(interpolate_axis(target, x_axis, y_axis, extrapolate=True))


def logical_to_physical(values: Any, logical: float) -> float:
    """逻辑索引 → 物理坐标（线性外推）。"""
    coords = _axis_values(values)
    if coords.size == 0:
        return float(logical)
    if coords.size == 1:
        return float(coords[0])
    logical_axis = np.arange(coords.size, dtype=np.float64)
    return float(interpolate_axis(float(logical), logical_axis, coords, extrapolate=True))


def _map_pair(
    old_values: Any,
    new_values: Any,
    low: float,
    high: float,
) -> tuple:
    old_axis = _axis_values(old_values)
    new_axis = _axis_values(new_values)
    if old_axis.size == 0 or new_axis.size == 0:
        raise ValueError("坐标轴为空，无法换算选区。")
    logical_low = physical_to_logical(old_axis, float(low))
    logical_high = physical_to_logical(old_axis, float(high))
    mapped_low = logical_to_physical(new_axis, logical_low)
    mapped_high = logical_to_physical(new_axis, logical_high)
    if not (math.isfinite(mapped_low) and math.isfinite(mapped_high)):
        raise ValueError("定标后的坐标范围包含非有限值。")
    if mapped_low <= mapped_high:
        return mapped_low, mapped_high
    return mapped_high, mapped_low


def _coerce_selection(selection: Any) -> CropSelection:
    if isinstance(selection, CropSelection):
        return selection
    if isinstance(selection, Mapping):
        return CropSelection.from_dict(dict(selection))
    raise ValueError("选区几何格式无效。")


def remap_selection(
    selection: Any,
    old_coords: Mapping[str, Any],
    new_coords: Mapping[str, Any],
) -> CropSelection:
    """把单个选区从旧坐标物理范围换算到新坐标物理范围。"""
    parsed = _coerce_selection(selection)
    axes = tuple(str(axis) for axis in (parsed.axes or ()))
    bounds = tuple(float(value) for value in (parsed.bounds or ()))
    if len(bounds) != 2 * len(axes):
        raise ValueError("选区边界与轴数量不匹配。")
    updated = list(bounds)
    for index, key in enumerate(axes):
        if key not in old_coords or key not in new_coords:
            raise ValueError(f"缺少坐标轴 {key} 的定标前后取值。")
        mapped = _map_pair(
            old_coords[key],
            new_coords[key],
            bounds[2 * index],
            bounds[2 * index + 1],
        )
        updated[2 * index] = mapped[0]
        updated[2 * index + 1] = mapped[1]
    logical = parsed.logical_bounds
    new_logical = logical
    if logical is not None:
        computed = []
        valid = True
        for index, key in enumerate(axes):
            new_axis = _axis_values(new_coords[key])
            logical_low = physical_to_logical(new_axis, updated[2 * index])
            logical_high = physical_to_logical(new_axis, updated[2 * index + 1])
            low_index, high_index = sorted((logical_low, logical_high))
            low_round = int(round(low_index))
            high_round = int(round(high_index))
            if (
                abs(low_index - low_round) > 1e-6
                or abs(high_index - high_round) > 1e-6
                or low_round < 0
                or high_round >= int(new_axis.size)
            ):
                valid = False
                break
            computed.extend((low_round, high_round))
        new_logical = tuple(computed) if valid else None
    return replace(parsed, bounds=tuple(updated), logical_bounds=new_logical)


__all__ = ["logical_to_physical", "physical_to_logical", "remap_selection"]
