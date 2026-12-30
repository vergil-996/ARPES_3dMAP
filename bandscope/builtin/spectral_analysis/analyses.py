# -*- coding: utf-8 -*-
"""``builtin.spectral_analysis`` 的外部能谱分析扩展目录（``ext.spectral_analyses``）。"""
from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import SpectralAnalysisRequest
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.params import ParameterSchema
from bandscope.contracts.services import EXT_SPECTRAL_ANALYSES
from bandscope.core.view_recipe import digest, plain
from bandscope.processing.scientific_analysis import snapshot_in_axis_order

from .common import MAX_POINTS, PAGE_KIND_GENERIC_CURVE, PAGE_KIND_GENERIC_MAP2D, normalize_map, page_params

SPECTRAL_ANALYSIS_POINT_VERSION = "1.0"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


class SpectralAnalysisCatalog:
    """按页面语义、选区和维度发现并执行 ``ext.spectral_analyses`` 外部能谱分析动作。"""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._registered = False

    def register_with_kernel(self, ctx: Any = None) -> None:
        if ctx is not None:
            self._ctx = ctx
        if self._ctx is None or self._registered:
            return
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return
        ext.define_point(
            EXT_SPECTRAL_ANALYSES,
            version=SPECTRAL_ANALYSIS_POINT_VERSION,
            description="按页面数据语义、选区和维度发现并生成通用曲线/二维结果的能谱分析动作",
        )
        self._registered = True

    @staticmethod
    def _check_compatibility(
        meta: Mapping[str, Any],
        semantics: Optional[Mapping[str, Any]],
        selection: Optional[Mapping[str, Any]],
    ) -> Tuple[bool, str]:
        if not isinstance(semantics, Mapping):
            return False, "目标页面不存在或无法读取页面数据语义。"
        req_kinds = [str(k).lower() for k in (meta.get("required_data_kinds") or ()) if str(k).strip()]
        page_kinds = [str(k).lower() for k in (semantics.get("data_kinds") or ())]
        if req_kinds and not any(k in page_kinds for k in req_kinds):
            return (
                False,
                f"当前页数据维度 {page_kinds or ['未知']} 不满足分析要求 {req_kinds}。",
            )
        req_axes = [str(a).lower() for a in (meta.get("required_axes") or ()) if str(a).strip()]
        page_axes = {str(a).lower() for a in (semantics.get("axis_roles") or ())}
        missing_axes = [a for a in req_axes if a not in page_axes]
        if missing_axes:
            return False, f"当前页缺少分析所需的必要轴：{', '.join(missing_axes)}。"
        required_units = meta.get("required_units")
        if isinstance(required_units, Mapping):
            units = {str(a.get("role")).lower(): a.get("unit") for a in semantics.get("axes", ())}
            for role, unit in required_units.items():
                if units.get(str(role).lower()) != unit:
                    return False, f"分析要求 {role} 轴单位为 {unit}。"
        if bool(meta.get("requires_selection", False)):
            if not bool(semantics.get("supports_selection", False)):
                return False, "当前页不支持框选，无法启动需要选区的分析。"
            has_sel = bool(selection and (selection.get("bounds") or selection.get("entries")))
            if not has_sel:
                return False, "请先在页面上创建至少一个框选区域。"
        return True, ""

    def discover_for_page(
        self,
        page_id: Optional[str],
        *,
        workspace: Any = None,
        crop_svc: Any = None,
        data: Any = None,
    ) -> Tuple[Dict[str, Any], ...]:
        """发现全部已注册分析，并按当前页语义/选区给出精确的可用性与不可用原因。"""
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            return ()
        semantics = None
        if workspace is not None and page_id and hasattr(workspace, "describe_page_semantics"):
            try:
                semantics = workspace.describe_page_semantics(page_id)
            except Exception:
                semantics = None
        selection = None
        if crop_svc is None and self._ctx is not None:
            try:
                crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            except Exception:
                crop_svc = None
        if crop_svc is not None and page_id:
            try:
                selection = crop_svc.get_selection_snapshot(page_id=page_id)
            except Exception:
                selection = None

        results: List[Dict[str, Any]] = []
        try:
            descs = ext.list(EXT_SPECTRAL_ANALYSES, available_only=False)
        except Exception:
            descs = ()
        unavailable = ""
        # 派生页可继承母体的轴清单。只有存在可见贡献时才读取实际页面。
        if descs and semantics and data is not None:
            try:
                snap = data.capture_view_data(page_id=page_id, scope="page_raw")
                semantics = _snapshot_semantics(semantics, snap, page_id, semantics.get("source_id"))
            except Exception as exc:
                unavailable = f"无法核实页面数值：{exc}"
        for desc in descs:
            meta = dict(getattr(desc, "metadata", None) or {})
            base_avail = bool(getattr(desc, "available", True))
            base_reason = str(getattr(desc, "unavailable_reason", "") or "")
            if base_avail and unavailable:
                compat_ok, compat_reason = False, unavailable
            elif base_avail:
                compat_ok, compat_reason = self._check_compatibility(meta, semantics, selection)
            else:
                compat_ok, compat_reason = False, base_reason
            schema = meta.get("schema")
            results.append(
                {
                    "analysis_id": str(getattr(desc, "contribution_id", "") or ""),
                    "display_name": str(getattr(desc, "display_name", "") or ""),
                    "description": str(getattr(desc, "description", "") or ""),
                    "owner_plugin_id": str(getattr(desc, "owner_plugin_id", "") or ""),
                    "version": str(getattr(desc, "version", "1.0") or "1.0"),
                    "result_kind": str(meta.get("result_kind") or "curve"),
                    "required_data_kinds": list(meta.get("required_data_kinds") or ()),
                    "required_axes": list(meta.get("required_axes") or ()),
                    "required_units": dict(meta.get("required_units") or {}),
                    "requires_selection": bool(meta.get("requires_selection", False)),
                    "available": bool(compat_ok),
                    "unavailable_reason": compat_reason,
                    "params_schema": schema.to_json_schema() if isinstance(schema, ParameterSchema) else None,
                }
            )
        return tuple(results)

    def _prepare(
        self, analysis_id: str, page_id: str, *, workspace: Any, data: Any,
        params: Optional[Mapping[str, Any]], crop_svc: Any = None, result_page: Any = None,
        mode: str = "current",
    ) -> "_PreparedAnalysis":
        aid = str(analysis_id or "").strip()
        pid = str(page_id or "").strip()
        if not aid or not pid or mode not in ("original", "current") or (
            params is not None and not isinstance(params, Mapping)
        ):
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "请提供分析 ID、源页面和有效的参数字典。")
        page = workspace.get_page(pid)
        if page is None:
            raise BandScopeError(ErrorCode.NO_SOURCE_PAGE, f"找不到源页面：{pid}")
        if result_page is not None and (
            result_page.parent_page_id != pid or result_page.source_id != page.source_id
        ):
            raise BandScopeError(ErrorCode.NO_SOURCE_PAGE, "结果记录的来源与当前父页不一致。")

        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            raise BandScopeError(ErrorCode.PLUGIN_PROVIDER_MISSING, "扩展目录不可用。")
        handle = ext.resolve(EXT_SPECTRAL_ANALYSES, aid)
        desc = handle.descriptor
        previous = {}
        if result_page is not None:
            previous = page_params(result_page)["external_analysis"]
            if (previous.get("version") != desc.version
                    or previous.get("provider_plugin_id") != desc.owner_plugin_id
                    or previous.get("provider_version", desc.owner_version) != desc.owner_version
                    or previous.get("param_version", desc.param_version) != desc.param_version):
                raise BandScopeError(ErrorCode.VERSION_INCOMPATIBLE, "来源算法或参数版本已变化，请重新运行分析。")
        meta = dict(desc.metadata or {})
        schema = meta.get("schema")
        canonical = dict(params or {})
        if isinstance(schema, ParameterSchema):
            validation = schema.validate(canonical)
            if not validation.ok:
                raise BandScopeError(
                    ErrorCode.INVALID_PARAMS, "分析参数校验失败：" + "；".join(validation.errors),
                    details={"errors": list(validation.errors)},
                )
            canonical = dict(validation.params)

        semantics = workspace.describe_page_semantics(pid)
        if crop_svc is None:
            crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
        selection = None
        revision = None
        if crop_svc is not None:
            selection = crop_svc.get_selection_snapshot(page_id=pid)
            if not isinstance(selection, Mapping) or not selection.get("ok") or selection.get("page_id") != pid:
                raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "无法核实源页选区。")
            revision = selection.get("revision")
        if mode == "original":
            if not previous.get("input_digest") or "selection" not in previous:
                raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "原输入或选区记录缺失，可按当前条件重新分析。")
            selection = copy.deepcopy(previous["selection"])
        if not isinstance(semantics, Mapping):
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "无法读取来源页面语义。")
        snapshot = data.capture_view_data(page_id=pid, scope="page_raw")
        actual = _snapshot_semantics(semantics, snapshot, pid, page.source_id)
        compatible, reason = self._check_compatibility(meta, actual, selection)
        if not compatible:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, reason)
        frozen = None
        if selection is not None:
            frozen = plain({k: v for k, v in selection.items() if k not in ("page_id", "view_id", "mask")})
            selection = dict(copy.deepcopy(frozen), page_id=pid, view_id=None,
                             mask=_selection_mask(snapshot, frozen.get("bounds")))
        request = SpectralAnalysisRequest(
            analysis_id=aid, page_id=pid, page_kind=page.page_kind,
            semantics=copy.deepcopy(actual), snapshot=snapshot,
            selection=selection, params=copy.deepcopy(canonical),
        )
        record = {
            "schema_version": 2, "analysis_id": aid,
            "provider_plugin_id": desc.owner_plugin_id, "version": desc.version,
            "provider_version": desc.owner_version,
            "param_version": desc.param_version, "source_page_id": pid,
            "params": copy.deepcopy(canonical), "selection": frozen, "mode": mode,
            "data_generation": snapshot.data_generation, "params_revision": _revision(page),
            "transforms": list(snapshot.metadata.get("applied_transforms") or ()),
        }
        expected = previous.get("input_digest") if mode == "original" else None
        return _PreparedAnalysis(request, handle, page, result_page, record, crop_svc, revision, expected)

    @staticmethod
    def _commit(job: "_PreparedAnalysis", raw: Any, *, workspace: Any,
                open_view: bool, activate: bool) -> Dict[str, Any]:
        if not job.handle.is_valid():
            raise BandScopeError(ErrorCode.STALE_INSTANCE, "分析算法已被停用或替换。")
        current = workspace.get_page(job.page.page_id)
        if (current is None or current.source_id != job.page.source_id
                or _revision(current) != job.record["params_revision"]):
            raise BandScopeError(ErrorCode.REVISION_CONFLICT, "计算期间源页面已变化。")
        if current.source_id:
            source = next((s for s in workspace.list_sources() if s.source_id == current.source_id), None)
            if source is None or source.data_generation != job.record["data_generation"]:
                raise BandScopeError(ErrorCode.DATA_GENERATION_STALE, "计算期间源数据已变化。")
        if job.crop is not None:
            live = job.crop.get_selection_snapshot(page_id=current.page_id)
            if not live.get("ok") or live.get("revision") != job.selection_revision:
                raise BandScopeError(ErrorCode.REVISION_CONFLICT, "计算期间选区已变化。")
        desc = job.handle.descriptor
        kind, params, title = _result_params(raw, desc)
        params["external_analysis"] = job.record
        target = job.result_page
        if target is None:
            receipt = workspace.create_page(
                kind, source_id=current.source_id, parent_page_id=current.page_id,
                params=params, title=title, open_view=open_view, activate=activate,
            )
        else:
            if target.page_kind != kind:
                raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "重算结果类型与原页不同。")
            latest = workspace.get_page(target.page_id)
            if (latest is None or latest.parent_page_id != current.page_id
                    or latest.source_id != current.source_id or _revision(latest) != _revision(target)):
                raise BandScopeError(ErrorCode.REVISION_CONFLICT, "计算期间结果页面已变化。")
            receipt = workspace.update_page_params(target.page_id, params, expected_params_revision=_revision(target))
        return {
            "ok": receipt.ok, "code": receipt.code, "message": receipt.message,
            "page_id": receipt.page_id if target is None else target.page_id,
            "view_id": receipt.view_id, "page_kind": kind, "analysis_record": job.record,
            "page_registered": receipt.page_registered, "view_opened": receipt.view_opened,
        }

    def _execute(self, analysis_id: str, page_id: str, *, workspace: Any, data: Any,
                 params: Optional[Mapping[str, Any]], crop_svc: Any, open_view: bool,
                 activate: bool, result_page: Any = None, submit=None, mode="current") -> Dict[str, Any]:
        try:
            job = self._prepare(analysis_id, page_id, workspace=workspace, data=data,
                                params=params, crop_svc=crop_svc, result_page=result_page, mode=mode)
            if submit is not None:
                return submit(job, open_view=open_view, activate=activate)
            raw = job.invoke()
            return self._commit(job, raw, workspace=workspace, open_view=open_view, activate=activate)
        except BandScopeError as exc:
            return exc.to_receipt()
        except Exception as exc:
            return {"ok": False, "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"分析 {analysis_id} 执行失败：{exc}"}

    def run_analysis(
        self, analysis_id: str, page_id: str, *, params: Optional[Mapping[str, Any]] = None,
        workspace: Any, data: Any, compute: Any = None, crop_svc: Any = None,
        open_view: bool = True, activate: bool = True, submit=None,
    ) -> Dict[str, Any]:
        return self._execute(analysis_id, page_id, workspace=workspace, data=data,
                             params=params, crop_svc=crop_svc, open_view=open_view, activate=activate, submit=submit)

    def recompute_analysis_page(
        self, result_page_id: str, *, params_override: Optional[Mapping[str, Any]] = None,
        workspace: Any, data: Any, crop_svc: Any = None, mode: str = "original", submit=None,
    ) -> Dict[str, Any]:
        page = workspace.get_page(result_page_id)
        if page is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "找不到结果页面。"}
        record = page_params(page).get("external_analysis")
        if (not isinstance(record, Mapping) or not isinstance(record.get("params", {}), Mapping)
                or (params_override is not None and not isinstance(params_override, Mapping))):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "外部分析记录或参数无效。"}
        src_pid = record.get("source_page_id", page.parent_page_id)
        if not src_pid:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "缺少分析来源。"}
        params = dict(record.get("params", {}))
        params.update(params_override or {})
        return self._execute(record.get("analysis_id"), src_pid, workspace=workspace, data=data,
                             params=params, crop_svc=crop_svc, open_view=False, activate=False, result_page=page,
                             mode=mode, submit=submit)


def _revision(page):
    return page.provenance.get("params_revision", 0)


def _snapshot_semantics(semantics, snapshot, pid, source_id):
    if (snapshot is None or snapshot.page_id != pid
            or (snapshot.source_id or "") != (source_id or "")):
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "页面数值来源与目标页不一致。")
    try:
        snapshot_in_axis_order(snapshot)
    except (TypeError, ValueError) as exc:
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, str(exc)) from exc
    kind = snapshot.kind.value
    if kind not in (semantics.get("data_kinds") or ()):
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "数值维度与源页声明不一致。")
    axes = [{"role": str(a.role).lower(), "unit": a.unit, "label": a.label, "length": len(a.values)}
            for a in snapshot.axes[:snapshot.array.ndim]]
    return dict(semantics, data_kinds=[kind], axes=axes, axis_roles=[a["role"] for a in axes])


def _selection_mask(snapshot, bounds):
    """按实际维序重放物理边界，不能用方阵边长推测 mask 朝向。"""
    if not bounds:
        return None
    n = snapshot.array.ndim
    if len(bounds) != n * 2:
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "选区维度与分析输入不匹配。")
    layout = tuple(snapshot.metadata.get("array_axis_order", range(n)))
    mask = np.isfinite(snapshot.array)
    if snapshot.mask is not None:
        mask &= snapshot.mask
    for i, axis in enumerate(snapshot.axes[:n]):
        low, high = sorted(bounds[i * 2:i * 2 + 2])
        shape = [1] * n
        shape[layout.index(i)] = -1
        mask &= ((axis.values >= low) & (axis.values <= high)).reshape(shape)
    if not mask.any():
        raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "选区内没有有效样本。")
    mask.flags.writeable = False
    return mask


def _input_digest(snapshot, cancel):
    """按值核实重开后的同一输入。工作线程分块读取非连续数组，不把体数组写入配方。"""
    h = hashlib.sha256()
    axes = [(a.role, a.label, a.unit, a.values) for a in snapshot.axes]
    if snapshot.scan is not None:
        scan = snapshot.scan
        axes.append((scan.scan_type, scan.label, scan.unit, scan.values))
    h.update(digest([axes, snapshot.array.shape, snapshot.array.dtype.str, snapshot.frame_index,
                     snapshot.time_interval, snapshot.metadata.get("array_axis_order"),
                     snapshot.metadata.get("applied_transforms")]).encode())
    for array in (snapshot.array, snapshot.mask):
        if array is not None:
            for chunk in np.nditer(array, order="C", flags=["external_loop", "buffered"], buffersize=65536):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                h.update(chunk.tobytes())
    return h.hexdigest()


@dataclass(frozen=True)
class _PreparedAnalysis:
    request: SpectralAnalysisRequest
    handle: Any
    page: Any
    result_page: Any
    record: Dict[str, Any]
    crop: Any
    selection_revision: Optional[int]
    expected_digest: Optional[str]

    def invoke(self, cancel=None, progress=None):
        actual = _input_digest(self.request.snapshot, cancel)
        if self.expected_digest and actual != self.expected_digest:
            raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "原输入、坐标或变换已变化，不能按原条件复现。")
        self.record["input_digest"] = actual
        if cancel is not None:
            cancel.raise_if_cancelled()
        return self.handle.invoke(self.request, cancel=cancel, progress=progress)


def _result_params(raw: Any, desc: Any) -> Tuple[str, Dict[str, Any], str]:
    """将贡献格式一次转换为页型格式。首次执行、重算使用同一校验。"""
    if not isinstance(raw, Mapping):
        raise ValueError("分析结果必须是字典。")
    title = str(raw.get("title") or desc.display_name or desc.contribution_id)
    kind = str(raw.get("result_kind") or desc.metadata.get("result_kind") or "curve").lower()
    if kind not in ("curve", "map2d"):
        raise ValueError(f"不支持的分析结果类型：{kind}")
    x = np.asarray(raw.get("x"), dtype=np.float64)
    y = np.asarray(raw.get("y"), dtype=np.float64)
    if x.ndim != 1 or y.ndim != 1 or not x.size or not y.size:
        raise ValueError("分析结果缺少一维坐标或数据。")
    x_label = raw.get("x_label") or raw.get("xlabel") or "X"
    y_label = raw.get("y_label") or raw.get("ylabel") or ("Intensity" if kind == "curve" else "Y")
    labels = {"xlabel": x_label, "ylabel": y_label, "x_unit": raw.get("x_unit", ""),
              "y_unit": raw.get("y_unit", "")}
    if not all(isinstance(value, str) for value in labels.values()):
        raise ValueError("坐标名称和单位必须为文本。")
    if kind == "curve":
        if (x.size > MAX_POINTS or x.size != y.size or not np.isfinite(x).all()
                or np.isinf(y).any() or not np.isfinite(y).any()):
            raise ValueError("曲线坐标、有效值或点数不符合要求。")
        curve = dict(labels, title=title, label=str(raw.get("label") or title),
                     x_data=x.tolist(), y_data=y.tolist())
        if raw.get("x_axis_key"):
            curve["x_axis_key"] = str(raw["x_axis_key"])
        return PAGE_KIND_GENERIC_CURVE, {"base_curve": curve}, title

    values = np.asarray(raw.get("data", raw.get("array")), dtype=np.float64)
    image = dict(labels, x=x, y=y, data=values, value_label=raw.get("value_label", "Value"),
                 value_unit=raw.get("value_unit", ""))
    if normalize_map({"map": image}) is None or not np.isfinite(values).any():
        raise ValueError("二维数据的坐标、有效值、值名或形状不符合要求。")
    image.update(x=x.tolist(), y=y.tolist(), data=values.tolist())
    return PAGE_KIND_GENERIC_MAP2D, {"map": image}, title
