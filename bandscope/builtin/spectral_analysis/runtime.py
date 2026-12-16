# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 运行时：页型创建动作、曲线剪贴板与对数曲线。"""
from __future__ import annotations

import copy
import uuid
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.contracts.data import DataSnapshot
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import WorkspaceReceipt
from bandscope.processing.edc_operation import (
    EMPTY_SOURCE,
    NO_SELECTIONS,
    SOURCE_UNAVAILABLE,
    UNSUPPORTED_PAGE_KIND,
    EdcOperationError,
    EdcPreparedSource,
    build_time_metadata,
    compute_edc_from_prepared_source,
    freeze_edc_source,
    replay_axis_source_crops,
    source_scope_metadata,
    spatial_source_from_context,
)

from . import contexts
from .intervals import EDC_SOURCE_PASSTHROUGH_KEYS
from .common import (
    AXIS_INDEX_BY_KEY,
    COMPARABLE_PAGE_KINDS,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SECOND_DERIVATIVE,
    PAGE_KIND_SLICE_DOS,
    SPATIAL_KEYS,
    canonical_kind,
    curve_x_matches,
    log10_curve_y,
    normalize_curve_snapshot,
    page_params,
)
from .render_support import replay_crop_regions, rotate_volume_xy, rotation_valid_mask

SELECTION_COMMAND_LIST = "builtin.crop_selection:list_selections"
SOURCE_SETTING_KEYS = (
    "frame_index",
    "time_range",
    "time_interval",
    "crop_bounds",
    "clip_ranges",
)


def _fail(code: Any, message: str) -> WorkspaceReceipt:
    value = code.value if isinstance(code, ErrorCode) else str(code)
    return WorkspaceReceipt(ok=False, code=value, message=str(message))


class SpectralRuntime:
    """插件级运行时：只经冻结契约方法访问工作区/数据/画布/外壳。"""

    def __init__(
        self,
        ctx: Any,
        *,
        workspace: Any = None,
        data: Any = None,
        canvas: Any = None,
        shell: Any = None,
    ) -> None:
        self._ctx = ctx
        self._workspace = workspace
        self._data = data
        self._canvas = canvas
        self._shell = shell
        self._logger = getattr(ctx, "logger", None)
        self._closed = False
        self.curve_clipboard: Optional[Dict[str, Any]] = None
        self.events: list = []

    # ------------------------------------------------------------------ 基础
    def deactivate(self) -> None:
        self._closed = True
        self.curve_clipboard = None
        self._ctx = None
        self._workspace = None
        self._data = None
        self._canvas = None
        self._shell = None

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        self.events.append((str(topic), dict(payload)))
        ctx = self._ctx
        if ctx is None:
            return
        try:
            ctx.publish(topic, dict(payload))
        except Exception:
            pass

    def _toast(self, level: str, message: str) -> None:
        shell = self._shell
        if shell is None:
            return
        try:
            shell.show_toast(level, message)
        except Exception:
            pass

    def _resolve_page(self, page_id: Any = None, page: Any = None) -> Any:
        if page is not None:
            return page
        workspace = self._workspace
        if workspace is None:
            return None
        try:
            if page_id:
                return workspace.get_page(str(page_id))
            return workspace.active_page()
        except Exception:
            return None

    def _page_id(self, page_id: Any = None, page: Any = None) -> Optional[str]:
        resolved = self._resolve_page(page_id, page)
        if resolved is None:
            return None
        return str(getattr(resolved, "page_id", "") or "") or None

    def _view_snapshot_for_page(self, page: Any) -> Any:
        workspace = self._workspace
        canvas = self._canvas
        if workspace is None or canvas is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return None
        try:
            views = workspace.list_views() or ()
        except Exception:
            return None
        for view in views:
            view_page = str(getattr(view, "page_id", "") or "")
            if view_page != page_id:
                continue
            view_id = str(getattr(view, "view_id", "") or "")
            if not view_id:
                continue
            try:
                snapshot = canvas.capture_view_snapshot(view_id)
            except Exception:
                snapshot = None
            if isinstance(snapshot, DataSnapshot):
                return snapshot
        return None

    def _display_context(self, page: Any) -> Dict[str, Any]:
        if self._data is None:
            raise ValueError("数据服务不可用。")
        page_id = str(getattr(page, "page_id", "") or "")
        params = page_params(page)
        view_snapshot = self._view_snapshot_for_page(page)
        if isinstance(view_snapshot, DataSnapshot):
            try:
                return contexts.context_from_snapshot(
                    view_snapshot,
                    params,
                    apply_page_crop=False,
                    skip_rotation=True,
                )
            except ValueError:
                pass
        snapshot = self._data.capture_view_data(
            page_id=page_id, scope="displayed_current"
        )
        return contexts.context_from_snapshot(snapshot, params, apply_page_crop=True)

    # ------------------------------------------------------------------ 选区 EDC 来源
    @staticmethod
    def _legacy_source_kind(page_kind: Any) -> Optional[str]:
        text = str(page_kind or "")
        if text in ("builtin:home", "home"):
            return "home"
        if text in ("builtin:axis_integral", "axis_integral"):
            return "axis_integral"
        if text in ("builtin:axis_integral_crop", "axis_integral_crop"):
            return "axis_integral_crop"
        return None

    @staticmethod
    def _region_view(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    def _view_id_for_page(self, page: Any) -> Optional[str]:
        workspace = self._workspace
        if workspace is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return None
        try:
            active = workspace.active_view()
        except Exception:
            active = None
        if active is not None and str(getattr(active, "page_id", "") or "") == page_id:
            view_id = str(getattr(active, "view_id", "") or "")
            if view_id:
                return view_id
        try:
            views = workspace.list_views() or ()
        except Exception:
            views = ()
        for view in views:
            if str(getattr(view, "page_id", "") or "") != page_id:
                continue
            view_id = str(getattr(view, "view_id", "") or "")
            if view_id:
                return view_id
        return None

    def _list_selections(self, page: Any) -> list:
        """经外壳命令表读取来源页框选盒框（不跨插件导入内部模块）。"""
        shell = self._shell
        if shell is None:
            return []
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return []
        view_id = self._view_id_for_page(page)
        kwargs = {"view_id": view_id} if view_id else {}
        try:
            receipt = shell.execute_command(SELECTION_COMMAND_LIST, **kwargs)
        except Exception:
            return []
        if not getattr(receipt, "ok", False):
            return []
        result = getattr(receipt, "result", None)
        if not isinstance(result, Mapping) or not bool(result.get("ok", False)):
            return []
        listed_page = str(result.get("page_id") or "")
        if listed_page and listed_page != page_id:
            return []
        entries = result.get("entries") or ()
        return [
            dict(entry)
            for entry in entries
            if isinstance(entry, Mapping) and entry.get("selection") is not None
        ]

    @staticmethod
    def _coord_meta_from_snapshot(snapshot: Any) -> tuple:
        metadata = getattr(snapshot, "metadata", None)
        metadata = metadata if isinstance(metadata, Mapping) else {}
        sources = metadata.get("coord_sources")
        sources = dict(sources) if isinstance(sources, Mapping) else {}
        units = metadata.get("coord_units")
        units = dict(units) if isinstance(units, Mapping) else {}
        for axis in tuple(getattr(snapshot, "axes", ()) or ()):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in SPATIAL_KEYS:
                continue
            unit = str(getattr(axis, "unit", "") or "").strip()
            if unit and not units.get(role):
                units[role] = unit
        return sources, units

    @staticmethod
    def _merged_source_settings(params: Mapping[str, Any], frozen: Mapping[str, Any]) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        if isinstance(frozen, Mapping):
            for key in SOURCE_SETTING_KEYS:
                if key in frozen:
                    result[key] = copy.deepcopy(frozen[key])
        if isinstance(params, Mapping):
            for key in SOURCE_SETTING_KEYS:
                if key in params:
                    result[key] = copy.deepcopy(params[key])
        return result

    @staticmethod
    def _aggregate_raw_volume(
        raw_snapshot: DataSnapshot, settings: Mapping[str, Any]
    ) -> tuple:
        array = np.asarray(raw_snapshot.array)
        raw_coords = contexts.coords_from_snapshot(raw_snapshot)
        coords = {
            role: np.asarray(raw_coords.get(role, np.arange(1, dtype=np.float64)), dtype=np.float64).copy()
            for role in SPATIAL_KEYS
        }
        delay = raw_coords.get("delay")
        scan = getattr(raw_snapshot, "scan", None)
        if scan is not None and getattr(scan, "values", None) is not None:
            delay = np.asarray(scan.values, dtype=np.float64).reshape(-1).copy()
        if delay is not None:
            coords["delay"] = np.asarray(delay, dtype=np.float64).reshape(-1).copy()
        meta: Dict[str, Any] = {"time_range": None, "frame_index": None}
        if array.ndim == 4:
            frame_count = int(array.shape[3])
            time_range = settings.get("time_range")
            time_interval = settings.get("time_interval")
            frame_index = settings.get("frame_index")
            if (
                time_range is not None
                and not isinstance(time_range, (str, bytes))
                and len(tuple(time_range)) == 2
            ):
                low, high = sorted((int(time_range[0]), int(time_range[1])))
                low = max(0, min(frame_count - 1, low))
                high = max(0, min(frame_count - 1, high))
                volume = np.sum(array[..., low : high + 1], axis=3, dtype=np.float32)
                meta["time_range"] = (low, high)
            elif (
                time_interval is not None
                and not isinstance(time_interval, (str, bytes))
                and len(tuple(time_interval)) == 2
            ):
                scan_values = (
                    np.asarray(coords["delay"], dtype=np.float64)
                    if "delay" in coords
                    else np.arange(frame_count, dtype=np.float64)
                )
                low_value, high_value = sorted(
                    (float(time_interval[0]), float(time_interval[1]))
                )
                mask = (scan_values >= low_value) & (scan_values <= high_value)
                if not bool(np.any(mask)):
                    raise ValueError("时间区间不包含任何扫描帧。")
                indices = np.flatnonzero(mask)
                volume = np.sum(array[..., indices], axis=3, dtype=np.float32)
                meta["time_range"] = (int(indices[0]), int(indices[-1]))
            elif frame_index is not None:
                index = max(0, min(frame_count - 1, int(frame_index)))
                volume = np.asarray(array[..., index])
                meta["frame_index"] = index
            else:
                volume = np.asarray(array[..., 0])
                meta["frame_index"] = 0
        elif array.ndim == 3:
            volume = np.asarray(array)
        else:
            raise ValueError("来源数据既不是三维体也不是四维扫描体。")
        return volume, coords, meta

    @staticmethod
    def _apply_crop_bounds(volume: np.ndarray, coords: Mapping[str, np.ndarray], settings: Mapping[str, Any]) -> tuple:
        raw = settings.get("crop_bounds")
        if raw is None:
            raw = settings.get("clip_ranges")
        if (
            raw is None
            or isinstance(raw, (str, bytes))
            or not isinstance(raw, (list, tuple))
            or len(raw) != 6
        ):
            return volume, coords
        try:
            values = [int(value) for value in raw]
        except (TypeError, ValueError):
            return volume, coords
        pairs = []
        for axis in range(3):
            low, high = sorted((values[2 * axis], values[2 * axis + 1]))
            dim = int(volume.shape[axis])
            if dim <= 0:
                return volume, coords
            low = max(0, min(dim - 1, low))
            high = max(0, min(dim - 1, high))
            if low > high:
                return volume, coords
            pairs.append((low, high))
        if all(pair == (0, int(volume.shape[i]) - 1) for i, pair in enumerate(pairs)):
            return volume, coords
        (x0, x1), (y0, y1), (e0, e1) = pairs
        cropped_volume = np.asarray(volume)[x0 : x1 + 1, y0 : y1 + 1, e0 : e1 + 1]
        cropped_coords = {
            role: np.asarray(coords[role], dtype=np.float64).copy()
            for role in SPATIAL_KEYS
        }
        cropped_coords["X"] = cropped_coords["X"][x0 : x1 + 1]
        cropped_coords["Y"] = cropped_coords["Y"][y0 : y1 + 1]
        cropped_coords["E"] = cropped_coords["E"][e0 : e1 + 1]
        if "delay" in coords:
            cropped_coords["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
        return cropped_volume, cropped_coords

    @staticmethod
    def _restore_volume_crop(context: Mapping[str, Any], full_shape: tuple, base: Mapping[str, Any]) -> Dict[str, Any]:
        """裁剪把体压成切片后，恢复成三维来源上下文。"""
        info = dict(context.get("slice_info") or {})
        collapsed_axis = int(info.get("axis", 0))
        collapsed_index = int(info.get("index", 0))
        bounds = [0] * 6
        bounds[2 * collapsed_axis : 2 * collapsed_axis + 2] = [
            collapsed_index,
            collapsed_index,
        ]
        rect = dict(context.get("plot_logical_bounds") or {})
        plot_axes = dict(context.get("plot_axes") or {})
        for prefix in ("x", "y"):
            key = str(plot_axes.get(prefix + "_key") or "")
            if key in AXIS_INDEX_BY_KEY:
                axis = AXIS_INDEX_BY_KEY[key]
                low = int(rect.get(prefix + "_low", 0))
                high = int(rect.get(prefix + "_up", low))
                bounds[2 * axis : 2 * axis + 2] = [low, high]
        data = np.expand_dims(np.asarray(context["data"]), axis=collapsed_axis)
        restored = dict(base)
        restored.pop("slice_info", None)
        restored.pop("plot_axes", None)
        restored.pop("plot_logical_bounds", None)
        restored.pop("crop_rect", None)
        restored["view"] = "3d"
        restored["data"] = data
        restored["coords"] = {
            role: np.asarray((context.get("coords") or base.get("coords") or {})[role], dtype=np.float64).copy()
            for role in SPATIAL_KEYS
        }
        if "delay" in (context.get("coords") or base.get("coords") or {}):
            restored["coords"]["delay"] = np.asarray(
                (context.get("coords") or base.get("coords"))["delay"], dtype=np.float64
            ).copy()
        restored["full_shape"] = tuple(int(size) for size in full_shape)
        restored["data_bounds"] = tuple(int(value) for value in bounds)
        for key in ("spatial_valid_mask", "canvas_mask"):
            if context.get(key) is not None:
                restored[key] = np.expand_dims(
                    np.asarray(context[key], dtype=bool), axis=collapsed_axis
                )
        restored["crop_empty"] = (
            not bool(np.any(np.isfinite(data))) if data.size else True
        )
        return restored

    def _prepare_home_edc_source(self, source: Any) -> EdcPreparedSource:
        params = page_params(source)
        page_id = str(getattr(source, "page_id", "") or "")
        snapshot = self._data.capture_view_data(page_id=page_id, scope="displayed_current")
        context = contexts.context_from_snapshot(snapshot, params, apply_page_crop=True)
        if context.get("view") != "3d":
            raise EdcOperationError(
                UNSUPPORTED_PAGE_KIND, "主页停在二维切片态，不能生成选区 EDC。"
            )
        if context.get("crop_empty"):
            raise EdcOperationError(EMPTY_SOURCE, "当前裁剪链没有剩余数据。")
        source_coords = context.get("coords") or contexts.coords_from_snapshot(snapshot)
        coords = {
            role: np.asarray(
                source_coords.get(role, np.arange(1, dtype=np.float64)), dtype=np.float64
            ).copy()
            for role in SPATIAL_KEYS
        }
        if "delay" in source_coords:
            coords["delay"] = np.asarray(source_coords["delay"], dtype=np.float64).reshape(-1).copy()
        data, full_shape, data_bounds, valid_mask = spatial_source_from_context(
            context, coords, context.get("data")
        )
        angle = float(
            context.get(
                "rotation_angle",
                params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)),
            )
            or 0.0
        )
        metadata = getattr(snapshot, "metadata", None)
        metadata = metadata if isinstance(metadata, Mapping) else {}
        time_metadata: Dict[str, Any] = {}
        if "delay" in coords:
            time_range = metadata.get("time_range")
            frame_index = metadata.get("frame_index")
            if (
                time_range is not None
                and not isinstance(time_range, (str, bytes))
                and len(tuple(time_range)) == 2
            ):
                indices = (int(time_range[0]), int(time_range[1]))
            elif frame_index is not None:
                indices = (int(frame_index), int(frame_index))
            else:
                indices = (0, 0)
            time_metadata = build_time_metadata(
                coords,
                indices,
                params.get("time_interval") or metadata.get("time_interval"),
            )
        coord_sources, coord_units = self._coord_meta_from_snapshot(snapshot)
        prepared = EdcPreparedSource(
            data=data,
            coords=coords,
            full_shape=tuple(int(size) for size in full_shape),
            view="3d",
            data_bounds=tuple(int(value) for value in data_bounds),
            axis_index=None,
            normal_index_bounds=None,
            valid_mask=valid_mask,
            rotation_angle=angle,
            source_page_id=page_id,
            source_page_kind="home",
            source_title=str(getattr(source, "title", "") or ""),
            data_scope_id="full",
            frozen_source=freeze_edc_source(
                "home", params, data_scope_id="full", rotation_angle=angle, clip_ranges=None
            ),
            source_scope_metadata={},
            time_metadata=time_metadata,
            coord_sources=coord_sources,
            coord_units=coord_units,
        )
        return replace(
            prepared, source_scope_metadata=source_scope_metadata(prepared)
        )

    def _prepare_axis_edc_source(
        self, source: Any, legacy_kind: str
    ) -> EdcPreparedSource:
        params = page_params(source)
        try:
            axis_index = int(params.get("axis_index"))
        except (TypeError, ValueError):
            raise EdcOperationError(
                UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。"
            )
        if axis_index not in (0, 1, 2):
            raise EdcOperationError(
                UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。"
            )
        frozen = params.get("source_3d")
        frozen = frozen if isinstance(frozen, Mapping) else {}
        source_page_id = str(
            params.get("source_page_id") or frozen.get("source_page_id") or ""
        )
        if not source_page_id:
            raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 轴积分来源页缺失。")
        raw_snapshot = self._data.capture_view_data(
            page_id=source_page_id, scope="source_raw"
        )
        settings = self._merged_source_settings(params, frozen)
        volume, coords, aggregate_meta = self._aggregate_raw_volume(raw_snapshot, settings)
        volume, coords = self._apply_crop_bounds(volume, coords, settings)
        remaining = [
            key for index, key in enumerate(SPATIAL_KEYS) if index != axis_index
        ]
        plot_axes = {"x_key": remaining[0], "y_key": remaining[1]}
        try:
            angle = float(
                params.get("rotation_deg", frozen.get("rotation_deg", 0.0)) or 0.0
            )
        except (TypeError, ValueError):
            angle = 0.0
        full_shape = tuple(
            int(np.asarray(coords[role], dtype=np.float64).size)
            for role in SPATIAL_KEYS
        )
        volume = np.asarray(volume, dtype=np.float32)
        context_coords = {
            role: np.asarray(coords[role], dtype=np.float64).copy()
            for role in SPATIAL_KEYS
        }
        if "delay" in coords:
            context_coords["delay"] = np.asarray(coords["delay"], dtype=np.float64).copy()
        context_3d: Dict[str, Any] = {
            "view": "3d",
            "data": volume,
            "coords": context_coords,
            "full_shape": full_shape,
            "data_bounds": (
                0,
                max(full_shape[0] - 1, 0),
                0,
                max(full_shape[1] - 1, 0),
                0,
                max(full_shape[2] - 1, 0),
            ),
            "rotation_angle": angle,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(angle) >= 1e-6:
            rotated = np.ascontiguousarray(rotate_volume_xy(volume, angle))
            valid = rotation_valid_mask(full_shape, angle)
            context_3d["data"] = rotated
            context_3d["spatial_valid_mask"] = np.broadcast_to(valid, full_shape).copy()
            context_3d["crop_empty"] = (
                not bool(
                    np.any(
                        np.isfinite(rotated) & context_3d["spatial_valid_mask"]
                    )
                )
                if rotated.size
                else True
            )
        frozen_regions = [
            region
            for region in (frozen.get("crop_regions") or ())
            if self._region_view(region) == "3d"
        ]
        if frozen_regions:
            replayed = replay_crop_regions(
                context_3d, frozen_regions, rotation_angle=angle
            )
            if replayed.get("crop_empty"):
                raise EdcOperationError(EMPTY_SOURCE, "当前裁剪链没有剩余数据。")
            if str(replayed.get("view")) == "3d":
                context_3d = dict(replayed)
                context_3d["data"] = np.asarray(replayed["data"])
            else:
                context_3d = self._restore_volume_crop(
                    replayed, full_shape, context_3d
                )
        if axis_index == 2:
            normal_bounds = (0, max(full_shape[2] - 1, 0))
        else:
            try:
                low = int(params.get("low", params.get("integral_low", 0)))
                up = int(params.get("up", params.get("integral_up", low)))
            except (TypeError, ValueError):
                low, up = 0, max(full_shape[axis_index] - 1, 0)
            low, up = sorted((low, up))
            low = max(0, min(full_shape[axis_index] - 1, low))
            up = max(0, min(full_shape[axis_index] - 1, up))
            normal_bounds = (low, up)
        replay_params = dict(params)
        replay_params["crop_regions"] = [
            region
            for region in (params.get("crop_regions") or ())
            if self._region_view(region) != "3d"
        ]
        try:
            data, full_shape_out, data_bounds, valid_mask = replay_axis_source_crops(
                page_kind=legacy_kind,
                params=replay_params,
                source_context=context_3d,
                coords=context_coords,
                raw_data=volume,
                plot_axes=plot_axes,
                normal_index_bounds=normal_bounds,
                rotation_angle=angle,
            )
        except EdcOperationError:
            raise
        except Exception as exc:
            raise EdcOperationError(SOURCE_UNAVAILABLE, str(exc) or "EDC 来源不可用。")
        time_metadata: Dict[str, Any] = {}
        if "delay" in context_coords:
            time_range = aggregate_meta.get("time_range")
            frame_index = aggregate_meta.get("frame_index")
            if time_range is not None:
                indices = (int(time_range[0]), int(time_range[1]))
            elif frame_index is not None:
                indices = (int(frame_index), int(frame_index))
            else:
                indices = (0, 0)
            try:
                time_metadata = build_time_metadata(
                    context_coords, indices, settings.get("time_interval")
                )
            except Exception:
                time_metadata = {}
        coord_sources, coord_units = self._coord_meta_from_snapshot(raw_snapshot)
        resolved = {
            "axis_index": int(axis_index),
            "low": int(normal_bounds[0] if axis_index != 2 else params.get("low", 0) or 0),
            "up": int(normal_bounds[1] if axis_index != 2 else params.get("up", 0) or 0),
            "mid": int(params.get("mid", round((int(params.get("low", 0) or 0) + int(params.get("up", 0) or 0)) / 2))),
        }
        prepared = EdcPreparedSource(
            data=data,
            coords=context_coords,
            full_shape=tuple(int(size) for size in full_shape_out),
            view="2d",
            data_bounds=tuple(int(value) for value in data_bounds),
            axis_index=int(axis_index),
            normal_index_bounds=tuple(int(value) for value in normal_bounds),
            valid_mask=valid_mask,
            rotation_angle=angle,
            source_page_id=str(getattr(source, "page_id", "") or ""),
            source_page_kind=legacy_kind,
            source_title=str(getattr(source, "title", "") or ""),
            data_scope_id="full",
            frozen_source=freeze_edc_source(
                legacy_kind,
                params,
                data_scope_id="full",
                rotation_angle=angle,
                resolved_axis_params=resolved,
            ),
            source_scope_metadata={},
            time_metadata=time_metadata,
            coord_sources=coord_sources,
            coord_units=coord_units,
        )
        return replace(
            prepared, source_scope_metadata=source_scope_metadata(prepared)
        )

    def _prepare_edc_source(self, source: Any) -> EdcPreparedSource:
        if self._data is None:
            raise EdcOperationError(SOURCE_UNAVAILABLE, "数据服务不可用。")
        legacy_kind = self._legacy_source_kind(getattr(source, "page_kind", ""))
        if legacy_kind is None:
            raise EdcOperationError(
                UNSUPPORTED_PAGE_KIND,
                "EDC 只支持主页三维体或轴积分二维页作为来源。",
            )
        if legacy_kind == "home":
            return self._prepare_home_edc_source(source)
        return self._prepare_axis_edc_source(source, legacy_kind)

    # ------------------------------------------------------------------ 创建页
    def create_edc(self, page_id: Any = None, *, open_view: bool = True, activate: bool = True) -> WorkspaceReceipt:
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        source = self._resolve_page(page_id)
        if source is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "找不到可生成 EDC 的当前页面。")
        source_id = str(getattr(source, "source_id", "") or "") or None
        resolved_id = str(getattr(source, "page_id", "") or "")
        try:
            prepared = self._prepare_edc_source(source)
            entries = self._list_selections(source)
            if not entries:
                raise EdcOperationError(
                    NO_SELECTIONS, "当前页面没有可用的 EDC 选区。"
                )
            result = compute_edc_from_prepared_source(prepared, entries)
        except EdcOperationError as exc:
            self._toast("warning", f"无法创建 EDC：{exc.message}")
            return _fail(exc.code, exc.message)
        except Exception as exc:
            self._toast("warning", f"无法创建 EDC：{exc}")
            return _fail(ErrorCode.INPUT_UNAVAILABLE, f"无法创建 EDC：{exc}")
        page_kind = canonical_kind(getattr(result, "page_kind", ""))
        if page_kind not in (PAGE_KIND_EDC, PAGE_KIND_CURVE_COMPARISON):
            page_kind = PAGE_KIND_EDC
        title = str(
            getattr(result, "title", "")
            or ("EDC Curve" if page_kind == PAGE_KIND_EDC else "EDC Curves")
        )
        params_out = copy.deepcopy(dict(getattr(result, "page_params", None) or {}))
        receipt = self._create_page(
            page_kind,
            source_id=source_id,
            parent_page_id=resolved_id or None,
            params=params_out,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": page_kind, "page_id": receipt.page_id, "source_page_id": resolved_id},
            )
        return receipt

    def create_energy_dos(self, page_id: Any = None, *, open_view: bool = True, activate: bool = True) -> WorkspaceReceipt:
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        source = self._resolve_page(page_id)
        if source is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "找不到可生成 Energy-DOS 的当前页面。")
        source_id = str(getattr(source, "source_id", "") or "") or None
        resolved_id = str(getattr(source, "page_id", "") or "")
        source_params = copy.deepcopy(page_params(source))
        try:
            context = self._display_context(source)
            source_rotation = float(
                context.get("rotation_angle", source_params.get("rotation_deg", 0.0)) or 0.0
            )
            energy, intensity, xlabel = contexts.compute_energy_dos_curve(context)
        except Exception as exc:
            self._toast("warning", f"无法生成 Energy-DOS：{exc}")
            return _fail(ErrorCode.INPUT_UNAVAILABLE, f"无法生成 Energy-DOS：{exc}")
        source_title = str(getattr(source, "title", "") or "")
        title = f"Energy-DOS - {source_title}" if source_title else "Energy-DOS"
        base_curve = {
            "curve_kind": PAGE_KIND_ENERGY_DOS,
            "curve_id": "main",
            "title": title,
            "source_title": source_title,
            "label": source_title or title,
            "xlabel": xlabel,
            "x_axis_key": "E",
            "x_data": np.asarray(energy, dtype=np.float64).tolist(),
            "y_data": np.asarray(intensity, dtype=np.float64).tolist(),
        }
        params_out = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "source_params": source_params,
            "source_rotation_angle": source_rotation,
            "base_curve": base_curve,
            "curve_metadata": [{"curve_id": "main"}],
            "x_axis_key": "E",
        }
        receipt = self._create_page(
            PAGE_KIND_ENERGY_DOS,
            source_id=source_id,
            parent_page_id=resolved_id or None,
            params=params_out,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": PAGE_KIND_ENERGY_DOS, "page_id": receipt.page_id, "source_page_id": resolved_id},
            )
        return receipt

    def create_slice_dos(self, page_id: Any = None, *, open_view: bool = True, activate: bool = True) -> WorkspaceReceipt:
        if self._workspace is None or self._data is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区或数据服务不可用。")
        source = self._resolve_page(page_id)
        if source is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "找不到可计算切片内强度积分的当前页面。")
        source_id = str(getattr(source, "source_id", "") or "") or None
        resolved_id = str(getattr(source, "page_id", "") or "")
        params = page_params(source)
        try:
            display_context = self._display_context(source)
            raw_snapshot = self._data.capture_view_data(
                page_id=resolved_id, scope="source_raw"
            )
            selections = self._list_selections(source)
            scan, intensity, xlabel, _ylabel = contexts.compute_slice_dos_curve(
                raw_snapshot, display_context, params, selections=selections
            )
        except Exception as exc:
            self._toast("warning", f"无法计算切片内强度积分：{exc}")
            return _fail(ErrorCode.INPUT_UNAVAILABLE, f"无法计算切片内强度积分：{exc}")
        source_title = str(getattr(source, "title", "") or "")
        title = f"切片内强度积分 - {source_title}" if source_title else "切片内强度积分"
        measured = {
            "x": np.asarray(scan, dtype=np.float64).tolist(),
            "y": np.asarray(intensity, dtype=np.float64).tolist(),
            "xlabel": xlabel,
        }
        params_out = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "measured_scan": measured,
            "xlabel": xlabel,
            "x_axis_key": "delay",
            "curve_metadata": [{"curve_id": "main"}],
        }
        receipt = self._create_page(
            PAGE_KIND_SLICE_DOS,
            source_id=source_id,
            parent_page_id=resolved_id or None,
            params=params_out,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": PAGE_KIND_SLICE_DOS, "page_id": receipt.page_id, "source_page_id": resolved_id},
            )
        return receipt

    def create_second_derivative(
        self,
        page_id: Any = None,
        *,
        derivative_axis: Any = "E",
        threshold: float = 0.0,
        open_view: bool = True,
        activate: bool = True,
    ) -> WorkspaceReceipt:
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        source = self._resolve_page(page_id)
        if source is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "找不到可生成二阶导的当前页面。")
        source_id = str(getattr(source, "source_id", "") or "") or None
        resolved_id = str(getattr(source, "page_id", "") or "")
        params = page_params(source)
        try:
            context = self._display_context(source)
            source_rotation = float(
                context.get("rotation_angle", params.get("rotation_deg", 0.0)) or 0.0
            )
            if context.get("view") != "2d":
                raise ValueError("二阶导结果页当前仅支持二维（动量-能量）图来源。")
            info = contexts.compute_second_derivative_map(
                context, threshold=float(threshold)
            )
            momentum_key = str((info.get("plot_axes") or {}).get("x_key") or "Y")
            output_key = str((info.get("plot_axes") or {}).get("y_key") or "E")
            axis_meta = context.get("axis_meta") or {}
            x_meta = axis_meta.get(momentum_key) or {}
            y_meta = axis_meta.get(output_key) or {}
            derivative_snapshot = {
                "data": np.asarray(info["data_xy"], dtype=np.float64).tolist(),
                "x": np.asarray(info["x_values"], dtype=np.float64).tolist(),
                "y": np.asarray(info["y_values"], dtype=np.float64).tolist(),
                "x_label": str(x_meta.get("label") or momentum_key),
                "x_unit": str(x_meta.get("unit") or ""),
                "y_label": str(y_meta.get("label") or output_key),
                "y_unit": str(y_meta.get("unit") or ""),
            }
        except Exception as exc:
            self._toast("warning", f"无法生成二阶导：{exc}")
            return _fail(ErrorCode.INVALID_PARAMS, f"无法生成二阶导：{exc}")
        source_title = str(getattr(source, "title", "") or "")
        title = f"二阶导 - {source_title}" if source_title else "二阶导"
        params_out = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "source_params": copy.deepcopy(params),
            "source_rotation_angle": source_rotation,
            "derivative_axis": "E",
            "second_derivative_params": {"threshold": float(threshold)},
            "threshold": float(threshold),
            "derivative_snapshot": derivative_snapshot,
        }
        receipt = self._create_page(
            PAGE_KIND_SECOND_DERIVATIVE,
            source_id=source_id,
            parent_page_id=resolved_id or None,
            params=params_out,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": PAGE_KIND_SECOND_DERIVATIVE, "page_id": receipt.page_id, "source_page_id": resolved_id},
            )
        return receipt

    def set_second_derivative_threshold(
        self,
        page_id: Any = None,
        threshold: float = 0.0,
        *,
        recompute: bool = True,
    ) -> WorkspaceReceipt:
        """页内修改二阶导阈值并经工作区契约写回页面参数。"""
        workspace = self._workspace
        if workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        page = self._resolve_page(page_id)
        if page is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "找不到可更新二阶导参数的页面。")
        kind = canonical_kind(getattr(page, "page_kind", ""))
        if kind != PAGE_KIND_SECOND_DERIVATIVE:
            return _fail(ErrorCode.INVALID_PARAMS, "只有二阶导结果页支持修改阈值。")
        params = page_params(page)
        source_page_id = params.get("source_page_id")
        if not source_page_id or self._data is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "二阶导页缺少可重算的来源页。")
        source_page = self._workspace.get_page(str(source_page_id))
        if source_page is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "二阶导来源页不存在。")
        source_params = params.get("source_params")
        source_params = source_params if isinstance(source_params, Mapping) else page_params(source_page)
        try:
            threshold_value = float(threshold)
            source_context = self._display_context(source_page)
            info = contexts.compute_second_derivative_map(
                source_context, threshold=threshold_value
            )
            momentum_key = str((info.get("plot_axes") or {}).get("x_key") or "Y")
            output_key = str((info.get("plot_axes") or {}).get("y_key") or "E")
            axis_meta = source_context.get("axis_meta") or {}
            x_meta = axis_meta.get(momentum_key) or {}
            y_meta = axis_meta.get(output_key) or {}
            derivative_snapshot = {
                "data": np.asarray(info["data_xy"], dtype=np.float64).tolist(),
                "x": np.asarray(info["x_values"], dtype=np.float64).tolist(),
                "y": np.asarray(info["y_values"], dtype=np.float64).tolist(),
                "x_label": str(x_meta.get("label") or momentum_key),
                "x_unit": str(x_meta.get("unit") or ""),
                "y_label": str(y_meta.get("label") or output_key),
                "y_unit": str(y_meta.get("unit") or ""),
            }
            updates = {
                "threshold": threshold_value,
                "second_derivative_params": {"threshold": threshold_value},
                "derivative_snapshot": derivative_snapshot,
            }
            receipt = workspace.update_page_params(
                str(getattr(page, "page_id", "") or ""),
                updates,
                recompute=bool(recompute),
            )
        except Exception as exc:
            self._toast("warning", f"无法更新二阶导阈值：{exc}")
            return _fail(ErrorCode.INVALID_PARAMS, f"无法更新二阶导阈值：{exc}")
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_params_updated",
                {
                    "page_kind": PAGE_KIND_SECOND_DERIVATIVE,
                    "page_id": str(getattr(page, "page_id", "") or ""),
                    "threshold": float(threshold),
                },
            )
        return receipt

    # ------------------------------------------------------------------ 1D 曲线操作
    def _single_curve_context(self, page: Any) -> Dict[str, Any]:
        kind = canonical_kind(getattr(page, "page_kind", ""))
        if kind == PAGE_KIND_EDC:
            return contexts.build_edc_context(page, self._data)
        if kind == PAGE_KIND_SLICE_DOS:
            return contexts.build_slice_dos_context(page, self._data)
        if kind == PAGE_KIND_ENERGY_DOS:
            return contexts.build_energy_dos_context(page, self._data)
        raise ValueError("当前页不是可比较的单条 1D 曲线结果页。")

    def _curve_group(self, page: Any) -> tuple:
        kind = canonical_kind(getattr(page, "page_kind", ""))
        params = page_params(page)
        if kind in COMPARABLE_PAGE_KINDS:
            context = self._single_curve_context(page)
            snapshot = normalize_curve_snapshot(
                {
                    "curve_kind": kind,
                    "curve_id": "main",
                    "title": context.get("title") or getattr(page, "title", ""),
                    "source_title": getattr(page, "title", "") or context.get("source_title") or "",
                    "label": getattr(page, "title", "") or context.get("label") or "",
                    "xlabel": context.get("xlabel") or "",
                    "x_axis_key": context.get("x_axis_key"),
                    "x_data": context.get("x_data"),
                    "y_data": context.get("y_data"),
                }
            )
            if snapshot is None:
                raise ValueError("当前页没有可用的 1D 曲线。")
            snapshot["curve_kind"] = kind
            return kind, snapshot, []
        if kind == PAGE_KIND_CURVE_COMPARISON:
            comparison_kind = canonical_kind(params.get("comparison_kind"))
            if comparison_kind not in COMPARABLE_PAGE_KINDS:
                raise ValueError("当前比较页缺少可比较的源曲线类型。")
            context = contexts.build_curve_comparison_context(page, data=self._data)
            curves = list(context.get("curves") or ())
            base_curve = normalize_curve_snapshot(curves[0] if curves else None)
            if base_curve is None:
                raise ValueError("当前比较页缺少有效的基础曲线。")
            base_curve["curve_kind"] = comparison_kind
            overlays = []
            for curve in curves[1:]:
                normalized = normalize_curve_snapshot(curve)
                if normalized is None:
                    continue
                normalized["curve_kind"] = comparison_kind
                overlays.append(normalized)
            return comparison_kind, base_curve, overlays
        raise ValueError("当前页不是可比较的 1D 曲线结果页。")

    def copy_curve(self, page_id: Any = None) -> Dict[str, Any]:
        page = self._resolve_page(page_id)
        if page is None:
            return {"ok": False, "code": "page_not_found", "message": "当前没有活动页面。"}
        try:
            kind = canonical_kind(getattr(page, "page_kind", ""))
            if kind not in COMPARABLE_PAGE_KINDS:
                raise ValueError("当前页没有可复制的单条 1D 曲线。")
            context = self._single_curve_context(page)
            snapshot = normalize_curve_snapshot(
                {
                    "curve_kind": kind,
                    "curve_id": "main",
                    "title": context.get("title") or getattr(page, "title", ""),
                    "source_title": getattr(page, "title", "") or context.get("source_title") or "",
                    "label": getattr(page, "title", "") or context.get("label") or "",
                    "xlabel": context.get("xlabel") or "",
                    "x_axis_key": context.get("x_axis_key"),
                    "x_data": context.get("x_data"),
                    "y_data": context.get("y_data"),
                }
            )
            if snapshot is None:
                raise ValueError("当前页没有可复制的单条 1D 曲线。")
            snapshot["curve_kind"] = kind
            self.curve_clipboard = copy.deepcopy(snapshot)
            return {
                "ok": True,
                "code": "ok",
                "message": "已复制曲线到剪贴板。",
                "curve_kind": kind,
                "label": snapshot.get("label") or "",
            }
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}

    def paste_curve(self, page_id: Any = None, *, open_view: bool = True, activate: bool = True) -> WorkspaceReceipt:
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        clipboard = normalize_curve_snapshot(self.curve_clipboard)
        if clipboard is None:
            return _fail(ErrorCode.INVALID_PARAMS, "没有可粘贴的 1D 曲线。")
        page = self._resolve_page(page_id)
        if page is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "当前没有可粘贴曲线的页面。")
        try:
            target_kind, base_curve, overlays = self._curve_group(page)
        except ValueError as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc))
        if canonical_kind(clipboard.get("curve_kind")) != target_kind:
            return _fail(ErrorCode.INVALID_PARAMS, "只能粘贴同类型的 1D 曲线。")
        params = page_params(page)
        policy = str(params.get("x_match_policy") or "shared")
        if policy != "per_curve" and not curve_x_matches(base_curve, clipboard):
            return _fail(ErrorCode.INVALID_PARAMS, "曲线横轴不匹配，无法粘贴比较。")
        pasted = copy.deepcopy(clipboard)
        pasted["curve_kind"] = target_kind
        pasted["curve_id"] = uuid.uuid4().hex
        overlay_curves = [copy.deepcopy(curve) for curve in overlays]
        overlay_curves.append(pasted)
        base_title = base_curve.get("source_title") or base_curve.get("title") or "1D 曲线"
        title = f"比较 - {base_title}"
        new_params = {
            "comparison_kind": target_kind,
            "base_curve": copy.deepcopy(base_curve),
            "overlay_curves": overlay_curves,
            "x_match_policy": policy,
        }
        if isinstance(params.get("curve_metadata"), list):
            new_params["curve_metadata"] = copy.deepcopy(params["curve_metadata"])
        for key in EDC_SOURCE_PASSTHROUGH_KEYS:
            if key in params:
                new_params[key] = copy.deepcopy(params[key])
        receipt = self._create_page(
            PAGE_KIND_CURVE_COMPARISON,
            source_id=str(getattr(page, "source_id", "") or "") or None,
            parent_page_id=str(getattr(page, "page_id", "") or "") or None,
            params=new_params,
            title=title,
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": PAGE_KIND_CURVE_COMPARISON, "page_id": receipt.page_id},
            )
        return receipt

    def apply_log_curve(self, page_id: Any = None, *, open_view: bool = True, activate: bool = True) -> WorkspaceReceipt:
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        page = self._resolve_page(page_id)
        if page is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, "当前没有可用的页面。")
        params = page_params(page)
        try:
            kind = canonical_kind(getattr(page, "page_kind", ""))
            if kind in COMPARABLE_PAGE_KINDS:
                context = self._single_curve_context(page)
                source_kind = kind
                curves_raw = [context]
            elif kind == PAGE_KIND_CURVE_COMPARISON:
                context = contexts.build_curve_comparison_context(page, data=self._data)
                source_kind = canonical_kind(
                    context.get("comparison_kind") or params.get("comparison_kind")
                )
                curves_raw = list(context.get("curves") or ())
            else:
                raise ValueError("当前页没有可用的 1D 曲线。")
            if not curves_raw:
                raise ValueError("当前页没有可用的 1D 曲线。")
            log_curves = []
            any_finite = False
            for curve in curves_raw:
                normalized = normalize_curve_snapshot(curve)
                if normalized is None:
                    continue
                log_y = log10_curve_y(normalized["y_data"])
                if np.any(np.isfinite(log_y)):
                    any_finite = True
                logged = copy.deepcopy(normalized)
                logged["y_data"] = log_y.astype(float).tolist()
                logged["curve_kind"] = source_kind
                if not logged.get("x_axis_key"):
                    if source_kind == PAGE_KIND_EDC or source_kind == PAGE_KIND_ENERGY_DOS:
                        logged["x_axis_key"] = "E"
                    elif source_kind == PAGE_KIND_SLICE_DOS:
                        logged["x_axis_key"] = "delay"
                log_curves.append(logged)
            if not log_curves or not any_finite:
                raise ValueError("曲线没有正值数据，无法取对数。")
            base_curve = log_curves[0]
            base_title = (
                base_curve.get("source_title")
                or base_curve.get("title")
                or "1D 曲线"
            )
            new_params = {
                "log_base": "log10",
                "comparison_kind": source_kind,
                "x_match_policy": str(
                    params.get("x_match_policy")
                    or context.get("x_match_policy")
                    or "shared"
                ),
                "base_curve": copy.deepcopy(base_curve),
                "overlay_curves": [copy.deepcopy(curve) for curve in log_curves[1:]],
            }
            context_metadata = context.get("curve_metadata")
            if context_metadata is not None:
                new_params["curve_metadata"] = copy.deepcopy(context_metadata)
            elif "curve_metadata" in params:
                new_params["curve_metadata"] = copy.deepcopy(params["curve_metadata"])
            for key in EDC_SOURCE_PASSTHROUGH_KEYS:
                if key in params:
                    new_params[key] = copy.deepcopy(params[key])
            receipt = self._create_page(
                PAGE_KIND_LOG_CURVE,
                source_id=str(getattr(page, "source_id", "") or "") or None,
                parent_page_id=str(getattr(page, "page_id", "") or "") or None,
                params=new_params,
                title=f"log10 - {base_title}",
                open_view=open_view,
                activate=activate,
            )
            if getattr(receipt, "ok", False):
                self._publish(
                    "builtin.spectral_analysis.page_created",
                    {"page_kind": PAGE_KIND_LOG_CURVE, "page_id": receipt.page_id},
                )
            return receipt
        except ValueError as exc:
            self._toast("warning", f"无法取对数：{exc}")
            return _fail(ErrorCode.INVALID_PARAMS, str(exc))

    # ------------------------------------------------------------------ 建页辅助
    def _create_page(
        self,
        page_kind: str,
        *,
        source_id: Optional[str],
        parent_page_id: Optional[str],
        params: Mapping[str, Any],
        title: str,
        open_view: bool,
        activate: bool,
    ) -> WorkspaceReceipt:
        workspace = self._workspace
        if workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        try:
            return workspace.create_page(
                page_kind,
                source_id=source_id,
                parent_page_id=parent_page_id,
                params=copy.deepcopy(dict(params)),
                title=title,
                open_view=bool(open_view),
                activate=bool(activate),
            )
        except Exception as exc:
            if self._logger is not None:
                try:
                    self._logger.exception("创建能谱分析页面失败：%s", page_kind)
                except Exception:
                    pass
            return _fail(ErrorCode.ACTIVATION_FAILED, f"创建页面失败：{exc}")


__all__ = ["SpectralRuntime"]
