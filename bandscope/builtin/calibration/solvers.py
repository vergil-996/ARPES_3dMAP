# -*- coding: utf-8 -*-
"""``builtin.calibration`` 的外部定标求解器扩展目录（``ext.calibration_solvers``）。

求解器只负责返回候选坐标、单位与依据，绝不直接写入数据源；宿主核对轴长、数据代次和用户显式确认后，
统一完成写入、选区重映射并广播 ``builtin.calibration.applied`` 事件。
"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import EXT_CALIBRATION_SOLVERS

CALIBRATION_SOLVER_POINT_VERSION = "1.0"
EVENT_CALIBRATION_APPLIED = "builtin.calibration.applied"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


@dataclass(frozen=True)
class CalibrationCandidate:
    """外部定标求解器返回的不可变候选结果（提交前不修改任何数据源或选区）。"""

    solver_id: str
    provider_plugin_id: str
    version: str
    kind: str  # "momentum" | "energy" | "both"
    source_id: str
    expected_generation: int
    axes: Mapping[str, np.ndarray]
    units: Mapping[str, str]
    evidence: Mapping[str, Any] = field(default_factory=dict)

    def to_record(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "solver_id": self.solver_id,
            "provider_plugin_id": self.provider_plugin_id,
            "version": self.version,
            "kind": self.kind,
            "source_id": self.source_id,
            "expected_generation": int(self.expected_generation),
            "axes_lengths": {role: int(np.asarray(vals).size) for role, vals in self.axes.items()},
            "units": dict(self.units),
            "evidence": copy.deepcopy(dict(self.evidence)),
        }


class CalibrationSolverCatalog:
    """管理 ``ext.calibration_solvers`` 扩展点及安全核对提交事务。"""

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
            EXT_CALIBRATION_SOLVERS,
            version=CALIBRATION_SOLVER_POINT_VERSION,
            description="外部动量/能量定标求解器（仅输出候选坐标、单位与依据，由宿主确认后统一提交）",
        )
        self._registered = True

    def list_solvers(self, *, available_only: bool = False) -> Tuple[Dict[str, Any], ...]:
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            return ()
        items: List[Dict[str, Any]] = []
        try:
            descs = ext.list(EXT_CALIBRATION_SOLVERS, available_only=available_only)
        except Exception:
            descs = ()
        for desc in descs:
            meta = dict(getattr(desc, "metadata", None) or {})
            items.append(
                {
                    "solver_id": str(getattr(desc, "contribution_id", "") or ""),
                    "display_name": str(getattr(desc, "display_name", "") or ""),
                    "description": str(getattr(desc, "description", "") or ""),
                    "owner_plugin_id": str(getattr(desc, "owner_plugin_id", "") or ""),
                    "version": str(getattr(desc, "version", "1.0") or "1.0"),
                    "kind": str(meta.get("kind") or "momentum"),
                    "available": bool(getattr(desc, "available", True)),
                    "unavailable_reason": str(getattr(desc, "unavailable_reason", "") or ""),
                }
            )
        return tuple(items)

    @staticmethod
    def _source_generation_and_axes(data: Any, source_id: str) -> Tuple[int, Dict[str, np.ndarray], Dict[str, str]]:
        snap = data.capture_view_data(scope="source_raw", include_source_transforms=False)
        generation = int(getattr(snap, "data_generation", 0) or 0)
        axes_map: Dict[str, np.ndarray] = {}
        units_map: Dict[str, str] = {}
        for ax in data.list_axes(source_id) or ():
            role = str(getattr(ax, "role", "") or "").upper()
            if role in ("X", "Y", "E"):
                arr = np.array(getattr(ax, "values", ()), dtype=np.float64, copy=True)
                arr.setflags(write=False)
                axes_map[role] = arr
                units_map[role] = str(getattr(ax, "unit", "") or "")
        return generation, axes_map, units_map

    def solve_candidate(
        self,
        solver_id: str,
        *,
        source_id: str,
        data: Any,
        params: Optional[Mapping[str, Any]] = None,
    ) -> CalibrationCandidate:
        """运行外部定标求解器，返回待宿主核对与用户确认的候选坐标（零写入副作用）。"""
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            raise BandScopeError(ErrorCode.PLUGIN_PROVIDER_MISSING, "扩展目录不可用。")
        sid = str(solver_id or "").strip()
        handle = ext.resolve(EXT_CALIBRATION_SOLVERS, sid)
        desc = next(
            (d for d in ext.list(EXT_CALIBRATION_SOLVERS, available_only=False) if d.contribution_id == sid),
            None,
        )
        gen, cur_axes, cur_units = self._source_generation_and_axes(data, source_id)
        request = {
            "source_id": str(source_id),
            "data_generation": gen,
            "axes": cur_axes,
            "units": dict(cur_units),
            "params": copy.deepcopy(dict(params or {})),
        }
        raw = handle.invoke(request)
        if not isinstance(raw, Mapping):
            raise BandScopeError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"定标求解器 {sid} 必须返回包含 axes/units/evidence 的字典。",
            )
        raw_axes = raw.get("axes")
        if not isinstance(raw_axes, Mapping) or not raw_axes:
            raise BandScopeError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"定标求解器 {sid} 未返回任何候选坐标轴。",
            )
        parsed_axes: Dict[str, np.ndarray] = {}
        for role_k, vals in raw_axes.items():
            role = str(role_k).upper()
            if role not in ("X", "Y", "E"):
                continue
            arr = np.asarray(vals, dtype=np.float64).reshape(-1)
            arr.setflags(write=False)
            parsed_axes[role] = arr
        if not parsed_axes:
            raise BandScopeError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"定标求解器 {sid} 返回的轴角色无效（仅支持 X/Y/E）。",
            )
        raw_units = raw.get("units") if isinstance(raw.get("units"), Mapping) else {}
        parsed_units = {str(k).upper(): str(v or "") for k, v in raw_units.items()}
        kind = str(raw.get("kind") or ("energy" if set(parsed_axes) == {"E"} else "momentum"))
        return CalibrationCandidate(
            solver_id=sid,
            provider_plugin_id=str(getattr(desc, "owner_plugin_id", "") or ""),
            version=str(getattr(desc, "version", "1.0") or "1.0"),
            kind=kind,
            source_id=str(source_id),
            expected_generation=gen,
            axes=parsed_axes,
            units=parsed_units,
            evidence=copy.deepcopy(dict(raw.get("evidence") or {})),
        )

    def commit_candidate(
        self,
        candidate: CalibrationCandidate,
        *,
        confirmed: bool,
        runtime: Any,
        page_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """在用户明确确认、轴长匹配且数据代次未变的前提下，统一写入坐标、重映射选区并广播事件。"""
        if not confirmed:
            return {
                "ok": False,
                "code": ErrorCode.CANCELLED.value,
                "message": "用户已取消定标，原始坐标与选区保持不变。",
                "committed": False,
            }
        data = getattr(runtime, "_data", None)
        workspace = getattr(runtime, "_workspace", None)
        if data is None:
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": "数据服务不可用。"}

        # 1) 核对数据代次
        try:
            cur_gen, old_axes, _old_units = self._source_generation_and_axes(data, candidate.source_id)
        except Exception as exc:
            return {"ok": False, "code": ErrorCode.INPUT_UNAVAILABLE.value, "message": f"无法读取目标数据源：{exc}"}
        if cur_gen != int(candidate.expected_generation):
            return {
                "ok": False,
                "code": ErrorCode.REVISION_CONFLICT.value,
                "message": f"数据源在求解后已发生变化（代次 {candidate.expected_generation} -> {cur_gen}），已拒绝提交并保持原状态。",
                "expected_generation": int(candidate.expected_generation),
                "current_generation": cur_gen,
                "committed": False,
            }

        # 2) 核对轴长与有限性
        for role, new_vals in candidate.axes.items():
            if role not in old_axes:
                return {
                    "ok": False,
                    "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"数据源不包含轴 {role}。",
                    "committed": False,
                }
            if new_vals.ndim != 1 or new_vals.size != old_axes[role].size:
                return {
                    "ok": False,
                    "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"候选轴 {role} 长度 {new_vals.size} 与当前数据源轴长 {old_axes[role].size} 不一致，已保持原状态。",
                    "committed": False,
                }
            if not np.all(np.isfinite(new_vals)):
                return {
                    "ok": False,
                    "code": ErrorCode.OUTPUT_VALIDATION_FAILED.value,
                    "message": f"候选轴 {role} 包含非有限值，已拒绝提交。",
                    "committed": False,
                }

        # 3) 经宿主统一原位定标命令写入
        cmd_kwargs: Dict[str, Any] = {
            "source_id": candidate.source_id,
            "units": {r: (candidate.units.get(r) or None) for r in candidate.axes},
        }
        if "X" in candidate.axes:
            cmd_kwargs["x"] = candidate.axes["X"].tolist()
        if "Y" in candidate.axes:
            cmd_kwargs["y"] = candidate.axes["Y"].tolist()
        if "E" in candidate.axes:
            cmd_kwargs["e"] = candidate.axes["E"].tolist()

        receipt = runtime._invoke_data_calibration(cmd_kwargs)
        if not isinstance(receipt, Mapping) or not receipt.get("ok"):
            return {
                "ok": False,
                "code": str((receipt or {}).get("code") or ErrorCode.INVALID_PARAMS.value),
                "message": str((receipt or {}).get("message") or "定标写入失败。"),
                "committed": False,
            }

        # 4) 重映射受影响页面的选区
        remapped_pages: List[str] = []
        page_ids: List[str] = []
        if workspace is not None:
            try:
                page_ids = [
                    str(getattr(p, "page_id", "") or "")
                    for p in (workspace.list_pages(candidate.source_id) or ())
                    if getattr(p, "page_id", None)
                ]
            except Exception:
                page_ids = []
        if page_id and str(page_id) not in page_ids:
            page_ids.append(str(page_id))

        new_coords_map = {role: np.asarray(vals, dtype=np.float64) for role, vals in candidate.axes.items()}
        old_coords_map = {role: np.asarray(old_axes[role], dtype=np.float64) for role in candidate.axes}
        crop_svc = None
        if self._ctx is not None:
            try:
                crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            except Exception:
                crop_svc = None
        if crop_svc is not None and page_ids:
            try:
                remap_res = crop_svc.remap_selections(page_ids, old_coords_map, new_coords_map)
                if remap_res.get("ok"):
                    remapped_pages = list(page_ids)
            except Exception:
                pass

        # 5) 广播定标应用事件
        record = candidate.to_record()
        payload = {
            "source_id": candidate.source_id,
            "solver_id": candidate.solver_id,
            "kind": candidate.kind,
            "units": dict(candidate.units),
            "evidence": copy.deepcopy(dict(candidate.evidence)),
            "remapped_pages": remapped_pages,
            "record": record,
        }
        runtime._publish(EVENT_CALIBRATION_APPLIED, payload)
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": f"定标求解器 {candidate.solver_id} 结果已提交。",
            "committed": True,
            **payload,
        }
