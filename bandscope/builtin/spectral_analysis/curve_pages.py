# -*- coding: utf-8 -*-
"""曲线页横轴服务：读取 1D/多曲线结果页的横纵轴并按页型参数结构原子写回横轴。

服务 ID：``builtin.spectral_analysis.curve_pages``（版本 ``"1.0"``）。
只依赖本插件上下文/提供者与共享纯库，不导入其他插件的内部模块。
"""
from __future__ import annotations

import copy
import re
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.core.axis_units import resolve_axis_unit
from bandscope.core.result_1d import resolve_1d_axis_key, should_flip_1d_x

from . import contexts
from .common import (
    MAX_CURVES,
    MAX_POINTS,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SLICE_DOS,
    canonical_kind,
    normalize_curve_snapshot,
    normalize_curves,
    page_params,
)
from .intervals import (
    canonical_source_kind,
    edc_recomputable,
    time_override_interval,
)
from .recompute import apply_curve_denoise

#: 服务契约 ID 与版本（定标工具经内核服务代理调用）。
CURVE_PAGES_SERVICE_ID = "builtin.spectral_analysis.curve_pages"
CURVE_PAGES_SERVICE_VERSION = "1.0"

#: 以 base_curve 单槽存储横轴的页型。
_SINGLE_BASE_CURVE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVE,
)
#: 以 base_curve / overlay_curves 存储横轴的页型。
_CURVE_SPEC_KINDS: Tuple[str, ...] = (
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_LOG_CURVE,
)
_SINGLE_CURVE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_EDC,
    PAGE_KIND_SLICE_DOS,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVE,
)
_MULTI_CURVE_KINDS: Tuple[str, ...] = (
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_GENERIC_CURVES,
)
_SUPPORTED_PAGE_KINDS: Tuple[str, ...] = _SINGLE_CURVE_KINDS + _MULTI_CURVE_KINDS
#: 可写页型：切片内强度积分页的扫描轴由来源重算，不在此列。
_WRITABLE_PAGE_KINDS: Tuple[str, ...] = (
    _SINGLE_BASE_CURVE_KINDS + _CURVE_SPEC_KINDS + (PAGE_KIND_GENERIC_CURVES,)
)

_UNIT_LABEL_RE = re.compile(r"\(([^()]*)\)\s*$")
_NON_UNIT_TOKENS = frozenset({"index", "a.u.", "arb. units", "arb.unit", "arbitrary units"})


def _failure(
    code: str,
    message: str,
    *,
    page_id: str = "",
    page_kind: str = "",
) -> Dict[str, Any]:
    return {
        "ok": False,
        "code": str(code or "input_unavailable"),
        "message": str(message or ""),
        "page_id": str(page_id or ""),
        "page_kind": str(page_kind or ""),
    }


def _write_failure(code: str, message: str) -> Dict[str, Any]:
    return {"ok": False, "code": str(code or "input_unavailable"), "message": str(message or "")}


def _coerce_x_values(values: Any) -> Optional[List[float]]:
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    if isinstance(values, (list, tuple)) and len(values) > MAX_POINTS:
        return None
    try:
        array = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError, OverflowError):
        return None
    if array.ndim == 0:
        array = array.reshape(1)
    array = array.ravel()
    if array.size == 0 or array.size > MAX_POINTS:
        return None
    if not bool(np.all(np.isfinite(array))):
        return None
    return [float(value) for value in array]


def _coerce_curve_axis(
    values: Any, *, allow_nan: bool, allow_empty: bool = False
) -> Optional[List[float]]:
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    if isinstance(values, (list, tuple)) and len(values) > MAX_POINTS:
        return None
    try:
        array = np.asarray(values, dtype=np.float64).ravel()
    except (TypeError, ValueError, OverflowError):
        return None
    if (not allow_empty and array.size == 0) or array.size > MAX_POINTS:
        return None
    if allow_nan:
        if not bool(np.all(np.isfinite(array) | np.isnan(array))):
            return None
    elif not bool(np.all(np.isfinite(array))):
        return None
    return [float(value) for value in array]


def _strict_monotonic_values(values: Any) -> bool:
    try:
        array = np.asarray(values, dtype=np.float64).ravel()
    except (TypeError, ValueError, OverflowError):
        return False
    if array.size < 2 or not bool(np.all(np.isfinite(array))):
        return False
    steps = np.diff(array)
    return bool(np.all(steps > 0) or np.all(steps < 0))


def _unit_from_label(label: Any) -> str:
    match = _UNIT_LABEL_RE.search(str(label or "").strip())
    if not match:
        return ""
    unit = str(match.group(1) or "").strip()
    if not unit or unit.lower() in _NON_UNIT_TOKENS:
        return ""
    return unit


def _apply_unit_to_label(label: Any, unit: Any) -> str:
    """保留标签文字，只替换或去掉末尾括号中的单位；空单位清空单位显示。"""
    text = str(label or "").rstrip()
    match = _UNIT_LABEL_RE.search(text)
    base = (text[: match.start()] if match else text).rstrip()
    unit_text = str(unit or "").strip()
    if not unit_text:
        return base
    if not base:
        return unit_text
    return f"{base} ({unit_text})"


def _raw_length(raw: Any, key: str) -> Optional[int]:
    if not isinstance(raw, Mapping):
        return None
    values = raw.get(key)
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    if isinstance(values, (list, tuple)) and len(values) > MAX_POINTS:
        return len(values)
    try:
        return int(np.asarray(values).ravel().size)
    except (TypeError, ValueError):
        return None


def _curve_data_issue(raw: Any) -> Optional[str]:
    if not isinstance(raw, Mapping):
        return "曲线不是映射"
    x = _coerce_curve_axis(raw.get("x_data"), allow_nan=False)
    y = _coerce_curve_axis(raw.get("y_data"), allow_nan=True)
    if x is None or y is None:
        return "x_data/y_data 不是有效数值数组或超过点数上限"
    if len(x) != len(y):
        return "x_data/y_data 长度不一致"
    return None


class CurvePagesService:
    """``builtin.spectral_analysis.curve_pages`` 服务实现。"""

    service_id = CURVE_PAGES_SERVICE_ID
    version = CURVE_PAGES_SERVICE_VERSION

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx

    def health_check(self) -> bool:
        return self._ctx is not None

    # ------------------------------------------------------------------ 内核服务访问
    def _service(self, service_id: str) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            return ctx.get_service(service_id, required=False)
        except Exception:
            return None

    def _lookup_page(self, page_id: Any):
        workspace = self._service(CORE_WORKSPACE)
        pid = str(page_id or "").strip()
        if workspace is None:
            return None, None, "", _failure("input_unavailable", "工作区服务不可用。", page_id=pid)
        if not pid:
            return workspace, None, "", _failure("not_found", "页面不存在：", page_id=pid)
        try:
            page = workspace.get_page(pid)
        except Exception as exc:
            return workspace, None, "", _failure(
                "input_unavailable", f"读取页面失败：{exc}", page_id=pid
            )
        if page is None:
            return workspace, None, "", _failure("not_found", f"页面不存在：{pid}", page_id=pid)
        raw_kind = str(getattr(page, "page_kind", "") or "")
        kind = canonical_kind(raw_kind)
        if kind not in _SUPPORTED_PAGE_KINDS:
            return workspace, page, kind, _failure(
                "unsupported_page",
                f"页面 {pid} 的页型 {raw_kind or '未知'} 不在 1D 曲线结果页范围内。",
                page_id=pid,
                page_kind=raw_kind,
            )
        return workspace, page, kind, None

    # ------------------------------------------------------------------ 提供者上下文
    def _provider_for(self, kind: str) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            contributions = ctx.contributions(EXT_PAGE_TYPES) or ()
        except Exception:
            return None
        for item in contributions:
            if canonical_kind(getattr(item, "page_kind", "")) == kind:
                return item
        return None

    def _build_context(self, page: Any, kind: str, data: Any) -> Optional[Mapping[str, Any]]:
        provider = self._provider_for(kind)
        if provider is not None:
            if kind in _MULTI_CURVE_KINDS:
                compute = getattr(provider, "compute_context", None)
                if callable(compute):
                    context = compute(page, data, None)
                    return context if isinstance(context, Mapping) else None
            build = getattr(provider, "_build_context", None)
            if callable(build):
                context = build(page, data, None)
                return context if isinstance(context, Mapping) else None
        # 提供者尚未贡献时的等价回退（与提供者实现调用同一批 contexts 纯函数）。
        if kind == PAGE_KIND_EDC:
            context = contexts.build_edc_context(page, data, ctx=self._ctx)
        elif kind == PAGE_KIND_SLICE_DOS:
            context = contexts.build_slice_dos_context(page, data, ctx=self._ctx)
        elif kind == PAGE_KIND_ENERGY_DOS:
            context = contexts.build_energy_dos_context(page, data, ctx=self._ctx)
        elif kind == PAGE_KIND_GENERIC_CURVE:
            context = contexts.build_generic_curve_context(page, data, ctx=self._ctx)
        elif kind == PAGE_KIND_CURVE_COMPARISON:
            context = contexts.build_curve_comparison_context(page, data=data, ctx=self._ctx)
        elif kind == PAGE_KIND_LOG_CURVE:
            context = contexts.build_log_curve_context(page, data=data, ctx=self._ctx)
        elif kind == PAGE_KIND_GENERIC_CURVES:
            context = contexts.build_generic_curves_context(page, ctx=self._ctx)
        else:
            return None
        return context if isinstance(context, Mapping) else None

    # ------------------------------------------------------------------ 重算判定
    @staticmethod
    def _source_page_id(page: Any, params: Mapping[str, Any]) -> str:
        candidates: List[Any] = [params.get("source_page_id")]
        source_params = params.get("source_params")
        if isinstance(source_params, Mapping):
            candidates.append(source_params.get("source_page_id"))
        slice_source = params.get("slice_source")
        if isinstance(slice_source, Mapping):
            candidates.append(slice_source.get("source_page_id"))
        candidates.append(getattr(page, "parent_page_id", None))
        for value in candidates:
            if value not in (None, ""):
                return str(value)
        return ""

    def _source_available(
        self,
        workspace: Any,
        data: Any,
        page: Any,
        params: Mapping[str, Any],
    ) -> bool:
        if workspace is None or data is None:
            return False
        source_pid = self._source_page_id(page, params)
        if not source_pid:
            return False
        try:
            source_page = workspace.get_page(source_pid)
        except Exception:
            return False
        return source_page is not None

    def _is_recomputable(
        self,
        kind: str,
        page: Any,
        params: Mapping[str, Any],
        workspace: Any,
        data: Any,
        context: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        try:
            static = False
            if kind == PAGE_KIND_EDC:
                static = bool(
                    self._source_available(workspace, data, page, params)
                    and time_override_interval(params) is not None
                    and edc_recomputable(params)
                )
            elif kind == PAGE_KIND_ENERGY_DOS:
                static = bool(
                    self._source_available(workspace, data, page, params)
                    and time_override_interval(params) is not None
                    and isinstance(params.get("source_params"), Mapping)
                    and canonical_source_kind(params.get("source_page_kind")) is not None
                )
            elif kind == PAGE_KIND_SLICE_DOS:
                static = bool(
                    isinstance(params.get("slice_source"), Mapping)
                    and self._source_available(workspace, data, page, params)
                )
            elif kind == PAGE_KIND_CURVE_COMPARISON:
                static = bool(
                    time_override_interval(params) is not None
                    and edc_recomputable(params, require_edc_kind=True)
                )
            elif kind == PAGE_KIND_LOG_CURVE:
                static = bool(
                    time_override_interval(params) is not None
                    and edc_recomputable(params, require_edc_kind=True, require_log10=True)
                )
            elif kind == PAGE_KIND_GENERIC_CURVE:
                static = bool(
                    time_override_interval(params) is not None
                    and edc_recomputable(params)
                )
            if isinstance(context, Mapping) and "_source_recomputed" in context:
                return bool(static and bool(context.get("_source_recomputed")))
            return static
        except Exception:
            return False

    # ------------------------------------------------------------------ 参数槽位
    @staticmethod
    def _curve_slots(kind: str, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
        slots: List[Dict[str, Any]] = []
        if kind in _SINGLE_BASE_CURVE_KINDS:
            raw = params.get("base_curve")
            raw_map = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}
            raw_id = str(raw_map.get("curve_id") or "")
            curve_id = raw_id or "main"
            slots.append(
                {
                    "curve_id": curve_id,
                    "storage": "base_curve",
                    "index": None,
                    "raw": raw_map,
                    "present": isinstance(raw, Mapping),
                    "aliases": {curve_id},
                }
            )
            return slots
        if kind == PAGE_KIND_SLICE_DOS:
            raw = params.get("measured_scan")
            raw_map = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}
            slots.append(
                {
                    "curve_id": "main",
                    "storage": "measured_scan",
                    "index": None,
                    "raw": raw_map,
                    "present": isinstance(raw, Mapping),
                    "aliases": {"main"},
                }
            )
            return slots
        if kind in _CURVE_SPEC_KINDS:
            base_raw = params.get("base_curve")
            base_map = copy.deepcopy(dict(base_raw)) if isinstance(base_raw, Mapping) else {}
            raw_id = str(base_map.get("curve_id") or "")
            base_id = raw_id or "legacy:base"
            slots.append(
                {
                    "curve_id": base_id,
                    "storage": "base_curve",
                    "index": None,
                    "raw": base_map,
                    "present": isinstance(base_raw, Mapping),
                    "aliases": {base_id},
                }
            )
            overlays = params.get("overlay_curves")
            overlay_list = list(overlays) if isinstance(overlays, (list, tuple)) else []
            for index, item in enumerate(overlay_list):
                if not isinstance(item, Mapping):
                    continue
                raw_map = copy.deepcopy(dict(item))
                raw_id = str(raw_map.get("curve_id") or "")
                curve_id = raw_id or f"legacy:overlay:{index}"
                slots.append(
                    {
                        "curve_id": curve_id,
                        "storage": "overlay_curves",
                        "index": index,
                        "raw": raw_map,
                        "present": True,
                        "aliases": {curve_id},
                    }
                )
            return slots
        if kind == PAGE_KIND_GENERIC_CURVES:
            spec = params.get("curves")
            spec_map = dict(spec) if isinstance(spec, Mapping) else {}
            series = spec_map.get("series")
            for index, item in enumerate(list(series) if isinstance(series, (list, tuple)) else []):
                if not isinstance(item, Mapping):
                    continue
                raw_map = copy.deepcopy(dict(item))
                curve_id = f"plugin:{index + 1}"
                slots.append(
                    {
                        "curve_id": curve_id,
                        "storage": "curves_series",
                        "index": index,
                        "raw": raw_map,
                        "present": True,
                        "aliases": {curve_id},
                    }
                )
            return slots
        return slots

    # ------------------------------------------------------------------ 参数校验
    @staticmethod
    def _validate_existing_curve_params(kind: str, params: Mapping[str, Any]) -> Optional[str]:
        if kind in _SINGLE_BASE_CURVE_KINDS:
            issue = _curve_data_issue(params.get("base_curve"))
            return f"base_curve: {issue}" if issue else None
        if kind in _CURVE_SPEC_KINDS:
            issue = _curve_data_issue(params.get("base_curve"))
            if issue:
                return f"base_curve: {issue}"
            overlays = params.get("overlay_curves")
            if overlays is None:
                return None
            if not isinstance(overlays, (list, tuple)):
                return "overlay_curves 不是列表"
            for index, item in enumerate(overlays):
                issue = _curve_data_issue(item)
                if issue:
                    return f"overlay_curves[{index}]: {issue}"
            return None
        if kind == PAGE_KIND_GENERIC_CURVES:
            spec = params.get("curves")
            if not isinstance(spec, Mapping):
                return "curves 不是映射"
            if not isinstance(spec.get("xlabel"), str) or not isinstance(spec.get("ylabel"), str):
                return "curves.xlabel/ylabel 不是字符串"
            series = spec.get("series")
            if not isinstance(series, (list, tuple)) or not 1 <= len(series) <= MAX_CURVES:
                return "curves.series 缺失或数量无效"
            for index, item in enumerate(series):
                issue = _curve_data_issue(item)
                if issue:
                    return f"curves.series[{index}]: {issue}"
            return None
        return None

    @staticmethod
    def _validate_candidate(
        kind: str,
        params: Mapping[str, Any],
        updates: Mapping[str, Any],
        policy: str,
    ) -> bool:
        candidate = dict(params)
        candidate.update(updates)
        try:
            if kind == PAGE_KIND_GENERIC_CURVES:
                return normalize_curves(candidate) is not None
            if kind in _SINGLE_BASE_CURVE_KINDS:
                normalized = normalize_curve_snapshot(candidate.get("base_curve"))
                if normalized is None:
                    return False
                x = normalized.get("x_data")
                y = np.asarray(normalized.get("y_data"), dtype=np.float64)
                return bool(
                    len(x) <= MAX_POINTS
                    and _strict_monotonic_values(x)
                    and np.all(np.isfinite(y) | np.isnan(y))
                )
            if kind in _CURVE_SPEC_KINDS:
                base = normalize_curve_snapshot(candidate.get("base_curve"))
                if base is None:
                    return False
                base_x = np.asarray(base.get("x_data"), dtype=np.float64)
                base_y = np.asarray(base.get("y_data"), dtype=np.float64)
                if (
                    base_x.size > MAX_POINTS
                    or not _strict_monotonic_values(base_x)
                    or not bool(np.all(np.isfinite(base_y) | np.isnan(base_y)))
                ):
                    return False
                overlays = candidate.get("overlay_curves")
                if overlays is None:
                    overlays = ()
                if not isinstance(overlays, (list, tuple)):
                    return False
                for item in overlays:
                    normalized = normalize_curve_snapshot(item)
                    if normalized is None:
                        return False
                    x = np.asarray(normalized.get("x_data"), dtype=np.float64)
                    y = np.asarray(normalized.get("y_data"), dtype=np.float64)
                    if (
                        x.size > MAX_POINTS
                        or not _strict_monotonic_values(x)
                        or not bool(np.all(np.isfinite(y) | np.isnan(y)))
                    ):
                        return False
                    if policy == "shared":
                        if x.size != base_x.size or not np.allclose(
                            x, base_x, rtol=1e-6, atol=1e-8
                        ):
                            return False
                return True
        except Exception:
            return False
        return False

    # ------------------------------------------------------------------ 横轴键/单位/策略
    @staticmethod
    def _resolve_x_match_policy(
        kind: str,
        context: Mapping[str, Any],
        params: Mapping[str, Any],
        view: str,
    ) -> str:
        context_policy = str(context.get("x_match_policy") or "").strip().lower()
        if context_policy in ("shared", "per_curve"):
            return context_policy
        if view == "1d":
            return "shared"
        raw_policy = str(params.get("x_match_policy") or "shared").strip().lower()
        return raw_policy if raw_policy in ("shared", "per_curve") else "shared"

    @staticmethod
    def _resolve_declared_axis_key(
        params: Mapping[str, Any], context: Mapping[str, Any]
    ) -> str:
        """上下文不带轴键时，按页面参数与横轴标签解析页面横轴角色。

        只用于告诉调用方横轴是否为 E；不参与翻转判定（翻转与渲染器同源）。
        """
        for holder in (params, params.get("base_curve"), params.get("curves")):
            if isinstance(holder, Mapping):
                candidate = holder.get("x_axis_key")
                if isinstance(candidate, str) and candidate.strip():
                    return candidate.strip()
        try:
            resolved = resolve_1d_axis_key(context)
        except Exception:
            resolved = None
        return str(resolved or "")

    @staticmethod
    def _resolve_x_unit(
        kind: str,
        params: Mapping[str, Any],
        x_axis_key: str,
        context: Mapping[str, Any],
    ) -> str:
        # 基准曲线显式 x_unit（含空串清除标记）具有最高优先级。
        if kind in _SINGLE_BASE_CURVE_KINDS or kind in _CURVE_SPEC_KINDS:
            base = params.get("base_curve")
            if isinstance(base, Mapping) and "x_unit" in base:
                value = base.get("x_unit")
                return "" if value is None else str(value).strip()
        elif kind == PAGE_KIND_GENERIC_CURVES:
            spec = params.get("curves")
            if isinstance(spec, Mapping) and "x_unit" in spec:
                value = spec.get("x_unit")
                return "" if value is None else str(value).strip()
        elif kind == PAGE_KIND_SLICE_DOS:
            measured = params.get("measured_scan")
            if isinstance(measured, Mapping) and "x_unit" in measured:
                value = measured.get("x_unit")
                return "" if value is None else str(value).strip()
        top_unit = params.get("x_unit")
        if isinstance(top_unit, str) and top_unit.strip():
            return top_unit.strip()
        source_units = params.get("source_coord_units")
        if isinstance(source_units, Mapping) and x_axis_key:
            lookup_keys = [x_axis_key, str(x_axis_key).upper(), str(x_axis_key).lower()]
            for key in lookup_keys:
                if key in source_units:
                    unit = str(source_units.get(key) or "").strip()
                    return str(resolve_axis_unit(x_axis_key, unit) or "")
        labels: List[Any] = []
        if kind in _SINGLE_BASE_CURVE_KINDS or kind in _CURVE_SPEC_KINDS:
            base = params.get("base_curve")
            if isinstance(base, Mapping):
                labels.append(base.get("xlabel"))
        elif kind == PAGE_KIND_GENERIC_CURVES:
            spec = params.get("curves")
            if isinstance(spec, Mapping):
                labels.append(spec.get("xlabel"))
        elif kind == PAGE_KIND_SLICE_DOS:
            labels.append(params.get("xlabel"))
            measured = params.get("measured_scan")
            if isinstance(measured, Mapping):
                labels.append(measured.get("xlabel"))
        labels.append(context.get("xlabel"))
        for label in labels:
            unit = _unit_from_label(label)
            if unit:
                return unit
        return str(resolve_axis_unit(x_axis_key, "") or "")

    # ------------------------------------------------------------------ 读取
    def _read_state(
        self,
        page: Any,
        kind: str,
        params: Mapping[str, Any],
        workspace: Any,
        data: Any,
    ) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        pid = str(getattr(page, "page_id", "") or "")
        raw_kind = str(getattr(page, "page_kind", "") or "")
        issue = self._validate_existing_curve_params(kind, params)
        if issue:
            return None, _failure(
                "context_unavailable",
                f"页面 {pid} 参数异常：{issue}",
                page_id=pid,
                page_kind=raw_kind,
            )
        try:
            context = self._build_context(page, kind, data)
            context = apply_curve_denoise(self._ctx, page, context)
        except Exception as exc:
            return None, _failure(
                "context_unavailable",
                f"无法构建页面 {pid} 的曲线上下文：{exc}",
                page_id=pid,
                page_kind=raw_kind,
            )
        if context is None:
            return None, _failure(
                "context_unavailable",
                f"无法构建页面 {pid} 的曲线上下文。",
                page_id=pid,
                page_kind=raw_kind,
            )
        context_view = str(context.get("view") or "")
        if context_view == "1d":
            view = "1d"
            context_curves = [context]
        elif context_view == "1d_comparison":
            view = "curves"
            context_curves = [
                item for item in (context.get("curves") or ()) if isinstance(item, Mapping)
            ]
        else:
            return None, _failure(
                "context_unavailable",
                f"页面 {pid} 的上下文视图 {context_view or '未知'} 不是 1D 曲线视图。",
                page_id=pid,
                page_kind=raw_kind,
            )
        if not context_curves:
            return None, _failure(
                "context_unavailable",
                f"页面 {pid} 没有可用的曲线。",
                page_id=pid,
                page_kind=raw_kind,
            )

        # 翻转判定与提供者渲染器同源：只用上下文显式 x_axis_key，不从 xlabel 反推。
        render_axis_key = str(context.get("x_axis_key") or "")
        e_flipped = bool(
            should_flip_1d_x(
                render_axis_key, display_e_flip=bool(params.get("e_flipped", False))
            )
        )
        # 页面横轴角色：上下文显式声明优先；上下文不带轴键的页型（通用曲线、通用曲线组）
        # 按页面参数与横轴标签解析，供调用方判断横轴是否为 E。解析出的角色不参与翻转判定，
        # 因此不会与渲染器的实际镜像状态不一致。
        x_axis_key = render_axis_key or self._resolve_declared_axis_key(params, context)
        x_unit = self._resolve_x_unit(kind, params, x_axis_key, context)
        page_recomputable = self._is_recomputable(
            kind, page, params, workspace, data, context
        )
        x_match_policy = self._resolve_x_match_policy(kind, context, params, view)

        workspace_source_id = str(getattr(page, "source_id", "") or "") or None
        if workspace_source_id is None:
            source_pid = self._source_page_id(page, params)
            if source_pid and workspace is not None:
                try:
                    source_page = workspace.get_page(source_pid)
                except Exception:
                    source_page = None
                if source_page is not None:
                    workspace_source_id = str(getattr(source_page, "source_id", "") or "") or None

        slots = self._curve_slots(kind, params)
        slot_by_id = {slot["curve_id"]: slot for slot in slots}
        curves_out: List[Dict[str, Any]] = []
        curve_lengths: Dict[str, int] = {}
        # 逐线采样的比较页裁剪后，部分曲线可能完全落在区间外，保留其 ID 和顺序。
        allow_empty = view == "curves" and bool(params.get("curve_x_crops"))
        for index, curve in enumerate(context_curves):
            x_values = _coerce_curve_axis(curve.get("x_data"), allow_nan=False, allow_empty=allow_empty)
            y_values = _coerce_curve_axis(curve.get("y_data"), allow_nan=True, allow_empty=allow_empty)
            if (
                x_values is None
                or y_values is None
                or len(x_values) != len(y_values)
            ):
                return None, _failure(
                    "context_unavailable",
                    f"页面 {pid} 的曲线数据无效或超过点数上限。",
                    page_id=pid,
                    page_kind=raw_kind,
                )
            curve_id = str(curve.get("curve_id") or "")
            slot: Optional[Dict[str, Any]] = None
            if curve_id:
                slot = slot_by_id.get(curve_id)
            if slot is None and len(context_curves) == 1 and len(slots) == 1:
                slot = slots[0]
            if not curve_id:
                if slot is not None:
                    curve_id = slot["curve_id"]
                elif view == "1d":
                    curve_id = "main"
                elif index == 0:
                    curve_id = "legacy:base"
                else:
                    curve_id = f"legacy:overlay:{index - 1}"
            label = str(
                curve.get("label")
                or curve.get("source_title")
                or curve.get("title")
                or getattr(page, "title", "")
                or ""
            )
            is_base = True if view == "1d" else bool(curve.get("is_base", index == 0))
            curve_source_id = workspace_source_id
            if slot is not None and isinstance(slot.get("raw"), Mapping):
                raw_source = slot["raw"].get("source_id")
                if raw_source not in (None, ""):
                    curve_source_id = str(raw_source)
            curves_out.append(
                {
                    "curve_id": curve_id,
                    "is_base": bool(is_base),
                    "label": label,
                    "x_data": x_values,
                    "y_data": y_values,
                    "source_id": curve_source_id,
                    "recomputable": bool(page_recomputable),
                }
            )
            curve_lengths[curve_id] = len(x_values)
            if slot is not None:
                curve_lengths[slot["curve_id"]] = len(x_values)

        base_curve_id: Optional[str] = None
        for curve in curves_out:
            if bool(curve.get("is_base")):
                base_curve_id = str(curve.get("curve_id") or "") or None
                break
        if base_curve_id is None and curves_out:
            base_curve_id = str(curves_out[0].get("curve_id") or "") or None

        state: Dict[str, Any] = {
            "view": view,
            "x_axis_key": x_axis_key,
            "x_unit": x_unit,
            "y_unit": str(context.get("y_unit") or ""),
            "e_flipped": bool(e_flipped),
            "recomputable": bool(page_recomputable),
            "x_match_policy": x_match_policy,
            "base_curve_id": base_curve_id,
            "source_id": workspace_source_id,
            "curves": curves_out,
            "_slots": slots,
            "_curve_lengths": curve_lengths,
        }
        return state, None

    def read_curve_axes(self, page_id: Any = "") -> Dict[str, Any]:
        """读取曲线结果页的横轴角色、单位、镜像/重算标记与逐曲线数据。"""
        try:
            workspace, page, kind, failure = self._lookup_page(page_id)
            if failure is not None:
                return failure
            assert page is not None
            params = page_params(page)
            data = self._service(CORE_DATA)
            state, failure = self._read_state(page, kind, params, workspace, data)
            if failure is not None:
                return failure
            assert state is not None
            result: Dict[str, Any] = {
                "ok": True,
                "code": "ok",
                "message": "已读取曲线页横纵轴。",
                "page_id": str(getattr(page, "page_id", "") or page_id or ""),
                "page_kind": str(getattr(page, "page_kind", "") or ""),
            }
            for key in (
                "view",
                "x_axis_key",
                "x_unit",
                "y_unit",
                "e_flipped",
                "recomputable",
                "x_match_policy",
                "base_curve_id",
                "source_id",
                "curves",
            ):
                result[key] = state[key]
            return result
        except Exception as exc:
            return _failure(
                "input_unavailable",
                f"读取曲线页失败：{exc}",
                page_id=str(page_id or ""),
            )

    # ------------------------------------------------------------------ 写入
    @staticmethod
    def _updated_curve_dict(raw: Mapping[str, Any], x_values: List[float], unit_value: str) -> Dict[str, Any]:
        updated = copy.deepcopy(dict(raw))
        updated["x_data"] = list(x_values)
        updated["x_unit"] = unit_value
        if unit_value or "xlabel" in updated:
            updated["xlabel"] = _apply_unit_to_label(updated.get("xlabel"), unit_value)
        return updated

    def write_curve_x(
        self,
        page_id: Any = "",
        curves: Any = None,
        x_unit: Any = "",
    ) -> Dict[str, Any]:
        """按页型参数结构原子写入曲线横轴（单次 update_page_params）。"""
        try:
            workspace, page, kind, failure = self._lookup_page(page_id)
            if failure is not None:
                return _write_failure(failure["code"], failure["message"])
            assert page is not None
            if kind not in _WRITABLE_PAGE_KINDS:
                raw_kind = str(getattr(page, "page_kind", "") or kind)
                return _write_failure(
                    "unsupported_page",
                    f"页型 {raw_kind} 不支持写入曲线横轴（扫描轴由来源重算）。",
                )
            pid = str(getattr(page, "page_id", "") or page_id or "")
            params = page_params(page)
            data = self._service(CORE_DATA)
            state, failure = self._read_state(page, kind, params, workspace, data)
            if failure is not None:
                return _write_failure(failure["code"], failure["message"])
            assert state is not None

            if isinstance(curves, (str, bytes, Mapping)) or not isinstance(curves, (list, tuple)):
                return _write_failure("invalid_params", "curves 必须是曲线写入项列表。")
            if not curves:
                return _write_failure("invalid_params", "curves 不能为空。")

            slots: List[Dict[str, Any]] = list(state["_slots"])
            alias_map: Dict[str, Dict[str, Any]] = {}
            for slot in slots:
                for alias in slot["aliases"]:
                    alias_map.setdefault(alias, slot)
            curve_lengths: Mapping[str, int] = state["_curve_lengths"]
            parsed: List[Tuple[Dict[str, Any], str, List[float]]] = []
            seen_slots = set()
            for item in curves:
                if not isinstance(item, Mapping):
                    return _write_failure(
                        "invalid_params", "curves 的每一项必须是包含 curve_id 与 x_data 的映射。"
                    )
                raw_id = item.get("curve_id")
                if not isinstance(raw_id, str) or not raw_id:
                    return _write_failure("invalid_params", "曲线缺少有效的 curve_id。")
                slot = alias_map.get(raw_id)
                if slot is None:
                    return _write_failure("curve_not_found", f"页面中不存在曲线：{raw_id}")
                slot_key = slot["curve_id"]
                if slot_key in seen_slots:
                    return _write_failure("invalid_params", f"曲线 {raw_id} 在写入列表中重复出现。")
                x_values = _coerce_x_values(item.get("x_data"))
                if x_values is None:
                    return _write_failure(
                        "invalid_params",
                        f"曲线 {raw_id} 的 x_data 必须是有限数值数组且不超过点数上限。",
                    )
                expected = curve_lengths.get(slot_key)
                if expected is None:
                    expected = _raw_length(slot.get("raw"), "x_data")
                if expected is not None and len(x_values) != int(expected):
                    return _write_failure(
                        "length_mismatch",
                        f"曲线 {raw_id} 的新横轴长度 {len(x_values)} 与原横轴长度 {int(expected)} 不一致。",
                    )
                seen_slots.add(slot_key)
                parsed.append((slot, raw_id, x_values))

            policy = str(state.get("x_match_policy") or "shared")
            if policy == "shared":
                first_x = parsed[0][2]
                first_array = np.asarray(first_x, dtype=np.float64)
                for _slot, curve_id, x_values in parsed[1:]:
                    if len(x_values) != len(first_x) or not np.array_equal(
                        np.asarray(x_values, dtype=np.float64), first_array
                    ):
                        return _write_failure(
                            "x_mismatch",
                            f"共享横轴页面要求所有曲线写入相同的横轴（曲线 {curve_id} 与其他曲线不一致）。",
                        )
                target_x = list(first_x)
                changes = [(slot, target_x) for slot in slots]
            else:
                changes = [(slot, x_values) for slot, _raw_id, x_values in parsed]

            # 所有目标槽位（含被上下文过滤掉的隐藏曲线）都必须存在且原 x/y 长度与新横轴一致。
            for slot, x_values in changes:
                if not bool(slot.get("present")) or not isinstance(slot.get("raw"), Mapping):
                    return _write_failure(
                        "invalid_params",
                        f"页面参数缺少曲线 {slot.get('curve_id')} 的存储结构，无法写入横轴。",
                    )
                raw_x_len = _raw_length(slot.get("raw"), "x_data")
                raw_y_len = _raw_length(slot.get("raw"), "y_data")
                if raw_x_len is None or raw_y_len is None:
                    return _write_failure(
                        "invalid_params",
                        f"曲线 {slot.get('curve_id')} 参数缺少有效的 x_data/y_data。",
                    )
                if raw_x_len != len(x_values) or raw_y_len != len(x_values):
                    return _write_failure(
                        "length_mismatch",
                        f"曲线 {slot.get('curve_id')} 原横纵轴长度 ({raw_x_len}, {raw_y_len}) 与新横轴长度 {len(x_values)} 不一致。",
                    )

            unit_value = "" if x_unit is None else str(x_unit).strip()
            if (policy == "per_curve" and kind == PAGE_KIND_GENERIC_CURVES
                    and len(changes) != len(slots) and unit_value != state.get("x_unit")):
                return _write_failure("invalid_params", "逐线更新不允许改变全组单位，请同时更新全部横轴。")
            if policy == "per_curve" and kind in _CURVE_SPEC_KINDS:
                base_slot = next(
                    (slot for slot in slots if slot.get("storage") == "base_curve"), None
                )
                target_slots = {id(slot) for slot, _x in changes}
                if base_slot is not None and id(base_slot) not in target_slots:
                    base_unit = str(state.get("x_unit") or "").strip()
                    if unit_value != base_unit:
                        return _write_failure(
                            "invalid_params",
                            "逐曲线页只支持与基准曲线一致的单位："
                            f"基准单位 {base_unit!r}，写入单位 {unit_value!r}。",
                        )

            updates: Dict[str, Any] = {}
            if kind in _SINGLE_BASE_CURVE_KINDS or kind in _CURVE_SPEC_KINDS:
                chosen = {
                    (slot["storage"], slot["index"]): x_values
                    for slot, x_values in changes
                }
                base_key = ("base_curve", None)
                base = params.get("base_curve")
                if base_key in chosen:
                    if not isinstance(base, Mapping):
                        return _write_failure(
                            "invalid_params", "页面参数缺少 base_curve，无法写入横轴。"
                        )
                    updates["base_curve"] = self._updated_curve_dict(
                        base, chosen[base_key], unit_value
                    )
                overlay_keys = [key for key in chosen if key[0] == "overlay_curves"]
                if overlay_keys:
                    overlays = params.get("overlay_curves")
                    if not isinstance(overlays, (list, tuple)):
                        return _write_failure(
                            "invalid_params",
                            "页面参数缺少 overlay_curves，无法写入横轴。",
                        )
                    new_overlays: List[Any] = []
                    for index, item in enumerate(list(overlays)):
                        key = ("overlay_curves", index)
                        if key in chosen:
                            if not isinstance(item, Mapping):
                                return _write_failure(
                                    "invalid_params",
                                    f"overlay_curves[{index}] 不是有效的曲线参数。",
                                )
                            new_overlays.append(
                                self._updated_curve_dict(item, chosen[key], unit_value)
                            )
                        else:
                            new_overlays.append(copy.deepcopy(item))
                    updates["overlay_curves"] = new_overlays
            elif kind == PAGE_KIND_GENERIC_CURVES:
                spec = params.get("curves")
                if not isinstance(spec, Mapping):
                    return _write_failure(
                        "invalid_params", "页面参数缺少 curves，无法写入横轴。"
                    )
                series = spec.get("series")
                if not isinstance(series, (list, tuple)):
                    return _write_failure(
                        "invalid_params", "页面参数缺少 curves.series，无法写入横轴。"
                    )
                chosen = {
                    (slot["storage"], slot["index"]): x_values
                    for slot, x_values in changes
                }
                new_series: List[Any] = []
                for index, item in enumerate(list(series)):
                    key = ("curves_series", index)
                    if key in chosen:
                        if not isinstance(item, Mapping):
                            return _write_failure(
                                "invalid_params",
                                f"curves.series[{index}] 不是有效的曲线参数。",
                            )
                        updated = copy.deepcopy(dict(item))
                        updated["x_data"] = list(chosen[key])
                        updated["x_unit"] = unit_value
                        if "xlabel" in updated:
                            updated["xlabel"] = _apply_unit_to_label(
                                updated.get("xlabel"), unit_value
                            )
                        new_series.append(updated)
                    else:
                        new_series.append(copy.deepcopy(item))
                new_spec = copy.deepcopy(dict(spec))
                new_spec["series"] = new_series
                new_spec["x_unit"] = unit_value
                if unit_value or "xlabel" in new_spec:
                    new_spec["xlabel"] = _apply_unit_to_label(
                        new_spec.get("xlabel"), unit_value
                    )
                updates["curves"] = new_spec
            else:
                return _write_failure("unsupported_page", f"不支持的页型：{kind}")

            if not updates:
                return _write_failure("invalid_params", "没有可写入的横轴更新。")
            if not self._validate_candidate(kind, params, updates, policy):
                return _write_failure(
                    "invalid_params",
                    "写入后的页面参数未通过页型归一化校验（长度/单调性/共享横轴/y 合法性）。",
                )
            try:
                receipt = workspace.update_page_params(pid, updates, recompute=True)
            except Exception as exc:
                return _write_failure("update_failed", f"写入页面参数失败：{exc}")
            if not bool(getattr(receipt, "ok", False)):
                code = str(getattr(receipt, "code", "") or "update_failed")
                message = str(getattr(receipt, "message", "") or "写入页面参数失败。")
                return _write_failure(code, message)
            return {"ok": True, "code": "ok", "message": "曲线横轴已更新。"}
        except Exception as exc:
            return _write_failure("input_unavailable", f"写入曲线横轴失败：{exc}")


__all__ = [
    "CURVE_PAGES_SERVICE_ID",
    "CURVE_PAGES_SERVICE_VERSION",
    "CurvePagesService",
]
