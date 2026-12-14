"""面向程序调用、桌面入口与 MCP 适配器的统一分析操作入口（首期：选区 EDC）。

桌面按钮、程序调用与未来的 MCP 工具都走这里：同一套目标解析、只读来源准备、纯计算
与按归属登记。入口永不弹窗，失败一律返回带稳定错误码的 :class:`EdcAnalysisOutcome`。
"""
from __future__ import annotations

import copy
import inspect
import types
from dataclasses import dataclass
from typing import Any, Optional, Sequence

import numpy as np

from bandscope.app.source_workspace import EMPTY_NAMESPACE, _MISSING
from bandscope.core.crop_model import SPATIAL_KEYS
from bandscope.processing.edc_operation import (
    AXIS_PAGE_KINDS,
    EMPTY_SOURCE,
    INVALID_SELECTION,
    NO_SELECTIONS,
    PAGE_NOT_FOUND,
    SOURCE_CLOSING,
    SOURCE_NOT_FOUND,
    SOURCE_PAGE_MISMATCH,
    SOURCE_UNAVAILABLE,
    UNSUPPORTED_PAGE_KIND,
    EdcOperationError,
    EdcOperationResult,
    EdcPreparedSource,
    EdcSelectionInput,
    build_time_metadata,
    compute_edc_from_prepared_source,
    freeze_edc_source,
    full_shape_from_coords,
    json_value,
    normalize_selection_inputs,
    replay_axis_source_crops,
    source_scope_metadata,
    spatial_source_from_context,
)
from bandscope.ui.result_workspace import AnalysisPageSpec


@dataclass(frozen=True)
class EdcAnalysisRequest:
    """一次选区 EDC 请求。

    ``source_id`` / ``page_id`` 都为空时指向当前活动源的当前活动页；只给 ``page_id``
    时按页面归属反查数据源。``selections`` 为 ``None`` 表示读取目标页在
    ``PageSelections`` 中的全部框选，显式传入时按传入列表计算且不改写框选记录。
    """

    source_id: Optional[str] = None
    page_id: Optional[str] = None
    selections: Optional[Sequence[Any]] = None
    register: bool = True
    activate: bool = False
    commit_active_edits: bool = False


@dataclass(frozen=True)
class EdcAnalysisOutcome:
    """选区 EDC 的结构化结果：成功时带结果页与计算结果，失败时带错误码与信息。"""

    ok: bool
    source_id: Optional[str] = None
    source_page_id: Optional[str] = None
    result_page_id: Optional[str] = None
    activated: bool = False
    result: Optional[EdcOperationResult] = None
    error_code: Optional[str] = None
    error_message: str = ""

    def to_dict(self, include_curves: bool = False) -> dict:
        """纯 JSON 可序列化字典；``include_curves=True`` 时一并导出逐点曲线数据。"""
        payload = {
            "ok": bool(self.ok),
            "source_id": self.source_id,
            "source_page_id": self.source_page_id,
            "result_page_id": self.result_page_id,
            "activated": bool(self.activated),
            "error_code": self.error_code,
            "error_message": self.error_message,
            "result": (
                self.result.to_summary_dict() if self.result is not None else None
            ),
        }
        if include_curves and self.result is not None:
            payload["curves"] = [
                {
                    "curve_id": curve.get("curve_id"),
                    "title": curve.get("title"),
                    "label": curve.get("label"),
                    "xlabel": curve.get("xlabel"),
                    "source_title": curve.get("source_title"),
                    "palette_slot": json_value(curve.get("palette_slot")),
                    "is_base": bool(curve.get("is_base", False)),
                    "x_data": json_value(curve.get("x_data")),
                    "y_data": json_value(curve.get("y_data")),
                    "curve_metadata": json_value(metadata),
                }
                for curve, metadata in zip(
                    self.result.curves, self.result.curve_metadata
                )
            ]
        return payload


@dataclass(frozen=True)
class _Target:
    """解析后的目标：数据源、来源页，以及它相对前台的位置。"""

    source_id: Optional[str]
    session: Any
    spec: Any
    is_active_source: bool
    is_current_page: bool


class _SessionWorkspaceView:
    """非活动会话的只读工作区：按页号找页面，不暴露"当前页"。

    没有当前页就不会触发宿主的"未落盘状态同步"，来源页参数保持原样只读。
    """

    def __init__(self, pages):
        self._pages = {str(spec.page_id): spec for spec in pages or ()}

    def page_by_id(self, page_id):
        if page_id is None:
            return None
        return self._pages.get(str(page_id))

    def current_spec(self):
        return None

    @property
    def current_page_id(self):
        return None

    @property
    def page_specs(self):
        return dict(self._pages)


class _SourceRuntimeView:
    """只读来源视图：把宿主上与数据源相关的读取重定向到目标来源。

    活动源读窗口属性；非活动源读 ``session.state`` 的同名键。窗口级的只读计算后端
    与缓存（``backend_manager``、旋转缓存等）照常共享。随数据源换入换出的属性落在
    视图自己身上，写入不会改写主窗口的实时状态。
    """

    def __init__(self, host, session=None, overrides=None):
        self.__dict__["_host"] = host
        state_attrs = tuple(getattr(type(host), "SOURCE_STATE_ATTRS", ()) or ())
        source = (session.state or {}) if session is not None else host.__dict__
        for name in state_attrs:
            value = source.get(name, _MISSING)
            if value is not _MISSING:
                self.__dict__[name] = value
        manager = host.__dict__.get("source_manager")
        if session is not None:
            namespace = session.session_id
            pages = ((session.state or {}).get("workspace") or {}).get("pages") or ()
            self.__dict__["left_workspace"] = _SessionWorkspaceView(pages)
        else:
            namespace = manager.active_id if manager is not None else None
            self.__dict__["left_workspace"] = host.left_workspace
        self.__dict__["_source_cache_namespace"] = (
            lambda: str(namespace) if namespace else EMPTY_NAMESPACE
        )
        for name, value in (overrides or {}).items():
            self.__dict__[name] = value

    def __getattr__(self, name):
        host = self.__dict__["_host"]
        attribute = inspect.getattr_static(type(host), name, None)
        if isinstance(attribute, staticmethod):
            return attribute.__func__
        if isinstance(attribute, classmethod):
            return attribute.__get__(type(host), type(host))
        if isinstance(attribute, property):
            return attribute.fget(self)
        if isinstance(attribute, types.FunctionType):
            return types.MethodType(attribute, self)
        return getattr(host, name)


# ------------------------------------------------------------------ 目标解析
def _current_page_id(workspace):
    page_id = getattr(workspace, "current_page_id", None)
    if page_id is not None:
        return str(page_id)
    current = workspace.current_spec()
    return str(current.page_id) if current is not None else None


def _session_page_specs(session):
    return ((session.state or {}).get("workspace") or {}).get("pages") or ()


def _find_spec(host, workspace, manager, session, page_id, source_id, is_active):
    if is_active:
        return workspace.page_by_id(page_id)
    for spec in _session_page_specs(session):
        if str(spec.page_id) == page_id:
            return spec
    candidate = workspace.page_by_id(page_id)
    if candidate is not None and manager.owner_of(page_id) == source_id:
        return candidate
    return None


def _resolve_target(host, request: EdcAnalysisRequest) -> _Target:
    workspace = getattr(host, "left_workspace", None)
    if workspace is None:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "宿主没有结果工作区。")
    manager = host.__dict__.get("source_manager")
    page_id = str(request.page_id) if request.page_id is not None else None
    source_id = str(request.source_id) if request.source_id is not None else None

    if manager is None:
        # 轻量宿主替身：没有数据源会话，只认当前活动页。
        if source_id is not None:
            raise EdcOperationError(SOURCE_NOT_FOUND, "宿主没有多数据源会话。")
        spec = workspace.current_spec()
        if spec is None:
            raise EdcOperationError(PAGE_NOT_FOUND, "当前没有活动页面。")
        if page_id is not None and str(spec.page_id) != page_id:
            raise EdcOperationError(PAGE_NOT_FOUND, f"找不到页面 {page_id}。")
        return _Target(None, None, spec, True, True)

    if page_id is not None and source_id is not None:
        owner = manager.owner_of(page_id)
        if owner is None:
            raise EdcOperationError(PAGE_NOT_FOUND, f"找不到页面 {page_id}。")
        if owner != source_id:
            raise EdcOperationError(
                SOURCE_PAGE_MISMATCH, f"页面 {page_id} 不属于数据源 {source_id}。"
            )
    elif page_id is not None:
        source_id = manager.owner_of(page_id)
        if source_id is None:
            raise EdcOperationError(PAGE_NOT_FOUND, f"找不到页面 {page_id}。")
    if source_id is None:
        source_id = manager.active_id
    if source_id is None:
        raise EdcOperationError(SOURCE_NOT_FOUND, "当前没有打开的数据源。")
    session = manager.get(source_id)
    if session is None:
        raise EdcOperationError(SOURCE_NOT_FOUND, f"数据源 {source_id} 不存在。")
    if manager.is_closing(source_id):
        raise EdcOperationError(SOURCE_CLOSING, f"数据源 {source_id} 正在关闭。")
    is_active = bool(manager.is_active(source_id))

    if page_id is None:
        candidates = []
        if is_active:
            candidates.append(_current_page_id(workspace))
        else:
            candidates.append(session.target_page_id)
            candidates.append(
                ((session.state or {}).get("workspace") or {}).get("current")
            )
        for candidate in candidates:
            if candidate is None:
                continue
            spec = _find_spec(
                host, workspace, manager, session, str(candidate), source_id, is_active
            )
            if spec is not None:
                return _Target(
                    source_id,
                    session,
                    spec,
                    is_active,
                    bool(is_active and _current_page_id(workspace) == str(candidate)),
                )
        raise EdcOperationError(PAGE_NOT_FOUND, "目标数据源没有可用的页面。")

    spec = _find_spec(host, workspace, manager, session, page_id, source_id, is_active)
    if spec is None:
        raise EdcOperationError(PAGE_NOT_FOUND, f"找不到页面 {page_id}。")
    is_current = bool(is_active and _current_page_id(workspace) == page_id)
    return _Target(source_id, session, spec, is_active, is_current)


# ------------------------------------------------------------------ 选区读取
def _selection_custom_name(controller, selection_id) -> str:
    """框选盒框的自定义名称：未改名、或控制器没有名称接口时返回空串。"""
    getter = getattr(controller, "selection_name", None)
    if not callable(getter):
        return ""
    try:
        return str(getter(selection_id) or "").strip()
    except (AttributeError, KeyError, TypeError):
        return ""


def _page_selections(host, controller):
    for owner in (controller, host):
        if owner is None:
            continue
        record = getattr(owner, "page_selections", None)
        if record is not None and callable(getattr(record, "entries_for_page", None)):
            return record
    return None


def _read_selections(host, request: EdcAnalysisRequest, target: _Target):
    if request.selections is not None:
        inputs = normalize_selection_inputs(request.selections)
        if not inputs:
            raise EdcOperationError(NO_SELECTIONS, "请求没有传入任何 EDC 选区。")
        return inputs

    controller = host.__dict__.get("selection_controller")
    spec = target.spec
    if target.is_current_page and request.commit_active_edits and controller is not None:
        controller.commit_edits()
    record = _page_selections(host, controller)
    if record is not None:
        # 按页读取：条目与自定义名称一起取，不依赖控制器当前的 page_id。
        return tuple(
            EdcSelectionInput(entry.selection_id, entry.selection, entry.name)
            for entry in record.entries_for_page(spec.page_id)
        )
    if controller is None:
        raise EdcOperationError(NO_SELECTIONS, "当前没有框选控制器。")
    return tuple(
        EdcSelectionInput(
            selection_id,
            selection,
            _selection_custom_name(controller, selection_id),
        )
        for selection_id, selection in tuple(
            controller.selections_for_page(spec.page_id)
        )
    )


# ------------------------------------------------------------------ 只读来源准备
def _is_session_target_page(target: _Target) -> bool:
    session = target.session
    if session is None:
        return False
    page_id = str(target.spec.page_id)
    current = ((session.state or {}).get("workspace") or {}).get("current")
    return page_id in {str(session.target_page_id), str(current)}


def _persisted_rotation_angle(target: _Target) -> float:
    """目标页自己保存的旋转角；绝不借用当前活动页的实时角度。"""
    params = target.spec.params or {}
    candidates = [params.get("source_rotation_angle")]
    source_3d = params.get("source_3d")
    if target.spec.page_kind not in AXIS_PAGE_KINDS and isinstance(source_3d, dict):
        # 与宿主 _rotation_angle_for_spec 同一口径：轴积分页按它自己的实时角度重建，
        # 不读冻结快照里的创建角度；主页才读 source_3d 的角度。
        candidates.append(source_3d.get("rotation_angle"))
    control_state = params.get("control_state")
    if isinstance(control_state, dict):
        image_state = control_state.get("image")
        if isinstance(image_state, dict):
            candidates.append(image_state.get("rotation_angle"))
    if not target.is_active_source and _is_session_target_page(target):
        candidates.append((target.session.state or {}).get("rotation_angle"))
    for value in candidates:
        if value is None:
            continue
        try:
            angle = float(value or 0.0)
        except (TypeError, ValueError) as exc:
            raise EdcOperationError(
                SOURCE_UNAVAILABLE, "来源页保存的旋转角度无效。"
            ) from exc
        if not np.isfinite(angle):
            raise EdcOperationError(SOURCE_UNAVAILABLE, "来源页保存的旋转角度无效。")
        return angle
    return 0.0


def _runtime_for(host, target: _Target):
    """当前活动页直接用窗口；其它页面用只读视图（按页取角度、切片与裁剪）。"""
    if target.session is None or (target.is_active_source and target.is_current_page):
        return host
    params = target.spec.params or {}
    return _SourceRuntimeView(
        host,
        None if target.is_active_source else target.session,
        {
            "rotation_angle": _persisted_rotation_angle(target),
            "home_slice_info": params.get("home_slice_info"),
            "clip_ranges": params.get("clip_ranges"),
        },
    )


def _source_rotation_angle(runtime, spec, context) -> float:
    resolver = getattr(runtime, "_rotation_angle_for_spec", None)
    fallback = (
        resolver(spec) if callable(resolver) else runtime.__dict__.get("rotation_angle")
    )
    value = fallback if fallback is not None else context.get("rotation_angle", 0.0)
    try:
        angle = float(value or 0.0)
    except (TypeError, ValueError) as exc:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源旋转角度无效。") from exc
    if not np.isfinite(angle):
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源旋转角度无效。")
    return angle


def _coord_metadata(runtime):
    """来源的坐标来源／单位元数据；随 EDC 结果页冻结，离线后仍用同一诚实标签。"""
    core = getattr(runtime, "core", None)
    if core is None:
        return {}, {}
    return (
        dict(getattr(core, "coord_sources", {}) or {}),
        dict(getattr(core, "coord_units", {}) or {}),
    )


def _scope_descriptor(runtime, spec):
    resolver = getattr(runtime, "_scope_for_spec", None)
    return resolver(spec) if callable(resolver) else None


def _with_scope_metadata(runtime, spec, prepared: EdcPreparedSource) -> EdcPreparedSource:
    metadata = source_scope_metadata(
        prepared,
        _scope_descriptor(runtime, spec),
        getattr(runtime, "_scope_export_metadata", None),
    )
    return EdcPreparedSource(
        **{**prepared.__dict__, "source_scope_metadata": metadata}
    )


def _resolved_axis_params(runtime, spec):
    resolved = runtime._resolved_axis_integral_params(spec)
    axis_index = -1 if resolved is None else int(resolved.get("axis_index", -1))
    if axis_index not in (0, 1, 2):
        raise EdcOperationError(UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。")
    return resolved, axis_index


def _prepare_home_source(
    host, target: _Target, runtime, *, context=None, rotation_angle=None
) -> EdcPreparedSource:
    spec = target.spec
    params = spec.params or {}
    if context is None:
        if not target.is_current_page and params.get("home_slice_info") is not None:
            raise EdcOperationError(
                UNSUPPORTED_PAGE_KIND, "主页停在二维切片态，不能生成选区 EDC。"
            )
        if target.is_current_page:
            context = host.__dict__.get("current_render_context")
            if context is None:
                raise EdcOperationError(
                    SOURCE_UNAVAILABLE, "当前页面还没有渲染上下文。"
                )
        else:
            context = runtime._compute_render_context(spec)
            if context is None:
                raise EdcOperationError(
                    SOURCE_UNAVAILABLE, "来源页的三维上下文不可用。"
                )
    if context.get("view") != "3d":
        raise EdcOperationError(
            UNSUPPORTED_PAGE_KIND, "主页停在二维切片态，不能生成选区 EDC。"
        )
    if context.get("crop_empty"):
        raise EdcOperationError(EMPTY_SOURCE, "当前裁剪链没有剩余数据。")

    raw_data, display_coords = runtime._get_display_state_for_spec(spec)
    coords = context.get("coords") or display_coords
    if coords is None:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源坐标不可用。")
    data, full_shape, data_bounds, valid_mask = spatial_source_from_context(
        context, coords, raw_data
    )
    angle = (
        _source_rotation_angle(runtime, spec, context)
        if rotation_angle is None
        else float(rotation_angle)
    )
    time_metadata = build_time_metadata(
        coords,
        runtime._time_indices_for_spec(spec),
        params.get("time_interval"),
    )
    coord_sources, coord_units = _coord_metadata(runtime)
    prepared = EdcPreparedSource(
        data=data,
        coords=coords,
        full_shape=full_shape,
        view="3d",
        data_bounds=data_bounds,
        axis_index=None,
        normal_index_bounds=None,
        valid_mask=valid_mask,
        rotation_angle=angle,
        source_page_id=str(spec.page_id),
        source_page_kind=str(spec.page_kind),
        source_title=str(spec.title),
        data_scope_id=str(getattr(spec, "data_scope_id", "full") or "full"),
        frozen_source=freeze_edc_source(
            spec.page_kind,
            params,
            data_scope_id=getattr(spec, "data_scope_id", "full"),
            rotation_angle=angle,
            clip_ranges=context.get("clip_ranges"),
        ),
        time_metadata=time_metadata,
        coord_sources=coord_sources,
        coord_units=coord_units,
    )
    return _with_scope_metadata(runtime, spec, prepared)


def _prepare_axis_source(
    host,
    target: _Target,
    runtime,
    *,
    context=None,
    plot_axes=None,
    rotation_angle=None,
    resolved=None,
) -> EdcPreparedSource:
    spec = target.spec
    params = spec.params or {}
    if resolved is None:
        resolved = runtime._resolved_axis_integral_params(spec)
    axis_index = -1 if resolved is None else int(resolved.get("axis_index", -1))
    if axis_index not in (0, 1, 2):
        raise EdcOperationError(UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。")

    if context is None:
        if target.is_current_page:
            context = host.__dict__.get("current_render_context") or {}
            plot_axes = context.get("plot_axes") or {}
        else:
            axis_info = runtime._axis_plot_info(axis_index)
            plot_axes = {"x_key": axis_info["x_key"], "y_key": axis_info["y_key"]}
            context = {"view": "2d", "plot_axes": plot_axes}
    if context.get("view") != "2d":
        raise EdcOperationError(
            UNSUPPORTED_PAGE_KIND, "轴积分页需要二维渲染上下文。"
        )
    plot_axes = plot_axes or {}
    expected_axes = set(SPATIAL_KEYS) - {SPATIAL_KEYS[axis_index]}
    if {plot_axes.get("x_key"), plot_axes.get("y_key")} != expected_axes:
        raise EdcOperationError(
            INVALID_SELECTION, "EDC 绘图轴与积分页的积分轴不匹配。"
        )

    axis_params = copy.deepcopy(params)
    axis_params.update(copy.deepcopy(resolved))
    source_spec = runtime._build_axis_source_spec_from_params(axis_params)
    if source_spec is None:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 轴积分来源无法还原。")
    raw_data, coords = runtime._get_display_state_for_spec(spec)
    if raw_data is None or coords is None:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源数据不可用。")
    source_context = runtime._get_3d_source_context_for_axis(source_spec, raw_data)
    if source_context is None or source_context.get("view") != "3d":
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 轴积分来源不是三维来源。")
    full_shape = full_shape_from_coords(coords)
    normal_index_bounds = (
        (0, full_shape[2] - 1)
        if axis_index == 2
        else tuple(sorted((int(resolved["low"]), int(resolved["up"]))))
    )
    angle = (
        _source_rotation_angle(runtime, spec, context)
        if rotation_angle is None
        else float(rotation_angle)
    )
    data, full_shape, data_bounds, valid_mask = replay_axis_source_crops(
        page_kind=spec.page_kind,
        params=params,
        source_context=source_context,
        coords=coords,
        raw_data=raw_data,
        plot_axes=plot_axes,
        normal_index_bounds=normal_index_bounds,
        rotation_angle=angle,
    )
    source_params = source_spec.params or {}
    time_metadata = build_time_metadata(
        coords,
        runtime._time_indices_for_spec(source_spec),
        source_params.get("time_interval"),
    )
    coord_sources, coord_units = _coord_metadata(runtime)
    prepared = EdcPreparedSource(
        data=data,
        coords=coords,
        full_shape=full_shape,
        view="2d",
        data_bounds=data_bounds,
        axis_index=axis_index,
        normal_index_bounds=normal_index_bounds,
        valid_mask=valid_mask,
        rotation_angle=angle,
        source_page_id=str(spec.page_id),
        source_page_kind=str(spec.page_kind),
        source_title=str(spec.title),
        data_scope_id=str(getattr(spec, "data_scope_id", "full") or "full"),
        frozen_source=freeze_edc_source(
            spec.page_kind,
            params,
            data_scope_id=getattr(spec, "data_scope_id", "full"),
            rotation_angle=angle,
            resolved_axis_params=resolved,
        ),
        time_metadata=time_metadata,
        coord_sources=coord_sources,
        coord_units=coord_units,
    )
    return _with_scope_metadata(runtime, spec, prepared)


def _prepare_source(host, target: _Target) -> EdcPreparedSource:
    spec = target.spec
    runtime = _runtime_for(host, target)
    if spec.page_kind == "home":
        return _prepare_home_source(host, target, runtime)
    if spec.page_kind in AXIS_PAGE_KINDS:
        return _prepare_axis_source(host, target, runtime)
    raise EdcOperationError(
        UNSUPPORTED_PAGE_KIND, f"页面类型 {spec.page_kind} 不支持选区 EDC。"
    )


def build_home_source(runtime, spec, context, *, rotation_angle=None) -> EdcPreparedSource:
    """按给定上下文准备主页来源；宿主的 EDC 时间重算与创建路径共用。"""
    target = _Target(None, None, spec, True, True)
    return _prepare_home_source(
        runtime, target, runtime, context=context, rotation_angle=rotation_angle
    )


def build_axis_source(
    runtime, spec, context, plot_axes, *, rotation_angle=None
) -> EdcPreparedSource:
    """按给定上下文与绘图轴准备轴积分来源；宿主的 EDC 时间重算与创建路径共用。"""
    target = _Target(None, None, spec, True, True)
    return _prepare_axis_source(
        runtime,
        target,
        runtime,
        context=context,
        plot_axes=plot_axes,
        rotation_angle=rotation_angle,
    )


# ------------------------------------------------------------------ 结果登记
def _seed_from_source_page(host, spec, source_spec) -> None:
    """结果页沿用目标来源页的控件态与局部增强，不抄当前屏幕页。"""
    assign = getattr(host, "_assign_scope_to_spec", None)
    if callable(assign):
        assign(spec, source_spec)
    source_params = source_spec.params or {}
    control_state = copy.deepcopy(source_params.get("control_state"))
    if control_state:
        spec.params["control_state"] = control_state
    if "local_enhancement" in source_params:
        from bandscope.core.local_enhancement import defer_range_locks

        spec.params["local_enhancement"] = copy.deepcopy(
            source_params["local_enhancement"]
        )
        defer_range_locks(spec.params["local_enhancement"])


def register_analysis_page(host, request: EdcAnalysisRequest, target: _Target, result):
    """Register a frozen page under its resolved source, without borrowing another page's focus."""
    params = copy.deepcopy(result.page_params)
    if target.session is not None and not target.is_active_source:
        adder = getattr(host, "_add_page_to_session", None)
        if not callable(adder):
            raise EdcOperationError(
                SOURCE_UNAVAILABLE, "宿主不支持按数据源登记结果页。"
            )
        spec = adder(
            target.session,
            title=result.title,
            page_kind=result.page_kind,
            source_module="data_process",
            source_page_id=result.source_page_id,
            source_title=result.source_title,
            data_scope_id=result.data_scope_id,
            params=params,
        )
        if spec is None:
            raise EdcOperationError(
                SOURCE_UNAVAILABLE, "目标数据源的页面集合不可用。"
            )
        # 非活动源的结果始终静默登记回目标源，不切前台、不抢焦点。
        return str(spec.page_id), False

    page_id = str(host._make_page_id())
    spec = AnalysisPageSpec(
        page_id=page_id,
        title=str(host._make_unique_page_title(result.title)),
        page_kind=result.page_kind,
        source_module="data_process",
        source_page_id=result.source_page_id,
        source_title=result.source_title,
        data_scope_id=result.data_scope_id,
        params=params,
    )
    if target.is_current_page or target.session is None:
        host._seed_control_state_for_spec(spec)
    else:
        _seed_from_source_page(host, spec, target.spec)

    publisher = getattr(host, "_publish_result_page", None)
    if request.activate:
        if callable(publisher):
            publisher(spec)
        else:
            host.left_workspace.add_page(spec)
        return page_id, True
    background = getattr(host, "_add_page_inactive_to_active_session", None)
    if callable(background):
        background(spec)
    else:
        inactive = getattr(host.left_workspace, "add_page_inactive", None)
        if callable(inactive):
            inactive(spec)
        else:
            host.left_workspace.add_page(spec)
    return page_id, False


# ------------------------------------------------------------------ 统一入口
def run_selection_edc(host, request: Optional[EdcAnalysisRequest] = None) -> EdcAnalysisOutcome:
    """对指定来源页执行选区 EDC：解析目标、读选区、只读准备来源、计算并按归属登记。"""
    request = request or EdcAnalysisRequest()
    target = None
    try:
        target = _resolve_target(host, request)
        selections = _read_selections(host, request, target)
        prepared = _prepare_source(host, target)
        formatter = getattr(host, "_format_filename_number", None)
        result = compute_edc_from_prepared_source(
            prepared,
            selections,
            format_number=formatter if callable(formatter) else None,
        )
        result_page_id, activated = None, False
        if request.register:
            result_page_id, activated = register_analysis_page(host, request, target, result)
        return EdcAnalysisOutcome(
            ok=True,
            source_id=target.source_id,
            source_page_id=result.source_page_id,
            result_page_id=result_page_id,
            activated=activated,
            result=result,
        )
    except EdcOperationError as exc:
        return _failed_outcome(target, exc.code, exc.message)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        return _failed_outcome(
            target, SOURCE_UNAVAILABLE, str(exc) or "EDC 分析失败。"
        )


# 同层模块（结果导出等）复用的目标寻址与只读来源视图：只开放名字，不复制实现。
resolve_target = _resolve_target
runtime_for = _runtime_for
Target = _Target
SourceRuntimeView = _SourceRuntimeView


def _failed_outcome(target, code, message) -> EdcAnalysisOutcome:
    return EdcAnalysisOutcome(
        ok=False,
        source_id=getattr(target, "source_id", None),
        source_page_id=(
            str(target.spec.page_id) if target is not None else None
        ),
        error_code=code,
        error_message=message,
    )
