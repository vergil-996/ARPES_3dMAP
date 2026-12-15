"""Read-only, coordinate-addressable scientific images for the assistant."""
from __future__ import annotations

from dataclasses import dataclass, replace
from io import BytesIO

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.patches import Rectangle

from bandscope.agent.tools import Rejected, invalid
from bandscope.core.crop_model import SPATIAL_KEYS
from bandscope.processing.edc_operation import spatial_source_from_context
from bandscope.rendering.path_slice import axis_edges


@dataclass(frozen=True)
class Panel:
    normal: int
    layers: tuple[int, int]
    horizontal: tuple[int, int]
    vertical: tuple[int, int]
    flip: bool

    @property
    def axes(self):
        return tuple(key for index, key in enumerate(SPATIAL_KEYS) if index != self.normal)

    def describe(self):
        return dict(axes=self.axes, normal=SPATIAL_KEYS[self.normal], indices=self.layers,
                    horizontal=self.horizontal, vertical=self.vertical, flipped=self.flip)

    def edges(self, coords):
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
        return boundaries

    def locate(self, coords, region):
        ranges = []
        for dimension, (edges, limits) in enumerate(zip(self.edges(coords), (self.horizontal, self.vertical))):
            positions = np.asarray(region[dimension::2])
            if dimension == 1 and not self.flip:
                positions = 1 - positions
            fractions = (edges - edges[0]) / (edges[-1] - edges[0])
            indices = np.searchsorted(fractions[1:-1], positions, side="right") + limits[0]
            ranges.append((int(indices.min()), int(indices.max())))
        return tuple(ranges)

    def zoom(self, region):
        def expand(limits, selected):
            margin = max(2, (selected[1] - selected[0] + 1) // 2,
                         (limits[1] - limits[0]) // 10)
            return max(limits[0], selected[0] - margin), min(limits[1], selected[1] + margin)

        return replace(self, horizontal=expand(self.horizontal, region[0]),
                       vertical=expand(self.vertical, region[1]))


def _save(figure):
    stream = BytesIO()
    FigureCanvasAgg(figure).print_png(stream)
    return stream.getvalue()


def _curve(context, page, flip):
    curves = [context] if context["view"] == "1d" else context["curves"]
    if not 1 <= len(curves) <= 12:
        raise Rejected("plot_limit")
    figure = Figure(figsize=(7.2, 4.6), layout="constrained")
    axes = figure.subplots()
    for number, curve in enumerate(curves, 1):
        axes.plot(curve["x_data"], curve["y_data"], label=str(number))
    if len(curves) > 1:
        axes.legend()
    key = context.get("x_axis_key") or curves[0].get("x_axis_key")
    axes.set_xlabel(page["axes"].get(key, {}).get("label", "Coordinate"), parse_math=False)
    axes.set_ylabel("Intensity")
    if key == "E" and flip:
        axes.invert_xaxis()
    return _save(figure), (), {"curve_count": len(curves)}


def _maps(context, args, previous, flip):
    coords = context["coords"]
    if context["view"] == "3d":
        data, _, bounds, mask = spatial_source_from_context(context, coords, None)
        normal = previous.normal if previous else {"xy": 2, "xz": 1, "yz": 0}[args.get("plane", "xy")]
        limits = list(zip(bounds[::2], bounds[1::2]))
        low, high = limits.pop(normal)
        indices = args.get("indices")
        if previous:
            indices = [previous.layers[0]]
        if not indices:
            indices = np.linspace(low, high, min(high - low + 1, 6), dtype=int).tolist()
        if min(indices) < low or max(indices) > high:
            raise Rejected("invalid_value", reason="layer_out_of_range", field="indices",
                           expected=f"{SPATIAL_KEYS[normal]} 索引 {low}–{high}", executed=False,
                           next_action="核对当前裁剪边界，分批请求有效层。")
        panels = [Panel(normal, (index, index), *limits, flip and normal != 2) for index in indices]
        planes = np.moveaxis(np.asarray(data), normal, 0)
        masks = None if mask is None else np.moveaxis(mask, normal, 0)
        frames = [(planes[index-low], None if masks is None else masks[index-low]) for index in indices]
    else:
        if "indices" in args or "plane" in args:
            raise invalid("plane", "二维切片请省略 plane 和 indices")
        info = context["slice_info"]
        normal = int(info["axis"])
        layers = tuple(map(int, info["range"])) if "range" in info else (int(info["index"]),) * 2
        data = np.asarray(context["data"])
        rect = context.get("plot_logical_bounds") or {}
        limits = [(int(rect.get(key + "_low", 0)), int(rect.get(key + "_up", size - 1)))
                  for key, size in zip(("x", "y"), data.shape)]
        panels = [Panel(normal, layers, *limits, flip and normal != 2)]
        mask = context.get("spatial_valid_mask", context.get("valid_mask"))
        canvas = context.get("canvas_mask")
        if canvas is not None:
            mask = canvas if mask is None else mask & canvas
        frames = [(data, mask)]

    selected = None
    if previous:
        if previous.layers != panels[0].layers or previous.flip != panels[0].flip:
            raise Rejected("stale_target", reason="image_expired", field="image_id",
                           executed=False, requires_user=False,
                           next_action="原图面板与当前页面版本不匹配：请重新调用 describe_page 核对原页，"
                                       "并按新的 image_id 重新取图，只重试该步骤。")
        selected = previous.locate(coords, args["region"])
        panels = [previous.zoom(selected) if args.get("zoom") else previous]
    images = []
    for panel, (frame, mask) in zip(panels, frames):
        slices = []
        for (start, stop), (lower, upper) in zip((panel.horizontal, panel.vertical), limits):
            if not lower <= start <= stop <= upper:
                raise Rejected("stale_target", reason="image_expired", field="image_id",
                               executed=False, requires_user=False,
                               next_action="原图面板范围与当前坐标不匹配：请重新调用 describe_page 核对原页，"
                                           "并按新的 image_id 重新取图，只重试该步骤。")
            slices.append(slice(start - lower, stop - lower + 1))
        values = frame[tuple(slices)]
        if values.size * len(panels) > 3_000_000:
            raise Rejected("plot_limit")
        if mask is not None:
            values = np.where(mask[tuple(slices)], values, np.nan)
        images.append(values)
    return panels, images, selected


def _highlight(axes, panel, edges, selected, coords, values):
    corners, bounds, slices = [], [], []
    for key, axis, (low, high), (start, _) in zip(
            panel.axes, edges, selected, (panel.horizontal, panel.vertical)):
        corners.append((axis[low - start], axis[high - start + 1]))
        bounds.extend(sorted((float(coords[key][low]), float(coords[key][high]))))
        slices.append(slice(low - start, high - start + 1))
    (left, right), (bottom, top) = corners
    if all(low == high for low, high in selected):
        axes.plot(coords[panel.axes[0]][selected[0][0]], coords[panel.axes[1]][selected[1][0]],
                  marker="+", color="cyan", markersize=20, markeredgewidth=2)
    else:
        axes.add_patch(Rectangle((left, bottom), right - left, top - bottom,
                                 fill=False, edgecolor="cyan", linewidth=2))
    samples = values[tuple(slices)]
    finite = samples[np.isfinite(samples)]
    return dict(axes=panel.axes, indices=selected, bounds=bounds, valid=int(finite.size),
                total=float(finite.sum(dtype=np.float64)) if finite.size else None,
                mean=float(finite.mean(dtype=np.float64)) if finite.size else None)


def _guide(axes):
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


def render_plot(context, page, args, previous=None, *, flip=False):
    """Return PNG, geometry for subsequent pointing, and a small JSON receipt."""
    if not context or context.get("crop_empty"):
        raise Rejected("empty_plot")
    if context["view"] in ("1d", "1d_comparison"):
        if args.keys() & {"indices", "plane", "region"}:
            raise invalid("plane", "一维曲线请省略 plane、indices 和 region")
        return _curve(context, page, flip)
    if context["view"] not in ("2d", "3d"):
        raise Rejected("unsupported_page_kind")
    panels, images, selected = _maps(context, args, previous, flip)
    coords = context["coords"]
    values = np.concatenate([image[np.isfinite(image)] for image in images])
    if not values.size:
        raise Rejected("empty_plot")
    minimum, maximum = float(values.min()), float(values.max())
    count = len(panels)
    columns = min(3, count)
    rows = (count + columns - 1) // columns
    figure = Figure(figsize=(6.4, 5.6) if count == 1 else (4.2 * columns, 3.9 * rows),
                    layout="constrained")
    metadata = {"panels": [panel.describe() for panel in panels]}
    for number, (panel, image) in enumerate(zip(panels, images), 1):
        axes = figure.add_subplot(rows, columns, number)
        edges = panel.edges(coords)
        if tuple(len(axis) - 1 for axis in edges) != image.shape:
            raise Rejected("invalid_value")
        horizontal, vertical = edges
        mesh = axes.pcolormesh(horizontal, vertical, image.T, shading="flat",
                               cmap="magma", vmin=minimum, vmax=maximum)
        axes.set_xlim(horizontal[0], horizontal[-1])
        axes.set_ylim(*(vertical[[-1, 0]] if panel.flip else vertical[[0, -1]]))
        _guide(axes)
        axes.set_xlabel(page["axes"][panel.axes[0]]["label"], parse_math=False)
        axes.set_ylabel(page["axes"][panel.axes[1]]["label"], parse_math=False)
        normal = SPATIAL_KEYS[panel.normal]
        start, stop = panel.layers
        interval = str(start) if start == stop else f"{start}:{stop}"
        axes.set_title(f"#{number}   {normal} index {interval}")
        for index, candidate in enumerate(context.get("candidate_marks", ()), 1):
            location = tuple(candidate["coordinates"][key] for key in panel.axes)
            axes.plot(*location, "o", markerfacecolor="none", markeredgecolor="cyan", markersize=12)
            axes.annotate(str(index), location, xytext=(6, 5), textcoords="offset points", color="cyan")
        if selected:
            metadata["region"] = _highlight(axes, panel, edges, selected, coords, image)
    figure.colorbar(mesh, ax=figure.axes, shrink=0.82, label="Intensity")
    return _save(figure), tuple(panels), metadata
