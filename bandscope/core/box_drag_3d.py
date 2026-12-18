# -*- coding: utf-8 -*-
"""3D 交互盒的纯数学坐标换算与射线拖动辅助（无界外推、零 Qt/VTK 依赖）。"""
from __future__ import annotations

import math
from typing import Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.core.axis_mapping import interpolate_axis

SPATIAL_AXES: Tuple[str, str, str] = ("X", "Y", "E")


def data_to_world_3d(
    coords: Mapping[str, Sequence[float]],
    data_xyz: Sequence[float],
    axes: Sequence[str] = SPATIAL_AXES,
) -> Optional[Tuple[float, float, float]]:
    """物理坐标 → 单位立方体世界坐标 [-0.5, 0.5]³（支持降序轴与域外线性外推）。"""
    if not coords or len(data_xyz) < 3 or len(axes) < 3:
        return None
    result = []
    for axis_idx in range(3):
        key = axes[axis_idx]
        if key not in coords:
            return None
        values = np.asarray(coords[key], dtype=np.float64).reshape(-1)
        if values.size == 0:
            return None
        val = float(data_xyz[axis_idx])
        if not math.isfinite(val):
            return None
        if values.size == 1:
            result.append(0.0)
            continue
        grid = np.linspace(-0.5, 0.5, int(values.size), dtype=np.float64)
        if values[0] <= values[-1]:
            w = float(interpolate_axis(val, values, grid, extrapolate=True))
        else:
            w = float(interpolate_axis(val, values[::-1], grid[::-1], extrapolate=True))
        if not math.isfinite(w):
            return None
        result.append(w)
    return (result[0], result[1], result[2])


def world_to_data_3d(
    coords: Mapping[str, Sequence[float]],
    world_xyz: Sequence[float],
    axes: Sequence[str] = SPATIAL_AXES,
) -> Optional[Tuple[float, float, float]]:
    """单位立方体世界坐标 → 物理坐标（支持降序轴与域外线性外推）。"""
    if not coords or len(world_xyz) < 3 or len(axes) < 3:
        return None
    result = []
    for axis_idx in range(3):
        key = axes[axis_idx]
        if key not in coords:
            return None
        values = np.asarray(coords[key], dtype=np.float64).reshape(-1)
        if values.size == 0:
            return None
        w = float(world_xyz[axis_idx])
        if not math.isfinite(w):
            return None
        if values.size == 1:
            result.append(float(values[0]))
            continue
        grid = np.linspace(-0.5, 0.5, int(values.size), dtype=np.float64)
        d = float(interpolate_axis(w, grid, values, extrapolate=True))
        if not math.isfinite(d):
            return None
        result.append(d)
    return (result[0], result[1], result[2])


def ray_axis_parameter(
    ray_origin: Sequence[float],
    ray_dir: Sequence[float],
    axis_origin: Sequence[float],
    axis_index: int,
) -> Optional[float]:
    """求轴线 L(s) = axis_origin + s * e_axis 上离视线射线最近点的参数 s。"""
    if axis_index not in (0, 1, 2):
        return None
    origin = np.asarray(ray_origin, dtype=np.float64)
    direction = np.asarray(ray_dir, dtype=np.float64)
    p0 = np.asarray(axis_origin, dtype=np.float64)
    if origin.shape != (3,) or direction.shape != (3,) or p0.shape != (3,):
        return None
    norm = float(np.linalg.norm(direction))
    if not math.isfinite(norm) or norm <= 1e-15:
        return None
    d_unit = direction / norm
    u_vec = np.zeros(3, dtype=np.float64)
    u_vec[axis_index] = 1.0
    w0 = p0 - origin
    b = float(np.dot(u_vec, d_unit))
    denom = 1.0 - b * b
    if abs(denom) <= 1e-6:
        return None
    d_dot = float(np.dot(u_vec, w0))
    e_dot = float(np.dot(d_unit, w0))
    s = (b * e_dot - d_dot) / denom
    return float(s) if math.isfinite(s) else None


def ray_plane_intersection(
    ray_origin: Sequence[float],
    ray_dir: Sequence[float],
    plane_point: Sequence[float],
    plane_normal: Sequence[float],
) -> Optional[Tuple[float, float, float]]:
    """求视线射线与给定平面的交点（世界坐标）。"""
    origin = np.asarray(ray_origin, dtype=np.float64)
    direction = np.asarray(ray_dir, dtype=np.float64)
    point = np.asarray(plane_point, dtype=np.float64)
    normal = np.asarray(plane_normal, dtype=np.float64)
    if origin.shape != (3,) or direction.shape != (3,) or point.shape != (3,) or normal.shape != (3,):
        return None
    denom = float(np.dot(direction, normal))
    if not math.isfinite(denom) or abs(denom) <= 1e-12:
        return None
    t = float(np.dot(point - origin, normal)) / denom
    hit = origin + t * direction
    if not np.all(np.isfinite(hit)):
        return None
    return (float(hit[0]), float(hit[1]), float(hit[2]))


__all__ = [
    "SPATIAL_AXES",
    "data_to_world_3d",
    "ray_axis_parameter",
    "ray_plane_intersection",
    "world_to_data_3d",
]
