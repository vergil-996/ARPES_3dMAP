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


def path_slice_aspect(data, source_id, *, lengths=None):
    """路径切片 (k, E) 的物理/绘制比例：E 轴每单位显示长度 ÷ k 轴每单位显示长度。"""
    if lengths is None:
        lengths = drawing_lengths(data, source_id)
    if lengths is None:
        return None
    try:
        coords = {str(axis.role).upper(): axis.values for axis in data.list_axes(source_id)}
    except (AttributeError, KeyError, TypeError, ValueError, RuntimeError, ContractError):
        return None
    if not all(role in coords for role in AXES):
        return None
    span_x = axis_span(coords["X"])
    span_y = axis_span(coords["Y"])
    span_e = axis_span(coords["E"])
    if span_e <= 0.0:
        return None
    per_k_candidates = []
    if span_x > 0.0 and float(lengths[0]) > 0.0:
        per_k_candidates.append(float(lengths[0]) / span_x)
    if span_y > 0.0 and float(lengths[1]) > 0.0:
        per_k_candidates.append(float(lengths[1]) / span_y)
    if not per_k_candidates:
        return None
    per_k = sum(per_k_candidates) / len(per_k_candidates)
    per_e = float(lengths[2]) / span_e
    if per_k <= 0.0 or per_e <= 0.0 or not math.isfinite(per_e / per_k):
        return None
    return float(per_e / per_k)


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
    if snapshot.mask is not None and snapshot.mask.shape != snapshot.array.shape:
        raise ValueError("二维地图掩膜形状必须与数值一致")
    order = meta.get("array_axis_order")
    if order is not None and (not isinstance(order, (tuple, list))
                              or any(type(i) is not int for i in order)
                              or tuple(order) not in ((0, 1), (1, 0))):
        raise ValueError("二维快照的 array_axis_order 必须是 (0, 1) 或 (1, 0)")
    if order is not None and tuple(order) == (1, 0):
        return snapshot
    # 兼容自行转置并保留了源切片元数据的旧页型。等长轴不能靠形状推断。
    transpose = meta.get("image_order") != "yx" and (
        order is not None or bool(meta.get("slice") and meta.get("axes_roles"))
    )
    image = snapshot.array.T if transpose else snapshot.array
    mask = snapshot.mask.T if transpose and snapshot.mask is not None else snapshot.mask
    return replace(snapshot, array=image, mask=mask, metadata={
        **meta, "image_order": "yx", "array_axis_order": (1, 0), "result_shape": tuple(image.shape),
    })
