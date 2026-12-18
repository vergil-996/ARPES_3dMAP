# -*- coding: utf-8 -*-
"""轴积分页的数据导出（G5-024）：在 core.export 服务层按页型恢复 1.x 载荷。

覆盖 builtin:axis_integral 与 builtin:axis_integral_crop：
- 格式：npz / mat / txt / csv（2D 矩阵经 tabular_export 网格写出）
- 载荷键：sample、integrated_axis/range/center、坐标键（kx/ky/E）、crop_range、
  时间/扫描元数据与 scope 元数据。
"""
from __future__ import annotations

import io
import os
import re
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import DataKind
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload

AXIS_INTEGRAL_KINDS = ("builtin:axis_integral", "builtin:axis_integral_crop", "axis_integral", "axis_integral_crop")
DATA_FORMATS = ("npz", "mat", "txt", "csv")
_AXIS_ROLES = ("X", "Y", "E")


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _kind(page: Any) -> str:
    return str(getattr(page, "page_kind", "") or "")


def handles(page: Any, format_id: str) -> bool:
    if _kind(page) not in AXIS_INTEGRAL_KINDS:
        return False
    return str(format_id or "").strip().lower() in DATA_FORMATS


def supported_formats(page: Any) -> Tuple[str, ...]:
    if _kind(page) not in AXIS_INTEGRAL_KINDS:
        return ()
    return DATA_FORMATS


def _safe_component(text: Any, fallback: str = "data") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\s]+', "_", str(text or "").strip()).strip("._")
    return cleaned or fallback


def _source_coords(data_service: Any, page: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {
        "X": None, "Y": None, "E": None, "delay": None,
        "scan_type": None, "scan_name": None, "scan_unit": None,
    }
    if data_service is None:
        return result
    try:
        snapshot = data_service.capture_view_data(
            page_id=str(getattr(page, "page_id", "") or ""), scope="source_raw"
        )
    except Exception:
        return result
    for axis in tuple(getattr(snapshot, "axes", ()) or ()):
        role = str(getattr(axis, "role", "") or "").strip().upper()
        if role in ("X", "Y", "E"):
            try:
                result[role] = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1).copy()
            except Exception:
                pass
    scan = getattr(snapshot, "scan", None)
    if scan is not None:
        try:
            values = np.asarray(getattr(scan, "values", ()), dtype=np.float64).reshape(-1)
            if values.size:
                result["delay"] = values.copy()
        except Exception:
            pass
        result["scan_type"] = str(getattr(scan, "scan_type", "") or "") or None
        result["scan_name"] = str(getattr(scan, "label", "") or "") or None
        result["scan_unit"] = str(getattr(scan, "unit", "") or "") or None
    return result


def _source_stem(workspace: Any, page: Any) -> str:
    source_id = str(getattr(page, "source_id", "") or "")
    if workspace is not None:
        try:
            for source in tuple(workspace.list_sources() or ()):
                if str(getattr(source, "source_id", "") or "") == source_id:
                    path = str(getattr(source, "file_path", "") or "")
                    if path:
                        return _safe_component(os.path.splitext(os.path.basename(path))[0])
                    name = str(getattr(source, "display_name", "") or "")
                    if name:
                        return _safe_component(name)
        except Exception:
            pass
    return _safe_component(source_id or "data")


def _fmt_number(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "0"
    return f"{number:.4g}".replace("-", "m").replace("+", "")


def _axis_tag(axis_index: int) -> str:
    return {0: "x", 1: "y", 2: "z"}.get(int(axis_index), "x")


def _time_metadata(metadata: Mapping[str, Any], params: Mapping[str, Any], source: Mapping[str, Any]) -> Dict[str, Any]:
    delay = source.get("delay")
    if delay is None or np.asarray(delay).size == 0:
        return {}
    delay = np.asarray(delay, dtype=np.float64).reshape(-1)
    low = 0
    up = 0
    time_range = metadata.get("time_range")
    if isinstance(time_range, (list, tuple)) and len(time_range) == 2:
        try:
            low, up = sorted((int(time_range[0]), int(time_range[1])))
        except (TypeError, ValueError):
            low = up = 0
    elif isinstance(params.get("time_range"), (list, tuple)) and len(params.get("time_range")) == 2:
        try:
            low, up = sorted((int(params["time_range"][0]), int(params["time_range"][1])))
        except (TypeError, ValueError):
            low = up = 0
    elif isinstance(params.get("time_interval"), Mapping):
        try:
            from bandscope.core.axis_interval import AxisInterval

            interval = AxisInterval.from_dict(dict(params["time_interval"]), default_axis_key="delay")
            if interval is not None:
                a, b = interval.to_indices(delay)
                low, up = sorted((int(a), int(b)))
        except Exception:
            low = up = 0
    elif metadata.get("frame_index") is not None or params.get("frame_index") is not None:
        try:
            frame = metadata.get("frame_index")
            if frame is None:
                frame = params.get("frame_index")
            low = up = int(frame)
        except (TypeError, ValueError):
            low = up = 0
    low = max(0, min(int(delay.size) - 1, low))
    up = max(low, min(int(delay.size) - 1, up))
    scan_type = source.get("scan_type")
    if scan_type and str(scan_type).strip().lower() != "time":
        return {
            "scan_coordinates": delay.copy(),
            "scan_type": np.asarray([str(scan_type)]),
            "scan_name": np.asarray([str(source.get("scan_name") or scan_type)]),
            "scan_unit": np.asarray([str(source.get("scan_unit") or "")]),
            "scan_range": np.asarray(sorted((float(delay[low]), float(delay[up]))), dtype=np.float64),
            "scan_indices": np.asarray([low, up], dtype=np.int32),
        }
    return {
        "source_t_indices": np.asarray([low, up], dtype=np.int32),
        "source_t_range": np.asarray([float(delay[low]), float(delay[up])], dtype=np.float32),
    }


def _scope_metadata(params: Mapping[str, Any]) -> Dict[str, Any]:
    scope = params.get("source_scope_metadata")
    if isinstance(scope, Mapping) and scope:
        result = {}
        for key, value in scope.items():
            if value is None:
                continue
            if isinstance(value, (str, bytes)):
                text = value.decode("utf-8", "replace") if isinstance(value, bytes) else value
                result[str(key)] = np.asarray([text])
            else:
                result[str(key)] = np.asarray(value)
        if result:
            return result
    return {
        "data_scope_id": np.asarray(["full"]),
        "data_scope_label": np.asarray(["完整数据"]),
    }


def _model_for(page: Any, data_service: Any, provider: Any) -> Tuple[Any, Dict[str, Any]]:
    snapshot = provider.compute_render_model(page, data_service, None)
    page_id = str(getattr(page, "page_id", "") or "")
    summaries = getattr(provider, "summaries", None)
    summary: Dict[str, Any] = {}
    if isinstance(summaries, Mapping):
        summary = dict(summaries.get(page_id) or {})
    if not summary and isinstance(getattr(snapshot, "metadata", None), Mapping):
        meta = dict(snapshot.metadata)
        summary = {
            "axis_index": int(meta.get("axis_index", 0) or 0),
            "low": int(meta.get("low", 0) or 0),
            "up": int(meta.get("up", 0) or 0),
            "mid": int(meta.get("mid", 0) or 0),
            "crop_rect": None,
        }
    return snapshot, summary


def _payload_dict(page: Any, data_service: Any, workspace: Any, provider: Any) -> Tuple[Dict[str, Any], str, str]:
    snapshot, summary = _model_for(page, data_service, provider)
    if snapshot is None or getattr(snapshot, "kind", None) is not DataKind.MAP_2D:
        raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "轴积分页没有可导出的二维结果快照。")
    params = _page_params(page)
    metadata = dict(getattr(snapshot, "metadata", None) or {})
    source = _source_coords(data_service, page)
    is_crop = _kind(page) in ("builtin:axis_integral_crop", "axis_integral_crop")
    axis_index = int(summary.get("axis_index", metadata.get("axis_index", params.get("axis_index", 0))) or 0)
    axis_index = max(0, min(2, axis_index))
    low = int(summary.get("low", metadata.get("low", params.get("low", 0))) or 0)
    up = int(summary.get("up", metadata.get("up", params.get("up", 0))) or 0)
    mid = int(summary.get("mid", metadata.get("mid", params.get("mid", round((low + up) / 2)))) or 0)
    axis_role = _AXIS_ROLES[axis_index]
    axis_values = source.get(axis_role)
    if axis_values is not None and np.asarray(axis_values).size:
        axis_array = np.asarray(axis_values, dtype=np.float64).reshape(-1)
        axis_len = int(axis_array.size)
        low = max(0, min(axis_len - 1, min(low, up)))
        up = max(low, min(axis_len - 1, max(low, up)))
        mid = max(low, min(up, mid))
        integrated_range = np.asarray(
            [float(axis_array[low]), float(axis_array[up])], dtype=np.float32
        )
        integrated_center = np.asarray([float(axis_array[mid])], dtype=np.float32)
    else:
        integrated_range = np.asarray([float(low), float(up)], dtype=np.float32)
        integrated_center = np.asarray([float(mid)], dtype=np.float32)
    image = np.asarray(snapshot.array, dtype=np.float64)
    sample = np.ascontiguousarray(image.T, dtype=np.float32)
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    x_axis = axes[0] if len(axes) >= 1 else None
    y_axis = axes[1] if len(axes) >= 2 else None
    x_values = np.asarray(getattr(x_axis, "values", np.arange(sample.shape[0])), dtype=np.float64).reshape(-1)
    y_values = np.asarray(getattr(y_axis, "values", np.arange(sample.shape[1])), dtype=np.float64).reshape(-1)
    if x_values.size != sample.shape[0]:
        x_values = np.arange(sample.shape[0], dtype=np.float64)
    if y_values.size != sample.shape[1]:
        y_values = np.arange(sample.shape[1], dtype=np.float64)
    remaining_roles = tuple(summary.get("remaining_roles") or ())
    if len(remaining_roles) != 2:
        x_role = str(getattr(x_axis, "role", "") or ("Y" if axis_index == 0 else "X")).upper()
        y_role = str(getattr(y_axis, "role", "") or ("E" if axis_index in (0, 1) else "Y")).upper()
        remaining_roles = (x_role, y_role)
    x_role, y_role = remaining_roles[0], remaining_roles[1]
    role_keys = {"X": "kx", "Y": "ky", "E": "E"}
    payload: Dict[str, Any] = {
        "sample": sample,
        "integrated_axis": np.asarray([axis_role]),
        "integrated_range": integrated_range,
        "integrated_center": integrated_center,
    }
    stem = _source_stem(workspace, page)
    if is_crop:
        rect = summary.get("crop_rect")
        if not isinstance(rect, (list, tuple)) or len(rect) != 4:
            crop_param = params.get("crop_rect")
            if isinstance(crop_param, Mapping):
                rect = (
                    int(crop_param.get("x_low", 0)), int(crop_param.get("x_up", sample.shape[0] - 1)),
                    int(crop_param.get("y_low", 0)), int(crop_param.get("y_up", sample.shape[1] - 1)),
                )
            else:
                rect = (0, int(sample.shape[0]) - 1, 0, int(sample.shape[1]) - 1)
        try:
            x_low, x_up, y_low, y_up = (int(value) for value in rect)
        except (TypeError, ValueError):
            x_low, x_up, y_low, y_up = 0, int(sample.shape[0]) - 1, 0, int(sample.shape[1]) - 1
        full_x = source.get(x_role)
        full_y = source.get(y_role)
        if full_x is not None and np.asarray(full_x).size:
            full_x = np.asarray(full_x, dtype=np.float64).reshape(-1)
            x_low = max(0, min(int(full_x.size) - 1, x_low))
            x_up = max(x_low, min(int(full_x.size) - 1, x_up))
            crop_x = [float(full_x[x_low]), float(full_x[x_up])]
        else:
            crop_x = [float(x_values[0]), float(x_values[-1])] if x_values.size else [0.0, 0.0]
        if full_y is not None and np.asarray(full_y).size:
            full_y = np.asarray(full_y, dtype=np.float64).reshape(-1)
            y_low = max(0, min(int(full_y.size) - 1, y_low))
            y_up = max(y_low, min(int(full_y.size) - 1, y_up))
            crop_y = [float(full_y[y_low]), float(full_y[y_up])]
        else:
            crop_y = [float(y_values[0]), float(y_values[-1])] if y_values.size else [0.0, 0.0]
        payload["crop_range"] = np.asarray(crop_x + crop_y, dtype=np.float32)
        if y_role == "E":
            payload["k"] = x_values.astype(np.float32)
            payload["E"] = y_values.astype(np.float32)
        else:
            payload[role_keys.get(x_role, "x")] = x_values.astype(np.float32)
            payload[role_keys.get(y_role, "y")] = y_values.astype(np.float32)
        x_label = "k" if y_role == "E" else role_keys.get(x_role, "x")
        y_label = role_keys.get(y_role, "y")
        default_name = _safe_component(
            f"{axis_role}_integral_crop_{x_label}_{x_low}_{x_up}_{y_label}_{y_low}_{y_up}_{stem}"
        )
        title = "Save cropped axis-integral result"
    else:
        payload[role_keys.get(x_role, "x")] = x_values.astype(np.float32)
        payload[role_keys.get(y_role, "y")] = y_values.astype(np.float32)
        default_name = _safe_component(
            f"{_fmt_number(integrated_range[0])}_{_fmt_number(integrated_range[1])}_"
            f"{_fmt_number(integrated_center[0])}_{_axis_tag(axis_index)}_{stem}"
        )
        title = "Save axis-integral result"
    payload.update(_time_metadata(metadata, params, source))
    payload.update(_scope_metadata(params))
    return payload, title, default_name


def dialog_info(
    page: Any, workspace: Any, provider: Any, data_service: Any = None
) -> Optional[Dict[str, Any]]:
    if _kind(page) not in AXIS_INTEGRAL_KINDS:
        return None
    try:
        _payload, title, default_name = _payload_dict(page, data_service, workspace, provider)
        return {"title": title, "default_name": default_name, "allow_tabular": True}
    except Exception:
        is_crop = _kind(page) in ("builtin:axis_integral_crop", "axis_integral_crop")
        return {
            "title": "Save cropped axis-integral result" if is_crop else "Save axis-integral result",
            "default_name": "axis_integral_crop.mat" if is_crop else "axis_integral.mat",
            "allow_tabular": True,
        }


def _encode(payload: Mapping[str, Any], fmt: str, suggested_name: str) -> ExportPayload:
    fmt = str(fmt or "").strip().lower()
    if fmt == "npz":
        buffer = io.BytesIO()
        np.savez(buffer, **{str(key): np.asarray(value) for key, value in payload.items()})
        return ExportPayload(
            format_id="npz",
            suggested_filename=suggested_name,
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )
    if fmt == "mat":
        from scipy.io import savemat

        buffer = io.BytesIO()
        savemat(buffer, {str(key): np.asarray(value) for key, value in payload.items()})
        return ExportPayload(
            format_id="mat",
            suggested_filename=suggested_name,
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )
    if fmt in ("csv", "txt"):
        import tempfile

        from bandscope.exporting import tabular_export

        with tempfile.TemporaryDirectory(prefix="bandscope-axis-export-") as folder:
            path = os.path.join(folder, "table." + fmt)
            tabular_export.save_dict_to_path(path, dict(payload))
            with open(path, encoding="utf-8", newline="") as handle:
                text = handle.read()
        return ExportPayload(
            format_id=fmt,
            suggested_filename=suggested_name,
            mime_type="text/csv" if fmt == "csv" else "text/plain",
            text=text,
        )
    raise ContractError(ErrorCode.UNSUPPORTED_FORMAT, f"不支持的导出格式：{fmt!r}")


def build_payload(
    page: Any, format_id: str, data_service: Any, workspace: Any, provider: Any
) -> Optional[ExportPayload]:
    if _kind(page) not in AXIS_INTEGRAL_KINDS:
        return None
    fmt = str(format_id or "").strip().lower()
    if fmt not in DATA_FORMATS:
        return None
    payload, _title, default_name = _payload_dict(page, data_service, workspace, provider)
    stem, ext = os.path.splitext(default_name)
    suggested = f"{stem}.{fmt}" if ext else f"{default_name}.{fmt}"
    return _encode(payload, fmt, suggested)


__all__ = [
    "AXIS_INTEGRAL_KINDS",
    "DATA_FORMATS",
    "build_payload",
    "dialog_info",
    "handles",
    "supported_formats",
]
