# -*- coding: utf-8 -*-
"""``builtin.spectral_analysis`` 的外部能谱分析扩展目录（``ext.spectral_analyses``）。"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.params import ParameterSchema
from bandscope.contracts.services import EXT_SPECTRAL_ANALYSES

from .common import PAGE_KIND_GENERIC_CURVE, PAGE_KIND_GENERIC_MAP2D

SPECTRAL_ANALYSIS_POINT_VERSION = "1.0"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


@dataclass(frozen=True)
class SpectralAnalysisRequest:
    """传递给外部能谱分析贡献的只读输入上下文。"""

    analysis_id: str
    page_id: str
    page_kind: str
    semantics: Mapping[str, Any]
    snapshot: Any
    selection: Optional[Mapping[str, Any]] = None
    params: Mapping[str, Any] = field(default_factory=dict)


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
        for desc in descs:
            meta = dict(getattr(desc, "metadata", None) or {})
            base_avail = bool(getattr(desc, "available", True))
            base_reason = str(getattr(desc, "unavailable_reason", "") or "")
            if base_avail:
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
                    "requires_selection": bool(meta.get("requires_selection", False)),
                    "available": bool(compat_ok),
                    "unavailable_reason": compat_reason,
                    "params_schema": schema.to_json_schema() if isinstance(schema, ParameterSchema) else None,
                }
            )
        return tuple(results)

    def run_analysis(
        self,
        analysis_id: str,
        page_id: str,
        *,
        params: Optional[Mapping[str, Any]] = None,
        workspace: Any,
        data: Any,
        compute: Any = None,
        crop_svc: Any = None,
        open_view: bool = True,
        activate: bool = True,
    ) -> Dict[str, Any]:
        """执行外部能谱分析，并把结果登记为标准通用结果页（支持重算与导出）。"""
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            return {"ok": False, "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value, "message": "扩展目录不可用。"}
        aid = str(analysis_id or "").strip()
        pid = str(page_id or "").strip()
        if not aid or not pid:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "缺少 analysis_id 或 page_id。"}

        discovered = {
            item["analysis_id"]: item
            for item in self.discover_for_page(pid, workspace=workspace, crop_svc=crop_svc)
        }
        entry = discovered.get(aid)
        if entry is None:
            return {
                "ok": False,
                "code": ErrorCode.CONTRIBUTION_NOT_FOUND.value,
                "message": f"未找到能谱分析动作：{aid}",
            }
        if not entry["available"]:
            return {
                "ok": False,
                "code": ErrorCode.INPUT_UNAVAILABLE.value,
                "message": entry["unavailable_reason"] or f"分析 {aid} 在当前页面不可用。",
            }

        desc = next(
            (d for d in ext.list(EXT_SPECTRAL_ANALYSES, available_only=False) if d.contribution_id == aid),
            None,
        )
        meta = dict(getattr(desc, "metadata", None) or {}) if desc is not None else {}
        schema = meta.get("schema")
        raw_params = dict(params or {})
        if isinstance(schema, ParameterSchema):
            validation = schema.validate(raw_params)
            if not validation.ok:
                return {
                    "ok": False,
                    "code": ErrorCode.INVALID_PARAMS.value,
                    "message": "分析参数校验失败：" + "; ".join(validation.errors),
                    "errors": list(validation.errors),
                }
            canonical_params = dict(validation.params)
        else:
            canonical_params = raw_params

        page = workspace.get_page(pid)
        if page is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": f"找不到源页面：{pid}"}
        semantics = workspace.describe_page_semantics(pid)
        selection = None
        if crop_svc is None:
            try:
                crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            except Exception:
                crop_svc = None
        if crop_svc is not None:
            try:
                selection = crop_svc.get_selection_snapshot(page_id=pid, include_mask=True)
            except Exception:
                selection = None

        snapshot = data.capture_view_data(page_id=pid, scope="page_raw")
        request = SpectralAnalysisRequest(
            analysis_id=aid,
            page_id=pid,
            page_kind=str(getattr(page, "page_kind", "") or ""),
            semantics=copy.deepcopy(dict(semantics or {})),
            snapshot=snapshot,
            selection=copy.deepcopy(selection) if isinstance(selection, Mapping) else None,
            params=copy.deepcopy(canonical_params),
        )

        try:
            handle = ext.resolve(EXT_SPECTRAL_ANALYSES, aid)
            raw_result = handle.invoke(request)
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.OUTPUT_VALIDATION_FAILED.value
            return {"ok": False, "code": code, "message": f"分析 {aid} 执行失败：{exc}"}

        if not isinstance(raw_result, Mapping):
            return {
                "ok": False,
                "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                "message": f"分析 {aid} 必须返回字典结果。",
            }

        result_kind = str(raw_result.get("result_kind") or entry.get("result_kind") or "curve").lower()
        title = str(raw_result.get("title") or f"{entry['display_name'] or aid}")
        analysis_record = {
            "schema_version": 1,
            "analysis_id": aid,
            "provider_plugin_id": entry["owner_plugin_id"],
            "version": entry["version"],
            "source_page_id": pid,
            "params": copy.deepcopy(canonical_params),
        }

        if result_kind == "curve":
            x = np.asarray(raw_result.get("x"), dtype=np.float64).reshape(-1)
            y = np.asarray(raw_result.get("y"), dtype=np.float64).reshape(-1)
            if x.size == 0 or x.size != y.size:
                return {
                    "ok": False,
                    "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"分析 {aid} 返回的曲线 x({x.size}) 与 y({y.size}) 长度无效。",
                }
            page_params = {
                "base_curve": {
                    "x": x.tolist(),
                    "y": y.tolist(),
                    "x_label": str(raw_result.get("x_label") or "X"),
                    "x_unit": str(raw_result.get("x_unit") or ""),
                    "y_label": str(raw_result.get("y_label") or "强度"),
                    "y_unit": str(raw_result.get("y_unit") or ""),
                    "label": str(raw_result.get("label") or title),
                },
                "external_analysis": analysis_record,
            }
            target_kind = PAGE_KIND_GENERIC_CURVE
        elif result_kind == "map2d":
            arr = np.asarray(raw_result.get("data", raw_result.get("array")), dtype=np.float64)
            x = np.asarray(raw_result.get("x"), dtype=np.float64).reshape(-1)
            y = np.asarray(raw_result.get("y"), dtype=np.float64).reshape(-1)
            if arr.ndim != 2 or arr.shape != (x.size, y.size):
                return {
                    "ok": False,
                    "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"分析 {aid} 返回的二维数组形状 {arr.shape} 与轴 ({x.size}, {y.size}) 不一致。",
                }
            page_params = {
                "map": {
                    "data": arr.tolist(),
                    "x": x.tolist(),
                    "y": y.tolist(),
                    "x_label": str(raw_result.get("x_label") or "X"),
                    "x_unit": str(raw_result.get("x_unit") or ""),
                    "y_label": str(raw_result.get("y_label") or "Y"),
                    "y_unit": str(raw_result.get("y_unit") or ""),
                },
                "external_analysis": analysis_record,
            }
            target_kind = PAGE_KIND_GENERIC_MAP2D
        else:
            return {
                "ok": False,
                "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                "message": f"不支持的分析结果类型：{result_kind}",
            }

        receipt = workspace.create_page(
            target_kind,
            source_id=getattr(page, "source_id", None),
            parent_page_id=pid,
            params=page_params,
            title=title,
            open_view=bool(open_view),
            activate=bool(activate),
        )
        return {
            "ok": bool(getattr(receipt, "ok", False)),
            "code": str(getattr(receipt, "code", "") or ""),
            "message": str(getattr(receipt, "message", "") or ""),
            "page_id": getattr(receipt, "page_id", None),
            "view_id": getattr(receipt, "view_id", None),
            "page_kind": target_kind,
            "analysis_record": analysis_record,
        }

    def recompute_analysis_page(
        self,
        result_page_id: str,
        *,
        params_override: Optional[Mapping[str, Any]] = None,
        workspace: Any,
        data: Any,
        crop_svc: Any = None,
    ) -> Dict[str, Any]:
        """按外部能谱分析结果页记录的 ``external_analysis`` 重算并原地更新该结果页。"""
        page = workspace.get_page(result_page_id)
        if page is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": f"找不到结果页：{result_page_id}"}
        prov = getattr(page, "provenance", None)
        params = dict(prov.get("params") or {}) if isinstance(prov, Mapping) else {}
        record = params.get("external_analysis")
        if not isinstance(record, Mapping):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "该页不是外部能谱分析结果页。"}
        aid = str(record.get("analysis_id") or "")
        src_pid = str(record.get("source_page_id") or getattr(page, "parent_page_id", "") or "")
        merged_params = dict(record.get("params") or {})
        if isinstance(params_override, Mapping):
            merged_params.update(dict(params_override))

        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            return {"ok": False, "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value, "message": "扩展目录不可用。"}
        try:
            handle = ext.resolve(EXT_SPECTRAL_ANALYSES, aid)
        except Exception as exc:
            code = exc.code.value if isinstance(exc, BandScopeError) else ErrorCode.PLUGIN_PROVIDER_MISSING.value
            return {"ok": False, "code": code, "message": f"无法解析分析 {aid}：{exc}"}

        src_page = workspace.get_page(src_pid)
        if src_page is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": f"找不到源页面：{src_pid}"}
        semantics = workspace.describe_page_semantics(src_pid)
        snapshot = data.capture_view_data(page_id=src_pid, scope="page_raw")
        selection = None
        if crop_svc is None:
            try:
                crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            except Exception:
                crop_svc = None
        if crop_svc is not None:
            try:
                selection = crop_svc.get_selection_snapshot(page_id=src_pid, include_mask=True)
            except Exception:
                selection = None
        req = SpectralAnalysisRequest(
            analysis_id=aid,
            page_id=src_pid,
            page_kind=str(getattr(src_page, "page_kind", "") or ""),
            semantics=copy.deepcopy(dict(semantics or {})),
            snapshot=snapshot,
            selection=copy.deepcopy(selection) if isinstance(selection, Mapping) else None,
            params=copy.deepcopy(merged_params),
        )
        raw_result = handle.invoke(req)
        updated_record = dict(record)
        updated_record["params"] = copy.deepcopy(merged_params)
        if getattr(page, "page_kind", "") == PAGE_KIND_GENERIC_CURVE:
            x = np.asarray(raw_result.get("x"), dtype=np.float64).reshape(-1)
            y = np.asarray(raw_result.get("y"), dtype=np.float64).reshape(-1)
            if x.size == 0 or x.size != y.size:
                return {"ok": False, "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value, "message": "重算曲线长度无效。"}
            updates = {
                "base_curve": {
                    **dict(params.get("base_curve") or {}),
                    "x": x.tolist(),
                    "y": y.tolist(),
                },
                "external_analysis": updated_record,
            }
        else:
            arr = np.asarray(raw_result.get("data", raw_result.get("array")), dtype=np.float64)
            x = np.asarray(raw_result.get("x"), dtype=np.float64).reshape(-1)
            y = np.asarray(raw_result.get("y"), dtype=np.float64).reshape(-1)
            if arr.ndim != 2 or arr.shape != (x.size, y.size):
                return {"ok": False, "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value, "message": "重算二维结果形状无效。"}
            updates = {
                "map": {
                    **dict(params.get("map") or {}),
                    "data": arr.tolist(),
                    "x": x.tolist(),
                    "y": y.tolist(),
                },
                "external_analysis": updated_record,
            }
        rec = workspace.update_page_params(result_page_id, updates)
        return {
            "ok": bool(getattr(rec, "ok", False)),
            "code": str(getattr(rec, "code", "") or ""),
            "message": str(getattr(rec, "message", "") or ""),
            "page_id": result_page_id,
            "analysis_record": updated_record,
        }
