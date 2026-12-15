# -*- coding: utf-8 -*-
"""选区盒框的纯几何辅助：手柄布局、缩放/平移与标签位置。

替代旧单体 `ui/interactive_crop_box.py` 中的 Matplotlib `RectangleSelector`：
2.0 中选框通过 `ICanvasService` 的声明式叠加层绘制与命中，本模块只做纯数学。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np

#: 左键按下到抬起的最大位移（逻辑像素）：不超过它只算轻点。
BOX_CLICK_SLOP_PX = 4.0

#: 2D 九手柄顺序：四角、四边中点、中心。
HANDLE_NAMES_2D: Tuple[str, ...] = (
    "x0y0",
    "x1y0",
    "x1y1",
    "x0y1",
    "x0",
    "x1",
    "y0",
    "y1",
    "c",
)
#: 3D 七手柄顺序：六个面中心加中心（对应 VTK BoxWidget 的 7 个手柄）。
HANDLE_NAMES_3D: Tuple[str, ...] = ("x0", "x1", "y0", "y1", "e0", "e1", "c")


def bounds_from_selection(selection: Any) -> Tuple[float, ...]:
    return tuple(float(value) for value in selection.bounds)


def handle_cursor(name: str) -> str:
    """手柄光标提示（契约 `Handle2D.cursor` 取值）。"""
    if name == "c":
        return "size_all"
    has_x_low = "x0" in name
    has_x_high = "x1" in name
    has_y_low = "y0" in name
    has_y_high = "y1" in name
    if (has_x_low or has_x_high) and (has_y_low or has_y_high):
        # y 增大方向在数据坐标向上；主对角线方向随组合变化。
        return "size_fdiag" if (has_x_low == has_y_low) else "size_bdiag"
    if has_x_low or has_x_high:
        return "size_horizontal"
    if has_y_low or has_y_high:
        return "size_vertical"
    return "size_vertical"


def handle_layout(bounds: Sequence[float], view: str) -> Dict[str, Tuple[float, ...]]:
    """按选区 bounds 返回 `{手柄名: 数据坐标}`。"""
    values = tuple(float(value) for value in bounds)
    if view == "3d":
        x0, x1, y0, y1, e0, e1 = values
        xm, ym, em = (x0 + x1) / 2.0, (y0 + y1) / 2.0, (e0 + e1) / 2.0
        return {
            "x0": (x0, ym, em),
            "x1": (x1, ym, em),
            "y0": (xm, y0, em),
            "y1": (xm, y1, em),
            "e0": (xm, ym, e0),
            "e1": (xm, ym, e1),
            "c": (xm, ym, em),
        }
    x0, x1, y0, y1 = values
    xm, ym = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    return {
        "x0y0": (x0, y0),
        "x1y0": (x1, y0),
        "x1y1": (x1, y1),
        "x0y1": (x0, y1),
        "x0": (x0, ym),
        "x1": (x1, ym),
        "y0": (xm, y0),
        "y1": (xm, y1),
        "c": (xm, ym),
    }


def _axis_side_tokens(handle: str) -> Dict[int, int]:
    tokens: Dict[int, int] = {}
    for token, axis, side in (
        ("x0", 0, 0),
        ("x1", 0, 1),
        ("y0", 1, 0),
        ("y1", 1, 1),
        ("e0", 2, 0),
        ("e1", 2, 1),
    ):
        if token in handle:
            tokens[axis] = side
    return tokens


def resize_bounds(
    start_bounds: Sequence[float], handle: str, data_xy: Sequence[float], view: str
) -> Optional[Tuple[float, ...]]:
    """按手柄与当前数据坐标计算缩放后的 bounds；保持每轴低<=高。"""
    if handle == "c":
        return None
    dims = 3 if view == "3d" else 2
    if len(data_xy) < dims or len(start_bounds) < dims * 2:
        return None
    bounds = [float(value) for value in start_bounds[: dims * 2]]
    tokens = _axis_side_tokens(handle)
    if not tokens:
        return None
    for axis, side in tokens.items():
        if axis >= len(data_xy):
            continue
        pair_low, pair_high = bounds[2 * axis], bounds[2 * axis + 1]
        value = float(data_xy[axis])
        if side == 0:
            pair_low = value
        else:
            pair_high = value
        low, high = sorted((pair_low, pair_high))
        bounds[2 * axis], bounds[2 * axis + 1] = low, high
    return tuple(bounds)


def move_bounds(
    start_bounds: Sequence[float],
    delta: Sequence[float],
    view: str,
    *,
    limits: Optional[Sequence[Tuple[float, float]]] = None,
) -> Tuple[float, ...]:
    """整体平移 bounds；给定显示轴范围时沿用旧选框的夹紧语义。

    旧 `InteractiveCropBox._onmove` 的规则：普通选区只在显示范围内移动；已经越界
    （数值编辑或超出当前 ROI）的选区保持尺寸，只允许不增加越界的位移。
    """
    dims = 3 if view == "3d" else 2
    bounds = [float(value) for value in start_bounds[: dims * 2]]
    for axis in range(dims):
        low, high = bounds[2 * axis], bounds[2 * axis + 1]
        shift = float(delta[axis]) if axis < len(delta) else 0.0
        if limits is not None and axis < len(limits) and limits[axis] is not None:
            limit_low, limit_high = sorted((float(limits[axis][0]), float(limits[axis][1])))
            # 保持大范围草稿尺寸：下限取 min(显示下限, 选区下限)，上限取 max(...)。
            lo_bound = min(limit_low, low)
            hi_bound = max(limit_high, high)
            shift = float(np.clip(shift, lo_bound - low, hi_bound - high))
        bounds[2 * axis] = low + shift
        bounds[2 * axis + 1] = high + shift
    return tuple(bounds)


def label_position(bounds: Sequence[float], view: str) -> Tuple[float, ...]:
    """盒框标号位置：2D 在左上（x0, y1），3D 在远角并留 3% 边距。"""
    values = tuple(float(value) for value in bounds)
    if view == "3d":
        x0, x1, y0, y1, e0, e1 = values
        padding = max(x1 - x0, y1 - y0, e1 - e0) * 0.03
        return (x1 + padding, y1 + padding, e1 + padding)
    x0, x1, y0, y1 = values
    return (x0, y1)


__all__ = [
    "BOX_CLICK_SLOP_PX",
    "HANDLE_NAMES_2D",
    "HANDLE_NAMES_3D",
    "handle_cursor",
    "handle_layout",
    "label_position",
    "move_bounds",
    "resize_bounds",
]
