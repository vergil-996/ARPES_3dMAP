# -*- coding: utf-8 -*-
"""外部求解器只生成候选。数据服务负责原位提交及唯一一次页面、选区换算。"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

import numpy as np

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.params import ParameterSchema
from bandscope.contracts.services import CORE_WORKSPACE, EXT_CALIBRATION_SOLVERS

CALIBRATION_SOLVER_POINT_VERSION = "1.0"
EVENT_CALIBRATION_APPLIED = "builtin.calibration.applied"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


@dataclass(frozen=True)
class CalibrationCandidate:
    """持有求解实例句柄和输入快照。公开回执仅给出副本及宿主管理的引用。"""

    solver_id: str
    provider_plugin_id: str
    version: str
    kind: str
    source_id: str
    expected_generation: int
    axes: Mapping[str, np.ndarray]
    units: Mapping[str, str]
    evidence: Mapping[str, Any]
    params: Mapping[str, Any]
    source_name: str
    page_id: Optional[str]
    revisions: Mapping[str, tuple[int, Optional[int]]]
    old_axes: Mapping[str, np.ndarray] = field(repr=False)
    old_units: Mapping[str, str]
    handle: Any = field(repr=False)

    def to_record(self) -> dict:
        return {
            "schema_version": 1,
            "solver_id": self.solver_id,
            "provider_plugin_id": self.provider_plugin_id,
            "version": self.version,
            "kind": self.kind,
            "source_id": self.source_id,
            "source_name": self.source_name,
            "page_id": self.page_id,
            "expected_generation": self.expected_generation,
            "axes_lengths": {role: int(vals.size) for role, vals in self.axes.items()},
            "units": dict(self.units),
            "params": copy.deepcopy(dict(self.params)),
            "evidence": copy.deepcopy(dict(self.evidence)),
            "affected_pages": [
                {"page_id": pid, "params_revision": rev, "selection_revision": selection_rev}
                for pid, (rev, selection_rev) in self.revisions.items()
            ],
        }

    def preview(self) -> dict:
        changes = {}
        for role, new in self.axes.items():
            old = self.old_axes[role]
            changes[role] = {
                "length": int(new.size),
                "old": [float(old[0]), float(old[-1])],
                "new": [float(new[0]), float(new[-1])],
                "old_unit": self.old_units[role],
                "new_unit": self.units[role],
                "max_abs_change": (float(np.max(np.abs(new - old)))
                                   if self.old_units[role] == self.units[role] else None),
            }
        return {**self.to_record(), "changes": changes}


class CalibrationSolverCatalog:
    """管理 ext.calibration_solvers、候选验证和提交事务。"""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._registered = False

    def register_with_kernel(self, ctx: Any = None) -> None:
        if ctx is not None:
            self._ctx = ctx
        ext = getattr(self._ctx, "extensions", None)
        if ext is None or self._registered:
            return
        ext.define_point(
            EXT_CALIBRATION_SOLVERS,
            version=CALIBRATION_SOLVER_POINT_VERSION,
            description="外部动量/能量定标求解器（仅输出候选坐标、单位与依据，由宿主确认后统一提交）",
        )
        self._registered = True

    def list_solvers(self, *, available_only: bool = False) -> tuple[dict, ...]:
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return ()
        items = []
        for desc in ext.list(EXT_CALIBRATION_SOLVERS, available_only=available_only):
            meta = desc.metadata or {}
            schema = meta.get("schema")
            items.append({
                "solver_id": desc.contribution_id,
                "display_name": desc.display_name or desc.contribution_id,
                "description": desc.description,
                "owner_plugin_id": desc.owner_plugin_id,
                "version": desc.version,
                "kind": str(meta.get("kind") or "momentum"),
                "available": desc.available,
                "unavailable_reason": desc.unavailable_reason,
                "params_schema": schema.to_json_schema() if isinstance(schema, ParameterSchema) else None,
            })
        return tuple(items)

    @staticmethod
    def _source(workspace, source_id):
        for source in workspace.list_sources():
            if source.source_id == source_id:
                return source
        raise BandScopeError(ErrorCode.SOURCE_NOT_FOUND, "目标数据源不存在，请重新选择。")

    def _revisions(self, workspace, source_id):
        crop = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
        revisions = {}
        for page in workspace.list_pages(source_id):
            if page.source_id != source_id:
                raise BandScopeError(ErrorCode.REVISION_CONFLICT, "页面与目标数据源不匹配。")
            rev = None
            if crop is not None:
                snapshot = crop.get_selection_snapshot(page_id=page.page_id)
                if not snapshot.get("ok") or snapshot.get("page_id") != page.page_id:
                    raise BandScopeError(ErrorCode.INPUT_UNAVAILABLE, "无法核实目标页面的选区。")
                rev = int(snapshot["revision"])
            revisions[page.page_id] = (int(page.provenance.get("params_revision", 0)), rev)
        return revisions

    @staticmethod
    def _axes(data, source_id):
        axes, units = {}, {}
        for axis in data.list_axes(source_id):
            role = str(axis.role).upper()
            if role in ("X", "Y", "E"):
                values = np.array(axis.values, dtype=np.float64, copy=True)
                values.setflags(write=False)
                axes[role] = values
                units[role] = str(axis.unit or "")
        return axes, units

    def solve_candidate(self, solver_id: str, *, source_id: str, data: Any,
                        page_id: Optional[str] = None, params: Optional[Mapping[str, Any]] = None
                        ) -> CalibrationCandidate:
        """不读焦点数据。轴和代次始终来自同一指定源，求解前后都核对。"""
        handle = self._ctx.extensions.resolve(EXT_CALIBRATION_SOLVERS, solver_id)
        desc = handle.descriptor
        workspace = self._ctx.get_service(CORE_WORKSPACE)
        source = self._source(workspace, source_id)
        revisions = self._revisions(workspace, source_id)
        if page_id is not None and page_id not in revisions:
            raise BandScopeError(ErrorCode.PAGE_NOT_FOUND, "指定页面不属于目标数据源。")
        old_axes, old_units = self._axes(data, source_id)
        if params is not None and not isinstance(params, Mapping):
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "求解参数必须是键值映射。")
        canonical = copy.deepcopy(dict(params or {}))
        schema = desc.metadata.get("schema")
        if isinstance(schema, ParameterSchema):
            validation = schema.validate(canonical, data_shape=source.shape)
            if not validation.ok:
                raise BandScopeError(ErrorCode.INVALID_PARAMS, validation.error_message)
            canonical = dict(validation.params)
        if self._source(workspace, source_id).data_generation != source.data_generation:
            raise BandScopeError(ErrorCode.REVISION_CONFLICT, "数据源已变化，请重新求解。")
        # 回调可能替换字典或保留数组引用，禁止写穿预览和实际提交。
        raw = handle.invoke({
            "source_id": source_id, "page_id": page_id, "data_generation": source.data_generation,
            "axes": {k: v.view() for k, v in old_axes.items()}, "units": dict(old_units),
            "params": copy.deepcopy(canonical),
        })
        if not isinstance(raw, Mapping) or not isinstance(raw.get("axes"), Mapping) or not raw["axes"]:
            raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "求解器须返回至少一条候选坐标轴。")
        axes = {}
        for key, values in raw["axes"].items():
            role = str(key).upper()
            if role not in old_axes or role in axes:
                raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "候选轴须为不重复的 X、Y 或 E。")
            try:
                if np.iscomplexobj(values):
                    raise ValueError("坐标不能含虚部")
                arr = np.array(values, dtype=np.float64, copy=True)
            except (TypeError, ValueError, OverflowError) as exc:
                raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, f"候选轴 {role} 格式无效。") from exc
            arr.setflags(write=False)
            axes[role] = arr
        if any(not isinstance(raw.get(k, {}), Mapping) for k in ("units", "evidence")):
            raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "定标单位与依据须为键值映射。")
        units = {str(k).upper(): v for k, v in raw.get("units", {}).items()}
        if any(not isinstance(v, str) and v is not None for v in units.values()):
            raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, "定标单位须为文本。")
        kind = "energy" if set(axes) == {"E"} else "both" if "E" in axes else "momentum"
        candidate = CalibrationCandidate(
            solver_id=desc.contribution_id, provider_plugin_id=desc.owner_plugin_id,
            version=desc.version, kind=str(raw.get("kind") or kind),
            source_id=source_id, source_name=source.display_name, page_id=page_id,
            expected_generation=int(source.data_generation), revisions=revisions, axes=axes,
            units={r: units.get(r) or old_units[r] for r in axes},
            evidence=copy.deepcopy(dict(raw.get("evidence", {}))), params=canonical,
            old_axes=old_axes, old_units=old_units, handle=handle,
        )
        self.check_target(candidate, workspace)
        return candidate

    def check_target(self, candidate, workspace):
        if not candidate.handle.is_valid():
            raise BandScopeError(ErrorCode.STALE_INSTANCE, "求解器实例或授权已变化，请重新求解。")
        source = self._source(workspace, candidate.source_id)
        if source.data_generation != candidate.expected_generation:
            raise BandScopeError(ErrorCode.REVISION_CONFLICT, "数据源已变化，请重新求解。",
                                 details={"expected_generation": candidate.expected_generation,
                                          "current_generation": source.data_generation})
        if self._revisions(workspace, candidate.source_id) != candidate.revisions:
            raise BandScopeError(ErrorCode.REVISION_CONFLICT, "受影响的页面或选区已变化，请重新预览。")

    @staticmethod
    def validate_axes(candidate):
        for role, values in candidate.axes.items():
            if values.ndim != 1 or not values.size or values.shape != candidate.old_axes[role].shape:
                raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, f"候选轴 {role} 维度或长度不匹配。")
            if not np.all(np.isfinite(values)):
                raise BandScopeError(ErrorCode.OUTPUT_VALIDATION_FAILED, f"候选轴 {role} 含非有限值。")

    def commit_candidate(self, candidate: CalibrationCandidate, *, confirmed: bool,
                         runtime: Any, page_id: Optional[str] = None) -> dict:
        """宿主确认后再次核对实例与目标。数据服务原子复核代次，负责页面和选区换算。"""
        if confirmed is not True:
            return {"ok": False, "code": ErrorCode.CANCELLED.value, "committed": False,
                    "message": "用户已取消定标，原始坐标与选区保持不变。"}
        try:
            if page_id is not None and page_id not in candidate.revisions:
                raise BandScopeError(ErrorCode.PAGE_NOT_FOUND, "指定页面不属于目标数据源。")
            self.validate_axes(candidate)
            self.check_target(candidate, runtime._workspace)
        except BandScopeError as exc:
            return {**exc.to_receipt(), **exc.details, "committed": False}

        record = candidate.to_record()
        receipt = runtime._invoke_data_calibration({
            "source_id": candidate.source_id,
            "expected_data_generation": candidate.expected_generation,
            "kind": candidate.kind,
            "units": {r: u or None for r, u in candidate.units.items()},
            "metadata": record,
            **{role.lower(): values.tolist() for role, values in candidate.axes.items()},
        })
        if not receipt or receipt.get("code") in ("command_failed", "invalid_result", "write_unknown"):
            return {"ok": False, "code": "write_unknown", "committed": None, "source_id": candidate.source_id,
                    "message": "未收到可靠的定标回执，请先检查原数据源，勿重复提交。"}
        if not receipt.get("ok"):
            return {"ok": False, "code": receipt.get("code") or ErrorCode.INVALID_PARAMS.value,
                    "message": receipt.get("message") or "定标写入失败。", "committed": False}

        # 不重试已派发的写入。只有回读到新代次和目标坐标才报告提交完成。
        try:
            source = self._source(runtime._workspace, candidate.source_id)
            axes, units = self._axes(runtime._data, candidate.source_id)
            if source.data_generation == candidate.expected_generation or any(
                not np.array_equal(axes[role], values) or units[role] != candidate.units[role]
                for role, values in candidate.axes.items()
            ):
                raise ValueError("回读的代次、坐标或单位不符")
        except Exception as exc:
            return {"ok": False, "code": "write_unknown", "committed": None, "source_id": candidate.source_id,
                    "message": f"定标已派发，无法核实结果，请检查原数据源，勿重复提交。{exc}"}

        payload = {
            "source_id": candidate.source_id, "page_id": candidate.page_id or page_id,
            "solver_id": candidate.solver_id, "kind": candidate.kind,
            "data_generation": int(source.data_generation),
            "units": dict(candidate.units), "evidence": copy.deepcopy(dict(candidate.evidence)),
            "remapped_pages": list(candidate.revisions), "record": record,
        }
        runtime._publish(EVENT_CALIBRATION_APPLIED, payload)
        runtime._refresh_source_views(candidate.source_id)
        return {"ok": True, "code": ErrorCode.OK.value, "status": "committed", "committed": True,
                "message": "已将定标结果应用于原数据源。", **payload}
