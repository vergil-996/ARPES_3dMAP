# -*- coding: utf-8 -*-
"""``builtin.slicing`` 的路径采样器扩展目录（``ext.path_samplers``）。"""
from __future__ import annotations

import copy
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.services import EXT_PATH_SAMPLERS
from bandscope.core.path_slice import PathNode, PathSliceModel
from bandscope.processing.path_slice import MomentumCalibration, PathSliceSampler

PATH_SAMPLER_POINT_VERSION = "1.0"
BUILTIN_LINEAR_SAMPLER_ID = "builtin.slicing:linear"


def _ro(arr: Any) -> np.ndarray:
    out = np.array(arr, dtype=np.float64, copy=True)
    out.setflags(write=False)
    return out


@dataclass(frozen=True)
class PathSliceRequest:
    """传递给路径采样器的只读上下文请求（含轴、单位、路径、厚度、区间与帧信息）。"""

    volume: np.ndarray
    coords: Mapping[str, np.ndarray]
    units: Mapping[str, str]
    nodes: Tuple[Tuple[float, float, str], ...]
    thickness: float = 0.0
    interval: Optional[Mapping[str, Any]] = None
    frame_index: Optional[int] = None
    time_interval: Optional[Mapping[str, Any]] = None
    params: Mapping[str, Any] = field(default_factory=dict)
    sampler_id: str = BUILTIN_LINEAR_SAMPLER_ID


@dataclass(frozen=True)
class PathSamplerEntry:
    sampler_id: str
    display_name: str
    owner_plugin_id: str
    version: str = "1.0"
    description: str = ""
    is_builtin: bool = False
    available: bool = True
    unavailable_reason: str = ""
    params_schema: Any = None


def _builtin_linear_sample(request: PathSliceRequest) -> Any:
    sampler = PathSliceSampler()
    x = np.asarray(request.coords["X"], dtype=np.float64)
    y = np.asarray(request.coords["Y"], dtype=np.float64)
    e = np.asarray(request.coords["E"], dtype=np.float64)
    x_unit = str(request.units.get("X") or "")
    y_unit = str(request.units.get("Y") or "")
    calibration = MomentumCalibration.create(
        x,
        y,
        x_source="file" if x_unit else "index",
        y_source="file" if y_unit else "index",
        x_unit=x_unit,
        y_unit=y_unit,
    )
    node_objs = [
        PathNode(x=float(n[0]), y=float(n[1]), label=str(n[2] if len(n) > 2 else f"P{i+1}"))
        for i, n in enumerate(request.nodes)
    ]
    model = PathSliceModel(nodes=node_objs)
    return sampler.sample(
        np.asarray(request.volume, dtype=np.float64),
        e,
        model,
        calibration,
    )


def _normalize_external_sample(raw: Any, request: PathSliceRequest, sampler_id: str) -> Any:
    """校验外部采样器返回的位置与数值，适配为统一 sample 对象。"""
    if hasattr(raw, "intensity") and hasattr(raw, "k_coords"):
        intensity = np.asarray(raw.intensity, dtype=np.float64)
        k_coords = np.asarray(raw.k_coords, dtype=np.float64).reshape(-1)
        e_coords = np.asarray(
            getattr(raw, "energy_coords", request.coords["E"]), dtype=np.float64
        ).reshape(-1)
        segments = tuple(getattr(raw, "segments", ()) or ())
        node_positions = tuple(float(v) for v in (getattr(raw, "node_positions", ()) or ()))
        extra_meta = dict(getattr(raw, "metadata", None) or {})
    elif isinstance(raw, Mapping):
        if "intensity" not in raw or "k_coords" not in raw:
            raise BandScopeError(
                ErrorCode.OUTPUT_VALIDATION_FAILED,
                f"路径采样器 {sampler_id} 返回结果缺少 intensity 或 k_coords。",
            )
        intensity = np.asarray(raw["intensity"], dtype=np.float64)
        k_coords = np.asarray(raw["k_coords"], dtype=np.float64).reshape(-1)
        e_coords = np.asarray(raw.get("energy_coords", request.coords["E"]), dtype=np.float64).reshape(-1)
        segments = tuple(raw.get("segments") or ())
        node_positions = tuple(float(v) for v in (raw.get("node_positions") or ()))
        extra_meta = dict(raw.get("metadata") or {})
    else:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"路径采样器 {sampler_id} 返回了不受支持的结果类型：{type(raw).__name__}",
        )

    expected_e = int(np.asarray(request.coords["E"]).size)
    if intensity.ndim != 2 or intensity.shape[0] != k_coords.size or intensity.shape[1] != expected_e:
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"路径采样器 {sampler_id} 输出形状 {intensity.shape} 与采样点 ({k_coords.size}, {expected_e}) 不一致。",
        )
    if k_coords.size == 0 or not np.all(np.isfinite(k_coords)):
        raise BandScopeError(
            ErrorCode.OUTPUT_VALIDATION_FAILED,
            f"路径采样器 {sampler_id} 返回的采样位置必须非空且有限。",
        )
    if not segments:
        segments = (
            SimpleNamespace(
                index=0,
                intensity=intensity,
                column_slice=slice(0, intensity.shape[0]),
            ),
        )
    if not node_positions and k_coords.size >= 2:
        n_nodes = max(2, len(request.nodes))
        node_positions = tuple(float(v) for v in np.linspace(float(k_coords[0]), float(k_coords[-1]), n_nodes))
    return SimpleNamespace(
        intensity=intensity,
        k=k_coords,
        k_coords=k_coords,
        energy=e_coords,
        energy_coords=e_coords,
        segments=segments,
        node_k=node_positions,
        node_positions=node_positions,
        sampler_id=sampler_id,
        metadata=extra_meta,
    )


class PathSamplerCatalog:
    """管理内置线性路径采样器与外部 ``ext.path_samplers`` 贡献。"""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._registered = False
        self._builtin = PathSamplerEntry(
            sampler_id=BUILTIN_LINEAR_SAMPLER_ID,
            display_name="标准线性路径采样",
            owner_plugin_id="builtin.slicing",
            version="1.0",
            description="沿二维折线路径进行标准线性插值采样",
            is_builtin=True,
        )

    def register_with_kernel(self, ctx: Any = None) -> None:
        if ctx is not None:
            self._ctx = ctx
        if self._ctx is None or self._registered:
            return
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return
        ext.define_point(
            EXT_PATH_SAMPLERS,
            version=PATH_SAMPLER_POINT_VERSION,
            description="路径切片采样器（接收只读体数据、坐标轴、单位、路径与帧上下文）",
        )
        ext.register(
            EXT_PATH_SAMPLERS,
            BUILTIN_LINEAR_SAMPLER_ID,
            _builtin_linear_sample,
            version="1.0",
            accepts=">=1,<2",
            entry="linear",
            display_name="标准线性路径采样",
            description="沿二维折线路径进行标准线性插值采样",
            metadata={"is_builtin": True},
        )
        self._registered = True

    def list_samplers(self, *, available_only: bool = False) -> Tuple[PathSamplerEntry, ...]:
        items: List[PathSamplerEntry] = [self._builtin]
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is not None:
            try:
                descs = ext.list(EXT_PATH_SAMPLERS, available_only=False)
            except Exception:
                descs = ()
            for desc in descs:
                cid = str(getattr(desc, "contribution_id", "") or "")
                if not cid or cid == BUILTIN_LINEAR_SAMPLER_ID:
                    continue
                meta = dict(getattr(desc, "metadata", None) or {})
                items.append(
                    PathSamplerEntry(
                        sampler_id=cid,
                        display_name=str(getattr(desc, "display_name", "") or cid),
                        owner_plugin_id=str(getattr(desc, "owner_plugin_id", "") or ""),
                        version=str(getattr(desc, "version", "1.0") or "1.0"),
                        description=str(getattr(desc, "description", "") or ""),
                        is_builtin=False,
                        available=bool(getattr(desc, "available", True)),
                        unavailable_reason=str(getattr(desc, "unavailable_reason", "") or ""),
                        params_schema=meta.get("schema"),
                    )
                )
        if available_only:
            items = [i for i in items if i.available]
        return tuple(items)

    def build_request(
        self,
        volume: np.ndarray,
        coords: Mapping[str, np.ndarray],
        units: Mapping[str, str],
        nodes: Sequence[Any],
        *,
        thickness: float = 0.0,
        interval: Optional[Mapping[str, Any]] = None,
        frame_index: Optional[int] = None,
        time_interval: Optional[Mapping[str, Any]] = None,
        params: Optional[Mapping[str, Any]] = None,
        sampler_id: str = BUILTIN_LINEAR_SAMPLER_ID,
    ) -> PathSliceRequest:
        norm_nodes: List[Tuple[float, float, str]] = []
        for idx, node in enumerate(nodes or ()):
            if isinstance(node, PathNode):
                norm_nodes.append((node.x, node.y, node.label))
            elif hasattr(node, "kx") and hasattr(node, "ky"):
                norm_nodes.append((float(node.kx), float(node.ky), str(getattr(node, "label", "") or f"P{idx+1}")))
            elif isinstance(node, Mapping):
                norm_nodes.append(
                    (
                        float(node.get("kx", node.get("x", 0.0))),
                        float(node.get("ky", node.get("y", 0.0))),
                        str(node.get("label") or f"P{idx+1}"),
                    )
                )
            elif isinstance(node, (list, tuple)) and len(node) >= 2:
                norm_nodes.append((float(node[0]), float(node[1]), str(node[2] if len(node) > 2 else f"P{idx+1}")))
        ro_coords = {str(k): _ro(v) for k, v in coords.items()}
        return PathSliceRequest(
            volume=_ro(volume),
            coords=ro_coords,
            units={str(k): str(v or "") for k, v in (units or {}).items()},
            nodes=tuple(norm_nodes),
            thickness=float(thickness or 0.0),
            interval=copy.deepcopy(dict(interval)) if isinstance(interval, Mapping) else None,
            frame_index=int(frame_index) if frame_index is not None else None,
            time_interval=copy.deepcopy(dict(time_interval)) if isinstance(time_interval, Mapping) else None,
            params=copy.deepcopy(dict(params or {})),
            sampler_id=str(sampler_id or BUILTIN_LINEAR_SAMPLER_ID),
        )

    def sample(
        self,
        request: PathSliceRequest,
        *,
        sampler_id: Optional[str] = None,
        cancel: Any = None,
    ) -> Any:
        sid = str(sampler_id or request.sampler_id or BUILTIN_LINEAR_SAMPLER_ID).strip()
        if sid == BUILTIN_LINEAR_SAMPLER_ID:
            return _builtin_linear_sample(request)
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        if ext is None:
            raise BandScopeError(
                ErrorCode.PLUGIN_PROVIDER_MISSING,
                f"路径采样器 {sid} 不可用：扩展目录未初始化。",
            )
        handle = ext.resolve(EXT_PATH_SAMPLERS, sid)
        raw = handle.invoke(request, cancel=cancel)
        return _normalize_external_sample(raw, request, sid)
