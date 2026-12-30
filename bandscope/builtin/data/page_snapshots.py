"""在页型边界解析结果快照，不依赖已挂载的画布或活动数据源。"""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import replace
from typing import Any

import numpy as np

from bandscope.contracts.data import AxisSpec, Curve, DataKind, DataScope, DataSnapshot, Map2D, Volume3D
from bandscope.contracts.errors import BandScopeError, ContractError, ErrorCode
from bandscope.core.data_scope import page_input_scope


_capturing = ContextVar("capturing_pages", default=())


class _Inputs:
    """只传递只读能力，避免把数据提供者自己的写权限交给页型。"""

    def __init__(self, data, page, include_transforms, read_input):
        self._data = data
        self._page = page
        self._include_transforms = include_transforms
        self._read_input = read_input
        self.transforms = []

    def capture_view_data(self, view_id=None, page_id=None, *, scope="displayed_current",
                          include_source_transforms=True):
        if page_id is None and view_id is None:
            page_id = self._page.page_id
        transforms = include_source_transforms and self._include_transforms
        if page_id == self._page.page_id and view_id is None and scope in (
                DataScope.PAGE_RAW, DataScope.DISPLAYED_CURRENT):
            # 旧提供者在 compute_render_model 中读取本页的帧/切面作为输入。
            # 仅此明确的本页请求可以读输入，其返回值仍须经提供者生成和校验。
            snap = self._read_input(scope, transforms)
        else:
            snap = self._data.capture_view_data(
                view_id=view_id, page_id=page_id, scope=scope, include_source_transforms=transforms,
            )
        for identity in snap.metadata.get("applied_transforms", ()):
            if identity not in self.transforms:
                self.transforms.append(identity)
        return snap

    def _source(self, source_id):
        if source_id is None:
            source_id = self._page.source_id
        if not source_id:
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "该页未绑定数据源。")
        return source_id

    def list_axes(self, source_id=None):
        return self._data.list_axes(self._source(source_id))

    def drawing_ratio(self, source_id=None):
        return self._data.drawing_ratio(self._source(source_id))

    def default_drawing_ratio(self, source_id=None):
        return self._data.default_drawing_ratio(self._source(source_id))


def _as_snapshot(model: Any, page, scope: DataScope, generation: int) -> DataSnapshot:
    if isinstance(model, DataSnapshot):
        if (model.scope == DataScope.SOURCE_RAW
                or (model.page_id and model.page_id != page.page_id)
                or (model.source_id and model.source_id != page.source_id)
                or model.data_generation not in (0, generation)):
            raise ContractError(ErrorCode.REVISION_CONFLICT, "页型返回的页面、来源或代次不匹配。")
        return model
    if isinstance(model, Curve):
        x = np.asarray(model.x)
        diffs = np.diff(x)
        axis = AxisSpec("X", model.x_label, model.x_unit, x,
                        bool(np.all(diffs > 0) or np.all(diffs < 0)),
                        bool(not diffs.size or np.allclose(diffs, diffs[0])))
        values = AxisSpec("Intensity", model.y_label, model.y_unit, np.arange(x.size), True, True)
        kind, array, axes = DataKind.CURVE_1D, model.y, (axis, values)
    elif isinstance(model, Map2D):
        kind, array, axes = DataKind.MAP_2D, model.array, (model.x, model.y)
    elif isinstance(model, Volume3D):
        kind, array, axes = DataKind.VOLUME_3D, model.array, model.axes
    else:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "该页型未提供可读取的单个数值结果。")
    return DataSnapshot(scope, kind, page.source_id or "", array, axes, generation, page_id=page.page_id)


def capture_result(provider, page, data, *, read_input, scope: DataScope, view_id, generation: int,
                   include_source_transforms: bool) -> DataSnapshot:
    """页内计算可递归读取父页或显式读取完整源，但不能将自己再次当作输入。"""
    compute = getattr(provider, "compute_render_model", None)
    regions = getattr(provider, "apply_page_regions", None) if getattr(provider, "uses_source_snapshot", False) else None
    if not callable(compute) and not callable(regions):
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "页型无法解析页面数据。")
    stack = _capturing.get()
    if page.page_id in stack:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "读取页面结果时发现循环引用。")
    raw = scope is DataScope.PAGE_RAW
    if raw:
        provenance = dict(page.provenance or {})
        params = dict(provenance.get("params") or {})
        # 不改变页面本身；保留决定采样网格的几何操作，清除显示翻转。
        if params.get("e_flipped"):
            provenance["params"] = dict(params, e_flipped=False)
            page = replace(page, provenance=provenance)
    inputs = _Inputs(data, page, include_source_transforms, read_input)
    token = _capturing.set((*stack, page.page_id))
    try:
        with page_input_scope(page.page_id):
            if raw and callable(regions):
                model = regions(page, inputs, inputs.capture_view_data(scope=scope))
            else:
                model = compute(page, inputs, None)
        snap = _as_snapshot(model, page, scope, generation)
    except BandScopeError:
        raise
    except Exception as exc:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, f"无法读取页面结果：{exc}") from exc
    finally:
        _capturing.reset(token)

    array, axes = snap.array, snap.axes
    kind = {1: DataKind.CURVE_1D, 2: DataKind.MAP_2D, 3: DataKind.VOLUME_3D}.get(array.ndim)
    if kind is None or snap.kind != kind or not array.size:
        raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "页面快照维数与类型不一致或为空。")
    meta = dict(snap.metadata or {})
    default_order = (1, 0) if kind is DataKind.MAP_2D else tuple(range(array.ndim))
    order = tuple(meta.get("array_axis_order", default_order))
    if kind is DataKind.MAP_2D and meta.get("image_order") == "yx":
        order = (1, 0)
    if (any(type(i) is not int for i in order) or sorted(order) != list(range(array.ndim)) or len(axes) < array.ndim
            or any(np.shape(axes[i].values) != (n,) for i, n in zip(order, array.shape))):
        raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "页面快照维序或坐标长度与数值不一致。")
    if snap.mask is not None and snap.mask.shape != array.shape:
        raise ContractError(ErrorCode.OUTPUT_VALIDATION_FAILED, "页面快照的掩膜与数值形状不一致。")
    meta.update(scope=scope.value, array_axis_order=order, result_shape=tuple(array.shape))
    if inputs.transforms:
        meta["applied_transforms"] = inputs.transforms
    if raw:
        if snap.e_flipped or any(a.is_flipped_display for a in axes):
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "该页型无法提供未经显示翻转的页面数值。")
        meta.update(display_mapping_stripped=True, e_flipped=False)
    return replace(snap, scope=scope, source_id=page.source_id or "", data_generation=generation,
                   page_id=page.page_id, view_id=view_id, metadata=meta, block_source=None)
