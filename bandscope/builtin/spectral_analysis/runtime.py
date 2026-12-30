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

from . import contexts, recompute as replay
from .analyses import SpectralAnalysisCatalog
from .intervals import EDC_SOURCE_PASSTHROUGH_KEYS
from .common import (
    AXIS_INDEX_BY_KEY,
    COMPARABLE_PAGE_KINDS,
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SECOND_DERIVATIVE,
    PAGE_KIND_SLICE_DOS,
    SPATIAL_KEYS,
    canonical_kind,
    curve_x_matches,
    log10_curve_y,
    log_curve_page_available,
    can_create_second_derivative_page,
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


def ask_second_derivative_axis(parent: Any = None) -> Optional[str]:
    """1.x 方向选择框：返回 'X'/'Y'/'E'，取消返回 None（默认 E 轴）。"""
    from PyQt5.QtWidgets import QInputDialog

    items = ["X 轴（Kx）", "Y 轴（Ky）", "E 轴（能量）"]
    keys = ["X", "Y", "E"]
    dialog = QInputDialog(parent)
    dialog.setWindowTitle("选择二阶导方向")
    dialog.setLabelText("请选择 3D 数据的求导方向：")
    dialog.setComboBoxItems(items)
    dialog.setComboBoxEditable(False)
    dialog.setTextValue(items[2])
    try:
        import bandscope.ui.theme as theme

        dialog.setStyleSheet(
            """
            QInputDialog {
                color: %(T1)s;
                background-color: %(BG3)s;
            }
            QInputDialog QLabel {
                color: %(T1)s;
                background-color: transparent;
            }
            QInputDialog QComboBox {
                color: palette(text);
                background-color: %(BG2)s;
                border: 1px solid %(BORD)s;
                border-radius: 4px;
                padding: 4px 8px;
            }
            QInputDialog QComboBox QAbstractItemView {
                color: palette(text);
                background-color: %(BG2)s;
                selection-color: palette(text);
                selection-background-color: %(BG4)s;
            }
            QInputDialog QPushButton {
                color: %(T1)s;
                background-color: %(BG4)s;
                border: 1px solid %(BORD)s;
                border-radius: 4px;
                min-width: 64px;
                padding: 4px 10px;
            }
            QInputDialog QPushButton:hover {
                background-color: %(BG3)s;
            }
            """
            % {
                "T1": theme.TEXT_1,
                "BG2": theme.BG_2,
                "BG3": theme.BG_3,
                "BG4": theme.BG_4,
                "BORD": theme.BORDER_HEX,
            }
        )
    except Exception:
        pass
    if dialog.exec_() != QInputDialog.Accepted:
        return None
    selected = dialog.textValue()
    try:
        return keys[items.index(selected)]
    except ValueError:
        return None


def _derivative_snapshot_from_info(info: Mapping[str, Any], source_context: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    if str(info.get("view") or "") == "3d":
        axes = info.get("coords") or {}
        axis_meta = ((source_context or info.get("source_context") or {}) or {}).get("axis_meta") or {}

        def _meta(role: str):
            item = axis_meta.get(role) or {}
            key = role.lower()
            return (
                str(info.get(f"{key}_label") or item.get("label") or role),
                str(info.get(f"{key}_unit") or item.get("unit") or ""),
            )

        x_label, x_unit = _meta("X")
        y_label, y_unit = _meta("Y")
        e_label, e_unit = _meta("E")
        return {
            "view": "3d",
            "data": np.asarray(info["data"], dtype=np.float64).tolist(),
            "x": np.asarray(axes["X"], dtype=np.float64).tolist(),
            "y": np.asarray(axes["Y"], dtype=np.float64).tolist(),
            "e": np.asarray(axes["E"], dtype=np.float64).tolist(),
            "x_label": x_label,
            "x_unit": x_unit,
            "y_label": y_label,
            "y_unit": y_unit,
            "e_label": e_label,
            "e_unit": e_unit,
            "derivative_axis": str(info.get("derivative_axis") or "E"),
        }
    momentum_key = str((info.get("plot_axes") or {}).get("x_key") or "Y")
    output_key = str((info.get("plot_axes") or {}).get("y_key") or "E")
    axis_meta = (source_context or {}).get("axis_meta") or {}
    x_meta = axis_meta.get(momentum_key) or {}
    y_meta = axis_meta.get(output_key) or {}
    return {
        "data": np.asarray(info["data_xy"], dtype=np.float64).tolist(),
        "x": np.asarray(info["x_values"], dtype=np.float64).tolist(),
        "y": np.asarray(info["y_values"], dtype=np.float64).tolist(),
        "plot_axes": {"x_key": momentum_key, "y_key": output_key},
        "x_label": str(info.get("x_label") or x_meta.get("label") or momentum_key),
        "x_unit": str(info.get("x_unit") or x_meta.get("unit") or ""),
        "y_label": str(info.get("y_label") or y_meta.get("label") or output_key),
        "y_unit": str(info.get("y_unit") or y_meta.get("unit") or ""),
        "path_metadata": info.get("path_metadata") or (source_context or {}).get("path_metadata"),
    }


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
        self.analysis_tasks = None
        self.curve_clipboard: Optional[Dict[str, Any]] = None
        self.events: list = []
        self._context_menu_payload: Optional[Dict[str, Any]] = None

    # ------------------------------------------------------------------ 基础
    def on_context_menu_requested(self, payload: Any = None) -> None:
        """记录右键菜单上下文（由画布主题事件转发，用于按命中页创建动作）。"""
        self._context_menu_payload = dict(payload) if isinstance(payload, Mapping) else None

    def on_context_menu_closed(self, _payload: Any = None) -> None:
        self._context_menu_payload = None

    def context_menu_page_id(self) -> Optional[str]:
        """右键菜单打开时命中页的 page_id；不在菜单上下文时返回 None。"""
        payload = self._context_menu_payload
        if not isinstance(payload, Mapping):
            return None
        page_id = payload.get("page_id")
        return str(page_id) if page_id else None

    def deactivate(self) -> None:
        self._closed = True
        if self.analysis_tasks is not None:
            self.analysis_tasks.close()
            self.analysis_tasks = None
        self.curve_clipboard = None
        self._context_menu_payload = None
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

    def _ask_derivative_axis(self, parent: Any = None) -> Optional[str]:
        """交互式 X/Y/E 方向选择（测试可替换实例方法，避免模态框阻塞）。"""
        return ask_second_derivative_axis(parent)

    def _toast(self, level: str, message: str) -> None:
        shell = self._shell
        if shell is None:
            return
        try:
            shell.show_toast(level, message)
        except Exception:
            pass

    def _source_scope_metadata_for(
        self, source: Any, source_params: Any = None, snapshot: Any = None
    ) -> Dict[str, Any]:
        """冻结结果页的来源数据域元数据（1.x G5-027）：完整数据或裁剪 ROI。"""
        params = source_params if isinstance(source_params, Mapping) else page_params(source)
        existing = params.get("source_scope_metadata")
        if isinstance(existing, Mapping) and existing:
            return copy.deepcopy(dict(existing))
        scope: Dict[str, Any] = {"data_scope_id": "full", "data_scope_label": "完整数据"}
        page_id = str(getattr(source, "page_id", "") or "")
        if self._data is None or not page_id:
            return scope
        try:
            displayed = snapshot or self._data.capture_view_data(
                page_id=page_id, scope="displayed_current"
            )
            meta = getattr(displayed, "metadata", None)
            meta = dict(meta) if isinstance(meta, Mapping) else {}
            crop = meta.get("crop_bounds")
            if not isinstance(crop, (list, tuple, np.ndarray)) or len(crop) != 6:
                return scope
            crop_ints = [int(value) for value in crop]
            scope = {
                "data_scope_id": "roi_crop",
                "data_scope_label": "裁剪区域",
                "roi_index_bounds": crop_ints,
            }
            try:
                raw = self._data.capture_view_data(page_id=page_id, scope="source_raw")
                coords: Dict[str, np.ndarray] = {}
                for axis in tuple(getattr(raw, "axes", ()) or ()):
                    role = str(getattr(axis, "role", "") or "").strip().upper()
                    if role in ("X", "Y", "E"):
                        coords[role] = np.asarray(
                            getattr(axis, "values", ()), dtype=np.float64
                        ).reshape(-1)
                physical = []
                for index, role in enumerate(("X", "Y", "E")):
                    values = coords.get(role)
                    if values is None or values.size == 0:
                        physical.extend([0.0, 0.0])
                        continue
                    low = max(0, min(int(values.size) - 1, min(crop_ints[2 * index], crop_ints[2 * index + 1])))
                    high = max(0, min(int(values.size) - 1, max(crop_ints[2 * index], crop_ints[2 * index + 1])))
                    physical.extend([float(values[low]), float(values[high])])
                scope["roi_physical_bounds"] = np.asarray(physical, dtype=np.float32)
            except Exception:
                pass
            return scope
        except Exception:
            return scope

    def _freeze_recipe_provenance(self, snapshot: Dict[str, Any], page: Any) -> None:
        """G5-018：经 core.persistence 冻结单页复现来源；失败时显式记录降级信息。"""
        page_id = str(getattr(page, "page_id", "") or "")
        ctx = self._ctx
        persistence = None
        if ctx is not None:
            try:
                persistence = ctx.get_service("core.persistence", required=False)
            except Exception:
                persistence = None
        recipe = None
        errors = []
        if persistence is not None:
            for name in (
                "capture_view_recipe",
                "freeze_view_recipe",
                "capture_recipe_document",
                "build_view_recipe",
                "capture_page_recipe",
                "freeze_page_recipe",
                "page_recipe_document",
                "create_view_recipe",
            ):
                getter = getattr(persistence, name, None)
                if not callable(getter):
                    continue
                result = None
                try:
                    result = getter(page_id)
                except TypeError:
                    try:
                        result = getter(page_id=page_id)
                    except Exception as exc:
                        errors.append(str(exc))
                        continue
                except Exception as exc:
                    errors.append(str(exc))
                    continue
                if result is None:
                    continue
                doc = result
                if isinstance(result, Mapping):
                    if isinstance(result.get("document"), Mapping):
                        doc = result["document"]
                    elif "pages" not in result and isinstance(result.get("data"), Mapping):
                        doc = result["data"]
                if isinstance(doc, Mapping) and "pages" in doc and doc.get("schema_version"):
                    recipe = dict(doc)
                    break
                code = getattr(result, "code", None)
                ok = getattr(result, "ok", None)
                message = getattr(result, "message", None)
                if isinstance(result, Mapping):
                    code = result.get("code", code)
                    ok = result.get("ok", ok)
                    message = result.get("message", message)
                if ok is False or code:
                    errors.append(str(message or code))
                else:
                    errors.append(str(result))
        if recipe is not None:
            try:
                import hashlib
                import json

                from bandscope.core.view_recipe import plain

                payload = json.dumps(
                    plain(recipe),
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                    allow_nan=False,
                ).encode("utf-8")
                snapshot["recipe_id"] = hashlib.sha256(payload).hexdigest()
                return
            except Exception as exc:
                errors.append(f"复现摘要计算失败：{exc}")
        elif persistence is None:
            errors.append("持久化服务不可用。")
        else:
            errors.append("持久化服务未提供单页复现冻结接口。")
        snapshot["provenance_error"] = "；".join(item for item in errors if item) or "无法冻结单页复现。"
        path = ""
        workspace = self._workspace
        try:
            if workspace is not None:
                sid = str(getattr(page, "source_id", "") or "")
                for src in tuple(workspace.list_sources() or ()):
                    if str(getattr(src, "source_id", "") or "") == sid:
                        path = str(getattr(src, "file_path", "") or "")
                        break
        except Exception:
            path = ""
        if path:
            snapshot["source_path"] = path

    def _resolve_page(self, page_id: Any = None, page: Any = None) -> Any:
        if page is not None:
            return page
        workspace = self._workspace
        if workspace is None:
            return None
        try:
            if page_id is not None:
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

    def _denoise_pipeline(self) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            return ctx.get_service("builtin.denoise.pipeline", required=False)
        except Exception:
            return None

    def _apply_page_denoise(self, page_id: str, payload: Any, *, override_nodes=None) -> Any:
        if not page_id or payload is None:
            return payload
        pipeline = self._denoise_pipeline()
        if pipeline is None:
            return payload
        fn = getattr(pipeline, "apply_page_transform", None)
        if not callable(fn):
            return payload
        try:
            if override_nodes is not None:
                return fn(str(page_id), payload, override_nodes=override_nodes)
            return fn(str(page_id), payload)
        except Exception:
            return payload

    def _display_context(self, page: Any, *, override_nodes=None, use_view_snapshot: bool = True) -> Dict[str, Any]:
        if self._data is None:
            raise ValueError("数据服务不可用。")
        page_id = str(getattr(page, "page_id", "") or "")
        params = page_params(page)
        if use_view_snapshot and override_nodes is None:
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
        snapshot = self._apply_page_denoise(page_id, snapshot, override_nodes=override_nodes)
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
            receipt = shell.execute_command(SELECTION_COMMAND_LIST, page_id=page_id, **kwargs)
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
        active_id = result.get("active_id")
        listed = []
        for entry in entries:
            if not isinstance(entry, Mapping) or entry.get("selection") is None:
                continue
            item = dict(entry)
            if "revision" in result:
                item["selection_revision"] = result["revision"]
            item["active"] = bool(
                active_id is not None
                and str(item.get("selection_id", "")) == str(active_id)
            )
            listed.append(item)
        return listed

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
        else:
            # context_from_snapshot 的空间坐标只含 X/Y/E；4D 主页的扫描轴从快照 scan 补齐，
            # build_time_metadata 才能产出 source_t_index / source_t_range。
            snapshot_scan = getattr(snapshot, "scan", None)
            if snapshot_scan is not None and getattr(snapshot_scan, "values", None) is not None:
                coords["delay"] = np.asarray(
                    snapshot_scan.values, dtype=np.float64
                ).reshape(-1).copy()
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
            "source_scope_metadata": self._source_scope_metadata_for(source, source_params),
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
            raw_snapshot = self._data.capture_view_data(
                page_id=resolved_id, scope="source_raw"
            )
            raw_array = np.asarray(raw_snapshot.array)
            if raw_array.ndim != 4:
                raise ValueError("当前数据不包含扫描轴，无法计算切片内强度积分。")
            frame_count = int(raw_array.shape[3])
            if frame_count <= 1:
                raise ValueError(
                    f"切片内强度积分至少需要两个扫描帧，当前数据只有 {frame_count} 帧。"
                )
            display_context = self._display_context(source)
            selections = self._list_selections(source)
            view = str(display_context.get("view") or "")
            frozen_selections = []
            if view == "2d":
                plot_axes = dict(display_context.get("plot_axes") or {})
                expected_axes = (
                    str(plot_axes.get("x_key") or ""),
                    str(plot_axes.get("y_key") or ""),
                )
                for entry in selections:
                    if not entry.get("active"):
                        continue
                    selection = entry.get("selection")
                    if not isinstance(selection, Mapping):
                        continue
                    if str(selection.get("view") or "") != "2d":
                        continue
                    if tuple(selection.get("axes") or ()) != expected_axes:
                        continue
                    frozen_selections.append(
                        {
                            "selection_id": str(entry.get("selection_id", "")),
                            "selection": copy.deepcopy(dict(selection)),
                            "active": True,
                        }
                    )
                if not frozen_selections:
                    raise ValueError(
                        "请在当前二维切片页建立并激活有效框选范围（选区轴需与当前绘图轴一致）。"
                    )
            else:
                for entry in selections:
                    selection = entry.get("selection")
                    if not isinstance(selection, Mapping):
                        continue
                    frozen_selections.append(
                        {
                            "selection_id": str(entry.get("selection_id", "")),
                            "selection": copy.deepcopy(dict(selection)),
                            "active": bool(entry.get("active", True)),
                        }
                    )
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
        display_template = {
            "view": view,
            "plot_axes": copy.deepcopy(dict(display_context.get("plot_axes") or {})),
            "slice_info": copy.deepcopy(dict(display_context.get("slice_info") or {})),
        }
        if display_context.get("_remaining_roles"):
            display_template["_remaining_roles"] = list(
                display_context.get("_remaining_roles") or ()
            )
        normal_range = {
            "axis_index": params.get("axis_index"),
            "low": params.get("low"),
            "up": params.get("up"),
            "mid": params.get("mid"),
        }
        slice_source = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "source_params": copy.deepcopy(dict(params)),
            "display_template": display_template,
            "normal_range": normal_range,
            "crop_regions": copy.deepcopy(list(params.get("crop_regions") or [])),
            "selections": frozen_selections,
            "scan": {
                "values": np.asarray(scan, dtype=np.float64).tolist(),
                "label": xlabel,
                "frame_count": frame_count,
                "x_axis_key": "delay",
            },
            "rotation_deg": float(
                display_context.get(
                    "rotation_angle", params.get("rotation_deg", 0.0)
                )
                or 0.0
            ),
            "e_flipped": bool(
                display_context.get("e_flip", params.get("e_flipped", False))
            ),
        }
        params_out = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "source_scope_metadata": self._source_scope_metadata_for(source, params),
            "measured_scan": measured,
            "slice_source": slice_source,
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
        derivative_axis: Any = None,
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
        params = replay.slice_source_params(source)
        if not can_create_second_derivative_page(source.page_kind, params):
            return _fail(ErrorCode.INVALID_PARAMS, "当前页不支持生成二阶导。")
        try:
            if source.page_kind in replay.SLICE_KINDS:
                context = replay.slice_context(
                    self._ctx, source, self._data, source.page_kind, params, resolved_id
                )
            else:
                context = self._display_context(source)
            source_rotation = float(
                params.get("rotation_deg", context.get("rotation_angle", 0.0)) or 0.0
            )
            view = str(context.get("view") or "")
            if view == "3d":
                if derivative_axis is None:
                    chosen = self._ask_derivative_axis()
                    if chosen is None:
                        return _fail(ErrorCode.CANCELLED, "已取消二阶导方向选择。")
                    axis = contexts.normalize_derivative_axis(chosen, "E")
                else:
                    axis = contexts.normalize_derivative_axis(derivative_axis, "E")
                info = contexts.compute_second_derivative_map(
                    context,
                    threshold=float(threshold),
                    derivative_axis=axis,
                )
            else:
                axis = "E"
                info = contexts.compute_second_derivative_map(
                    context, threshold=float(threshold)
                )
            derivative_snapshot = _derivative_snapshot_from_info(info, context)
            if self._data is not None and source_id:
                origin = params.get("path_source") or params.get("source_3d") or {}
                upstream = (origin.get("volume_recipe") or {}).get("source_params") or {}
                params["frozen_spatial_axes"] = (
                    upstream.get("frozen_spatial_axes") or replay.freeze_spatial_axes(self._data, source_id)
                )
        except Exception as exc:
            self._toast("warning", f"无法生成二阶导：{exc}")
            return _fail(ErrorCode.INVALID_PARAMS, f"无法生成二阶导：{exc}")
        source_title = str(getattr(source, "title", "") or "")
        if view == "3d":
            title = f"二阶导 [3D-{axis}方向]"
        else:
            title = f"二阶导 - {source_title}" if source_title else "二阶导"
        params_out = {
            "source_page_id": resolved_id,
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": source_title,
            "source_params": copy.deepcopy(params),
            "source_rotation_angle": source_rotation,
            "source_scope_metadata": self._source_scope_metadata_for(source, params),
            "source_view": view if view in ("2d", "3d") else "2d",
            "derivative_axis": axis,
            "second_derivative_params": {"threshold": float(threshold)},
            "threshold": float(threshold),
            "derivative_snapshot": derivative_snapshot,
        }
        if view == "2d":
            params_out["e_flipped"] = bool(context.get("e_flip", False))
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
        if not isinstance(params.get("source_params"), Mapping) or self._data is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "二阶导页缺少重算所需的来源参数。")
        try:
            threshold_value = float(threshold)
            updates = {
                "threshold": threshold_value,
                "second_derivative_params": {"threshold": threshold_value},
            }
            # 与时间条使用相同的来源、参数和区间。绝不重新读取父页的当前状态。
            info = replay.recompute_second_derivative_context(
                page, {**params, **updates}, self._data, ctx=self._ctx, force=True
            )
            if info is None:
                return _fail(ErrorCode.INPUT_UNAVAILABLE, "无法重建二阶导来源，已保留原结果。")
            updates["derivative_snapshot"] = _derivative_snapshot_from_info(info)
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
    def _single_curve_context(self, page: Any, *, apply_denoise: bool = True) -> Dict[str, Any]:
        kind = canonical_kind(getattr(page, "page_kind", ""))
        if kind == PAGE_KIND_EDC:
            ctx_out = contexts.build_edc_context(page, self._data, ctx=self._ctx)
        elif kind == PAGE_KIND_SLICE_DOS:
            ctx_out = contexts.build_slice_dos_context(page, self._data, ctx=self._ctx)
        elif kind == PAGE_KIND_ENERGY_DOS:
            ctx_out = contexts.build_energy_dos_context(page, self._data, ctx=self._ctx)
        else:
            raise ValueError("当前页不是可比较的单条 1D 曲线结果页。")
        if apply_denoise:
            pid = str(getattr(page, "page_id", "") or "")
            ctx_out = self._apply_page_denoise(pid, ctx_out)
        return ctx_out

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
            context = contexts.build_curve_comparison_context(page, data=self._data, ctx=self._ctx)
            context = self._apply_page_denoise(str(getattr(page, "page_id", "") or ""), context)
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

    def can_copy_curve(self, page_id: Any = None) -> bool:
        """1.x 复制可用性：当前页存在可提取的单条 1D 曲线。"""
        page = self._resolve_page(page_id)
        if page is None:
            return False
        try:
            kind = canonical_kind(getattr(page, "page_kind", ""))
            if kind not in COMPARABLE_PAGE_KINDS:
                return False
            context = self._single_curve_context(page)
        except Exception:
            return False
        if not isinstance(context, Mapping):
            return False
        x_data = context.get("x_data")
        y_data = context.get("y_data")
        has_x = x_data is not None and np.asarray(x_data).size > 0
        has_y = y_data is not None and np.asarray(y_data).size > 0
        return bool(has_x or has_y)

    def can_paste_curve(self, page_id: Any = None) -> bool:
        """1.x 粘贴可用性：剪贴板有效、当前页可比较、类型一致且横轴匹配。"""
        clipboard = normalize_curve_snapshot(self.curve_clipboard)
        if clipboard is None:
            return False
        page = self._resolve_page(page_id)
        if page is None:
            return False
        try:
            target_kind, base_curve, _overlays = self._curve_group(page)
        except ValueError:
            return False
        if canonical_kind(clipboard.get("curve_kind")) != target_kind:
            return False
        params = page_params(page)
        policy = str(params.get("x_match_policy") or "shared")
        if policy != "per_curve" and not curve_x_matches(base_curve, clipboard):
            return False
        return True

    def on_denoise_ancestors_synced(self, payload: Mapping[str, Any]) -> None:
        """子页点击更新按钮同步祖先去噪链后，按更新后的锁定祖先链重算冻结结果页数据。"""
        if not isinstance(payload, Mapping) or self._workspace is None or self._data is None:
            return
        page_id = str(payload.get("page_id") or "").strip()
        if not page_id:
            return
        page = self._resolve_page(page_id)
        if page is None:
            return
        kind = canonical_kind(getattr(page, "page_kind", ""))
        params = page_params(page)
        if params.get("curve_x_crops"):
            # 裁剪页以同类型曲线为父页。重绘时逐级读取锁定节点，避免误把父曲线当作体数据来源。
            return
        pipeline = self._denoise_pipeline()
        locked_by_pid: Dict[str, Any] = {}
        if pipeline is not None and hasattr(pipeline, "ancestor_chain"):
            try:
                for entry in pipeline.ancestor_chain(page_id)[1:]:
                    anc_pid = str(entry.get("page_id") or "")
                    if anc_pid:
                        locked_by_pid[anc_pid] = list(entry.get("nodes") or ())
            except Exception:
                pass
        parent_id = str(
            getattr(page, "parent_page_id", "") or params.get("source_page_id") or ""
        ).strip()
        parent = self._resolve_page(parent_id) if parent_id else None

        try:
            if kind == PAGE_KIND_ENERGY_DOS:
                parent_ctx = self._rebuild_parent_context_for_sync(
                    page_id, parent, locked_by_pid
                )
                if parent_ctx is None:
                    return
                energy, intensity, xlabel = contexts.compute_energy_dos_curve(parent_ctx)
                saved = normalize_curve_snapshot(params.get("base_curve")) or {}
                updated_curve = dict(saved)
                updated_curve["x_data"] = np.asarray(energy, dtype=np.float64).astype(float).tolist()
                updated_curve["y_data"] = np.asarray(intensity, dtype=np.float64).astype(float).tolist()
                updated_curve.setdefault("xlabel", xlabel)
                self._workspace.update_page_params(page_id, {"base_curve": updated_curve})
            elif kind == PAGE_KIND_SECOND_DERIVATIVE:
                self.set_second_derivative_threshold(
                    page_id, threshold=float(params.get("threshold", 0.0) or 0.0)
                )
            elif kind == PAGE_KIND_LOG_CURVE and parent is not None:
                p_kind = canonical_kind(getattr(parent, "page_kind", ""))
                p_nodes = locked_by_pid.get(parent_id)
                if p_kind in COMPARABLE_PAGE_KINDS:
                    p_ctx = self._single_curve_context(parent, apply_denoise=False)
                    p_ctx = self._apply_page_denoise(parent_id, p_ctx, override_nodes=p_nodes)
                    curves_raw = [p_ctx]
                elif p_kind == PAGE_KIND_CURVE_COMPARISON:
                    p_ctx = contexts.build_curve_comparison_context(parent, data=self._data, ctx=self._ctx)
                    p_ctx = self._apply_page_denoise(parent_id, p_ctx, override_nodes=p_nodes)
                    curves_raw = list(p_ctx.get("curves") or ())
                elif p_kind == PAGE_KIND_GENERIC_CURVE:
                    p_ctx = contexts.build_generic_curve_context(parent, self._data, ctx=self._ctx)
                    p_ctx = self._apply_page_denoise(parent_id, p_ctx, override_nodes=p_nodes)
                    curves_raw = [p_ctx]
                else:
                    return
                existing_curves = list(params.get("curves") or ())
                rebuilt = []
                for idx, item in enumerate(curves_raw):
                    y_arr = log10_curve_y(np.asarray(item.get("y_data"), dtype=np.float64))
                    base_entry = (
                        copy.deepcopy(dict(existing_curves[idx]))
                        if idx < len(existing_curves) and isinstance(existing_curves[idx], Mapping)
                        else {}
                    )
                    base_entry["x_data"] = np.asarray(item.get("x_data"), dtype=np.float64).astype(float).tolist()
                    base_entry["y_data"] = np.asarray(y_arr, dtype=np.float64).astype(float).tolist()
                    rebuilt.append(base_entry)
                if rebuilt:
                    self._workspace.update_page_params(page_id, {"curves": rebuilt})
            elif kind == PAGE_KIND_EDC:
                res = replay.recompute_edc_curves(page, params, self._data, log=False)
                if res and res.get("curves"):
                    self._workspace.update_page_params(
                        page_id,
                        {
                            "base_curve": res["curves"][0],
                            "curve_metadata": res.get("curve_metadata", params.get("curve_metadata")),
                        },
                    )
        except Exception:
            pass

    def _rebuild_parent_context_for_sync(
        self,
        consumer_page_id: str,
        parent: Any,
        locked_by_pid: Mapping[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """按消费子页当前锁定链（3D 祖先经 consumer_page_id 抓 source_raw + 父页锁定节点）重建父页上下文。"""
        if parent is None or self._data is None:
            return None
        parent_id = str(getattr(parent, "page_id", "") or "")
        parent_kind = str(getattr(parent, "page_kind", "") or "")
        parent_params = page_params(parent)
        parent_locked_nodes = locked_by_pid.get(parent_id)
        if parent_kind in ("builtin:home", "home"):
            # 用 consumer_page_id 抓 source_raw 以使用 consumer 锁定的 3D 祖先去噪体
            raw = self._data.capture_view_data(page_id=consumer_page_id, scope="source_raw")
            snap = sources.build_home_display_snapshot(raw, parent_params)
            return contexts.context_from_snapshot(snap, parent_params, apply_page_crop=True)
        # 2D 轴切片 / 路径切片 / 其他页：先用页型 provider 算未去噪模型，再应用子页锁定的父页 2D 节点
        provider = self._page_provider(parent_kind)
        compute = getattr(provider, "compute_render_model", None)
        if callable(compute):
            # 临时构造带 consumer_page_id 的代理页，使 capture_source_volume 读取 consumer 锁定的 3D 祖先体
            class _ScopedDataProxy:
                def __init__(self, real, cid):
                    self._real = real
                    self._cid = cid

                def capture_view_data(self, view_id=None, page_id=None, *, scope="displayed_current", include_source_transforms=True):
                    if scope == "source_raw" and include_source_transforms:
                        return self._real.capture_view_data(
                            page_id=self._cid,
                            scope="source_raw",
                            include_source_transforms=True,
                        )
                    return self._real.capture_view_data(
                        view_id=view_id,
                        page_id=page_id,
                        scope=scope,
                        include_source_transforms=include_source_transforms,
                    )

                def __getattr__(self, name):
                    return getattr(self._real, name)

            model = compute(parent, _ScopedDataProxy(self._data, consumer_page_id), None)
            if isinstance(model, DataSnapshot):
                model = self._apply_page_denoise(
                    parent_id, model, override_nodes=parent_locked_nodes
                )
                return contexts.context_from_snapshot(
                    model, parent_params, apply_page_crop=False, skip_rotation=True
                )
        return self._display_context(
            parent, override_nodes=parent_locked_nodes, use_view_snapshot=False
        )

    def _page_provider(self, page_kind: str) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            for item in ctx.contributions("ext.page_types") or ():
                if str(getattr(item, "page_kind", "") or "") == str(page_kind):
                    return item
        except Exception:
            return None
        return None

    def can_log_curve(self, page_id: Any = None) -> bool:
        """1.x 取对数可用性：当前页为可处理的 1D 曲线页（单曲线或比较页）。"""
        page = self._resolve_page(page_id)
        if page is None:
            return False
        return log_curve_page_available("1d", getattr(page, "page_kind", ""))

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
            self._freeze_recipe_provenance(snapshot, page)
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

    def compare_curves(
        self,
        page_ids: Sequence[Any],
        *,
        x_match_policy: Optional[str] = None,
        title: Optional[str] = None,
        open_view: bool = True,
        activate: bool = True,
    ) -> WorkspaceReceipt:
        """声明式叠绘两条及以上可比较 1D 曲线为 curve_comparison_1d 页面（不依赖全局剪贴板）。"""
        if self._workspace is None:
            return _fail(ErrorCode.INPUT_UNAVAILABLE, "工作区服务不可用。")
        ids = [str(pid) for pid in (page_ids or ()) if str(pid or "").strip()]
        if len(ids) < 2:
            return _fail(ErrorCode.INVALID_PARAMS, "至少需要提供 2 个曲线页 ID 才能叠绘比较。")
        first_page = self._resolve_page(ids[0])
        if first_page is None:
            return _fail(ErrorCode.PAGE_NOT_FOUND, f"找不到曲线页 {ids[0]}。")
        try:
            target_kind, base_curve, overlays = self._curve_group(first_page)
        except ValueError as exc:
            return _fail(ErrorCode.INVALID_PARAMS, str(exc))
        params = page_params(first_page)
        policy = str(x_match_policy or params.get("x_match_policy") or "shared").strip().lower()
        if policy not in ("shared", "per_curve"):
            return _fail(ErrorCode.INVALID_PARAMS, "x_match_policy 必须是 shared 或 per_curve。")
        overlay_curves = [copy.deepcopy(curve) for curve in overlays]
        for pid in ids[1:]:
            other_page = self._resolve_page(pid)
            if other_page is None:
                return _fail(ErrorCode.PAGE_NOT_FOUND, f"找不到曲线页 {pid}。")
            try:
                other_kind, other_base, other_overlays = self._curve_group(other_page)
            except ValueError as exc:
                return _fail(ErrorCode.INVALID_PARAMS, str(exc))
            if other_kind != target_kind:
                return _fail(ErrorCode.INVALID_PARAMS, "只能叠绘同类型的 1D 曲线。")
            for curve in [other_base, *other_overlays]:
                if policy != "per_curve" and not curve_x_matches(base_curve, curve):
                    return _fail(ErrorCode.INVALID_PARAMS, "曲线横轴不匹配；若需按各自横轴叠绘请传 x_match_policy='per_curve'。")
                copied = copy.deepcopy(curve)
                copied["curve_kind"] = target_kind
                copied["curve_id"] = uuid.uuid4().hex
                overlay_curves.append(copied)
        base_title = base_curve.get("source_title") or base_curve.get("title") or "1D 曲线"
        new_params = {
            "comparison_kind": target_kind,
            "base_curve": copy.deepcopy(base_curve),
            "overlay_curves": overlay_curves,
            "x_match_policy": policy,
        }
        for key in EDC_SOURCE_PASSTHROUGH_KEYS:
            if key in params:
                new_params[key] = copy.deepcopy(params[key])
        receipt = self._create_page(
            PAGE_KIND_CURVE_COMPARISON,
            source_id=str(getattr(first_page, "source_id", "") or "") or None,
            parent_page_id=str(getattr(first_page, "page_id", "") or "") or None,
            params=new_params,
            title=str(title) if title else f"比较 - {base_title}",
            open_view=open_view,
            activate=activate,
        )
        if getattr(receipt, "ok", False):
            self._publish(
                "builtin.spectral_analysis.page_created",
                {"page_kind": PAGE_KIND_CURVE_COMPARISON, "page_id": receipt.page_id},
            )
        return receipt

    def describe_curves(self, page_id: Any = None) -> Dict[str, Any]:
        """结构化返回单曲线页或曲线比较页的全部曲线、轴信息与峰位摘要。"""
        page = self._resolve_page(page_id)
        if page is None:
            return {"ok": False, "code": "page_not_found", "message": "找不到目标曲线页。"}
        params = page_params(page)
        policy = str(params.get("x_match_policy") or "shared")
        curve_kind = canonical_kind(getattr(page, "page_kind", ""))
        try:
            if curve_kind in (PAGE_KIND_GENERIC_CURVE, PAGE_KIND_GENERIC_CURVES):
                if curve_kind == PAGE_KIND_GENERIC_CURVE:
                    context = contexts.build_generic_curve_context(page, self._data, ctx=self._ctx)
                else:
                    context = contexts.build_generic_curves_context(page, ctx=self._ctx)
                context = self._apply_page_denoise(str(page.page_id), context)
                policy = str(context.get("x_match_policy") or policy)
                axes = {key: context.get(key, "") for key in ("xlabel", "x_axis_key", "x_unit", "y_unit")}
                all_curves = [{**axes, **item} for item in context.get("curves", [context])]
            else:
                curve_kind, base_curve, overlays = self._curve_group(page)
                all_curves = [base_curve, *overlays]
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        summaries: List[Dict[str, Any]] = []
        for idx, curve in enumerate(all_curves, 1):
            x_arr = np.asarray(curve.get("x_data", ()), dtype=np.float64).reshape(-1)
            y_arr = np.asarray(curve.get("y_data", ()), dtype=np.float64).reshape(-1)
            finite = np.isfinite(x_arr) & np.isfinite(y_arr) if x_arr.size == y_arr.size else np.zeros(0, dtype=bool)
            peak = None
            x_range = None
            y_range = None
            if finite.size and np.any(finite):
                valid_idx = np.nonzero(finite)[0]
                best = valid_idx[int(np.argmax(y_arr[valid_idx]))]
                peak = {"index": int(best), "x": float(x_arr[best]), "y": float(y_arr[best])}
                x_range = [float(np.min(x_arr[valid_idx])), float(np.max(x_arr[valid_idx]))]
                y_range = [float(np.min(y_arr[valid_idx])), float(np.max(y_arr[valid_idx]))]
            summaries.append({
                "index": idx,
                "curve_id": str(curve.get("curve_id") or f"curve-{idx}"),
                "label": str(curve.get("label") or curve.get("title") or f"Curve {idx}"),
                "xlabel": str(curve.get("xlabel") or ""),
                "x_axis_key": str(curve.get("x_axis_key") or ""),
                "x_unit": str(curve.get("x_unit") or ""),
                "y_unit": str(curve.get("y_unit") or ""),
                "point_count": int(np.count_nonzero(finite)),
                "missing_count": int(x_arr.size - np.count_nonzero(finite)),
                "x_range": x_range,
                "y_range": y_range,
                "peak": peak,
            })
        return {
            "ok": True,
            "code": "ok",
            "page_id": str(getattr(page, "page_id", "") or ""),
            "page_kind": str(getattr(page, "page_kind", "") or ""),
            "curve_kind": curve_kind,
            "x_match_policy": policy,
            "curve_count": len(summaries),
            "curves": summaries,
        }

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
                context = self._apply_page_denoise(
                    str(getattr(page, "page_id", "") or ""),
                    contexts.build_curve_comparison_context(page, data=self._data, ctx=self._ctx),
                )
                source_kind = canonical_kind(
                    context.get("comparison_kind") or params.get("comparison_kind")
                )
                curves_raw = list(context.get("curves") or ())
            elif kind == PAGE_KIND_GENERIC_CURVE:
                context = self._apply_page_denoise(
                    str(getattr(page, "page_id", "") or ""),
                    contexts.build_generic_curve_context(page, self._data, ctx=self._ctx),
                )
                source_kind = kind
                curves_raw = [context]
            elif kind == PAGE_KIND_GENERIC_CURVES:
                context = self._apply_page_denoise(
                    str(getattr(page, "page_id", "") or ""),
                    contexts.build_generic_curves_context(page, ctx=self._ctx),
                )
                source_kind = canonical_kind(
                    params.get("comparison_kind")
                    or context.get("comparison_kind")
                    or kind
                )
                curves_raw = list(context.get("curves") or ())
            else:
                raise ValueError("当前页没有可用的 1D 曲线。")
            if not curves_raw:
                raise ValueError("当前页没有可用的 1D 曲线。")
            log_curves = []
            for curve in curves_raw:
                normalized = normalize_curve_snapshot(curve)
                if normalized is None:
                    continue
                log_y = log10_curve_y(normalized["y_data"])
                if not bool(np.any(np.isfinite(log_y))):
                    raise ValueError("曲线没有正值数据，无法取对数。")
                logged = copy.deepcopy(normalized)
                logged["y_data"] = log_y.astype(float).tolist()
                logged["curve_kind"] = source_kind
                if not logged.get("x_axis_key"):
                    if source_kind == PAGE_KIND_EDC or source_kind == PAGE_KIND_ENERGY_DOS:
                        logged["x_axis_key"] = "E"
                    elif source_kind == PAGE_KIND_SLICE_DOS:
                        logged["x_axis_key"] = "delay"
                log_curves.append(logged)
            if not log_curves:
                raise ValueError("当前页没有可用的 1D 曲线。")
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
            if isinstance(params.get("plugin_analysis"), Mapping):
                new_params["plugin_analysis"] = copy.deepcopy(dict(params["plugin_analysis"]))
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

    # ------------------------------------------------------------------ 外部能谱分析扩展目录
    def analysis_command(self, operation: str, **kwargs) -> Dict[str, Any]:
        """菜单、普通插件及获准的 Agent 工具共享同一受控入口。"""
        if self._closed or self.analysis_tasks is None:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "能谱组件已停用。"}
        tasks = self.analysis_tasks
        if operation == "discover_external_analyses":
            pid = kwargs.get("page_id")
            page = self._resolve_page(pid)
            if page is None:
                return {"ok": False, "code": ErrorCode.PAGE_NOT_FOUND.value, "message": "找不到分析页面。"}
            return {"ok": True, "code": "ok", "page_id": page.page_id,
                    "analyses": list(self.discover_external_analyses(page.page_id))}
        if operation in ("get_analysis_task", "cancel_analysis_task"):
            return tasks.lookup(kwargs.get("task_id"), cancel=operation == "cancel_analysis_task")
        if operation == "run_external_analysis":
            page = self._resolve_page(kwargs.get("page_id"))
            if page is None:
                return {"ok": False, "code": ErrorCode.PAGE_NOT_FOUND.value, "message": "找不到分析页面。"}
            return self.analysis_catalog.run_analysis(
                kwargs.get("analysis_id"), page.page_id, params=kwargs.get("params"),
                workspace=self._workspace, data=self._data, submit=tasks.submit,
                open_view=kwargs.get("open_view", True), activate=kwargs.get("activate", True),
            )
        if operation == "recompute_external_analysis":
            return self.analysis_catalog.recompute_analysis_page(
                kwargs.get("result_page_id"), params_override=kwargs.get("params_override"),
                mode=kwargs.get("mode", "original"), workspace=self._workspace, data=self._data,
                submit=tasks.submit,
            )
        return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "未知能谱操作。"}

    def discover_external_analyses(self, page_id: Optional[str] = None) -> tuple:
        catalog = getattr(self, "analysis_catalog", None)
        if catalog is None:
            return ()
        pid = str(page_id or "")
        if page_id is None and self._workspace is not None:
            try:
                active = self._workspace.active_page()
                pid = str(getattr(active, "page_id", "") or "")
            except Exception:
                pid = ""
        return catalog.discover_for_page(pid, workspace=self._workspace, data=self._data)

    def run_external_analysis(
        self,
        analysis_id: str,
        page_id: Optional[str] = None,
        *,
        params: Optional[Mapping[str, Any]] = None,
        open_view: bool = True,
        activate: bool = True,
    ) -> Dict[str, Any]:
        catalog = getattr(self, "analysis_catalog", None)
        if catalog is None:
            return {"ok": False, "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value, "message": "外部能谱分析目录未初始化。"}
        pid = str(page_id or "")
        if page_id is None and self._workspace is not None:
            active = self._workspace.active_page()
            pid = str(getattr(active, "page_id", "") or "")
        return catalog.run_analysis(
            analysis_id,
            pid,
            params=params,
            workspace=self._workspace,
            data=self._data,
            open_view=open_view,
            activate=activate,
        )

    def recompute_external_analysis(
        self,
        result_page_id: str,
        *,
        params_override: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        catalog = getattr(self, "analysis_catalog", None)
        if catalog is None:
            return {"ok": False, "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value, "message": "外部能谱分析目录未初始化。"}
        return catalog.recompute_analysis_page(
            result_page_id,
            params_override=params_override,
            workspace=self._workspace,
            data=self._data,
        )


__all__ = ["SpectralRuntime"]
