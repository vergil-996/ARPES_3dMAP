# -*- coding: utf-8 -*-
"""builtin:path_slice 页型提供者：2D 折线路径采样、预览叠加层与导出载荷。"""
from __future__ import annotations

import copy
import io
import re
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.canvas import Line2D, OverlayStyle, Text2D
from bandscope.contracts.persistence import ExportPayload
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.path_slice import (
    PATH_DRAFT_KEY,
    PATH_NODES_KEY,
    PATH_SEGMENTS_KEY,
    PATH_SELECTED_KEY,
    PATH_SHOW_GUIDES_KEY,
    PATH_SHOW_LABELS_KEY,
    PATH_SLICE_PAGE_KIND,
    PATH_SOURCE_KEY,
    PATH_VIEWPORT_KEY,
    PathNode,
    PathSliceModel,
    common_segment_values,
)
from bandscope.processing.path_slice import MomentumCalibration, PathSliceSampler

from .common import (
    LAYER_PATH_GUIDES,
    PAGE_KIND_PATH_SLICE,
    capture_source_volume,
    crop_bounds_from_settings,
    make_axis_spec,
    page_params,
    source_settings,
)
from .axis_pages import _SurfaceCompanionController, _safe_filename
from .render_support import (
    integrate_metadata,
    replay_crop_regions,
    rotate_volume_xy,
    rotation_valid_mask,
)


def _calibration_from_info(coords, axis_specs) -> MomentumCalibration:
    x_spec = axis_specs.get("X")
    y_spec = axis_specs.get("Y")
    x_unit = getattr(x_spec, "unit", "") or None
    y_unit = getattr(y_spec, "unit", "") or None
    return MomentumCalibration.create(
        coords["X"],
        coords["Y"],
        x_source="file" if x_unit else "index",
        y_source="file" if y_unit else "index",
        x_unit=x_unit,
        y_unit=y_unit,
    )


def compute_path_model(page, data, sampler: PathSliceSampler, *, cancel: Any = None):
    """按页面参数采样路径切片；返回 (snapshot, sample, model, meta)。"""
    params = page_params(page)
    model = PathSliceModel.from_params(params)
    model.validate()
    source = params.get(PATH_SOURCE_KEY)
    source_map = source if isinstance(source, Mapping) else {}
    frozen_3d = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
    source_page_id = source_map.get("source_page_id") or params.get("source_page_id")
    settings = source_settings(params)
    info = capture_source_volume(data, page, settings, source_page_id=source_page_id)
    volume = np.asarray(info["volume"], dtype=np.float64)
    coords = {role: np.asarray(info["coords"][role], dtype=np.float64) for role in ("X", "Y", "E")}
    axis_specs = info["axis_specs"]
    angle_raw = source_map.get("rotation_deg", source_map.get("rotation_angle"))
    if angle_raw is None:
        angle_raw = frozen_3d.get("rotation_deg", frozen_3d.get("rotation_angle", 0.0))
    try:
        source_rotation = float(angle_raw or 0.0)
    except (TypeError, ValueError):
        source_rotation = 0.0
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        volume = np.ascontiguousarray(rotate_volume_xy(volume, source_rotation), dtype=np.float64)
    valid = np.isfinite(volume)
    if abs(source_rotation) >= 1e-6 and volume.ndim == 3:
        valid &= np.broadcast_to(
            rotation_valid_mask(volume.shape, source_rotation), volume.shape
        )
    crop = crop_bounds_from_settings(settings, volume.shape)
    if crop is not None:
        (x0, x1), (y0, y1), (e0, e1) = crop
        mask = np.zeros(volume.shape, dtype=bool)
        mask[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1] = True
        valid &= mask

    def _view_of(region: Any) -> str:
        if isinstance(region, Mapping):
            return str(region.get("view") or "")
        return str(getattr(region, "view", "") or "")

    source_regions = list(source_map.get("crop_regions") or []) + list(
        frozen_3d.get("crop_regions") or []
    )
    page_regions = list(params.get("crop_regions") or [])
    regions_3d = [r for r in source_regions if _view_of(r) == "3d"] + [
        r for r in page_regions if _view_of(r) == "3d"
    ]
    regions_2d = [r for r in page_regions if _view_of(r) != "3d"]
    source_shape = tuple(int(size) for size in volume.shape)
    if regions_3d and volume.ndim == 3:
        rotation_3d = source_rotation
        ctx_3d = {
            "view": "3d",
            "data": volume,
            "coords": {role: coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": source_shape,
            "data_bounds": (
                0, source_shape[0] - 1, 0, source_shape[1] - 1, 0, source_shape[2] - 1
            ),
            "rotation_angle": rotation_3d,
            "crop_empty": not bool(np.any(np.isfinite(volume))) if volume.size else True,
        }
        if abs(rotation_3d) >= 1e-6:
            ctx_3d["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(volume.shape, rotation_3d), volume.shape
            ).copy()
            ctx_3d["crop_empty"] = not bool(np.any(np.isfinite(volume)))
        replayed = replay_crop_regions(ctx_3d, regions_3d, rotation_angle=rotation_3d)
        if replayed.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        if str(replayed.get("view")) == "3d":
            bounds = replayed.get("data_bounds") or ctx_3d["data_bounds"]
            data_compact = np.asarray(replayed["data"], dtype=np.float64)
            embedded = np.full(source_shape, np.nan, dtype=np.float64)
            slices = tuple(
                slice(int(bounds[2 * axis]), int(bounds[2 * axis + 1]) + 1)
                for axis in range(3)
            )
            try:
                embedded[slices] = data_compact
            except ValueError:
                embedded = np.full(source_shape, np.nan, dtype=np.float64)
            volume = embedded
            valid = np.isfinite(volume)
            if crop is not None:
                valid &= mask
    energy_flags = valid.any(axis=(0, 1))
    energy_indices = np.flatnonzero(energy_flags)
    if energy_indices.size == 0:
        raise ValueError("来源范围内没有有效的能量数据。")
    e0, e1 = int(energy_indices[0]), int(energy_indices[-1])
    volume = volume[:, :, e0:e1 + 1]
    valid = valid[:, :, e0:e1 + 1]
    energy = coords["E"][e0:e1 + 1]
    calibration = _calibration_from_info(coords, axis_specs)
    if cancel is not None:
        try:
            cancel.raise_if_cancelled()
        except Exception:
            raise
    source_key = (
        str(source_page_id or getattr(page, "page_id", "")),
        int(info["data_generation"]),
        str(info["aggregation"]),
        info["frame_index"],
        tuple(info["time_range"]) if info["time_range"] is not None else None,
        crop,
        repr(regions_3d),
        repr(regions_2d),
        round(float(source_rotation), 6),
        e0,
        e1,
    )
    sample = sampler.sample(
        volume, energy, model, calibration,
        source_key=source_key, valid_mask=valid,
    )
    intensity = np.asarray(sample.intensity, dtype=np.float64)
    base_k = np.asarray(sample.k, dtype=np.float64)
    base_e = np.asarray(sample.energy, dtype=np.float64)
    k_role = "K"
    e_role = "E"

    def _axis_spec_for(role, values, *, label, unit, flipped=False):
        return make_axis_spec(role, values, label=label, unit=unit, flipped=flipped)

    k_axis = _axis_spec_for(
        k_role, base_k,
        label="k" if calibration.calibrated else "k (index)",
        unit=calibration.unit,
    )
    e_spec = axis_specs.get("E")
    e_flipped = bool(params.get("e_flipped", False) or source_map.get("display_e_flip", False))
    rotation_deg = float(
        params.get("rotation_deg", source_rotation)
        if params.get("rotation_deg", source_rotation) is not None
        else source_rotation
    ) or 0.0
    z_rotated = bool(params.get("z_rotated", False))
    e_axis = _axis_spec_for(
        e_role, base_e,
        label=getattr(e_spec, "label", None) or "E",
        unit=getattr(e_spec, "unit", "") or "",
        flipped=e_flipped,
    )
    data_xy = np.asarray(intensity, dtype=np.float64)
    k_values = base_k
    e_values = base_e
    context_2d: Dict[str, Any] = {
        "view": "2d",
        "data": data_xy,
        "coords": {k_role: k_values.copy(), e_role: e_values.copy()},
        "full_shape": (int(k_values.size), int(e_values.size), 1),
        "data_bounds": (0, max(int(k_values.size) - 1, 0), 0, max(int(e_values.size) - 1, 0), 0, 0),
        "plot_axes": {
            "x_key": k_role,
            "y_key": e_role,
            "x_label": "k",
            "y_label": "E",
        },
        "plot_logical_bounds": {
            "x_low": 0,
            "x_up": max(int(k_values.size) - 1, 0),
            "y_low": 0,
            "y_up": max(int(e_values.size) - 1, 0),
        },
        "slice_info": {"axis": 0, "index": 0},
        "rotation_angle": rotation_deg,
        "e_flip": e_flipped,
        "crop_empty": not bool(np.any(np.isfinite(data_xy))) if data_xy.size else True,
    }
    if regions_2d:
        x_key_orig = str(context_2d["plot_axes"]["x_key"])
        y_key_orig = str(context_2d["plot_axes"]["y_key"])
        replay_context = context_2d
        plot_axes_replay = dict(context_2d["plot_axes"])
        coords_replay = dict(context_2d["coords"])
        data_replay = data_xy
        normalized_regions = list(regions_2d)
        if x_key_orig not in ("X", "Y", "E") or y_key_orig not in ("X", "Y", "E"):
            spatial_present = {role for role in (x_key_orig, y_key_orig) if role in ("X", "Y", "E")}
            remaining_roles = [role for role in ("X", "Y", "E") if role not in spatial_present]
            if x_key_orig in ("X", "Y", "E"):
                x_role_replay = x_key_orig
                y_role_replay = remaining_roles[0]
            elif y_key_orig in ("X", "Y", "E"):
                y_role_replay = y_key_orig
                x_role_replay = remaining_roles[0]
            else:
                x_role_replay, y_role_replay = remaining_roles[0], remaining_roles[1]
            normal_role_replay = next(
                role for role in ("X", "Y", "E") if role not in (x_role_replay, y_role_replay)
            )
            coords_replay = {x_role_replay: context_2d["coords"][x_key_orig]}
            coords_replay[y_role_replay] = context_2d["coords"][y_key_orig]
            coords_replay[normal_role_replay] = np.arange(1, dtype=np.float64)
            full_shape_replay = [1, 1, 1]
            full_shape_replay[("X", "Y", "E").index(x_role_replay)] = int(k_values.size)
            full_shape_replay[("X", "Y", "E").index(y_role_replay)] = int(e_values.size)
            plot_axes_replay = {
                "x_key": x_role_replay,
                "y_key": y_role_replay,
                "x_label": context_2d["plot_axes"].get("x_label", x_role_replay),
                "y_label": context_2d["plot_axes"].get("y_label", y_role_replay),
            }
            replay_context = dict(
                context_2d,
                coords=coords_replay,
                full_shape=tuple(int(size) for size in full_shape_replay),
                plot_axes=plot_axes_replay,
                slice_info={"axis": ("X", "Y", "E").index(normal_role_replay), "index": 0},
            )
            normalized_regions = []
            for region in regions_2d:
                if isinstance(region, Mapping):
                    payload = dict(region)
                    axes = tuple(payload.get("axes") or ())
                    if axes == (x_key_orig, y_key_orig):
                        payload["axes"] = (x_role_replay, y_role_replay)
                    normalized_regions.append(payload)
                elif hasattr(region, "axes") and tuple(region.axes) == (x_key_orig, y_key_orig):
                    from dataclasses import replace as _replace

                    normalized_regions.append(
                        _replace(region, axes=(x_role_replay, y_role_replay))
                    )
                else:
                    normalized_regions.append(region)
        replayed_2d = replay_crop_regions(
            replay_context, normalized_regions, rotation_angle=rotation_deg
        )
        if replayed_2d.get("crop_empty"):
            raise ValueError("裁剪范围内没有有效数据。")
        data_xy = np.asarray(replayed_2d["data"], dtype=np.float64)
        bounds = dict(replayed_2d.get("plot_logical_bounds") or {})
        x_lo = int(bounds.get("x_low", 0))
        x_hi = int(bounds.get("x_up", k_values.size - 1))
        y_lo = int(bounds.get("y_low", 0))
        y_hi = int(bounds.get("y_up", e_values.size - 1))
        k_values = np.array(k_values[x_lo: x_hi + 1], dtype=np.float64, copy=True)
        e_values = np.array(e_values[y_lo: y_hi + 1], dtype=np.float64, copy=True)
        context_2d = dict(
            context_2d,
            data=data_xy,
            coords={k_role: k_values.copy(), e_role: e_values.copy()},
            full_shape=(int(k_values.size), int(e_values.size), 1),
            data_bounds=(0, max(int(k_values.size) - 1, 0), 0, max(int(e_values.size) - 1, 0), 0, 0),
            plot_logical_bounds={"x_low": 0, "x_up": max(int(k_values.size) - 1, 0), "y_low": 0, "y_up": max(int(e_values.size) - 1, 0)},
        )
        k_axis = _axis_spec_for(
            k_role, k_values,
            label="k" if calibration.calibrated else "k (index)",
            unit=calibration.unit,
        )
        e_axis = _axis_spec_for(
            e_role, e_values,
            label=getattr(e_spec, "label", None) or "E",
            unit=getattr(e_spec, "unit", "") or "",
            flipped=e_flipped,
        )
    viewport = model.viewport
    display_k = np.asarray(k_values, dtype=np.float64)
    display_e = np.asarray(e_values, dtype=np.float64)
    array = np.ascontiguousarray(np.asarray(data_xy, dtype=np.float64).T)
    from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
    base_metadata = {
        "path_nodes": [node.to_mapping() for node in model.nodes],
        "path_node_k": [float(v) for v in sample.node_k],
        "path_segments": [style.to_mapping() for style in model.segments],
        "path_selected": list(model.selected),
        "path_show_guides": bool(model.show_guides),
        "path_show_labels": bool(model.show_labels),
        "path_viewport": list(viewport) if viewport is not None else None,
        "path_calibrated": bool(calibration.calibrated),
        "path_k_unit": str(calibration.unit),
        "aggregation": info["aggregation"],
        "frame_index": info["frame_index"],
        "time_range": list(info["time_range"]) if info["time_range"] is not None else None,
        "crop_regions_applied": len(regions_3d) + len(regions_2d),
    }
    metadata = integrate_metadata(params, array.shape, context=context_2d, base=base_metadata)
    metadata.setdefault("rotation_deg", float(rotation_deg))
    snapshot = DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id=str(info["source_id"] or ""),
        array=array,
        axes=(k_axis, e_axis),
        data_generation=int(info["data_generation"] or 0),
        page_id=getattr(page, "page_id", None),
        e_flipped=e_flipped,
        rotation_deg=rotation_deg,
        z_rotated=z_rotated,
        metadata=metadata,
    )
    meta = {
        "source_info": info,
        "calibration": calibration,
        "k": display_k,
        "energy": display_e,
        "intensity": array,
    }
    return snapshot, sample, model, meta


class PathPageController(_SurfaceCompanionController):
    """路径切片页的伴随控制器：经公开叠加层绘制竖虚线与点名。"""

    def __init__(self, view_id: str, page: Any, ctx: Any, provider: "PathSliceProvider") -> None:
        super().__init__(view_id, page)
        self._ctx = ctx
        self._provider = provider
        self.page_id = str(getattr(page, "page_id", "") or "")
        self._layer = None
        self._disposed = False

    def _layer_handle(self):
        if self._disposed:
            return None
        if self._layer is not None:
            return self._layer
        if self._ctx is None:
            return None
        try:
            canvas = self._ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            canvas = None
        if canvas is None:
            return None
        try:
            self._layer = canvas.acquire_overlay_layer(self.view_id, LAYER_PATH_GUIDES, z_order=72)
        except Exception:
            self._layer = None
        return self._layer

    def sync_overlay(self, sample=None, model=None) -> None:
        if self._disposed:
            return
        if sample is None or model is None:
            sample, model = self._provider.latest(self.page_id)
        if sample is None or model is None:
            layer = self._layer_handle()
            if layer is not None:
                try:
                    layer.clear()
                except Exception:
                    pass
            return
        layer = self._layer_handle()
        if layer is None:
            return
        energy = np.asarray(sample.energy, dtype=np.float64)
        if energy.size == 0:
            return
        e_low = float(np.min(energy))
        e_high = float(np.max(energy))
        items = []
        line_style = OverlayStyle(
            color="#9aa4b2", alpha=0.72, line_width=0.8, line_style="dashed", z_order=72,
        )
        text_style = OverlayStyle(color="#e6e6e6", alpha=0.95, line_width=1.0, z_order=86)
        positions = np.asarray(sample.node_k, dtype=np.float64)
        if model.show_guides:
            for index, position in enumerate(positions):
                items.append(
                    Line2D(
                        id=f"path-guide:{index}",
                        start=(float(position), e_low),
                        end=(float(position), e_high),
                        style=line_style,
                    )
                )
        if model.show_labels:
            for index, (position, node) in enumerate(zip(positions, model.nodes)):
                items.append(
                    Text2D(
                        id=f"path-label:{index}",
                        data_xy=(float(position), e_low),
                        text=str(node.label),
                        style=text_style,
                    )
                )
        try:
            layer.set_items(items)
        except Exception:
            pass

    def on_page_updated(self, page: Any) -> None:
        self.page = page
        self.sync_overlay()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self.disposed += 1
        layer = self._layer
        self._layer = None
        if layer is not None:
            try:
                layer.release()
            except Exception:
                pass
        try:
            self._provider.drop_controller(self.view_id)
        except Exception:
            pass


class PathSliceProvider:
    """builtin:path_slice 页型提供者。"""

    page_kind = PAGE_KIND_PATH_SLICE
    display_name = "路径切片"
    requires_source = True
    can_duplicate = True
    surface_kind = "2d"
    export_formats = ("npz",)
    owner_plugin_id = "builtin.slicing"

    def __init__(self) -> None:
        self.sampler = PathSliceSampler()
        self.compute_calls = []
        self._samples: Dict[str, Tuple[Any, Any]] = {}
        self._controllers: Dict[str, PathPageController] = {}

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {}))
        model = PathSliceModel.from_params(params)
        model.write_params(params)
        params.setdefault(PATH_DRAFT_KEY, [])
        if not isinstance(params.get(PATH_SOURCE_KEY), Mapping):
            params[PATH_SOURCE_KEY] = {
                "source_page_id": str(init_args.get("parent_page_id") or ""),
            }
        return params

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        page_id = str(getattr(page, "page_id", "") or "")
        self.compute_calls.append(page_id)
        snapshot, sample, model, _meta = compute_path_model(page, data, self.sampler, cancel=cancel)
        self._samples[page_id] = (sample, model)
        for controller in list(self._controllers.values()):
            if getattr(controller, "page_id", "") == page_id:
                try:
                    controller.sync_overlay(sample, model)
                except Exception:
                    pass
        return snapshot

    def latest(self, page_id: str):
        entry = self._samples.get(str(page_id or ""))
        if entry is None:
            return None, None
        return entry

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        controller = PathPageController(view_id, page, ctx, self)
        self._controllers[str(view_id)] = controller
        sample, model = self.latest(str(getattr(page, "page_id", "") or ""))
        if sample is not None:
            controller.sync_overlay(sample, model)
        return controller

    def drop_controller(self, view_id: str) -> None:
        self._controllers.pop(str(view_id), None)

    def clear(self) -> None:
        self.sampler.clear()
        self._samples.clear()
        self._controllers.clear()

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {}))

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        if str(format_id) != "npz":
            raise ValueError(f"不支持的导出格式：{format_id!r}")
        snapshot, sample, model, meta = compute_path_model(page, data, self.sampler)
        calibration = meta["calibration"]
        buffer = io.BytesIO()
        np.savez(
            buffer,
            k=np.asarray(sample.k, dtype=np.float32),
            E=np.asarray(sample.energy, dtype=np.float32),
            intensity=np.asarray(sample.intensity, dtype=np.float32),
            path_nodes=np.asarray([[node.x, node.y] for node in model.nodes], dtype=np.float64),
            path_node_names=np.asarray([node.label for node in model.nodes]),
            path_node_k=np.asarray(sample.node_k, dtype=np.float64),
            path_thickness=np.asarray([style.thickness for style in model.segments], dtype=np.float64),
            path_segment_ranges=np.asarray(sample.segment_ranges, dtype=np.int32),
            path_show_guides=np.asarray([bool(model.show_guides)]),
            path_show_labels=np.asarray([bool(model.show_labels)]),
            path_coordinate_mode=np.asarray(["physical" if calibration.calibrated else "index"]),
            path_k_unit=np.asarray([calibration.unit]),
        )
        title = _safe_filename(getattr(page, "title", "") or self.display_name)
        return ExportPayload(
            format_id="npz",
            suggested_filename=f"{title}.npz",
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )

