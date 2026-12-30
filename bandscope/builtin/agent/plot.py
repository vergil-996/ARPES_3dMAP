# -*- coding: utf-8 -*-
"""只读、可按坐标定位的科学图像渲染（数据快照 → PNG）。

等价覆盖旧 `bandscope/rendering/agent_plot.py` 的 read-only 观察图能力：
- 1D 曲线：单图绘制；
- 2D 图：带 0.1 归一化参考网格、区域标注；
- 3D 体：按 xy/xz/yz 切面与层号出面板，支持 image_id 复看、归一化区域 `[u,v]` /
  `[left,top,right,bottom]` 定位、高亮与 `zoom` 放大。

坐标一律来自 `DataSnapshot.axes` 与 `scan`；不访问任何页面私有字段，也不按
`page_kind` 业务分派。图像只在内存中生成并返回 PNG 字节，由运行时登记 `image_id`。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from io import BytesIO
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from .tools import Rejected, invalid

SPATIAL_KEYS: Tuple[str, ...] = ("X", "Y", "E")
PLANE_NORMAL = {"xy": 2, "xz": 1, "yz": 0}


def kind_value(snapshot: Any) -> str:
    kind = getattr(snapshot, "kind", "")
    return str(getattr(kind, "value", kind) or "").lower()


def axis_edges(values: Any) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size < 2 or not np.isfinite(arr).all():
        raise Rejected("invalid_plot_axis")
    mid = (arr[:-1] + arr[1:]) / 2.0
    first = arr[0] - (mid[0] - arr[0])
    last = arr[-1] + (arr[-1] - mid[-1])
    edges = np.concatenate(([first], mid, [last]))
    steps = np.diff(arr)
    if not (np.all(steps > 0) or np.all(steps < 0)):
        raise Rejected("invalid_plot_axis")
    return edges


def _normalize_role(axis: Any, fallback: str) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in SPATIAL_KEYS:
        return role
    return fallback


def snapshot_coords(snapshot: Any) -> Dict[str, np.ndarray]:
    """角色 → 物理坐标值。缺失角色用单点索引占位。"""
    coords: Dict[str, np.ndarray] = {
        key: np.asarray([0.0], dtype=np.float64) for key in SPATIAL_KEYS
    }
    kind = kind_value(snapshot)
    axes = list(getattr(snapshot, "axes", ()) or ())
    if kind == "1d" and axes:
        role = _normalize_role(axes[0], "E")
        values = np.asarray(getattr(axes[0], "values", ()), dtype=np.float64).reshape(-1)
        if values.size:
            coords[role] = values
        return coords
    if kind == "2d" and len(axes) >= 2:
        roles = (
            _normalize_role(axes[0], "X"),
            _normalize_role(axes[1], "Y"),
        )
        if roles[0] == roles[1]:
            roles = ("X", "Y")
        for role, axis in zip(roles, axes[:2]):
            values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            if values.size:
                coords[role] = values
        return coords
    for index, axis in enumerate(axes[:3]):
        fallback = SPATIAL_KEYS[index % 3]
        role = _normalize_role(axis, fallback)
        values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
        if values.size:
            coords[role] = values
    return coords


@dataclass(frozen=True)
class Panel:
    normal: int
    axes: Tuple[str, str]
    layers: Tuple[int, int]
    horizontal: Tuple[int, int]
    vertical: Tuple[int, int]
    flip: bool

    def describe(self) -> Dict[str, Any]:
        return dict(
            axes=list(self.axes),
            normal=SPATIAL_KEYS[self.normal],
            indices=list(self.layers),
            horizontal=list(self.horizontal),
            vertical=list(self.vertical),
            flipped=self.flip,
        )

    def edges(self, coords: Mapping[str, np.ndarray]) -> Tuple[np.ndarray, np.ndarray]:
        boundaries = []
        for key, (low, high) in zip(self.axes, (self.horizontal, self.vertical)):
            values = np.asarray(coords[key][low:high + 1], dtype=np.float64)
            if values.shape != (high - low + 1,) or not values.size or not np.isfinite(values).all():
                raise Rejected("invalid_plot_axis")
            edges = axis_edges(values)
            for steps in (np.diff(values), np.diff(edges)):
                if not np.isfinite(steps).all() or not (np.all(steps > 0) or np.all(steps < 0)):
                    raise Rejected("invalid_plot_axis")
            boundaries.append(edges)
        return boundaries[0], boundaries[1]

    def locate(self, coords: Mapping[str, np.ndarray], region: Sequence[float]) -> Tuple[Tuple[int, int], Tuple[int, int]]:
        ranges = []
        edges_h, edges_v = self.edges(coords)
        for dimension, (edges, limits) in enumerate(
            zip((edges_h, edges_v), (self.horizontal, self.vertical))
        ):
            positions = np.asarray(region[dimension::2], dtype=np.float64)
            if dimension == 1 and not self.flip:
                positions = 1 - positions
            fractions = (edges - edges[0]) / (edges[-1] - edges[0])
            indices = np.searchsorted(fractions[1:-1], positions, side="right") + limits[0]
            indices = np.clip(indices, limits[0], limits[1])
            ranges.append((int(indices.min()), int(indices.max())))
        return ranges[0], ranges[1]

    def zoom(self, region: Tuple[Tuple[int, int], Tuple[int, int]]) -> "Panel":
        def expand(limits: Tuple[int, int], selected: Tuple[int, int]) -> Tuple[int, int]:
            margin = max(2, (selected[1] - selected[0] + 1) // 2,
                         (limits[1] - limits[0]) // 10)
            return max(limits[0], selected[0] - margin), min(limits[1], selected[1] + margin)

        return replace(self, horizontal=expand(self.horizontal, region[0]),
                       vertical=expand(self.vertical, region[1]))


def render_figure_png(figure: Figure) -> bytes:
    """Apply the publication fallback only to non-ASCII labels in this preview."""
    from matplotlib.text import Text
    from bandscope.exporting.plugin_result_figures import FONT_FAMILY

    for artist in figure.findobj(match=Text):
        if not artist.get_text().isascii():
            artist.set_fontfamily(FONT_FAMILY)
    stream = BytesIO()
    FigureCanvasAgg(figure).print_png(stream)
    return stream.getvalue()


def _adjacent_steps(image: np.ndarray, axes: Sequence[str]) -> Dict[str, Any]:
    """Measure changes along increasing array indices, after masks and before color mapping."""
    steps = {}
    for dimension, role in enumerate(axes):
        matrix = image if dimension == 0 else image.T
        total = max(0, matrix.shape[0]-1) * matrix.shape[1]
        sampled = min(total, 2048)
        offsets = np.linspace(0, total-1, num=sampled, dtype=np.intp)
        rows, columns = np.divmod(offsets, matrix.shape[1])
        with np.errstate(invalid="ignore", over="ignore"):
            delta = matrix[rows+1, columns] - matrix[rows, columns]
        valid = delta[np.isfinite(delta)]
        steps[role] = {
            "total_pairs": total, "sampled_pairs": sampled, "valid_pairs": int(valid.size),
            "min_step": float(valid.min()) if valid.size else None,
            "max_step": float(valid.max()) if valid.size else None,
            "max_abs_step": float(np.max(np.abs(valid))) if valid.size else None,
        }
    return steps


def _guide(axes: Any) -> None:
    fractions = np.linspace(0, 1, 11)
    labels = [f"{fraction:.1f}" for fraction in fractions]
    top = axes.secondary_xaxis("top")
    right = axes.secondary_yaxis("right")
    top.set_xticks(np.linspace(*axes.get_xlim(), len(fractions)), labels)
    right.set_yticks(np.linspace(*reversed(axes.get_ylim()), len(fractions)), labels)
    for guide in (top, right):
        guide.tick_params(labelsize=8, colors="#006d85")
    for position in fractions[1:-1]:
        axes.plot([position, position], [0, 1], transform=axes.transAxes,
                  color="white", alpha=.32, linewidth=.6, linestyle=":")
        axes.plot([0, 1], [position, position], transform=axes.transAxes,
                  color="white", alpha=.32, linewidth=.6, linestyle=":")


def _curve(snapshot: Any, title: str, flip: bool) -> Tuple[bytes, Tuple[Panel, ...], Dict[str, Any]]:
    axes_list = list(getattr(snapshot, "axes", ()) or ())
    metadata = getattr(snapshot, "metadata", None)
    raw_curves = metadata.get("curves") if isinstance(metadata, Mapping) else None
    figure = Figure(figsize=(7.2, 4.6), layout="constrained")
    ax = figure.subplots()
    if isinstance(raw_curves, list) and raw_curves:
        labels: List[str] = []
        peaks: List[Dict[str, Any]] = []
        xlabel = ""
        for idx, item in enumerate(raw_curves, 1):
            if not isinstance(item, Mapping):
                continue
            cx = np.asarray(item.get("x_data") if item.get("x_data") is not None else item.get("x", []), dtype=np.float64).reshape(-1)
            cy = np.asarray(
                [np.nan if v is None else v for v in (item.get("y_data") if item.get("y_data") is not None else item.get("y", []))],
                dtype=np.float64,
            ).reshape(-1)
            if not cx.size or cx.size != cy.size:
                continue
            lbl = str(item.get("label") or item.get("title") or f"Curve {idx}")
            ax.plot(cx, cy, label=lbl)
            labels.append(lbl)
            if not xlabel and item.get("xlabel"):
                xlabel = str(item.get("xlabel"))
            finite = np.isfinite(cy) & np.isfinite(cx)
            if np.any(finite):
                valid_idx = np.nonzero(finite)[0]
                best = valid_idx[int(np.argmax(cy[valid_idx]))]
                peaks.append({"label": lbl, "index": int(best), "x": float(cx[best]), "y": float(cy[best])})
        if not labels:
            raise Rejected("empty_plot")
        if not xlabel and axes_list:
            axis_label = str(getattr(axes_list[0], "label", "") or "Coordinate")
            axis_unit = str(getattr(axes_list[0], "unit", "") or "").strip()
            xlabel = axis_label if (not axis_unit or f"({axis_unit})" in axis_label) else f"{axis_label} ({axis_unit})"
        ax.set_xlabel(xlabel or "Coordinate", parse_math=False)
        ax.set_ylabel("Intensity")
        if title:
            ax.set_title(title, parse_math=False)
        if len(labels) > 1:
            ax.legend(loc="best", fontsize=8)
        if flip:
            ax.invert_xaxis()
        return render_figure_png(figure), (), {
            "curve_count": len(labels),
            "labels": labels,
            "xlabel": xlabel or "Coordinate",
            "peaks": peaks,
            "axis_roles": [str(getattr(axes_list[0], "role", "") or "X")] if axes_list else ["X"],
        }

    y = np.asarray(getattr(snapshot, "array", np.asarray([])), dtype=np.float64).reshape(-1)
    if not y.size:
        raise Rejected("empty_plot")
    if axes_list:
        x = np.asarray(getattr(axes_list[0], "values", np.arange(y.size)), dtype=np.float64).reshape(-1)
    else:
        x = np.arange(y.size, dtype=np.float64)
    if x.size != y.size:
        raise Rejected("empty_plot")
    ax.plot(x, y, label=title or "1")
    if axes_list:
        axis_label = str(getattr(axes_list[0], "label", "") or "Coordinate")
        axis_unit = str(getattr(axes_list[0], "unit", "") or "").strip()
        x_label = axis_label if (not axis_unit or f"({axis_unit})" in axis_label) else f"{axis_label} ({axis_unit})"
    else:
        x_label = "Coordinate"
    ax.set_xlabel(x_label, parse_math=False)
    ax.set_ylabel("Intensity")
    if title:
        ax.set_title(title, parse_math=False)
    if flip:
        ax.invert_xaxis()
    finite = np.isfinite(y) & np.isfinite(x)
    peaks = []
    if np.any(finite):
        valid_idx = np.nonzero(finite)[0]
        best = valid_idx[int(np.argmax(y[valid_idx]))]
        peaks.append({"label": title or "1", "index": int(best), "x": float(x[best]), "y": float(y[best])})
    return render_figure_png(figure), (), {
        "curve_count": 1,
        "xlabel": x_label,
        "peaks": peaks,
        "axis_roles": [str(getattr(axes_list[0], "role", "") or "X")] if axes_list else ["X"],
    }


def _normalized_3d_array(snapshot: Any) -> np.ndarray:
    axes_list = list(getattr(snapshot, "axes", ()) or ())
    dims_by_role: Dict[str, int] = {}
    for index, axis in enumerate(axes_list[:3]):
        role = _normalize_role(axis, SPATIAL_KEYS[index])
        dims_by_role.setdefault(role, index)
    for index, role in enumerate(SPATIAL_KEYS):
        dims_by_role.setdefault(role, index)
    data = np.asarray(getattr(snapshot, "array", np.asarray([])), dtype=np.float64)
    if data.ndim == 4:
        frame_index = getattr(snapshot, "frame_index", None)
        index = int(frame_index) if isinstance(frame_index, int) and 0 <= frame_index < data.shape[3] else 0
        data = data[..., index]
    if data.ndim != 3:
        raise Rejected("empty_plot")
    order = [dims_by_role[role] for role in SPATIAL_KEYS]
    if sorted(order) == [0, 1, 2] and order != [0, 1, 2]:
        data = np.transpose(data, order)
    return data


def _frames(snapshot: Any, coords: Dict[str, np.ndarray], args: Mapping[str, Any], previous: Optional[Panel]) -> Tuple[Tuple[Panel, ...], list, list]:
    kind = kind_value(snapshot)
    array = np.asarray(getattr(snapshot, "array", np.asarray([])))
    if kind == "2d":
        axes_list = list(getattr(snapshot, "axes", ()) or ())
        roles = [
            _normalize_role(axes_list[0], "X") if axes_list else "X",
            _normalize_role(axes_list[1], "Y") if len(axes_list) > 1 else "Y",
        ]
        if roles[0] == roles[1]:
            roles = ["X", "Y"]
        missing = next((i for i, key in enumerate(SPATIAL_KEYS) if key not in roles), 2)
        data = np.asarray(array, dtype=np.float64)
        if data.ndim != 2:
            raise Rejected("empty_plot")
        frame = np.ascontiguousarray(data.T)
        mask = getattr(snapshot, "mask", None)
        if mask is not None:
            mask = np.ascontiguousarray(np.asarray(mask).T)
        horizontal = (0, max(0, frame.shape[0] - 1))
        vertical = (0, max(0, frame.shape[1] - 1))
        panel = Panel(missing, (roles[0], roles[1]), (0, 0), horizontal, vertical, bool(args.get("flip", False)) and missing != 2)
        return (panel,), [(frame, mask)], [panel]
    if kind != "3d":
        raise Rejected("unsupported_page_kind")
    data = _normalized_3d_array(snapshot)
    plane_name = str(args.get("plane") or "xy").lower()
    if previous is None and plane_name == "ortho":
        sizes_normalized = {role: data.shape[index] for index, role in enumerate(SPATIAL_KEYS)}
        raw_ortho = args.get("ortho_indices") if isinstance(args.get("ortho_indices"), Mapping) else {}
        panels = []
        frames = []
        for normal_idx, normal_role in ((2, "E"), (1, "Y"), (0, "X")):
            plane_roles = tuple(key for key in SPATIAL_KEYS if key != normal_role)
            hi = max(0, sizes_normalized[normal_role] - 1)
            raw_val = raw_ortho.get(normal_role)
            layer = int(raw_val) if isinstance(raw_val, int) and not isinstance(raw_val, bool) else hi // 2
            if not 0 <= layer <= hi:
                raise Rejected("invalid_value", reason="layer_out_of_range", field="ortho_indices",
                               expected=f"{normal_role} 索引 0–{hi}", executed=False)
            panel = Panel(
                normal_idx,
                plane_roles,
                (layer, layer),
                (0, max(0, sizes_normalized[plane_roles[0]] - 1)),
                (0, max(0, sizes_normalized[plane_roles[1]] - 1)),
                bool(args.get("flip", False)) and normal_idx != 2,
            )
            panels.append(panel)
            frames.append((np.asarray(np.take(data, layer, axis=normal_idx), dtype=np.float64), None))
        return tuple(panels), frames, panels

    normal = previous.normal if previous is not None else PLANE_NORMAL.get(plane_name, 2)
    normal_role = SPATIAL_KEYS[normal]
    plane_roles = [key for key in SPATIAL_KEYS if key != normal_role]
    sizes = list(data.shape)
    low, high = 0, max(0, sizes[normal] - 1)
    if previous is not None:
        indices = [previous.layers[0]]
    else:
        raw_indices = args.get("indices")
        indices = [int(item) for item in raw_indices] if isinstance(raw_indices, (list, tuple)) and raw_indices else None
        if not indices:
            count = min(high - low + 1, 6)
            indices = np.linspace(low, high, count, dtype=int).tolist()
        if min(indices) < low or max(indices) > high:
            raise Rejected("invalid_value", reason="layer_out_of_range", field="indices",
                           expected=f"{normal_role} 索引 {low}–{high}", executed=False,
                           next_action="核对当前裁剪边界，分批请求有效层。")
    sizes_normalized = {role: data.shape[index] for index, role in enumerate(SPATIAL_KEYS)}
    horizontal = (0, max(0, sizes_normalized[plane_roles[0]] - 1))
    vertical = (0, max(0, sizes_normalized[plane_roles[1]] - 1))
    panels = [
        Panel(normal, (plane_roles[0], plane_roles[1]), (int(index), int(index)),
              horizontal, vertical, bool(args.get("flip", False)) and normal != 2)
        for index in indices
    ]
    frames = []
    for panel in panels:
        index = panel.layers[0]
        frame = np.take(data, index, axis=normal)
        frame = np.asarray(frame, dtype=np.float64)
        frames.append((frame, None))
    return tuple(panels), frames, panels


def _draw_selection_overlays(
    ax: Any,
    panel: Panel,
    overlay_boxes: Optional[Sequence[Mapping[str, Any]]],
) -> List[str]:
    if not overlay_boxes:
        return []
    drawn: List[str] = []
    h_role, v_role = panel.axes
    for item in overlay_boxes:
        if not isinstance(item, Mapping):
            continue
        axes = [str(a).upper() for a in (item.get("axes") or ())]
        bounds = item.get("bounds")
        if not isinstance(bounds, (list, tuple)) or len(bounds) < len(axes) * 2:
            continue
        if h_role not in axes or v_role not in axes:
            continue
        hi = axes.index(h_role)
        vi = axes.index(v_role)
        x0, x1 = sorted((float(bounds[hi * 2]), float(bounds[hi * 2 + 1])))
        y0, y1 = sorted((float(bounds[vi * 2]), float(bounds[vi * 2 + 1])))
        is_draft = bool(item.get("draft"))
        color = "#ffaa00" if is_draft else "#00ff88"
        linestyle = "--" if is_draft else "-"
        ax.add_patch(Rectangle(
            (x0, y0), max(x1 - x0, 1e-12), max(y1 - y0, 1e-12),
            fill=False, edgecolor=color, linewidth=1.6, linestyle=linestyle,
        ))
        label = str(item.get("label") or item.get("name") or item.get("selection_id") or "")
        if label:
            tag = f"[draft] {label}" if is_draft else label
            ax.text(x0, y1, tag, color=color, fontsize=7.5, va="top", ha="left",
                    bbox={"facecolor": "black", "alpha": 0.45, "pad": 1.0, "edgecolor": "none"})
            drawn.append(tag)
    return drawn


def render_snapshot_plot(
    snapshot: Any,
    *,
    title: str = "",
    args: Optional[Mapping[str, Any]] = None,
    previous: Optional[Panel] = None,
    flip: bool = False,
    overlay_boxes: Optional[Sequence[Mapping[str, Any]]] = None,
) -> Tuple[bytes, Tuple[Panel, ...], Dict[str, Any]]:
    """Return PNG, panels for later pointing, and a small JSON receipt."""
    args = dict(args or {})
    args.setdefault("flip", flip)
    if snapshot is None:
        raise Rejected("empty_plot")
    kind = kind_value(snapshot)
    if kind == "1d":
        return _curve(snapshot, title, flip)
    if kind not in ("2d", "3d"):
        raise Rejected("unsupported_page_kind")
    coords = snapshot_coords(snapshot)
    panels, frames, panel_list = _frames(snapshot, coords, args, previous)
    selected = None
    if previous is not None:
        if not args.get("region"):
            raise invalid("region", "复看原图时提供 region")
        selected = previous.locate(coords, args["region"])
        if args.get("zoom"):
            zoomed = previous.zoom(selected)
            panels = (zoomed,)
            # 重新按面板范围裁剪图像
            kind2 = kind_value(snapshot)
            if kind2 == "3d":
                data = _normalized_3d_array(snapshot)
                # 保持 previous 层切片，仅改水平/垂直窗口
                layer = previous.layers[0]
                frame = np.take(data, layer, axis=previous.normal)
                slice_h = slice(zoomed.horizontal[0], zoomed.horizontal[1] + 1)
                slice_v = slice(zoomed.vertical[0], zoomed.vertical[1] + 1)
                frames = [(frame[slice_h, slice_v], None)]
            else:
                frame, mask = frames[0]
                slice_h = slice(zoomed.horizontal[0], zoomed.horizontal[1] + 1)
                slice_v = slice(zoomed.vertical[0], zoomed.vertical[1] + 1)
                frames = [(frame[slice_h, slice_v], None if mask is None else mask[slice_h, slice_v])]
    minimum, maximum = np.inf, -np.inf
    values_per_panel = []
    for (frame, mask), panel in zip(frames, panels):
        image = np.asarray(frame, dtype=np.float64)
        if mask is not None:
            image = np.where(mask, image, np.nan)
        finite = np.isfinite(image)
        minimum = min(minimum, float(np.min(image, where=finite, initial=np.inf)))
        maximum = max(maximum, float(np.max(image, where=finite, initial=-np.inf)))
        values_per_panel.append(image)
    if not np.isfinite(minimum):
        raise Rejected("empty_plot")
    count = len(panels)
    columns = min(3, count)
    rows = (count + columns - 1) // columns
    figure = Figure(figsize=(6.4, 5.6) if count == 1 else (4.2 * columns, 3.9 * rows),
                    layout="constrained")
    metadata: Dict[str, Any] = {
        "panels": [dict(panel.describe(), adjacent_steps=_adjacent_steps(image, panel.axes))
                   for panel, image in zip(panels, values_per_panel)],
        "adjacent_step_scope": "当前面板按网格索引递增的相邻强度差。各轴均匀抽取至多 2048 对，"
                               "仅计掩膜内且差值有限的相邻对。局部或抽样差值为零不能断言整轴不变。",
    }
    if kind == "2d" and frames:
        frame_shape = [int(size) for size in np.asarray(frames[0][0]).shape]
        source_meta = getattr(snapshot, "metadata", None)
        source_meta = dict(source_meta) if isinstance(source_meta, Mapping) else {}
        metadata["shape"] = frame_shape
        metadata["value_label"] = str(source_meta.get("value_label") or source_meta.get("ylabel") or "Intensity")
        metadata["value_unit"] = str(source_meta.get("value_unit") or source_meta.get("y_unit") or "")
    mesh = None
    for number, (panel, image) in enumerate(zip(panels, values_per_panel), 1):
        ax = figure.add_subplot(rows, columns, number)
        edges_h, edges_v = panel.edges(coords)
        if tuple(len(axis) - 1 for axis in (edges_h, edges_v)) != image.shape:
            raise Rejected("invalid_value")
        mesh = ax.pcolormesh(edges_h, edges_v, image.T, shading="flat",
                             cmap="magma", vmin=minimum, vmax=maximum)
        ax.set_xlim(edges_h[0], edges_h[-1])
        ax.set_ylim(*(edges_v[[-1, 0]] if panel.flip else edges_v[[0, -1]]))
        _guide(ax)
        axes_values = list(getattr(snapshot, "axes", ()) or ())
        label_by_role = {}
        roles = ["X", "Y", "E"]
        if kind == "2d":
            roles = [_normalize_role(axes_values[0], "X") if axes_values else "X",
                     _normalize_role(axes_values[1], "Y") if len(axes_values) > 1 else "Y"]
        for index, axis in enumerate(axes_values[:3]):
            role = roles[index % len(roles)]
            label_by_role.setdefault(role, str(getattr(axis, "label", "") or role))
        ax.set_xlabel(label_by_role.get(panel.axes[0], panel.axes[0]), parse_math=False)
        ax.set_ylabel(label_by_role.get(panel.axes[1], panel.axes[1]), parse_math=False)
        normal_role = SPATIAL_KEYS[panel.normal]
        start, stop = panel.layers
        interval = str(start) if start == stop else f"{start}:{stop}"
        ax.set_title(f"#{number}   {normal_role} index {interval}")
        if selected is not None:
            metadata.update(_highlight(ax, panel, coords, selected, image))
        if overlay_boxes:
            drawn = _draw_selection_overlays(ax, panel, overlay_boxes)
            if drawn:
                prev_drawn = list(metadata.get("overlaid_selections") or [])
                for tag in drawn:
                    if tag not in prev_drawn:
                        prev_drawn.append(tag)
                metadata["overlaid_selections"] = prev_drawn
                metadata["overlay_count"] = len(prev_drawn)
    if mesh is not None:
        figure.colorbar(mesh, ax=figure.axes, shrink=0.82, label="Intensity")
    return render_figure_png(figure), panels, metadata


def _highlight(ax: Any, panel: Panel, coords: Mapping[str, np.ndarray],
               selected: Tuple[Tuple[int, int], Tuple[int, int]], image: np.ndarray) -> Dict[str, Any]:
    slices = []
    bounds = []
    corners = []
    for key, (low, high), (start, _stop), values in zip(
        panel.axes, selected, (panel.horizontal, panel.vertical),
        (coords[panel.axes[0]], coords[panel.axes[1]]),
    ):
        bounds.extend(sorted((float(values[low]), float(values[high]))))
        corners.append((float(values[low]), float(values[high])))
        slices.append((low - start, high - start + 1))
    (left, right), (bottom, top) = corners
    if all(low == high for low, high in selected):
        ax.plot(corners[0][0], corners[1][0], marker="+", color="cyan",
                markersize=20, markeredgewidth=2)
    else:
        ax.add_patch(Rectangle((left, bottom), right - left, top - bottom,
                               fill=False, edgecolor="cyan", linewidth=2))
    h_slice = slice(max(0, slices[0][0]), max(0, slices[0][1]))
    v_slice = slice(max(0, slices[1][0]), max(0, slices[1][1]))
    samples = image[h_slice, v_slice]
    finite = samples[np.isfinite(samples)]
    return {
        "region": {
            "axes": list(panel.axes),
            "indices": [list(selected[0]), list(selected[1])],
            "bounds": bounds,
            "valid": int(finite.size),
            "total": float(finite.sum(dtype=np.float64)) if finite.size else None,
            "mean": float(finite.mean(dtype=np.float64)) if finite.size else None,
        }
    }


__all__ = ["Panel", "render_snapshot_plot", "snapshot_coords", "kind_value", "axis_edges", "SPATIAL_KEYS", "PLANE_NORMAL"]
