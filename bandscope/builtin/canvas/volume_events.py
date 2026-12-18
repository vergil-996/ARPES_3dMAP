# -*- coding: utf-8 -*-
"""体数据画布事件：入场 / 过渡 / 双视图迁移（`canvas.volume_*`）。

`builtin.canvas` 是 `core.canvas` 当前提供者，只有它能发布 `canvas.*`
命名空间事件（§8 第 28 条）。这里把 1.x 宿主里的「体数据入场 / 裁剪过渡 /
双视图定向迁移」触发语义迁移为声明式事件：

* 某个 3D 视图首次成功渲染出体数据 -> `canvas.volume_loaded`（kind=intro）；
* 同一 3D 视图后续渲染的体素集合变化（裁剪 / 置空 / 切回）-> 按两页体素差集
  发布 `canvas.volume_transition`（kind=exit / enter，可同时）；
* 3D 页面迁移到另一视图（同一页面、派生的裁剪子页等）-> 对来源视图发
  `canvas.volume_migration`（kind=migrate_out）、对目标视图发 kind=migrate_in。

数值语义直接复用 1.x 的纯函数：抽样按显示亮度加权、裁剪到 256~200000 点、
exit/enter 使用两页体素差集掩码、迁移使用保留体素掩码并在两侧网格间映射。
本模块不创建线程 / 定时器，不改动任何渲染数值、色标或导出；所有入口异常
都在这里吞掉并记日志，绝不影响渲染路径。
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.services import (
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_CANVAS_VOLUME_LOADED,
    EVENT_CANVAS_VOLUME_MIGRATION,
    EVENT_CANVAS_VOLUME_TRANSITION,
)
from bandscope.core.crop_model import diff_samples_masks, retained_samples_mask
from bandscope.processing.volume_intro import (
    display_positions,
    intro_world_positions,
    sample_intro_targets,
    screen_vector_to_camera_world_direction,
    shifted_origin,
    viewport_escape_distance,
)
from bandscope.processing import display_transfer

_LOGGER = logging.getLogger("bandscope.canvas.volume_events")

# 与 1.x 宿主一致的点数裁剪区间与默认抽样规模（voxel_swarm_intro 默认 60000）。
MIN_INTRO_POINTS = 256
MAX_INTRO_POINTS = 200000
DEFAULT_VOLUME_EVENT_POINTS = 60000

# 与 bandscope/extensions/plugin_host.py 的 1.x 常量逐值一致。
INTRO_SAMPLE_SEED = 20240607
MIGRATION_SAMPLE_SEED = 4000000007
MIGRATION_OUT_PHASE = (0.0, 0.55)
MIGRATION_IN_PHASE = (0.12, 0.92)

_INTRO = "intro"
_EXIT = "exit"
_ENTER = "enter"
_MIGRATE_OUT = "migrate_out"
_MIGRATE_IN = "migrate_in"
_TRANSITION_KINDS = (_EXIT, _ENTER)
_MIGRATION_KINDS = (_MIGRATE_OUT, _MIGRATE_IN)
_ALL_KINDS = (_INTRO, _EXIT, _ENTER, _MIGRATE_OUT, _MIGRATE_IN)


def _clamp_points(count: int) -> int:
    try:
        value = int(count)
    except (TypeError, ValueError):
        value = DEFAULT_VOLUME_EVENT_POINTS
    return max(MIN_INTRO_POINTS, min(MAX_INTRO_POINTS, value))


def _grid_frame(
    shape: Tuple[int, int, int], *, fallback_full_shape: Optional[Tuple[int, int, int]] = None
) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
    """紧凑体素网格 -> 2.0 场景世界坐标的 `(origin, spacing)`。

    与 `VolumeGeometry.map_voxel_to_world` 同一套换算：单轴长度 > 1 时索引
    0..n-1 映射到 -0.5..0.5（origin=-0.5，spacing=1/(n-1)）；长度为 1 时世界
    坐标恒为 0（origin=0，spacing 取完整网格的步长以便相邻页偏移换算）。
    """
    sizes = tuple(int(size) for size in shape)
    fallback = tuple(int(size) for size in (fallback_full_shape or sizes))
    origin: List[float] = []
    spacing: List[float] = []
    for axis in range(3):
        size = int(sizes[axis]) if axis < len(sizes) else 1
        if size > 1:
            origin.append(-0.5)
            spacing.append(1.0 / float(size - 1))
        else:
            origin.append(0.0)
            full = int(fallback[axis]) if axis < len(fallback) else 1
            spacing.append(1.0 / float(full - 1) if full > 1 else 1.0)
    return (origin[0], origin[1], origin[2]), (spacing[0], spacing[1], spacing[2])


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _match_axis_bounds(rendered: np.ndarray, source: np.ndarray) -> Optional[Tuple[int, int]]:
    """把渲染快照的紧凑轴坐标匹配回来源完整轴，返回闭区间下标。"""
    values = np.asarray(rendered, dtype=np.float64).reshape(-1)
    full = np.asarray(source, dtype=np.float64).reshape(-1)
    if values.size == 0 or full.size == 0:
        return None
    if values.size == full.size and np.allclose(values, full, rtol=1e-7, atol=1e-9):
        return 0, int(full.size) - 1
    if values.size > full.size:
        return None

    def _index_of(value: float) -> Optional[int]:
        index = int(np.argmin(np.abs(full - float(value))))
        tolerance = max(1e-9, 1e-6 * max(1.0, abs(float(value))))
        if abs(float(full[index]) - float(value)) > tolerance:
            return None
        return index

    low = _index_of(values[0])
    high = _index_of(values[-1])
    if low is None or high is None or high < low:
        return None
    if high - low + 1 != int(values.size):
        return None
    if not np.allclose(full[low:high + 1], values, rtol=1e-7, atol=1e-9):
        return None
    return low, high


@dataclass
class VolumeRenderState:
    """一个 3D 视图最近一次成功渲染的体积事件上下文（只读引用，不复制大数组）。"""

    view_id: str
    page_id: str
    page_title: str
    source_id: str
    data: np.ndarray
    shape: Tuple[int, int, int]
    full_shape: Tuple[int, int, int]
    bounds: Optional[Tuple[int, int, int, int, int, int]]
    spatial_valid_mask: Optional[np.ndarray]
    origin: Tuple[float, float, float]
    spacing: Tuple[float, float, float]
    level_info: Optional[Dict[str, Any]]
    data_generation: int = 0
    voxel_signature: Any = None
    display_style: Optional[Dict[str, Any]] = None
    include_zero: bool = False


class VolumeEventPublisher:
    """画布服务内部的事件发布器；无定时器、无线程，全部入口失败关闭。"""

    def __init__(self, service: Any) -> None:
        self._service = service
        self._ctx = getattr(service, "_ctx", None)
        self._logger = getattr(service, "_logger", None) or _LOGGER
        self._states: Dict[str, VolumeRenderState] = {}
        self._source_axes_cache: Dict[Tuple[str, str, int], Optional[Tuple[Tuple[int, int, int], Tuple[np.ndarray, np.ndarray, np.ndarray]]]] = {}
        self._closed = False

    def _target_point_count(self) -> int:
        """默认 60000；插件经画布注册了可选请求时按请求裁剪。"""
        getter = getattr(self._service, "volume_event_point_limit", None)
        if callable(getter):
            try:
                requested = getter()
            except Exception:
                requested = None
            if requested is not None:
                return _clamp_points(requested)
        return _clamp_points(DEFAULT_VOLUME_EVENT_POINTS)

    # ---- 生命周期 -----------------------------------------------------
    def forget_view(self, view_id: Any) -> None:
        self._states.pop(str(view_id or ""), None)

    def shutdown(self) -> None:
        self._closed = True
        self._states.clear()
        self._source_axes_cache.clear()

    # ---- 渲染入口 -----------------------------------------------------
    def after_render(self, attached: Any) -> None:
        """在 3D 视图成功应用渲染模型后调用；任何异常都不得冒泡到渲染路径。"""
        if self._closed:
            return
        try:
            self._after_render(attached)
        except Exception:  # noqa: BLE001 - 发布失败绝不影响渲染
            try:
                self._logger.exception(
                    "体积事件发布失败（view_id=%s）", str(getattr(attached, "view_id", "") or "")
                )
            except Exception:
                pass

    def _after_render(self, attached: Any) -> None:
        view_id = str(getattr(attached, "view_id", "") or "")
        surface = getattr(attached, "surface", None)
        geometry = getattr(surface, "geometry", None)
        volume = getattr(geometry, "volume", None) if geometry is not None else None
        if view_id == "" or volume is None:
            if view_id:
                self.forget_view(view_id)
            return
        array = np.asarray(volume)
        if array.ndim != 3 or array.size == 0:
            self.forget_view(view_id)
            return
        snapshot = getattr(surface, "_snapshot", None) or getattr(geometry, "snapshot", None)
        if snapshot is None:
            return
        state = self._build_state(attached, surface, snapshot, array)
        if state is None:
            self.forget_view(view_id)
            return
        previous = self._states.get(view_id)
        if previous is None:
            source = self._find_migration_source(attached, state)
            migrated = False
            if source is not None:
                source_attached, source_state = source
                migrated = self._emit_migration(
                    source_attached, source_state, attached, state
                )
            if not migrated:
                self._emit_intro(attached, state)
            self._states[view_id] = state
            return
        try:
            if previous.voxel_signature == state.voxel_signature and str(
                previous.source_id
            ) == str(state.source_id):
                return
            self._emit_transition(attached, previous, state)
        finally:
            self._states[view_id] = state

    # ---- 状态构建 -----------------------------------------------------
    def _build_state(
        self, attached: Any, surface: Any, snapshot: Any, volume: np.ndarray
    ) -> Optional[VolumeRenderState]:
        shape = tuple(int(size) for size in volume.shape[:3])
        if len(shape) != 3 or min(shape) <= 0:
            return None
        metadata = getattr(snapshot, "metadata", None)
        if not isinstance(metadata, Mapping):
            metadata = {}
        page = getattr(attached, "page", None)
        page_id = str(
            getattr(page, "page_id", None)
            or getattr(snapshot, "page_id", None)
            or ""
        )
        page_title = str(getattr(page, "title", "") or "")
        source_id = str(
            getattr(snapshot, "source_id", "") or getattr(page, "source_id", "") or ""
        )
        data_generation = int(getattr(snapshot, "data_generation", 0) or 0)
        source_info = self._source_spatial_axes(page_id, source_id, data_generation)
        full_shape, bounds = self._resolve_grid(
            snapshot, shape, metadata, source_info
        )
        spatial_mask = self._spatial_valid_mask(snapshot, metadata, full_shape, bounds, shape)
        origin, spacing = _grid_frame(shape, fallback_full_shape=full_shape)
        raw_style = metadata.get("display_style")
        display_style = dict(raw_style) if isinstance(raw_style, Mapping) else None
        include_zero = False
        enhancement = metadata.get("enhancement")
        if isinstance(enhancement, Mapping):
            include_zero = bool(enhancement.get("include_zero", False))
        signature = self._voxel_signature(
            page, snapshot, metadata, source_id, data_generation, shape, bounds
        )
        return VolumeRenderState(
            view_id=str(getattr(attached, "view_id", "") or ""),
            page_id=page_id,
            page_title=page_title,
            source_id=source_id,
            data=volume,
            shape=shape,  # type: ignore[arg-type]
            full_shape=full_shape,
            bounds=bounds,
            spatial_valid_mask=spatial_mask,
            origin=origin,
            spacing=spacing,
            level_info=None,
            data_generation=data_generation,
            voxel_signature=signature,
            display_style=display_style,
            include_zero=include_zero,
        )

    @staticmethod
    def _voxel_signature(
        page: Any,
        snapshot: Any,
        metadata: Mapping[str, Any],
        source_id: str,
        data_generation: int,
        shape: Tuple[int, int, int],
        bounds: Optional[Tuple[int, int, int, int, int, int]],
    ) -> str:
        params = _page_params(page)
        relevant = {
            key: params.get(key)
            for key in (
                "crop_regions",
                "rotation_deg",
                "e_flipped",
                "z_rotated",
                "source_3d",
                "frame_index",
                "time_range",
                "time_interval",
                "crop_bounds",
                "clip_ranges",
            )
            if key in params
        }
        meta = {
            key: metadata.get(key)
            for key in (
                "aggregation",
                "frame_index",
                "time_range",
                "time_interval",
                "crop_bounds",
                "source_shape",
                "result_shape",
                "rotation_deg",
                "applied_transform_ids",
            )
            if key in metadata
        }
        try:
            params_text = json.dumps(
                relevant, sort_keys=True, ensure_ascii=False, default=repr
            )
            meta_text = json.dumps(meta, sort_keys=True, ensure_ascii=False, default=repr)
        except Exception:
            params_text = repr(relevant)
            meta_text = repr(meta)
        return "|".join(
            (
                str(getattr(page, "page_id", "") or ""),
                str(source_id),
                str(int(data_generation)),
                repr(tuple(int(size) for size in shape)),
                repr(bounds),
                params_text,
                meta_text,
            )
        )

    def _source_spatial_axes(
        self, page_id: str, source_id: str, data_generation: int
    ) -> Optional[Tuple[Tuple[int, int, int], Tuple[np.ndarray, np.ndarray, np.ndarray]]]:
        if not page_id or self._ctx is None:
            return None
        key = (source_id, page_id, int(data_generation))
        if key in self._source_axes_cache:
            return self._source_axes_cache[key]
        result = None
        try:
            data_service = self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            data_service = None
        if data_service is not None:
            try:
                snapshot = data_service.capture_view_data(
                    page_id=page_id, scope="source_raw"
                )
                axes = tuple(getattr(snapshot, "axes", ()) or ())[:3]
                if len(axes) == 3:
                    values = tuple(
                        np.asarray(axis.values, dtype=np.float64).reshape(-1)
                        for axis in axes
                    )
                    sizes = tuple(int(array.size) for array in values)
                    if len(sizes) == 3 and min(sizes) > 0:
                        result = (
                            (sizes[0], sizes[1], sizes[2]),
                            (values[0], values[1], values[2]),
                        )
            except Exception:
                result = None
        if len(self._source_axes_cache) >= 64 and key not in self._source_axes_cache:
            self._source_axes_cache.clear()
        self._source_axes_cache[key] = result
        return result

    @staticmethod
    def _resolve_grid(
        snapshot: Any,
        shape: Tuple[int, int, int],
        metadata: Mapping[str, Any],
        source_info: Optional[Tuple[Tuple[int, int, int], Tuple[np.ndarray, np.ndarray, np.ndarray]]],
    ) -> Tuple[Tuple[int, int, int], Optional[Tuple[int, int, int, int, int, int]]]:
        full_shape: Tuple[int, int, int] = shape
        bounds: Optional[Tuple[int, int, int, int, int, int]] = None
        if source_info is not None:
            candidate_full, axis_values = source_info
            full_shape = candidate_full
            axes = tuple(getattr(snapshot, "axes", ()) or ())
            if len(axes) >= 3:
                ranges: List[Tuple[int, int]] = []
                ok = True
                for axis in range(3):
                    rendered = np.asarray(
                        getattr(axes[axis], "values", ()), dtype=np.float64
                    ).reshape(-1)
                    if int(rendered.size) != int(shape[axis]):
                        ok = False
                        break
                    match = _match_axis_bounds(rendered, axis_values[axis])
                    if match is None:
                        ok = False
                        break
                    ranges.append(match)
                if ok:
                    bounds = (
                        ranges[0][0],
                        ranges[0][1],
                        ranges[1][0],
                        ranges[1][1],
                        ranges[2][0],
                        ranges[2][1],
                    )
        else:
            raw_shape = metadata.get("source_shape")
            if isinstance(raw_shape, (list, tuple)) and len(raw_shape) >= 3:
                try:
                    candidate = tuple(int(value) for value in raw_shape[:3])
                except (TypeError, ValueError):
                    candidate = None
                if (
                    candidate is not None
                    and len(candidate) == 3
                    and min(candidate) > 0
                    and all(candidate[i] >= shape[i] for i in range(3))
                ):
                    full_shape = candidate  # type: ignore[assignment]
            if full_shape == shape:
                bounds = (
                    0,
                    shape[0] - 1,
                    0,
                    shape[1] - 1,
                    0,
                    shape[2] - 1,
                )
            else:
                raw_bounds = metadata.get("crop_bounds")
                if isinstance(raw_bounds, (list, tuple)) and len(raw_bounds) == 6:
                    try:
                        values = tuple(int(value) for value in raw_bounds)
                    except (TypeError, ValueError):
                        values = None
                    if values is not None and all(
                        values[2 * axis] >= 0
                        and values[2 * axis + 1] >= values[2 * axis]
                        and values[2 * axis + 1] < full_shape[axis]
                        and values[2 * axis + 1] - values[2 * axis] + 1 == shape[axis]
                        for axis in range(3)
                    ):
                        bounds = values  # type: ignore[assignment]
        if bounds is not None:
            if not (
                len(bounds) == 6
                and all(
                    bounds[2 * axis] >= 0
                    and bounds[2 * axis + 1] >= bounds[2 * axis]
                    and bounds[2 * axis + 1] < full_shape[axis]
                    and bounds[2 * axis + 1] - bounds[2 * axis] + 1 == shape[axis]
                    for axis in range(3)
                )
            ):
                bounds = None
        return full_shape, bounds

    @staticmethod
    def _spatial_valid_mask(
        snapshot: Any,
        metadata: Mapping[str, Any],
        full_shape: Tuple[int, int, int],
        bounds: Optional[Tuple[int, int, int, int, int, int]],
        shape: Tuple[int, int, int],
    ) -> Optional[np.ndarray]:
        if bounds is None:
            return None
        raw_rotation = metadata.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0))
        try:
            angle = float(raw_rotation or 0.0)
        except (TypeError, ValueError):
            return None
        if not np.isfinite(angle) or abs(angle) < 1e-6:
            return None
        try:
            from bandscope.core.rotation_geometry import xy_canvas_mask

            mask_xy = np.asarray(
                xy_canvas_mask((int(full_shape[0]), int(full_shape[1])), angle), dtype=bool
            )
            if mask_xy.shape != (int(full_shape[0]), int(full_shape[1])):
                return None
            slices = tuple(
                slice(int(bounds[2 * axis]), int(bounds[2 * axis + 1]) + 1)
                for axis in range(3)
            )
            broadcast = np.broadcast_to(mask_xy[:, :, None], full_shape)
            mask = np.ascontiguousarray(broadcast[slices])
            if tuple(mask.shape) != tuple(shape):
                return None
            return mask
        except Exception:
            return None

    def _state_level_info(self, state: VolumeRenderState) -> Optional[Dict[str, Any]]:
        if state.level_info is not None:
            return state.level_info
        state.level_info = self._level_info_for(
            state.data, state.display_style, state.include_zero
        )
        return state.level_info

    @staticmethod
    def _level_info_for(
        data: np.ndarray,
        style: Optional[Mapping[str, Any]],
        include_zero: bool = False,
    ) -> Optional[Dict[str, Any]]:
        if not isinstance(style, Mapping):
            style = None
        try:
            return dict(
                display_transfer.display_level_info(
                    data, style, include_zero=include_zero
                )
            )
        except Exception:
            try:
                data_range = display_transfer.finite_minmax(data) or (0.0, 1.0)
                return dict(
                    display_transfer.level_info(
                        (float(data_range[0]), float(data_range[1])),
                        (0.0, 50.0, 100.0),
                        include_zero=include_zero,
                    )
                )
            except Exception:
                return None

    @staticmethod
    def _diff_context(state: VolumeRenderState) -> Dict[str, Any]:
        context: Dict[str, Any] = {
            "view": "3d",
            "data": state.data,
            "full_shape": tuple(int(size) for size in state.full_shape),
            "data_bounds": tuple(int(value) for value in (state.bounds or ())),
        }
        if state.spatial_valid_mask is not None:
            context["spatial_valid_mask"] = state.spatial_valid_mask
        return context

    # ---- 事件构造与自检 -----------------------------------------------
    def _make_payload(
        self,
        *,
        view_id: str,
        kind: str,
        state: VolumeRenderState,
        targets: np.ndarray,
        weights: np.ndarray,
        origin: Tuple[float, float, float],
        spacing: Tuple[float, float, float],
        shape: Tuple[int, int, int],
        full_shape: Tuple[int, int, int],
        source_token: Optional[str] = None,
        flow_direction: Optional[Tuple[float, float, float]] = None,
        flow_distance: Optional[float] = None,
        flow_phase: Optional[Tuple[float, float]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "view_id": str(view_id),
            "source_token": str(source_token or uuid.uuid4().hex),
            "source_id": str(state.source_id),
            "page_id": str(state.page_id),
            "page_title": str(state.page_title),
            "kind": str(kind),
            "targets": np.ascontiguousarray(np.asarray(targets, dtype=np.float32)),
            "weights": np.ascontiguousarray(
                np.asarray(weights, dtype=np.float32).reshape(-1)
            ),
            "shape": [int(size) for size in shape],
            "full_shape": [int(size) for size in full_shape],
            "spacing": [float(value) for value in spacing],
            "origin": [float(value) for value in origin],
        }
        if flow_direction is not None:
            payload["flow_direction"] = [float(value) for value in flow_direction]
        if flow_distance is not None:
            payload["flow_distance"] = float(flow_distance)
        if flow_phase is not None:
            payload["flow_phase"] = [float(flow_phase[0]), float(flow_phase[1])]
        return payload

    def _valid_payload(self, payload: Mapping[str, Any]) -> bool:
        try:
            view_id = str(payload.get("view_id") or "")
            token = str(payload.get("source_token") or "")
            kind = str(payload.get("kind") or "")
            if not view_id or not token or kind not in _ALL_KINDS:
                return False
            if not all(
                isinstance(payload.get(key), str)
                for key in ("source_id", "page_id", "page_title")
            ):
                return False
            targets = np.asarray(payload.get("targets"))
            if targets.ndim != 2 or targets.shape[1] != 3 or targets.shape[0] == 0:
                return False
            if int(targets.shape[0]) > MAX_INTRO_POINTS:
                return False
            if not bool(np.all(np.isfinite(targets))):
                return False
            weights = np.asarray(payload.get("weights"))
            if weights.ndim != 1 or int(weights.size) != int(targets.shape[0]):
                return False
            if not bool(np.all(np.isfinite(weights))):
                return False
            for key in ("shape", "full_shape"):
                raw = payload.get(key)
                if not isinstance(raw, (list, tuple)) or len(raw) != 3:
                    return False
                if any(int(value) <= 0 for value in raw):
                    return False
            raw_spacing = payload.get("spacing")
            if not isinstance(raw_spacing, (list, tuple)) or len(raw_spacing) != 3:
                return False
            spacing = [float(value) for value in raw_spacing]
            if any(not np.isfinite(value) or value <= 0.0 for value in spacing):
                return False
            raw_origin = payload.get("origin")
            if not isinstance(raw_origin, (list, tuple)) or len(raw_origin) != 3:
                return False
            if any(not np.isfinite(float(value)) for value in raw_origin):
                return False
            if kind in _MIGRATION_KINDS:
                direction = payload.get("flow_direction")
                if not isinstance(direction, (list, tuple)) or len(direction) != 3:
                    return False
                if any(not np.isfinite(float(value)) for value in direction):
                    return False
                if abs(float(np.linalg.norm(np.asarray(direction, dtype=np.float64))) - 1.0) > 1e-3:
                    return False
                distance = float(payload.get("flow_distance", 0.0))
                if not np.isfinite(distance) or distance <= 0.0:
                    return False
                phase = payload.get("flow_phase")
                if not isinstance(phase, (list, tuple)) or len(phase) != 2:
                    return False
                if any(not np.isfinite(float(value)) for value in phase):
                    return False
            return True
        except Exception:
            return False

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> bool:
        if not self._valid_payload(payload):
            try:
                self._logger.warning(
                    "跳过体数据事件 %s：载荷自检未通过（view_id=%s kind=%s）",
                    topic,
                    payload.get("view_id"),
                    payload.get("kind"),
                )
            except Exception:
                pass
            return False
        ctx = self._ctx
        if ctx is None:
            return False
        try:
            ctx.publish(topic, payload)
            return True
        except Exception:  # noqa: BLE001 - 发布失败绝不影响渲染
            try:
                self._logger.exception(
                    "发布体数据事件失败：%s（view_id=%s kind=%s）",
                    topic,
                    payload.get("view_id"),
                    payload.get("kind"),
                )
            except Exception:
                pass
            return False

    # ---- 入场 ---------------------------------------------------------
    def _emit_intro(self, attached: Any, state: VolumeRenderState) -> bool:
        level_info = self._state_level_info(state)
        if not level_info:
            return False
        try:
            flat, weights = sample_intro_targets(
                state.data,
                level_info,
                count=self._target_point_count(),
                seed=INTRO_SAMPLE_SEED,
            )
        except Exception:
            self._logger.debug("体数据入场抽样失败（view_id=%s）", state.view_id, exc_info=True)
            return False
        if flat.size == 0:
            return False
        try:
            targets = intro_world_positions(
                flat,
                state.shape,
                origin=state.origin,
                spacing=state.spacing,
            )
        except Exception:
            return False
        payload = self._make_payload(
            view_id=state.view_id,
            kind=_INTRO,
            state=state,
            targets=targets,
            weights=np.asarray(weights, dtype=np.float32).reshape(-1),
            origin=state.origin,
            spacing=state.spacing,
            shape=state.shape,
            full_shape=state.full_shape,
        )
        return self._publish(EVENT_CANVAS_VOLUME_LOADED, payload)

    # ---- 过渡 ---------------------------------------------------------
    def _emit_transition(
        self, attached: Any, previous: VolumeRenderState, current: VolumeRenderState
    ) -> None:
        if previous.bounds is None or current.bounds is None:
            return
        if str(previous.source_id) != str(current.source_id):
            return
        if tuple(previous.full_shape) != tuple(current.full_shape):
            return
        level_info = self._state_level_info(current)
        if not level_info:
            return
        old_context = self._diff_context(previous)
        new_context = self._diff_context(current)
        try:
            diff = diff_samples_masks(old_context, new_context)
        except Exception:
            self._logger.debug("体数据过渡差集计算失败（view_id=%s）", current.view_id, exc_info=True)
            return
        if not isinstance(diff, Mapping):
            return
        has_removed = bool(diff.get("has_removed"))
        has_added = bool(diff.get("has_added"))
        if not has_removed and not has_added:
            return
        count = self._target_point_count()
        if has_removed:
            try:
                mask = np.asarray(diff.get("removed_in_old"), dtype=bool)
                if tuple(mask.shape) == tuple(previous.shape) and bool(mask.any()):
                    flat, weights = sample_intro_targets(
                        previous.data,
                        level_info,
                        count=count,
                        seed=INTRO_SAMPLE_SEED + 1,
                        restrict=mask,
                    )
                    if flat.size:
                        start = tuple(
                            int(current.bounds[2 * axis]) - int(previous.bounds[2 * axis])
                            for axis in range(3)
                        )
                        origin_full = shifted_origin(
                            current.origin, start, current.spacing
                        )
                        targets = intro_world_positions(
                            flat,
                            previous.shape,
                            origin=origin_full,
                            spacing=current.spacing,
                        )
                        payload = self._make_payload(
                            view_id=current.view_id,
                            kind=_EXIT,
                            state=current,
                            targets=targets,
                            weights=np.asarray(weights, dtype=np.float32).reshape(-1),
                            origin=origin_full,
                            spacing=current.spacing,
                            shape=previous.shape,
                            full_shape=current.full_shape,
                        )
                        self._publish(EVENT_CANVAS_VOLUME_TRANSITION, payload)
            except Exception:
                self._logger.debug("体数据退场事件失败（view_id=%s）", current.view_id, exc_info=True)
        if has_added:
            try:
                mask = np.asarray(diff.get("added_in_new"), dtype=bool)
                if tuple(mask.shape) == tuple(current.shape) and bool(mask.any()):
                    flat, weights = sample_intro_targets(
                        current.data,
                        level_info,
                        count=count,
                        seed=INTRO_SAMPLE_SEED + 2,
                        restrict=mask,
                    )
                    if flat.size:
                        targets = intro_world_positions(
                            flat,
                            current.shape,
                            origin=current.origin,
                            spacing=current.spacing,
                        )
                        payload = self._make_payload(
                            view_id=current.view_id,
                            kind=_ENTER,
                            state=current,
                            targets=targets,
                            weights=np.asarray(weights, dtype=np.float32).reshape(-1),
                            origin=current.origin,
                            spacing=current.spacing,
                            shape=current.shape,
                            full_shape=current.full_shape,
                        )
                        self._publish(EVENT_CANVAS_VOLUME_TRANSITION, payload)
            except Exception:
                self._logger.debug("体数据吸回事件失败（view_id=%s）", current.view_id, exc_info=True)

    # ---- 双视图迁移 ---------------------------------------------------
    def _workspace(self) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            return ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            return None

    def _page_descends_from(
        self, page: Any, ancestor_page_id: str, workspace: Any
    ) -> bool:
        if page is None or not ancestor_page_id:
            return False
        target = str(ancestor_page_id)
        getter = getattr(workspace, "get_page", None) if workspace is not None else None
        current = page
        seen = set()
        for _ in range(64):
            if current is None:
                return False
            page_id = str(getattr(current, "page_id", "") or "")
            if page_id and page_id in seen:
                return False
            seen.add(page_id)
            parent = getattr(current, "parent_page_id", None)
            if parent is not None and str(parent) == target:
                return True
            params = _page_params(current)
            if str(params.get("source_page_id") or "") == target:
                return True
            source_3d = params.get("source_3d")
            if isinstance(source_3d, Mapping) and str(
                source_3d.get("source_page_id") or ""
            ) == target:
                return True
            if parent is None or not callable(getter):
                return False
            try:
                current = getter(str(parent))
            except Exception:
                return False
        return False

    @staticmethod
    def _crop_params_descend(target_page: Any, source_page_id: str, workspace: Any) -> bool:
        if target_page is None or not source_page_id:
            return False
        target_params = _page_params(target_page)
        target_regions = list(target_params.get("crop_regions") or [])
        if not target_regions:
            return False
        getter = getattr(workspace, "get_page", None) if workspace is not None else None
        source_page = None
        if callable(getter):
            try:
                source_page = getter(str(source_page_id))
            except Exception:
                source_page = None
        if source_page is None:
            return False
        source_regions = list(_page_params(source_page).get("crop_regions") or [])
        if len(target_regions) <= len(source_regions):
            return False
        try:
            target_prefix = json.dumps(
                target_regions[: len(source_regions)],
                sort_keys=True,
                ensure_ascii=False,
                default=repr,
            )
            source_text = json.dumps(
                source_regions, sort_keys=True, ensure_ascii=False, default=repr
            )
        except Exception:
            target_prefix = repr(target_regions[: len(source_regions)])
            source_text = repr(source_regions)
        return target_prefix == source_text

    def _find_migration_source(
        self, attached: Any, state: VolumeRenderState
    ) -> Optional[Tuple[Any, VolumeRenderState]]:
        views = getattr(self._service, "_views", None)
        if not isinstance(views, Mapping):
            return None
        target_view_id = str(getattr(attached, "view_id", "") or "")
        target_page = getattr(attached, "page", None)
        workspace = self._workspace()
        candidates: List[Tuple[int, str, Any, VolumeRenderState]] = []
        for view_id, other in list(views.items()):
            vid = str(view_id)
            if vid == target_view_id:
                continue
            other_state = self._states.get(vid)
            if other_state is None:
                continue
            if str(other_state.source_id) != str(state.source_id):
                continue
            score = 0
            if (
                state.page_id
                and other_state.page_id
                and str(state.page_id) == str(other_state.page_id)
            ):
                score = 3
            elif other_state.page_id and self._page_descends_from(
                target_page, other_state.page_id, workspace
            ):
                score = 2
            elif other_state.page_id and self._crop_params_descend(
                target_page, other_state.page_id, workspace
            ):
                score = 1
            if score > 0:
                candidates.append((score, vid, other, other_state))
        if not candidates:
            return None
        candidates.sort(key=lambda item: -item[0])
        return candidates[0][2], candidates[0][3]

    def _screen_direction(self, source_view_id: str, target_view_id: str) -> Tuple[float, float]:
        workspace = self._workspace()
        slots: Dict[str, int] = {}
        lister = getattr(workspace, "list_views", None) if workspace is not None else None
        if callable(lister):
            try:
                for record in lister() or ():
                    slots[str(getattr(record, "view_id", ""))] = int(
                        getattr(record, "slot_index", 0) or 0
                    )
            except Exception:
                slots = {}
        source_slot = slots.get(str(source_view_id))
        target_slot = slots.get(str(target_view_id))
        if source_slot is not None and target_slot is not None and source_slot != target_slot:
            delta = float(target_slot - source_slot)
            return (1.0 if delta > 0.0 else -1.0), 0.0
        return 1.0, 0.0

    @staticmethod
    def _camera_flow(
        attached: Any,
        state: VolumeRenderState,
        screen_dx: float,
        screen_dy: float,
    ) -> Tuple[Tuple[float, float, float], float]:
        counts = np.asarray(state.shape, dtype=np.float64)
        spacing = np.asarray(state.spacing, dtype=np.float64)
        origin = np.asarray(state.origin, dtype=np.float64)
        extent = np.maximum(counts - 1.0, 0.0) * spacing
        center = origin + 0.5 * extent
        half_diagonal = float(0.5 * np.linalg.norm(extent))
        fallback_distance = 2.5 * max(half_diagonal, 1e-6)
        surface = getattr(attached, "surface", None)
        geometry = getattr(surface, "geometry", None)
        camera = getattr(geometry, "camera", None)
        if camera is None:
            return (1.0, 0.0, 0.0), fallback_distance
        try:
            position = tuple(float(value) for value in camera.position)
            focal_point = tuple(float(value) for value in camera.focal_point)
            view_up = tuple(float(value) for value in camera.up)
        except Exception:
            return (1.0, 0.0, 0.0), fallback_distance
        direction = screen_vector_to_camera_world_direction(
            screen_dx,
            screen_dy,
            camera_position=position,
            focal_point=focal_point,
            view_up=view_up,
        )
        try:
            width, height = geometry.viewport_size
            aspect = float(width) / float(height) if float(height) > 0.0 else 1.0
        except Exception:
            aspect = 1.0
        projection = str(getattr(camera, "projection", "perspective") or "perspective")
        parallel = projection == "orthographic"
        try:
            view_angle = float(getattr(camera, "fov_deg", 40.0) or 40.0)
        except Exception:
            view_angle = 40.0
        try:
            parallel_scale = float(getattr(camera, "ortho_scale", 1.9) or 1.9)
        except Exception:
            parallel_scale = 1.9
        distance = viewport_escape_distance(
            tuple(float(value) for value in center),
            half_diagonal,
            camera_position=position,
            focal_point=focal_point,
            view_angle=view_angle,
            aspect=aspect,
            parallel_projection=parallel,
            parallel_scale=parallel_scale,
        )
        try:
            distance = float(distance)
        except (TypeError, ValueError):
            distance = fallback_distance
        if not np.isfinite(distance) or distance <= 0.0:
            distance = fallback_distance
        return direction, float(distance)

    def _emit_migration(
        self,
        source_attached: Any,
        source_state: VolumeRenderState,
        target_attached: Any,
        target_state: VolumeRenderState,
    ) -> bool:
        if source_state.bounds is None or target_state.bounds is None:
            return False
        if tuple(source_state.full_shape) != tuple(target_state.full_shape):
            return False
        source_level = self._state_level_info(source_state)
        target_level = self._state_level_info(target_state)
        if not source_level or not target_level:
            return False
        try:
            mask = retained_samples_mask(
                self._diff_context(source_state), self._diff_context(target_state)
            )
        except Exception:
            self._logger.debug("体数据迁移保留掩码计算失败", exc_info=True)
            return False
        if mask is None or tuple(mask.shape) != tuple(source_state.shape):
            return False
        if not bool(mask.any()):
            return False
        count = self._target_point_count()
        try:
            flat, weights_out = sample_intro_targets(
                source_state.data,
                source_level,
                count=count,
                seed=MIGRATION_SAMPLE_SEED,
                restrict=mask,
            )
            weights_out = np.asarray(weights_out, dtype=np.float32).reshape(-1)
        except Exception:
            self._logger.debug("体数据迁移抽样失败", exc_info=True)
            return False
        if flat.size == 0:
            return False
        ns = source_state.shape
        nt = target_state.shape
        bounds_out = source_state.bounds
        bounds_in = target_state.bounds
        ny, nz = int(ns[1]), int(ns[2])
        ix = flat // (ny * nz)
        iy = (flat // nz) % ny
        iz = flat % nz
        fx = ix + int(bounds_out[0]) - int(bounds_in[0])
        fy = iy + int(bounds_out[2]) - int(bounds_in[2])
        fz = iz + int(bounds_out[4]) - int(bounds_in[4])
        inside = (
            (fx >= 0)
            & (fx < int(nt[0]))
            & (fy >= 0)
            & (fy < int(nt[1]))
            & (fz >= 0)
            & (fz < int(nt[2]))
        )
        if not bool(inside.all()):
            keep = np.flatnonzero(inside)
            if keep.size == 0:
                return False
            flat = flat[keep]
            weights_out = weights_out[keep]
            fx, fy, fz = fx[keep], fy[keep], fz[keep]
        target_data = np.asarray(target_state.data)
        values_in = target_data[fx, fy, fz]
        finite = np.isfinite(values_in)
        if not bool(finite.all()):
            keep = np.flatnonzero(finite)
            if keep.size == 0:
                return False
            flat = flat[keep]
            weights_out = weights_out[keep]
            fx, fy, fz = fx[keep], fy[keep], fz[keep]
            values_in = values_in[keep]
        try:
            weights_in = np.asarray(
                display_positions(values_in, target_level), dtype=np.float32
            ).reshape(-1)
        except Exception:
            self._logger.debug("体数据迁移目标权重计算失败", exc_info=True)
            return False
        nz_t = int(nt[2])
        flat_in = (fx * int(nt[1]) + fy) * nz_t + fz
        try:
            targets_out = intro_world_positions(
                flat,
                ns,
                origin=source_state.origin,
                spacing=source_state.spacing,
            )
            targets_in = intro_world_positions(
                flat_in,
                nt,
                origin=target_state.origin,
                spacing=target_state.spacing,
            )
        except Exception:
            self._logger.debug("体数据迁移世界坐标换算失败", exc_info=True)
            return False
        if targets_out.shape[0] == 0 or targets_out.shape != targets_in.shape:
            return False
        source_view_id = str(getattr(source_attached, "view_id", "") or source_state.view_id)
        target_view_id = str(getattr(target_attached, "view_id", "") or target_state.view_id)
        screen_dx, screen_dy = self._screen_direction(source_view_id, target_view_id)
        direction_out, distance_out = self._camera_flow(
            source_attached, source_state, screen_dx, screen_dy
        )
        direction_in, distance_in = self._camera_flow(
            target_attached, target_state, screen_dx, screen_dy
        )
        payload_out = self._make_payload(
            view_id=source_view_id,
            kind=_MIGRATE_OUT,
            state=source_state,
            targets=targets_out,
            weights=weights_out,
            origin=source_state.origin,
            spacing=source_state.spacing,
            shape=source_state.shape,
            full_shape=source_state.full_shape,
            source_token=uuid.uuid4().hex,
            flow_direction=direction_out,
            flow_distance=distance_out,
            flow_phase=MIGRATION_OUT_PHASE,
        )
        payload_in = self._make_payload(
            view_id=target_view_id,
            kind=_MIGRATE_IN,
            state=target_state,
            targets=targets_in,
            weights=weights_in,
            origin=target_state.origin,
            spacing=target_state.spacing,
            shape=target_state.shape,
            full_shape=target_state.full_shape,
            source_token=uuid.uuid4().hex,
            flow_direction=direction_in,
            flow_distance=distance_in,
            flow_phase=MIGRATION_IN_PHASE,
        )
        if not (self._valid_payload(payload_out) and self._valid_payload(payload_in)):
            self._logger.warning("体数据迁移事件载荷自检未通过，跳过成对发布")
            return False
        published_out = self._publish(EVENT_CANVAS_VOLUME_MIGRATION, payload_out)
        published_in = self._publish(EVENT_CANVAS_VOLUME_MIGRATION, payload_in)
        return bool(published_out or published_in)


__all__ = [
    "DEFAULT_VOLUME_EVENT_POINTS",
    "INTRO_SAMPLE_SEED",
    "MAX_INTRO_POINTS",
    "MIN_INTRO_POINTS",
    "MIGRATION_IN_PHASE",
    "MIGRATION_OUT_PHASE",
    "VolumeEventPublisher",
    "VolumeRenderState",
]
