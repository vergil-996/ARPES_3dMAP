# -*- coding: utf-8 -*-
"""可复用的轴向切片构造：冻结来源 → 同一快照重建上下文 → 按轴生成结果页规格。

本模块只负责分析侧：冻结三维来源快照、由快照重建渲染上下文、按轴计算范围/区间/
参数并生成 :class:`AnalysisPageSpec`。页面登记、视图打开、切换当前页与界面提示
仍由主窗口和结果工作区负责，不进入本模块。

单轴入口 :func:`build_axis_slice_spec` 与多轴入口 :func:`build_axis_slice_specs`
共享同一份冻结快照：多张切片必须从同一次冻结构造，避免第一张切片登记后改变当前
页或控制状态，从而让后续切的来源发生漂移。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Dict, Optional, Sequence, Tuple

import numpy as np

from bandscope.extensions.api import AXIS_SLICE_PLANES, ERROR_INVALID_PARAMS, ERROR_SLICE_FAILED
from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.core.axis_interval import AxisInterval, nearest_index
from bandscope.core.data_scope import (
    DataScopeDescriptor,
    ScopedSpatialArray,
    scoped_descriptor_from_array,
)
from bandscope.ui.result_workspace import AnalysisPageSpec

#: 方向标识 → 被积分/切掉的轴下标：xy 去掉 E 轴（2），xz 去掉 Y 轴（1），yz 去掉 X 轴（0）。
PLANE_AXIS_INDEX: Dict[str, int] = {"xy": 2, "xz": 1, "yz": 0}
#: 轴下标 → 生成平面名称。
AXIS_PLANE_NAMES: Dict[int, str] = {0: "YZ", 1: "XZ", 2: "XY"}
#: 可作为轴向切片来源的三维页类型。
SLICE_SOURCE_KINDS = ("home", "second_derivative")


def normalize_planes(planes) -> Tuple[str, ...]:
    """把调用方给出的方向规范成 ``xy / xz / yz`` 元组。

    允许传入单个字符串；重复项按首次出现去重并保持顺序。非法或空方向抛
    :class:`ValueError`，由宿主翻译成 ``invalid_params`` 回执。
    """
    if planes is None:
        return tuple(AXIS_SLICE_PLANES)
    if isinstance(planes, str):
        candidates = (planes,)
    else:
        try:
            candidates = tuple(planes)
        except TypeError as exc:
            raise ValueError("planes 必须是方向字符串序列（xy / xz / yz）。") from exc
    normalized = []
    for item in candidates:
        text = str(item or "").strip().lower()
        if text not in PLANE_AXIS_INDEX:
            raise ValueError(f"未知切片方向 {item!r}；planes 只能包含 xy、xz、yz。")
        if text not in normalized:
            normalized.append(text)
    if not normalized:
        raise ValueError("planes 不能为空；至少指定 xy、xz、yz 中的一个方向。")
    return tuple(normalized)


def axis_indices_for_planes(planes: Sequence[str]) -> Tuple[int, ...]:
    """有效方向序列 → 轴下标序列（保持方向顺序）。"""
    return tuple(PLANE_AXIS_INDEX[str(item)] for item in planes)


def freeze_axis_source(window, source) -> dict:
    """冻结来源页参数与当时的显示状态；之后不再读取当前页控件。"""
    params = copy.deepcopy(source.params)
    for key in list(params):
        if key.startswith("_restored_"):
            params.pop(key, None)
    if source.page_kind == "home":
        params.update(window._time_interval_params_for_spec(source))
        params["clip_ranges"] = copy.deepcopy(window.clip_ranges)
        params["home_slice_info"] = copy.deepcopy(window.home_slice_info)
    return {
        "page_kind": source.page_kind,
        "params": params,
        "data_scope_id": source.data_scope_id,
        "rotation_angle": window._rotation_angle_for_spec(source),
        "cache_page_id": str(source.page_id),
    }


def _compute_axis_source_context(window, snapshot, *, time_interval=None, rotation_angle=None):
    """由一份已冻结快照重建三维渲染上下文；返回 ``(context, code, message)``。"""
    if not isinstance(snapshot, dict):
        return None, "input_unavailable", "当前三维来源不可用，无法生成切片。"
    kind = str(snapshot.get("page_kind") or "")
    if kind not in SLICE_SOURCE_KINDS:
        return (
            None,
            "not_3d_page",
            "当前显示的不是三维图，请先切到三维图再点这个按钮。",
        )
    params = copy.deepcopy(snapshot.get("params") or {})
    if isinstance(time_interval, dict):
        params["time_interval"] = copy.deepcopy(time_interval)
    source_spec = AnalysisPageSpec(
        page_id="__axis_slice_source__",
        title="切片来源",
        page_kind=kind,
        source_module="axis_slice",
        params=params,
        data_scope_id=str(snapshot.get("data_scope_id", "full")),
    )
    source_spec._local_crop_cache_owner = str(
        snapshot.get("cache_page_id", source_spec.page_id)
    )
    previous_rotation = window.rotation_angle
    source_rotation = (
        snapshot.get("rotation_angle", previous_rotation)
        if rotation_angle is None
        else rotation_angle
    )
    try:
        window.rotation_angle = float(source_rotation)
        context = window._compute_render_context(source_spec)
    finally:
        window.rotation_angle = previous_rotation
    if context is None:
        return None, "input_unavailable", "当前三维来源没有可用数据，无法生成切片。"
    if context.get("crop_empty"):
        return None, "crop_empty", "当前裁剪区域为空，请调整或清除裁剪后再生成切片。"
    if context.get("view") != "3d":
        return (
            None,
            "not_3d_page",
            "当前显示的不是三维图，请先切到三维图再点这个按钮。",
        )
    if context.get("data_bounds") is not None and scoped_descriptor_from_array(context["data"]) is None:
        full_shape = tuple(context.get("full_shape", window.core.raw_data.shape[:3]))
        descriptor = DataScopeDescriptor(
            "axis_slice_source",
            full_shape + (int(window.core.raw_data.shape[3]),),
            tuple(int(value) for value in context["data_bounds"]),
        )
        context = dict(context, data=ScopedSpatialArray(context["data"], descriptor))
    return context, "", ""


def compute_frozen_axis_source(window, snapshot, *, time_interval=None, rotation_angle=None):
    """由冻结快照重建三维上下文；失败返回 ``None``（保持原调用方语义）。"""
    context, _code, _message = _compute_axis_source_context(
        window,
        snapshot,
        time_interval=time_interval,
        rotation_angle=rotation_angle,
    )
    return context


@dataclass(frozen=True)
class AxisSliceSpecResult:
    """单个方向的切片构造结果：成功带 spec，失败带稳定错误码与白话原因。"""

    axis_index: int
    plane: str
    spec: Optional[AnalysisPageSpec] = None
    code: str = ""
    message: str = ""

    @property
    def ok(self) -> bool:
        return self.spec is not None


@dataclass(frozen=True)
class AxisSliceBatch:
    """一次多方向切片构造的结果；所有 spec 共用同一份冻结快照与上下文。"""

    snapshot: Optional[dict] = None
    context: Optional[dict] = None
    code: str = ""
    message: str = ""
    items: Tuple[AxisSliceSpecResult, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.code and bool(self.items)

    @property
    def completed_planes(self) -> Tuple[str, ...]:
        return tuple(item.plane for item in self.items if item.spec is not None)

    @property
    def failed_planes(self) -> Tuple[str, ...]:
        return tuple(item.plane for item in self.items if item.spec is None)


def build_axis_slice_spec_from_context(window, source, snapshot, context, axis_index):
    """由同一份快照与上下文按轴构造切片页规格；该方向不可用时返回 None。"""
    axis_index = int(axis_index)
    key = AnalyzerCore.AXIS_INDEX_MAP[axis_index]
    coords = window._coords_for_axis(axis_index)
    bounds = context.get("data_bounds") or [
        value for size in context["data"].shape[:3] for value in (0, size - 1)
    ]
    low_bound, up_bound = sorted(int(value) for value in bounds[2 * axis_index:2 * axis_index + 2])
    effective = coords[low_bound:up_bound + 1]
    if not effective.size:
        return None
    minimum = float(np.min(effective))
    maximum = float(np.max(effective))
    single = effective.size == 1 or minimum == maximum
    low = minimum if single else minimum + (maximum - minimum) * 0.25
    up = minimum if single else minimum + (maximum - minimum) * 0.75
    interval = AxisInterval(
        minimum, maximum, low=low, up=up, locked=single, axis_key=key,
    )
    low_index, up_index = interval.to_indices(coords)
    mid_index = int(np.clip(nearest_index(coords, interval.center), low_index, up_index))
    params = {
        "axis_index": axis_index,
        "axis_name": ["X轴", "Y轴", "Z轴"][axis_index],
        "axis_domain": {"minimum": minimum, "maximum": maximum},
        "axis_interval": interval.as_dict(),
        "low": int(low_index),
        "up": int(up_index),
        "mid": int(mid_index),
        "source_page_kind": source.page_kind,
        "source_3d": snapshot,
        "3d_source_page_id": source.page_id,
        **window._time_interval_params_for_spec(source),
    }
    plane = AXIS_PLANE_NAMES[axis_index]
    spec = AnalysisPageSpec(
        page_id=window._make_page_id(),
        title=window._make_unique_page_title(f"{plane} 切片"),
        page_kind="axis_integral",
        source_module="canvas_axis_slice",
        source_page_id=source.page_id,
        source_title=source.title,
        data_scope_id=source.data_scope_id,
        params=params,
    )
    window._seed_control_state_for_spec(spec)
    return spec


def build_axis_slice_specs(
    window,
    source,
    axis_indices: Sequence[int],
    *,
    snapshot: Optional[dict] = None,
    context: Optional[dict] = None,
) -> AxisSliceBatch:
    """多轴入口：只冻结来源一次，三张切片都从同一份快照构造。"""
    indices = []
    for item in axis_indices:
        try:
            index = int(item)
        except (TypeError, ValueError):
            continue
        if index in AXIS_PLANE_NAMES and index not in indices:
            indices.append(index)
    if not indices:
        return AxisSliceBatch(
            code=ERROR_INVALID_PARAMS,
            message="没有可生成的切片方向。",
        )
    if source is None:
        return AxisSliceBatch(
            code="input_unavailable",
            message="找不到可用的三维页面，无法生成切片。",
        )
    if snapshot is None:
        snapshot = freeze_axis_source(window, source)
    if context is None:
        context, code, message = _compute_axis_source_context(window, snapshot)
        if context is None:
            return AxisSliceBatch(
                snapshot=snapshot,
                code=code,
                message=message,
            )
    items = []
    for index in indices:
        plane = AXIS_PLANE_NAMES[index].lower()
        spec = build_axis_slice_spec_from_context(window, source, snapshot, context, index)
        if spec is None:
            items.append(
                AxisSliceSpecResult(
                    index,
                    plane,
                    None,
                    ERROR_SLICE_FAILED,
                    f"{AXIS_PLANE_NAMES[index]} 切片无法生成：该方向没有可用的坐标范围或数据。",
                )
            )
        else:
            items.append(AxisSliceSpecResult(index, plane, spec))
    return AxisSliceBatch(snapshot=snapshot, context=context, items=tuple(items))


def build_axis_slice_spec(window, source, axis_index):
    """单轴入口：内部走多轴入口，只冻结一次来源，行为与原单轴构造一致。"""
    batch = build_axis_slice_specs(window, source, [axis_index])
    if batch.items and batch.items[0].spec is not None:
        return batch.items[0].spec
    return None
