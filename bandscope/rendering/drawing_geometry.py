"""从源级绘制比例推导画布、切片定位器和出版图共用的几何量。"""
from __future__ import annotations

from dataclasses import replace
import math
from typing import Mapping

from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import ContractError
from bandscope.core.drawing_ratio import (
    AXES, DrawingRatio, aspect_2d, axis_span, world_lengths,
)


def drawing_lengths(data, source_id):
    """读取完整 X、Y、E 轴的世界长度。无源的独立图保留提供方原有布局。"""
    if data is None or not source_id:
        return None
    try:
        default = data.default_drawing_ratio(source_id)
        ratio = data.drawing_ratio(source_id)
        if isinstance(ratio, Mapping):
            ratio = DrawingRatio.from_mapping(ratio)
        elif ratio is not None and not isinstance(ratio, DrawingRatio):
            ratio = DrawingRatio(ratio.x, ratio.y, ratio.e)
        lengths = world_lengths(ratio, default.lengths)
        if len(lengths) == 3 and all(math.isfinite(v) and v > 0 for v in lengths):
            return lengths
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, ContractError):
        pass
    return None


def map_aspect(data, source_id, axes, *, lengths=None):
    """v1.28.0 的物理坐标比例。裁剪仅改变可见区间，不参与单位长度的计算。"""
    pair = tuple(str(getattr(axis, "role", "")).upper() for axis in axes[:2])
    if len(set(pair)) != 2 or not set(pair).issubset(AXES):
        return None
    if lengths is None:
        lengths = drawing_lengths(data, source_id)
    if lengths is None:
        return None
    try:
        coords = {str(axis.role).upper(): axis.values for axis in data.list_axes(source_id)}
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, ContractError):
        return None
    if not all(role in coords for role in pair):
        return None
    return aspect_2d(pair, coords, lengths)


def unit_box_aspect(aspect, x_values, y_values):
    """画布的横纵坐标都归一化为 0..1，需把每单位比例换算成可见图框的高宽比。"""
    if aspect is None:
        return "auto"
    width, height = axis_span(x_values), axis_span(y_values)
    if width <= 0 or height <= 0:
        return 1.0
    return float(aspect) * height / width


def display_map(snapshot):
    """源切片按 (横轴, 纵轴) 取数，图像按 (行, 列) 读入。积分图本身已是图像顺序。"""
    if snapshot.kind is not DataKind.MAP_2D:
        return snapshot
    meta = snapshot.metadata or {}
    if not meta.get("slice") or not meta.get("axes_roles") or meta.get("image_order") == "yx":
        return snapshot
    image = snapshot.array.T
    return replace(snapshot, array=image, mask=None if snapshot.mask is None else snapshot.mask.T,
                   metadata={**meta, "image_order": "yx", "result_shape": tuple(image.shape)})
