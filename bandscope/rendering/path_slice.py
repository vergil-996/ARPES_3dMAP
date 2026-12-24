"""Matplotlib rendering for per-segment E–k path slices."""
from __future__ import annotations

from typing import Dict, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib import colormaps
from matplotlib.cm import ScalarMappable
from matplotlib.colors import ListedColormap, Normalize

import bandscope.ui.theme as theme
from bandscope.core.display_style import normalize_display_smoothing, smoothing_2d_params
from bandscope.core.path_slice import PathSegmentStyle, PathSliceModel
from bandscope.processing import display_transfer
from bandscope.processing.path_slice import PathSample
from bandscope.rendering.render_core import VisualEngine


def segment_level_info(values, style: PathSegmentStyle, *, locked_range=None) -> Dict[str, float]:
    data_range = locked_range or display_transfer.finite_minmax(values) or (0.0, 1.0)
    return display_transfer.level_info(
        data_range, style.levels,
        colormap_range=(style.colormap_start, style.colormap_end),
    )


def _mapped_colors(info, intensity_map: str, count: int = 256) -> np.ndarray:
    positions = np.linspace(0.0, 1.0, count)
    mapped = display_transfer.mapped_positions(info, positions)
    ramp = display_transfer.OPACITY_MAPS.get(
        str(intensity_map), display_transfer.OPACITY_MAPS["linear"]
    )
    colors = np.interp(mapped, np.linspace(0.0, 1.0, len(ramp)), ramp)
    return display_transfer.colormap_positions(info, colors)


def display_cmap(cmap, info, intensity_map: str) -> ListedColormap:
    base = colormaps.get_cmap(cmap) if isinstance(cmap, str) else cmap
    colors = base(_mapped_colors(info, intensity_map))
    return ListedColormap(colors, name=f"{getattr(base, 'name', 'path')}-mapped")


def segment_rgba(
    values,
    style: PathSegmentStyle,
    cmap,
    *,
    locked_range=None,
) -> Tuple[np.ndarray, Dict[str, float]]:
    source = np.asarray(values, dtype=np.float64)
    info = segment_level_info(source, style, locked_range=locked_range)
    normalized = display_transfer.normalized_color_samples(source, info)
    positions = display_transfer.mapped_positions(info, normalized)
    ramp = display_transfer.OPACITY_MAPS.get(
        str(style.intensity_map), display_transfer.OPACITY_MAPS["linear"]
    )
    mapped = np.interp(positions, np.linspace(0.0, 1.0, len(ramp)), ramp)
    mapped = display_transfer.colormap_positions(info, mapped)
    base = colormaps.get_cmap(cmap) if isinstance(cmap, str) else cmap
    rgba = base(mapped)
    rgba[~np.isfinite(source)] = (0.0, 0.0, 0.0, 0.0)
    return rgba, info


def axis_edges(values: Sequence[float]) -> np.ndarray:
    coordinates = np.asarray(values, dtype=np.float64).reshape(-1)
    if coordinates.size == 1:
        step = max(abs(float(coordinates[0])) * 0.01, 0.5)
        return np.asarray([coordinates[0] - step, coordinates[0] + step])
    edges = np.empty(coordinates.size + 1, dtype=np.float64)
    edges[1:-1] = (coordinates[:-1] + coordinates[1:]) / 2.0
    edges[0] = coordinates[0] + (coordinates[0] - edges[1])
    edges[-1] = coordinates[-1] + (coordinates[-1] - edges[-2])
    return edges


def full_viewport(sample: PathSample) -> Tuple[float, float]:
    if sample.k.size == 1:
        edges = axis_edges(sample.k)
        return float(edges[0]), float(edges[-1])
    return float(sample.k[0]), float(sample.k[-1])


def clamp_viewport(viewport, sample: PathSample) -> Tuple[float, float]:
    full_low, full_high = full_viewport(sample)
    span = full_high - full_low
    if span <= 0:
        return full_low, full_high
    if viewport is None:
        return full_low, full_high
    low, high = sorted((float(viewport[0]), float(viewport[1])))
    width = min(high - low, span)
    if width <= 0:
        return full_viewport(sample)
    low = float(np.clip(low, full_low, full_high - width))
    return low, low + width


def recommended_viewport(sample: PathSample, width_px: float, height_px: float) -> Tuple[float, float]:
    full_low, full_high = full_viewport(sample)
    total = full_high - full_low
    if sample.k.size < 2 or total <= 0:
        return full_low, full_high
    spacing = float(np.median(np.abs(np.diff(sample.k))))
    energy_rows = max(1, sample.energy.size - 1)
    aspect = max(float(width_px), 1.0) / max(float(height_px), 1.0)
    visible_columns = max(12.0, aspect * energy_rows)
    width = min(total, spacing * visible_columns)
    return full_low, full_low + width


def viewport_for_segment(sample: PathSample, index: int, viewport) -> Tuple[float, float]:
    current = clamp_viewport(viewport, sample)
    if not 0 <= index < len(sample.segments):
        return current
    segment = sample.segments[index]
    width = current[1] - current[0]
    if segment.start_k >= current[0] and segment.end_k <= current[1]:
        return current
    center = (segment.start_k + segment.end_k) / 2.0
    return clamp_viewport((center - width / 2.0, center + width / 2.0), sample)


def matching_colorbar(model: PathSliceModel, sample: PathSample, locked_range=None):
    selected = [index for index in model.selected if 0 <= index < len(sample.segments)]
    if not selected:
        return None
    reference = None
    for index in selected:
        item = sample.segments[index]
        style = model.segments[index]
        info = segment_level_info(item.intensity, style, locked_range=locked_range)
        signature = (style.intensity_map, tuple(round(float(info[key]), 12) for key in (
            "black_value", "gray_value", "white_value", "gamma_power",
            "colormap_start", "colormap_end",
        )))
        if reference is None:
            reference = (signature, info, style)
        elif signature != reference[0]:
            return None
    return reference[1:]


def clear_path_artists(ax) -> None:
    for artist in getattr(ax, "_path_slice_artists", ()):
        if getattr(artist, "axes", None) is not ax:
            continue
        try:
            artist.remove()
        except (ValueError, AttributeError):
            pass
    ax._path_slice_artists = []


def stitch_path_segments_rgba(segments: Sequence[Mapping[str, object]]) -> Tuple[np.ndarray, np.ndarray]:
    """把各段 ``(k, rgba)`` 拼接为连续无接缝的整张 RGBA 与累计 k 坐标。

    输入每段的 ``rgba`` 形状为 ``(nE, nk, 4)``；非首段若首列是全透明的重复共享节点
    （由分段 ``pcolormesh`` 口径置 ``alpha=0``），自动跳过该列，避免整图插值时
    在段交界处渗入黑缝/透明缝。
    """
    k_parts = []
    rgba_parts = []
    for index, segment in enumerate(segments):
        k_seg = np.asarray(segment["k"], dtype=np.float64).reshape(-1)
        rgba_seg = np.asarray(segment["rgba"], dtype=np.float64)
        if k_seg.size == 0 or rgba_seg.ndim != 3 or rgba_seg.shape[1] != k_seg.size:
            continue
        if index > 0 and k_seg.size > 1:
            first_col_transparent = bool(np.all(rgba_seg[:, 0, 3] <= 0.0))
            prev_k_end = float(k_parts[-1][-1]) if k_parts else None
            if first_col_transparent or (
                prev_k_end is not None and abs(float(k_seg[0]) - prev_k_end) <= 1e-9
            ):
                k_seg = k_seg[1:]
                rgba_seg = rgba_seg[:, 1:, :]
        if k_seg.size == 0:
            continue
        k_parts.append(k_seg)
        rgba_parts.append(rgba_seg)
    if not k_parts:
        return np.zeros((0,), dtype=np.float64), np.zeros((0, 0, 4), dtype=np.float64)
    return np.concatenate(k_parts, axis=0), np.concatenate(rgba_parts, axis=1)


def is_uniform_axis(values: Sequence[float], *, rtol: float = 1e-4, atol: float = 1e-7) -> bool:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size <= 2:
        return True
    diffs = np.diff(arr)
    if not np.all(np.isfinite(diffs)):
        return False
    return bool(np.allclose(diffs, diffs[0], rtol=rtol, atol=atol))


def resample_rgba_to_uniform_grid(
    rgba: np.ndarray,
    k_values: Sequence[float],
    energy_values: Sequence[float],
) -> np.ndarray:
    """把非均匀轴上的 ``(nE, nk, 4)`` RGBA 线性重采样到同尺寸均匀网格，供 ``imshow`` 使用。"""
    source = np.asarray(rgba, dtype=np.float64)
    k_arr = np.asarray(k_values, dtype=np.float64).reshape(-1)
    e_arr = np.asarray(energy_values, dtype=np.float64).reshape(-1)
    ny, nx = source.shape[:2]
    if ny == 0 or nx == 0:
        return source
    if k_arr.size == nx and nx > 1 and not is_uniform_axis(k_arr):
        k_target = np.linspace(float(k_arr[0]), float(k_arr[-1]), nx)
        k_order = np.argsort(k_arr)
        k_sorted = k_arr[k_order]
        out_k = np.empty_like(source)
        for row in range(ny):
            for ch in range(4):
                out_k[row, :, ch] = np.interp(k_target, k_sorted, source[row, k_order, ch])
        source = out_k
    if e_arr.size == ny and ny > 1 and not is_uniform_axis(e_arr):
        e_target = np.linspace(float(e_arr[0]), float(e_arr[-1]), ny)
        e_order = np.argsort(e_arr)
        e_sorted = e_arr[e_order]
        out_e = np.empty_like(source)
        for col in range(nx):
            for ch in range(4):
                out_e[:, col, ch] = np.interp(e_target, e_sorted, source[e_order, col, ch])
        source = out_e
    return np.clip(source, 0.0, 1.0)


def render_path_slice(
    ax,
    canvas,
    sample: PathSample,
    model: PathSliceModel,
    *,
    cmap="magma",
    title="",
    viewport=None,
    display_e_flip=False,
    locked_range=None,
    energy_label="E",
    smoothing="off",
) -> Dict[str, object]:
    VisualEngine.clear_2d_colorbar(ax)
    VisualEngine._last_data_range = display_transfer.finite_minmax(sample.intensity)
    clear_path_artists(ax)
    ax.clear()
    ax._path_slice_artists = []
    ax._arpes_image = None
    ax.set_facecolor(theme.CANVAS_BG)
    for spine in ax.spines.values():
        spine.set_color(theme.BORDER_HEX)
    ax.tick_params(colors=theme.TEXT_2, labelsize=9)
    ax.set_title(
        str(title or model.path_name()), color=theme.TEXT_1, fontsize=11, pad=12,
        fontfamily=theme.MPL_FONT_FAMILIES,
    )
    VisualEngine.reset_2d_axis_labels(ax)
    ax.set_xlabel(
        sample.calibration.label, color=theme.TEXT_1,
        labelpad=22 if model.show_labels else 8, fontfamily=theme.MPL_FONT_FAMILIES,
    )
    ax.set_ylabel(str(energy_label), color=theme.TEXT_1, fontfamily=theme.MPL_FONT_FAMILIES)

    energy = np.asarray(sample.energy, dtype=np.float64)
    descending = energy.size > 1 and energy[0] > energy[-1]
    resolved_smoothing = normalize_display_smoothing(smoothing)
    segment_payloads = []
    for item in sample.segments:
        values = np.asarray(item.intensity, dtype=np.float64)
        k = np.linspace(item.start_k, item.end_k, values.shape[0])
        if descending:
            values = np.flip(values, axis=1)
        rgba, _ = segment_rgba(values, model.segments[item.index], cmap, locked_range=locked_range)
        if item.index and rgba.shape[0]:
            rgba[0, :, 3] = 0.0
        segment_payloads.append({"k": k, "rgba": np.transpose(rgba, (1, 0, 2))})
    viewport = clamp_viewport(viewport, sample)
    y_edges = axis_edges(energy)
    y_low, y_high = sorted((float(y_edges[0]), float(y_edges[-1])))
    if resolved_smoothing == "off":
        for seg in segment_payloads:
            image = ax.pcolormesh(
                axis_edges(seg["k"]),
                axis_edges(energy),
                seg["rgba"],
                shading="auto",
                rasterized=True,
            )
            ax._path_slice_artists.append(image)
    else:
        stitched_k, stitched_rgba = stitch_path_segments_rgba(segment_payloads)
        if stitched_k.size and stitched_rgba.size:
            e_sorted = energy[::-1] if descending else energy
            if not is_uniform_axis(stitched_k) or not is_uniform_axis(e_sorted):
                stitched_rgba = resample_rgba_to_uniform_grid(stitched_rgba, stitched_k, e_sorted)
            k_edges = axis_edges(stitched_k)
            interpolation, resample = smoothing_2d_params(resolved_smoothing)
            image = ax.imshow(
                stitched_rgba,
                extent=(float(k_edges[0]), float(k_edges[-1]), y_low, y_high),
                origin="lower",
                aspect="auto",
                interpolation=interpolation,
                resample=resample,
            )
            ax._path_slice_artists.append(image)

    ax.set_xlim(*viewport)
    ax.set_ylim(y_high, y_low) if display_e_flip else ax.set_ylim(y_low, y_high)
    ax.set_xticks([])
    if model.show_guides:
        for position in sample.node_k:
            line = ax.axvline(
                float(position), color=theme.TEXT_2, linestyle=(0, (4, 4)),
                linewidth=0.8, alpha=0.72, zorder=5,
            )
            ax._path_slice_artists.append(line)
    if model.show_labels:
        transform = ax.get_xaxis_transform()
        for position, node in zip(sample.node_k, model.nodes):
            label = ax.text(
                float(position), -0.035, node.label, transform=transform,
                ha="center", va="top", color=theme.TEXT_1, fontsize=9,
                fontfamily=theme.MPL_FONT_FAMILIES, clip_on=False, zorder=6,
            )
            ax._path_slice_artists.append(label)

    try:
        ax.figure.subplots_adjust(left=0.13, right=0.92, top=0.88, bottom=0.22)
    except Exception:
        pass
    colorbar_state = matching_colorbar(model, sample, locked_range)
    if colorbar_state is not None:
        info, style = colorbar_state
        image = ScalarMappable(
            norm=Normalize(vmin=info["black_value"], vmax=info["white_value"]),
            cmap=display_cmap(cmap, info, style.intensity_map),
        )
        ax.set_position(VisualEngine._2d_image_position(ax))
        colorbar_ax = ax.inset_axes([
            1.0 + VisualEngine.COLORBAR_INSET_PAD,
            0.0,
            VisualEngine.COLORBAR_INSET_WIDTH,
            1.0,
        ])
        colorbar_ax._arpes_colorbar_axis = True
        colorbar = ax.figure.colorbar(image, cax=colorbar_ax)
        VisualEngine._configure_2d_colorbar(colorbar, info)
        if len(model.selected) == 1:
            colorbar.set_label(
                f"{VisualEngine.COLORBAR_TITLE} · {model.segment_name(model.selected[0])}",
                color=theme.TEXT_1,
            )
        ax._arpes_colorbar = colorbar
        ax._arpes_colorbar_ax = colorbar_ax
    canvas.draw_idle()
    return {
        "viewport": viewport,
        "colorbar": colorbar_state is not None,
        "full_viewport": full_viewport(sample),
    }
