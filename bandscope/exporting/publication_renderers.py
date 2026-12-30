# -*- coding: utf-8 -*-
"""图片导出：独立渲染器与共用布局引擎。

原则（plan v2 §5/§6）：

- 不复用活动 Figure/Axes/Plotter，不修改全局 rcParams/theme；每个产物由
  独立 Figure(Agg) 或独立 off-screen Plotter 生成。
- 色阶映射与主视图完全一致：复用 render_core 的 leveled-cmap / opacity
  纯函数，但色阶范围用 ``compute_level_info`` 纯函数计算，绝不触碰
  ``VisualEngine._last_data_range / _locked_data_range`` 类级共享状态。
- 固定物理画布（mm → inch → dpi 像素），两遍布局：先按样式边距排版，
  再实测文字外接框，必要时只增大边距防止裁切，不使用 tight bbox。
- 3D 体渲染为栅格，文字/坐标/色条由 matplotlib 矢量排版；VTK 世界坐标
  经 renderer.WorldToDisplay 投影后叠加轴线/刻度，不拉伸体渲染。
"""
from __future__ import annotations

import math
import os
import threading
import time
from contextlib import contextmanager
from itertools import permutations
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import matplotlib

# 不调用 matplotlib.use()；按需使用 Figure/Agg，不经过 pyplot 全局状态。
from matplotlib import colormaps
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.cm import ScalarMappable
from matplotlib.colors import Colormap, Normalize
from matplotlib.figure import Figure
from matplotlib.patches import Circle, FancyArrowPatch, PathPatch
from matplotlib.textpath import TextPath
from matplotlib.ticker import MaxNLocator, ScalarFormatter
from matplotlib.transforms import Affine2D
import numpy as np

from bandscope.rendering.render_core import VisualEngine, VolumeRenderSession, set_volume_rotation
from bandscope.rendering.rotation_grid import rotation_grid
from bandscope.rendering.path_slice import axis_edges, display_cmap
from bandscope.exporting.publication_text import figure_snapshot, label as figure_label, resolve_language
from bandscope.exporting.publication_models import (
    DRAGGABLE_TEXT_IDS,
    PUB_CURVE_PALETTE,
    PUB_LINESTYLES,
    TITLE_GAP_DEFAULT_MM,
    resolve_axis_labels,
    publication_font_family,
)

RENDER_LOCK = threading.RLock()

MM_PER_INCH = 25.4
LAYOUT_DPI = 150  # 排版按固定物理字形度量，输出 DPI 只决定栅格分辨率。


def _font_style_params(style, overrides):
    from matplotlib.font_manager import fontManager
    installed = {font.name for font in fontManager.ttflist}
    params = dict(style.params)
    params["font_family"] = [
        name for name in publication_font_family(params, overrides)
        if name in installed or name == "sans-serif"
    ]
    return params


class RenderError(Exception):
    """导出渲染失败（调用方负责给出用户可读提示，不静默回退抓屏）。"""


# ---------------------------------------------------------------------------
# 色阶（纯函数版本，不写 VisualEngine 类状态）
# ---------------------------------------------------------------------------


def compute_level_info(
    data,
    levels_params: Sequence[float],
    include_zero: bool = False,
    locked_range: Optional[Tuple[float, float]] = None,
    style=None,
    resolved_range: Optional[Tuple[float, float]] = None,
) -> Dict[str, float]:
    """与 VisualEngine._level_info 数值一致，但不读写任何类级共享状态。"""
    if style is not None or resolved_range is not None:
        from bandscope.core.display_style import is_independent, legacy_display_style
        from bandscope.processing.display_transfer import display_level_info, level_info

        selected = legacy_display_style(levels_params) if style is None else style
        if resolved_range is None or is_independent(selected):
            return display_level_info(
                data, selected, locked_range=locked_range, include_zero=include_zero,
            )
        return level_info(
            resolved_range, selected["levels"],
            colormap_range=selected.get("colormap_range", (0.0, 1.0)),
        )
    black, gamma, white = (float(v) for v in levels_params)
    if locked_range is not None:
        d_min, d_max = float(locked_range[0]), float(locked_range[1])
    else:
        source = np.asarray(data)
        if source.size == 0:
            d_min, d_max = 0.0, 1.0
        else:
            try:
                d_min, d_max = float(np.nanmin(source)), float(np.nanmax(source))
            except (TypeError, ValueError):
                d_min, d_max = 0.0, 1.0
            if not np.isfinite(d_min) or not np.isfinite(d_max):
                finite = source[np.isfinite(source)]
                if finite.size == 0:
                    d_min, d_max = 0.0, 1.0
                else:
                    d_min, d_max = float(np.min(finite)), float(np.max(finite))
        if include_zero:
            d_min = min(d_min, 0.0)
            d_max = max(d_max, 0.0)

    span = d_max - d_min
    if span <= 0:
        span = 1.0
        d_max = d_min + span

    black_pos = float(np.clip(black / 100.0, 0.0, 1.0))
    white_pos = float(np.clip(white / 100.0, 0.0, 1.0))
    if white_pos <= black_pos:
        white_pos = min(1.0, black_pos + 0.01)
    if white_pos <= black_pos:
        black_pos = max(0.0, white_pos - 0.01)

    gamma_power = float(np.power(10, (50 - gamma) / 50.0))
    gamma_power = max(gamma_power, 1e-6)
    gray_pos = black_pos + (white_pos - black_pos) * np.power(0.5, 1.0 / gamma_power)

    return {
        "data_min": d_min,
        "data_max": d_max,
        "span": span,
        "black_pos": black_pos,
        "gray_pos": float(gray_pos),
        "white_pos": white_pos,
        "black_value": d_min + black_pos * span,
        "gray_value": d_min + float(gray_pos) * span,
        "white_value": d_min + white_pos * span,
        "gamma_power": gamma_power,
    }


def actual_data_range(data) -> Tuple[float, float]:
    """冻结数据的实际范围（用于色条截断端点判断）。"""
    source = np.asarray(data)
    if source.size == 0:
        return 0.0, 1.0
    finite = source[np.isfinite(source)]
    if finite.size == 0:
        return 0.0, 1.0
    return float(np.min(finite)), float(np.max(finite))


def build_display_cmap(cmap, level_info: Mapping[str, float]) -> Colormap:
    return VisualEngine._leveled_cmap(cmap, level_info)


def mapped_opacity_values(opac_mode: str, level_info: Mapping[str, float]) -> List[float]:
    values = VolumeRenderSession.OPACITY_MAPS.get(
        str(opac_mode), VolumeRenderSession.OPACITY_MAPS["linear"]
    )
    return VisualEngine._mapped_opacity(values, level_info)


# ---------------------------------------------------------------------------
# 刻度与数值格式化
# ---------------------------------------------------------------------------


def nice_ticks(vmin: float, vmax: float, target: int) -> np.ndarray:
    """[vmin, vmax] 内约 target 个好读刻度；常量数据返回单一有效值。"""
    vmin, vmax = float(vmin), float(vmax)
    if not np.isfinite(vmin) or not np.isfinite(vmax):
        return np.asarray([])
    if vmax < vmin:
        vmin, vmax = vmax, vmin
    if vmax - vmin <= 1e-12 * max(1.0, abs(vmin), abs(vmax)):
        return np.asarray([vmin])
    locator = MaxNLocator(
        nbins=max(1, int(target) - 1),
        steps=[1, 2, 2.5, 5, 10],
        min_n_ticks=2,
    )
    ticks = np.asarray(locator.tick_values(vmin, vmax), dtype=np.float64)
    eps = (vmax - vmin) * 1e-9
    return ticks[(ticks >= vmin - eps) & (ticks <= vmax + eps)]


def _strip_negative_zero(text: str) -> str:
    return "0" if text in ("-0", "−0") else text


def format_tick_labels(ticks: Sequence[float], vmin: float, vmax: float):
    """返回 (labels, offset_text)。公共科学计数指数只出现一次（offset text）。"""
    ticks = [float(t) for t in ticks]
    if not ticks:
        return [], ""
    formatter = ScalarFormatter(useMathText=False)
    formatter.set_powerlimits((-3, 4))
    formatter.create_dummy_axis()
    formatter.axis.set_data_interval(float(vmin), float(vmax))
    formatter.axis.set_view_interval(float(vmin), float(vmax))
    formatter.set_locs(ticks)
    labels = [_strip_negative_zero(formatter(t)) for t in ticks]
    try:
        offset = formatter.get_offset() or ""
    except Exception:
        offset = ""
    return labels, offset


def _apply_formatter(axis, ticks: np.ndarray, lo: float, hi: float) -> None:
    axis.set_major_locator(matplotlib.ticker.FixedLocator(ticks))
    # ScalarFormatter owns get_offset(); Axis.draw() otherwise erases manually
    # assigned exponents when FixedFormatter.get_offset() returns an empty string.
    formatter = ScalarFormatter(useMathText=False)
    formatter.set_powerlimits((-3, 4))
    axis.set_major_formatter(formatter)
    axis.get_offset_text().set_visible(True)


# ---------------------------------------------------------------------------
# 布局引擎
# ---------------------------------------------------------------------------


def _mm(value: float) -> float:
    return float(value) / MM_PER_INCH


def _new_figure(
    width_mm: float, height_mm: float, dpi: int, transparent: bool = False
) -> Figure:
    fig = Figure(
        figsize=(_mm(width_mm), _mm(height_mm)),
        dpi=int(dpi),
        facecolor="none" if transparent else "white",
    )
    FigureCanvasAgg(fig)
    return fig


def _fraction_rect(rect_mm, width_mm, height_mm):
    x0, y0, x1, y1 = rect_mm
    return [x0 / width_mm, y0 / height_mm, (x1 - x0) / width_mm, (y1 - y0) / height_mm]


def _compute_rects(
    width_mm: float,
    height_mm: float,
    margins_mm: Mapping[str, float],
    colorbar: Optional[Mapping[str, Any]],
) -> Tuple[List[float], Optional[List[float]]]:
    """按边距与色条位置计算主图与色条矩形（mm 坐标，左下角原点）。"""
    ml, mr = margins_mm["left"], margins_mm["right"]
    mb, mt = margins_mm["bottom"], margins_mm["top"]
    main = [ml, mb, width_mm - mr, height_mm - mt]
    if colorbar is None:
        return main, None
    thickness = float(colorbar["thickness_mm"])
    gap = float(colorbar["gap_mm"])
    position = colorbar["position"]
    # 色带沿长轴的长度比例（1.0 = 占满可用跨度），缩短时在主图跨度内居中
    frac = max(0.0, min(1.0, float(colorbar.get("length_frac", 1.0))))
    # 用户指定的色带中心（画布 % → mm）；缺省时按边距自动定位
    cx_pct = colorbar.get("center_x_pct")
    cy_pct = colorbar.get("center_y_pct")
    cx_mm = None if cx_pct is None else float(cx_pct) / 100.0 * width_mm
    cy_mm = None if cy_pct is None else float(cy_pct) / 100.0 * height_mm
    if position in ("right", "left"):
        full_h = height_mm - mt - mb
        bar_h = full_h * frac
        cy = mb + full_h / 2.0 if cy_mm is None else cy_mm
        # 色带始终完整落在画布内
        cy = min(max(cy, bar_h / 2.0), height_mm - bar_h / 2.0)
        if cx_mm is None:
            cx = (width_mm - mr - thickness / 2.0) if position == "right" else (ml + thickness / 2.0)
        else:
            cx = min(max(cx_mm, thickness / 2.0), width_mm - thickness / 2.0)
        cbar = [cx - thickness / 2.0, cy - bar_h / 2.0,
                cx + thickness / 2.0, cy + bar_h / 2.0]
        # 手动中心只移动色条；主图区仍按该 side 的自动位置预留空间。
        if position == "right":
            main[2] = width_mm - mr - thickness - gap
        else:
            main[0] = ml + thickness + gap
    elif position in ("top", "bottom"):
        if cy_mm is None:
            cy = (height_mm - mt - thickness / 2.0) if position == "top" else (mb + thickness / 2.0)
        else:
            cy = min(max(cy_mm, thickness / 2.0), height_mm - thickness / 2.0)
        cbar = [0.0, cy - thickness / 2.0, 0.0, cy + thickness / 2.0]
        if position == "top":
            main[3] = height_mm - mt - thickness - gap
        else:
            main[1] = mb + thickness + gap
        bar_width = (main[2] - main[0]) * 0.62 * frac
        cx = (main[0] + main[2]) / 2.0 if cx_mm is None else cx_mm
        cx = min(max(cx, bar_width / 2.0), width_mm - bar_width / 2.0)
        cbar[0], cbar[2] = cx - bar_width / 2.0, cx + bar_width / 2.0
    else:
        return main, None
    if main[2] - main[0] < 10.0 or main[3] - main[1] < 10.0:
        raise RenderError("画布尺寸过小，无法容纳所选样式的边距与色条。")
    return main, cbar


def _annotation_artists(ax):
    artists = []
    # set_axis_off() 和 Axis.set_visible(False) 并不逐个隐藏子 Text。
    # 这些未绘制的默认刻度随像素范围/DPI变化，不能参与实际注记的留白测量。
    if ax.axison:
        for axis in (ax.xaxis, ax.yaxis):
            if axis.get_visible():
                artists.extend(axis.get_ticklabels())
                artists.append(axis.label)
                artists.append(axis.get_offset_text())
    artists.append(ax.title)
    legend = ax.get_legend()
    if legend is not None:
        artists.append(legend)
    artists.extend(ax.texts)
    return artists


@contextmanager
def _layout_renderer(fig):
    original_dpi = fig.get_dpi()
    try:
        if original_dpi != LAYOUT_DPI:
            fig.set_dpi(LAYOUT_DPI)
        fig.canvas.draw()
        yield fig.canvas.get_renderer()
    finally:
        if original_dpi != LAYOUT_DPI:
            fig.set_dpi(original_dpi)


def _measure_overflow(fig, axes_list) -> Dict[str, float]:
    """测量注释艺术家超出当前坐标框的部分（figure 分数坐标）。"""
    overflow = {"left": 0.0, "right": 0.0, "bottom": 0.0, "top": 0.0}
    with _layout_renderer(fig) as renderer:
        for ax in axes_list:
            bbox = ax.get_position()
            for artist in _annotation_artists(ax):
                if artist is None or not artist.get_visible():
                    continue
                try:
                    extent = artist.get_window_extent(renderer)
                except (RuntimeError, ValueError):
                    continue
                if extent.width <= 0 or extent.height <= 0:
                    continue
                corners = fig.transFigure.inverted().transform(
                    [(extent.x0, extent.y0), (extent.x1, extent.y1)]
                )
                x0, y0 = corners[0]
                x1, y1 = corners[1]
                overflow["left"] = max(overflow["left"], bbox.x0 - x0)
                overflow["right"] = max(overflow["right"], x1 - bbox.x1)
                overflow["bottom"] = max(overflow["bottom"], bbox.y0 - y0)
                overflow["top"] = max(overflow["top"], y1 - bbox.y1)
    return overflow


def _fit_layout(
    fig,
    ax,
    cbar_ax,
    width_mm,
    height_mm,
    margins_mm: Dict[str, float],
    colorbar_layout: Optional[Mapping[str, Any]],
    pad_mm: float = 1.2,
    iterations: int = 2,
    title_plan: Optional[Mapping[str, Any]] = None,
):
    """两遍布局：先按样式边距排版，再按实测文字外接框只增不减地调整。

    返回 (margins, overflow)：overflow 为最终布局下各侧注释超出内容区的
    实测比例（figure 分数），供 place_title 把标题排在注释之外。
    """
    axes_list = [ax] + ([cbar_ax] if cbar_ax is not None else [])
    # 边距增长上限：极端长文本不能无限侵占数据区（双侧各 40%，保证主区 ≥10mm）
    max_lr = width_mm * 0.40
    max_tb = height_mm * 0.40
    for _ in range(max(1, int(iterations))):
        main_rect, cbar_rect = _compute_rects(width_mm, height_mm, margins_mm, colorbar_layout)
        ax.set_position(_fraction_rect(main_rect, width_mm, height_mm))
        if cbar_ax is not None and cbar_rect is not None:
            cbar_ax.set_position(_fraction_rect(cbar_rect, width_mm, height_mm))
        overflow = _measure_overflow(fig, axes_list)
        changed = False
        for side, key in (("left", "left"), ("right", "right"), ("bottom", "bottom"), ("top", "top")):
            # overflow 是 figure 分数；换算为 mm
            over_mm = overflow[side] * (width_mm if side in ("left", "right") else height_mm)
            need = over_mm + pad_mm
            if title_plan is not None and side == title_plan["side"]:
                # 标题排在注释之外，并在边上留出距离与标题带
                need = max(need, title_margin_need_mm(title_plan, over_mm))
            # 夹在上限内：极端长文本宁可略微出血也不触发画布过小错误
            cap = max_lr if side in ("left", "right") else max_tb
            need = min(need, cap)
            if need > margins_mm[key] + 1e-6:
                margins_mm[key] = need
                changed = True
        if not changed:
            break
    main_rect, cbar_rect = _compute_rects(width_mm, height_mm, margins_mm, colorbar_layout)
    ax.set_position(_fraction_rect(main_rect, width_mm, height_mm))
    if cbar_ax is not None and cbar_rect is not None:
        cbar_ax.set_position(_fraction_rect(cbar_rect, width_mm, height_mm))
    # 实测即绘制：_measure_overflow 内部会 draw 一次
    overflow = _measure_overflow(fig, axes_list)
    return margins_mm, overflow


def _style_axes_frame(ax, style_params: Mapping[str, Any], overrides: Mapping[str, Any], family: str):
    ink = style_params.get("ink_color", "#000000")
    lw = float(style_params.get("axes_linewidth", 0.6))
    frame_mode = overrides.get("frame_mode", style_params.get("frame_mode", "open"))
    if family == "2d":
        frame_mode = overrides.get("frame_mode", style_params.get("frame_mode", "box"))
    for name, spine in ax.spines.items():
        visible = frame_mode == "box" or name in ("left", "bottom")
        spine.set_visible(visible)
        spine.set_color(ink)
        spine.set_linewidth(lw)
    direction = style_params.get("tick_direction", "out")
    tick_color = ink
    if family == "2d":
        direction = overrides.get("tick_direction", direction)
        tick_color = overrides.get("tick_color", ink)
    ax.tick_params(
        axis="both",
        which="major",
        direction=direction,
        length=float(style_params.get("tick_length", 2.0)),
        width=float(style_params.get("tick_width", 0.6)),
        color=tick_color,
        labelcolor=ink,
        labelsize=float(style_params.get("tick_label_size", 6.0)),
        labelfontfamily=style_params.get("font_family", "DejaVu Sans"),
    )
    for axis in (ax.xaxis, ax.yaxis):
        axis.get_offset_text().set_fontfamily(style_params.get("font_family", "DejaVu Sans"))
        axis.get_offset_text().set_fontsize(float(style_params.get("tick_label_size", 6.0)))
        axis.get_offset_text().set_color(ink)
    ax.grid(False)


def _style_axis_labels(ax, style_params, xlabel, ylabel):
    ink = style_params.get("ink_color", "#000000")
    family = style_params.get("font_family", "DejaVu Sans")
    ax.set_xlabel(
        xlabel, fontsize=float(style_params.get("axis_label_size", 7.0)),
        color=ink, fontfamily=family, labelpad=2.0,
    )
    ax.set_ylabel(
        ylabel, fontsize=float(style_params.get("axis_label_size", 7.0)),
        color=ink, fontfamily=family, labelpad=2.0,
    )
    ax.xaxis.label.set_gid("publication-xlabel")
    ax.yaxis.label.set_gid("publication-ylabel")


def _add_panel_label(ax, overrides, style_params):
    text = str(overrides.get("panel_label") or "").strip()
    if not text:
        return
    ax.text(
        -0.16, 1.03, text,
        transform=ax.transAxes,
        fontsize=float(style_params.get("panel_label_size", 8.0)),
        fontweight="bold",
        fontfamily=style_params.get("font_family", "DejaVu Sans"),
        color=style_params.get("ink_color", "#000000"),
        ha="left", va="bottom",
        clip_on=False,
    )


# ---------------------------------------------------------------------------
# 标题（画布级文字：自动命名 / 位置 / 对齐 / 距离）
# ---------------------------------------------------------------------------

# 标题带与画布边缘之间保留的最小空白（毫米）
_TITLE_EDGE_INSET_MM = 0.6


def _resolve_title(snapshot, overrides) -> Optional[str]:
    """解析图片上要显示的标题。

    - 关闭显示（show_title=False）→ 无标题；
    - 显式给出 title_text（含空串）→ 用用户命名的文字，空串即不显示标题；
    - 缺省 → 回退到快照自动标题（切片/积分/结果类型），没有则无标题。
    """
    if not overrides.get("show_title", True):
        return None
    if "title_text" in overrides:
        return str(overrides.get("title_text") or "").strip() or None
    return str(snapshot.payload.get("title") or "").strip() or None


def _wrap_title(text: str, width_mm: float) -> str:
    """长标题换行而不是裁掉或无限撑大边距；无空格的极端串也强制断行。"""
    import textwrap

    wrapped = "\n".join(
        textwrap.wrap(
            str(text), width=max(20, int(width_mm * 0.45)),
            break_long_words=True, break_on_hyphens=False,
        )
    )
    return wrapped or str(text)


def _title_band_mm(wrapped: str, style_params) -> float:
    """标题文字带高度估算（毫米）：行数 × 字号 × 行距。"""
    lines = str(wrapped).count("\n") + 1
    return lines * float(style_params.get("title_size", 7.0)) * 1.3 / 72.0 * MM_PER_INCH


def _title_side(overrides) -> str:
    return "bottom" if overrides.get("title_position", "top") == "bottom" else "top"


def _title_gap_mm(overrides) -> float:
    try:
        return max(0.0, float(overrides.get("title_gap_mm", TITLE_GAP_DEFAULT_MM)))
    except (TypeError, ValueError):
        return TITLE_GAP_DEFAULT_MM


def plan_title(snapshot, overrides, style_params, width_mm) -> Optional[Dict[str, Any]]:
    """标题排版计划：字形与位置参数，供布局引擎预留边距、供绘制时定位。

    标题是画布级文字，_measure_overflow 测不到它，所以边距必须由
    _fit_layout / _fit_layout_3d 按本计划显式叠加在注释之外。
    """
    title = _resolve_title(snapshot, overrides)
    if not title:
        return None
    wrapped = _wrap_title(title, width_mm)
    return {
        "text": wrapped,
        "side": _title_side(overrides),
        "gap_mm": _title_gap_mm(overrides),
        "band_mm": _title_band_mm(wrapped, style_params),
        "align": overrides.get("title_align", "center"),
        "fontsize": float(style_params.get("title_size", 7.0)),
        "color": style_params.get("ink_color", "#000000"),
        "fontfamily": style_params.get("font_family", "DejaVu Sans"),
    }


def title_margin_need_mm(plan: Optional[Mapping[str, Any]], over_mm: float) -> float:
    """标题所在边需要的边距：注释外接框 + 距离 + 标题带 + 贴边留白。"""
    if plan is None:
        return 0.0
    return float(over_mm) + plan["gap_mm"] + plan["band_mm"] + _TITLE_EDGE_INSET_MM


def place_title(fig, plan, width_mm, height_mm, margins, colorbar_layout,
                overflow) -> None:
    """排版后把标题画到画布上（位置/对齐/距离来自 plan）。

    与坐标框在水平方向对齐（左/中/右）；垂直方向排在注释（刻度、轴名、
    图例、顶/底色条）之外 gap 处——注释外接框由 _measure_overflow 实测，
    所以标题不会压住轴名或色条。位置最后夹在画布内：即使标题带被上限
    截断或色条被手动拖到画布边缘，标题也不会出血。
    """
    if plan is None:
        return
    main, _cbar = _compute_rects(width_mm, height_mm, margins, colorbar_layout)
    side = plan["side"]
    over_mm = float(overflow.get(side, 0.0)) * height_mm
    band = float(plan["band_mm"])
    gap = float(plan["gap_mm"])
    if side == "top":
        y_mm = (height_mm - margins["top"]) + over_mm + gap
        y_mm = min(y_mm, height_mm - _TITLE_EDGE_INSET_MM - band)
        va = "bottom"
    else:
        y_mm = margins["bottom"] - over_mm - gap
        y_mm = max(y_mm, _TITLE_EDGE_INSET_MM + band)
        va = "top"
    align = plan["align"]
    if align == "left":
        x_mm, ha = main[0], "left"
    elif align == "right":
        x_mm, ha = main[2], "right"
    else:
        x_mm, ha = (main[0] + main[2]) / 2.0, "center"
    title = fig.text(
        x_mm / width_mm, y_mm / height_mm, plan["text"],
        ha=ha, va=va,
        fontsize=float(plan["fontsize"]),
        color=plan["color"],
        fontfamily=plan["fontfamily"],
    )
    title.set_gid("publication-title")


def _draggable_text_artists(fig):
    result = {}
    artists = list(fig.texts)
    for ax in fig.axes:
        artists.extend(ax.texts)
        artists.extend((ax.xaxis.label, ax.yaxis.label))
    for artist in artists:
        gid = str(artist.get_gid() or "")
        if not gid.startswith("publication-"):
            continue
        name = gid[len("publication-"):]
        if name in DRAGGABLE_TEXT_IDS and artist.get_visible() and artist.get_text().strip():
            result[name] = artist
    return result


def _copy_text_to_figure(fig, artist):
    display = artist.get_transform().transform(artist.get_position())
    x, y = fig.transFigure.inverted().transform(display)
    copied = fig.text(
        x, y, artist.get_text(),
        fontproperties=artist.get_fontproperties(),
        color=artist.get_color(), alpha=artist.get_alpha(),
        ha=artist.get_ha(), va=artist.get_va(),
        rotation=artist.get_rotation(), rotation_mode=artist.get_rotation_mode(),
        linespacing=getattr(artist, "_linespacing", 1.2), zorder=artist.get_zorder(),
        clip_on=False,
    )
    copied.set_gid(artist.get_gid())
    return copied


def apply_manual_annotation_positions(fig, overrides):
    """把手动标题位置应用到最终排版，不改变自动布局和科学内容。"""
    if not any(
        key in overrides
        for name in DRAGGABLE_TEXT_IDS
        for key in (f"{name}_cx", f"{name}_cy")
    ):
        return
    fig.canvas.draw()
    manual = []
    for name, artist in _draggable_text_artists(fig).items():
        cx_key, cy_key = f"{name}_cx", f"{name}_cy"
        if cx_key not in overrides or cy_key not in overrides:
            continue
        try:
            center = (float(overrides[cx_key]) / 100., float(overrides[cy_key]) / 100.)
        except (TypeError, ValueError):
            continue
        copied = _copy_text_to_figure(fig, artist)
        artist.set_visible(False)
        copied.set_position(center)
        copied.set_ha("center")
        copied.set_va("center")
        manual.append(copied)
    if not manual:
        return
    fig.canvas.draw()
    canvas = fig.bbox
    for artist in manual:
        box = artist.get_window_extent()
        dx = dy = 0.0
        if box.x0 < canvas.x0:
            dx = canvas.x0 - box.x0
        if box.x1 > canvas.x1:
            dx = canvas.x1 - box.x1
        if box.y0 < canvas.y0:
            dy = canvas.y0 - box.y0
        if box.y1 > canvas.y1:
            dy = canvas.y1 - box.y1
        if dx or dy:
            display = fig.transFigure.transform(artist.get_position())
            artist.set_position(fig.transFigure.inverted().transform(
                (display[0] + dx, display[1] + dy)
            ))


def _draw_colorbar(
    fig,
    cbar_ax,
    cmap,
    level_info,
    data_range,
    position: str,
    tick_mode: str,
    target_ticks: int,
    outline: bool,
    title: str,
    style_params: Mapping[str, Any],
    mappable=None,
    language="en",
):
    """在指定 cbar_ax 绘制色条；刻度与冻结的 LUT/norm 严格一致。"""
    ink = style_params.get("ink_color", "#000000")
    tick_size = float(style_params.get("tick_label_size", 6.0))
    family = style_params.get("font_family", "DejaVu Sans")
    low = float(level_info["black_value"])
    high = float(level_info["white_value"])
    if high <= low:
        high = low + 1.0
    if mappable is None:
        mappable = VisualEngine._colorbar_mappable(cmap, level_info)

    d_lo, d_hi = data_range
    eps = (high - low) * 1e-9
    extend = "neither"
    if d_lo < low - eps and d_hi > high + eps:
        extend = "both"
    elif d_lo < low - eps:
        extend = "min"
    elif d_hi > high + eps:
        extend = "max"

    orientation = "vertical" if position in ("left", "right") else "horizontal"
    colorbar = fig.colorbar(mappable, cax=cbar_ax, orientation=orientation, extend=extend)

    if tick_mode == "values":
        ticks = (nice_ticks(low, high, target_ticks) if level_info["gamma_power"] == 1. else
                 mappable.norm.inverse(np.linspace(0., 1., max(2, target_ticks))))
    elif tick_mode == "endpoints":
        ticks = np.asarray([low, high]) if high > low else np.asarray([low])
    else:
        ticks = np.asarray([])

    if tick_mode == "lowhigh":
        ends = [low, high] if high > low else [low]
        labels = ([figure_label(name, language) for name in ("Min", "Max")]
                  if high > low else [format_tick_labels([low], low, high)[0][0]])
        colorbar.set_ticks(ends)
        colorbar.set_ticklabels(labels)
    elif tick_mode == "none":
        colorbar.set_ticks([])
    else:
        colorbar.set_ticks(list(ticks))
        labels, offset = format_tick_labels(ticks, low, high)
        colorbar.set_ticklabels(labels)
        if offset:
            # 公共科学计数指数只显示一次
            offset_text = cbar_ax.yaxis.get_offset_text() if orientation == "vertical" else cbar_ax.xaxis.get_offset_text()
            offset_text.set_text(offset)
            offset_text.set_visible(True)

    if title:
        colorbar.set_label(
            title,
            fontsize=float(style_params.get("colorbar_title_size", 7.0)),
            color=ink,
            fontfamily=family,
        )
        if orientation == "horizontal":
            cbar_ax.xaxis.set_label_position("top" if position == "top" else "bottom")

    cbar_ax.tick_params(
        axis="both", which="major", direction="out",
        length=float(style_params.get("tick_length", 2.0)),
        width=float(style_params.get("tick_width", 0.6)),
        colors=ink, labelsize=tick_size, labelfontfamily=family,
    )
    if orientation == "vertical" and position == "left":
        cbar_ax.yaxis.set_ticks_position("left")
        cbar_ax.yaxis.set_label_position("left")
    for spine in cbar_ax.spines.values():
        spine.set_visible(bool(outline))
        spine.set_edgecolor(ink)
        spine.set_linewidth(0.4)
    try:
        colorbar.outline.set_visible(bool(outline))
        if outline:
            colorbar.outline.set_edgecolor(ink)
            colorbar.outline.set_linewidth(0.4)
    except Exception:
        pass
    cbar_ax.set_label("publication-colorbar")
    return colorbar


def _colorbar_bounds(fig, ax):
    with _layout_renderer(fig) as renderer:
        tight = ax.get_tightbbox(renderer)
        if tight is None:
            return None
        box = tight.transformed(fig.transFigure.inverted())
        # 2pt 留白吸收不同输出 DPI 的字形栅格取整；矩形自身仍按物理坐标定位。
        px, py = (2. / (72. * length) for length in fig.get_size_inches())
        return (float(box.x0) - px, float(box.y0) - py,
                float(box.x1) + px, float(box.y1) + py)


def colorbar_preview_geometry(fig):
    """返回色条参考矩形与含刻度/标题的完整包围盒（figure 比例坐标）。"""
    ax = next((axis for axis in fig.axes
               if axis.get_label() == "publication-colorbar" and axis.get_visible()), None)
    if ax is None:
        return None
    box = _colorbar_bounds(fig, ax)
    if box is None:
        return None
    x0, y0 = max(0., box[0]), max(0., box[1])
    x1, y1 = min(1., box[2]), min(1., box[3])
    rect = tuple(float(value) for value in ax.get_position(original=True).bounds)
    return rect, (x0, y0, max(0., x1 - x0), max(0., y1 - y0))


def _fit_manual_colorbar_to_canvas(fig, overrides):
    """自由放置色条时整体平移，使刻度和标题也完整留在图幅内。"""
    if not any(key in overrides for key in ("colorbar_cx", "colorbar_cy")):
        return
    ax = next((axis for axis in fig.axes
               if axis.get_label() == "publication-colorbar"), None)
    if ax is None:
        return
    for _ in range(2):
        box = _colorbar_bounds(fig, ax)
        if box is None:
            return
        dx = max(0., -box[0]) + min(0., 1. - box[2])
        dy = max(0., -box[1]) + min(0., 1. - box[3])
        if abs(dx) < 1e-9 and abs(dy) < 1e-9:
            return
        ax.set_position(ax.get_position(original=True).translated(dx, dy))


def _colorbar_layout_for(style_params, overrides, family):
    visible = overrides.get("colorbar_visible", True)
    if not visible or family == "1d":
        return None
    try:
        length_pct = int(overrides.get("colorbar_length", 100))
    except (TypeError, ValueError):
        length_pct = 100
    try:
        thickness = float(overrides.get(
            "colorbar_thickness", style_params.get("colorbar_thickness_mm", 2.2)
        ))
    except (TypeError, ValueError):
        thickness = 2.2
    layout = {
        "position": overrides.get(
            "colorbar_position", style_params.get("colorbar_position", "right")
        ),
        "thickness_mm": max(0.5, min(10.0, thickness)),
        "gap_mm": float(style_params.get("colorbar_gap_mm", 2.5)),
        "length_frac": max(0.3, min(1.0, length_pct / 100.0)),
    }
    # 用户指定的色带中心（画布宽/高百分比），由 _compute_rects 换算成 mm
    for key, name in (("colorbar_cx", "center_x_pct"), ("colorbar_cy", "center_y_pct")):
        if key in overrides:
            try:
                layout[name] = max(0.0, min(100.0, float(overrides[key])))
            except (TypeError, ValueError):
                pass
    return layout


def default_colorbar_center(style_params, overrides, family, width_mm, height_mm):
    """无中心覆盖时按当前布局求色带中心（画布宽/高 %）。无色带返回 None。"""
    clean = {
        k: v for k, v in (overrides or {}).items()
        if k not in ("colorbar_cx", "colorbar_cy")
    }
    cbar_layout = _colorbar_layout_for(style_params, clean, family)
    if cbar_layout is None:
        return None
    margins = _initial_margins(style_params)
    try:
        _, cbar = _compute_rects(
            float(width_mm), float(height_mm), margins, cbar_layout
        )
    except RenderError:
        return None
    if cbar is None:
        return None
    return (
        (cbar[0] + cbar[2]) / 2.0 / float(width_mm) * 100.0,
        (cbar[1] + cbar[3]) / 2.0 / float(height_mm) * 100.0,
    )


def _initial_margins(style_params) -> Dict[str, float]:
    return {
        "left": float(style_params.get("margin_left_mm", 11.0)),
        "right": float(style_params.get("margin_right_mm", 15.0)),
        "bottom": float(style_params.get("margin_bottom_mm", 9.0)),
        "top": float(style_params.get("margin_top_mm", 8.0)),
    }


# ---------------------------------------------------------------------------
# 2D 强度图
# ---------------------------------------------------------------------------


def render_path_slice_publication(snapshot, style, overrides, options, dpi: int) -> Figure:
    from bandscope.exporting.publication_models import recommended_path_slice_size_mm

    snapshot = figure_snapshot(snapshot, options.effective_language)
    params = _font_style_params(style, overrides)
    family = "2d"
    if options.height_mm is None and snapshot.payload.get("aspect") is not None:
        width_mm, height_mm = recommended_path_slice_size_mm(
            snapshot, base_width_mm=float(options.width_mm)
        )
    else:
        width_mm = float(options.width_mm)
        height_mm = options.resolved_height_mm(family)
    fig = _new_figure(width_mm, height_mm, dpi, bool(options.transparent))
    ax = fig.add_axes([0.15, 0.15, 0.7, 0.7])
    energy = np.asarray(snapshot.payload["energy"], dtype=np.float64)
    ext = [float(value) for value in snapshot.payload["extent"]]
    from bandscope.core.display_style import normalize_display_smoothing, smoothing_2d_params
    from bandscope.rendering.path_slice import (
        is_uniform_axis,
        resample_rgba_to_uniform_grid,
        stitch_path_segments_rgba,
    )

    smoothing_mode = normalize_display_smoothing(snapshot.payload.get("display_smoothing"))
    is_vector = str(getattr(options, "fmt", "png") or "png").strip().lower() in ("pdf", "svg", "ai")
    if smoothing_mode == "off" and not is_vector:
        for segment in snapshot.payload["path_segments"]:
            ax.pcolormesh(
                axis_edges(segment["k"]), axis_edges(energy),
                np.asarray(segment["rgba"], dtype=np.float64),
                shading="auto", rasterized=True,
            )
    else:
        stitched_k, stitched_rgba = stitch_path_segments_rgba(snapshot.payload["path_segments"])
        if stitched_k.size and stitched_rgba.size:
            if not is_uniform_axis(stitched_k) or not is_uniform_axis(energy):
                stitched_rgba = resample_rgba_to_uniform_grid(stitched_rgba, stitched_k, energy)
            interpolation, resample = smoothing_2d_params(smoothing_mode, vector_export=is_vector)
            k_edges = axis_edges(stitched_k)
            y_lo, y_hi = sorted((ext[2], ext[3]))
            ax.imshow(
                stitched_rgba,
                extent=(float(k_edges[0]), float(k_edges[-1]), y_lo, y_hi),
                origin="lower",
                aspect="auto",
                interpolation=interpolation,
                resample=resample,
            )
    ax.set_xlim(ext[0], ext[1])
    ax.set_ylim(ext[2], ext[3])
    max_ticks = int(overrides.get("axis_nticks", params.get("max_major_ticks", 5)))
    _apply_formatter(ax.yaxis, nice_ticks(ext[2], ext[3], max_ticks), ext[2], ext[3])
    _style_axes_frame(ax, params, overrides, family)
    ax.set_xticks([])
    ink = params.get("ink_color", "#000000")
    x_min, x_max = min(ext[0], ext[1]) - 1e-9, max(ext[0], ext[1]) + 1e-9
    if snapshot.payload.get("show_guides"):
        for position in snapshot.payload["node_k"]:
            pos = float(position)
            if x_min <= pos <= x_max:
                ax.axvline(pos, color=ink, linestyle=(0, (4, 4)), linewidth=0.55, alpha=0.65)
    if snapshot.payload.get("show_labels"):
        transform = ax.get_xaxis_transform()
        for position, name in zip(snapshot.payload["node_k"], snapshot.payload["node_names"]):
            pos = float(position)
            if x_min <= pos <= x_max:
                ax.text(
                    pos, -0.035, str(name), transform=transform,
                    ha="center", va="top", color=ink,
                    fontsize=float(params.get("tick_label_size", 6.0)),
                    fontfamily=params.get("font_family", "DejaVu Sans"), clip_on=False,
                )
    xlabel, ylabel = resolve_axis_labels(snapshot, overrides)
    _style_axis_labels(ax, params, xlabel, ylabel)
    ax.xaxis.labelpad = 18 if snapshot.payload.get("show_labels") else 6
    _add_panel_label(ax, overrides, params)

    colorbar_payload = snapshot.payload.get("path_colorbar")
    cbar_layout = _colorbar_layout_for(params, overrides, family) if colorbar_payload else None
    cbar_ax = None
    if cbar_layout is not None:
        info = colorbar_payload["level_info"]
        cmap = display_cmap(snapshot.cmap_name, info, colorbar_payload["intensity_map"])
        mappable = ScalarMappable(
            norm=Normalize(vmin=info["black_value"], vmax=info["white_value"]), cmap=cmap
        )
        cbar_ax = fig.add_axes([0.85, 0.15, 0.05, 0.7])
        _draw_colorbar(
            fig, cbar_ax, cmap, info, (info["data_min"], info["data_max"]),
            position=cbar_layout["position"],
            tick_mode=overrides.get("colorbar_tick_mode", "values"),
            target_ticks=int(overrides.get("colorbar_nticks", params.get("colorbar_ticks", 3))),
            outline=bool(overrides.get("colorbar_outline", params.get("colorbar_outline", False))),
            title=snapshot.payload.get("intensity_label", figure_label("Intensity (a.u.)", options.effective_language)),
            language=options.effective_language,
            style_params=params, mappable=mappable,
        )
    margins = _initial_margins(params)
    if snapshot.payload.get("show_labels"):
        margins["bottom"] = max(margins["bottom"], 13.0)
    title_plan = plan_title(snapshot, overrides, params, width_mm)
    margins, overflow = _fit_layout(
        fig, ax, cbar_ax, width_mm, height_mm, margins, cbar_layout, title_plan=title_plan
    )
    place_title(fig, title_plan, width_mm, height_mm, margins, cbar_layout, overflow)
    _fit_manual_colorbar_to_canvas(fig, overrides)
    apply_manual_annotation_positions(fig, overrides)
    return fig


def render_2d(snapshot, style, overrides, options, dpi: int) -> Figure:
    if snapshot.view == "path_slice":
        return render_path_slice_publication(snapshot, style, overrides, options, dpi)
    snapshot = figure_snapshot(snapshot, options.effective_language)
    params = _font_style_params(style, overrides)
    family = "2d"
    width_mm = float(options.width_mm)
    height_mm = options.resolved_height_mm(family)

    lattice = rotation_grid(snapshot.payload)
    img = np.asarray(lattice.samples.T if lattice is not None else snapshot.payload["image"],
                     dtype=np.float64)
    if img.size == 0 or not np.any(np.isfinite(img)):
        raise RenderError("数据为空或全部无效，不能生成图片。")
    ext = [float(v) for v in snapshot.payload["extent"]]
    level_info = snapshot.payload["level_info"]
    cmap = build_display_cmap(snapshot.cmap_name, level_info)
    data_range = actual_data_range(img)

    fig = _new_figure(width_mm, height_mm, dpi, bool(options.transparent))
    ax = fig.add_axes([0.15, 0.15, 0.7, 0.7])

    from bandscope.core.display_style import normalize_display_smoothing, smoothing_2d_params

    smoothing_mode = normalize_display_smoothing(snapshot.payload.get("display_smoothing"))
    is_vector = str(getattr(options, "fmt", "png") or "png").strip().lower() in ("pdf", "svg", "ai")
    interpolation, resample = smoothing_2d_params(smoothing_mode, vector_export=is_vector)
    frozen_aspect = snapshot.payload.get("aspect")
    enhancement = snapshot.payload.get("enhancement")
    if lattice is not None and enhancement is not None:
        from bandscope.rendering.local_enhancement import display_rgba

        img = display_rgba(enhancement["color"], enhancement["alpha"], snapshot.cmap_name)
    flipped = bool(snapshot.payload.get("flip_grid_y"))
    if flipped:
        img = np.flipud(img)
    image = ax.imshow(
        img,
        cmap=cmap,
        aspect="auto" if frozen_aspect is None else float(frozen_aspect),
        origin="lower",
        extent=ext,
        interpolation=interpolation,
        resample=resample,
        vmin=float(level_info["black_value"]),
        vmax=float(level_info["white_value"]),
    )
    if lattice is not None:
        lattice.transform_image(image, flipped=flipped, cmap=cmap)
    elif enhancement is not None and enhancement["active"]:
        # 截图只保留增强后的着色通道。区域轮廓、编号/图例与区域色带都是
        # 主视图的交互提示，不能进入出版图片。
        from bandscope.rendering.local_enhancement import draw_region_layers_2d
        # 叠加层与导出底图保持同一种取样。
        draw_region_layers_2d(ax, enhancement["layers"], snapshot.cmap_name,
                              interpolation=interpolation, resample=resample)
    ax.set_xlim(ext[0], ext[1])
    ax.set_ylim(ext[2], ext[3])

    max_ticks = int(overrides.get("axis_nticks", params.get("max_major_ticks", 5)))
    _apply_formatter(ax.xaxis, nice_ticks(ext[0], ext[1], max_ticks), ext[0], ext[1])
    _apply_formatter(ax.yaxis, nice_ticks(ext[2], ext[3], max_ticks), ext[2], ext[3])

    _style_axes_frame(ax, params, overrides, family)
    cbar_layout = _colorbar_layout_for(params, overrides, family)
    xlabel, ylabel = resolve_axis_labels(snapshot, overrides)
    _style_axis_labels(ax, params, xlabel, ylabel)
    _add_panel_label(ax, overrides, params)

    cbar_ax = None
    if cbar_layout is not None:
        cbar_ax = fig.add_axes([0.85, 0.15, 0.05, 0.7])
        _draw_colorbar(
            fig, cbar_ax, cmap, level_info, data_range,
            position=cbar_layout["position"],
            tick_mode=overrides.get("colorbar_tick_mode", "values"),
            target_ticks=int(overrides.get(
                "colorbar_nticks", params.get("colorbar_ticks", 3)
            )),
            outline=bool(overrides.get(
                "colorbar_outline", params.get("colorbar_outline", False)
            )),
            title=snapshot.payload.get("intensity_label", figure_label("Intensity (a.u.)", options.effective_language)),
            language=options.effective_language,
            style_params=params,
        )

    margins = _initial_margins(params)
    title_plan = plan_title(snapshot, overrides, params, width_mm)
    margins, overflow = _fit_layout(
        fig, ax, cbar_ax, width_mm, height_mm, margins, cbar_layout, title_plan=title_plan
    )
    place_title(fig, title_plan, width_mm, height_mm, margins, cbar_layout, overflow)
    _fit_manual_colorbar_to_canvas(fig, overrides)
    apply_manual_annotation_positions(fig, overrides)
    return fig


# ---------------------------------------------------------------------------
# 1D 曲线（单曲线 / 比较 / 瀑布图共用样式库）
# ---------------------------------------------------------------------------


def _pub_curve_style(index: int, is_base: bool, params):
    color = PUB_CURVE_PALETTE[index % len(PUB_CURVE_PALETTE)]
    linestyle = PUB_LINESTYLES[(index // len(PUB_CURVE_PALETTE)) % len(PUB_LINESTYLES)]
    linewidth = float(params.get("curve_linewidth", 0.8))
    if is_base:
        linewidth *= 1.5  # 保留基准强调，不被统一线宽抹掉
    return color, linestyle, linewidth


def _curve_label_is_meaningful(label: Optional[str]) -> bool:
    return bool(label and str(label).strip())


def _render_1d_axes_content(ax, snapshot, params, language="en"):
    """返回是否有图例内容。曲线身份颜色按索引确定映射，样式间不重新分配。"""
    view = snapshot.view
    has_legend = False
    if view == "1d":
        curve = snapshot.payload["curve"]
        x, y = np.asarray(curve["x"], dtype=np.float64), np.asarray(curve["y"], dtype=np.float64)
        color, linestyle, linewidth = _pub_curve_style(0, True, params)
        label = curve.get("label")
        ax.plot(
            x, y, color=color, linestyle=linestyle, linewidth=linewidth,
            label=label if _curve_label_is_meaningful(label) else None,
        )
        has_legend = _curve_label_is_meaningful(label)
    elif view == "1d_comparison":
        for idx, curve in enumerate(snapshot.payload["curves"]):
            x = np.asarray(curve["x"], dtype=np.float64)
            y = np.asarray(curve["y"], dtype=np.float64)
            label = str(curve.get("label") or f"{figure_label('Curve', language)} {idx + 1}")
            if idx == 0:
                label = f"{figure_label('Reference', language)} - {label}"
            color, linestyle, linewidth = _pub_curve_style(idx, idx == 0, params)
            ax.plot(x, y, color=color, linestyle=linestyle, linewidth=linewidth, label=label)
        has_legend = len(snapshot.payload["curves"]) > 1
    elif view == "waterfall":
        energy = np.asarray(snapshot.payload["energy_axis"], dtype=np.float64)
        curves = np.asarray(snapshot.payload["curves"], dtype=np.float64)
        k_values = np.asarray(snapshot.payload["k_values"], dtype=np.float64)
        offset_step = float(snapshot.payload["offset_step"])
        ink = params.get("ink_color", "#000000")
        offsets = np.asarray(snapshot.payload.get("curve_offsets", np.arange(len(curves)) * offset_step))
        for idx, curve in enumerate(curves):
            offset = float(offsets[idx])
            if not np.any(np.isfinite(curve)):
                continue
            ax.plot(curve + offset, energy, color=ink, linewidth=float(params.get("curve_linewidth", 0.8)))
            # 保留原有动量序列标签（横轴数据位置 + 轴上方）
            ax.annotate(
                f"{k_values[idx]:.4g}",
                xy=(offset + 0.5, 1.01),
                xycoords=("data", "axes fraction"),
                fontsize=float(params.get("tick_label_size", 6.0)),
                fontfamily=params.get("font_family", "DejaVu Sans"),
                color=ink, ha="center", va="bottom",
                annotation_clip=False,
            )
        ax.set_xlim(-0.1, max(1.25, (len(curves) - 1) * offset_step + 1.1))
        has_legend = False  # 瀑布图不为每条线生成冗长图例
    return has_legend


def layout_auto_legend(ax, params, margins, title_plan=None):
    """Fit an automatic legend using the same collision checks as the curve editor."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from bandscope.exporting import publication_renderers
    from bandscope.exporting.curve_presentation import Figure1DPresentation
    from bandscope.exporting.curve_renderer import _CurveLayout, _legend

    fig = ax.figure
    if not hasattr(fig.canvas, "get_renderer"):
        FigureCanvasAgg(fig)
    dpi = fig.get_dpi()
    width, height = fig.get_size_inches() * MM_PER_INCH
    lines, labels = ax.get_legend_handles_labels()
    handles = [(str(i), line, label, i) for i, (line, label) in enumerate(zip(lines, labels))]
    try:
        fig.set_dpi(LAYOUT_DPI)
        layout = _CurveLayout(ax, width, height, None, margins, title_plan, publication_renderers, dpi)
        layout.fit_axes()
        presentation = Figure1DPresentation(figure={"legend_columns": 2 if len(handles) >= 4 else 1})
        _legend(layout, presentation, params, handles)
        return layout.margins, layout.overflow
    finally:
        fig.set_dpi(dpi)


def render_1d(snapshot, style, overrides, options, dpi: int, *, presentation=None) -> Figure:
    snapshot = figure_snapshot(snapshot, options.effective_language)
    if presentation is None and snapshot.payload.get("curve_view"):
        from bandscope.exporting.curve_presentation import Figure1DPresentation
        presentation = Figure1DPresentation().for_range(snapshot.payload["curve_view"], "current")
    if presentation is not None:
        from bandscope.exporting.curve_renderer import render_presentation
        return render_presentation(snapshot, style, overrides, options, dpi, presentation)
    params = _font_style_params(style, overrides)
    family = "1d"
    width_mm = float(options.width_mm)
    height_mm = options.resolved_height_mm(family)

    fig = _new_figure(width_mm, height_mm, dpi, bool(options.transparent))
    ax = fig.add_axes([0.18, 0.18, 0.68, 0.68])

    has_legend = _render_1d_axes_content(ax, snapshot, params, options.effective_language)
    ax.margins(x=0.02, y=0.08)
    # E 轴翻转是画面镜像：只反向显示方向，曲线与坐标保持原始排列。
    flip_axis = snapshot.payload.get("flip_axis")
    if flip_axis == "x":
        low, high = ax.get_xlim()
        ax.set_xlim(high, low)
    elif flip_axis == "y":
        low, high = ax.get_ylim()
        ax.set_ylim(high, low)

    max_ticks = int(overrides.get("axis_nticks", params.get("max_major_ticks", 5)))
    x0, x1 = ax.get_xlim()
    y0, y1 = ax.get_ylim()
    _apply_formatter(ax.xaxis, nice_ticks(x0, x1, max_ticks), x0, x1)
    _apply_formatter(ax.yaxis, nice_ticks(y0, y1, max_ticks), y0, y1)

    _style_axes_frame(ax, params, overrides, family)
    xlabel, ylabel = resolve_axis_labels(snapshot, overrides)
    _style_axis_labels(ax, params, xlabel, ylabel)
    _add_panel_label(ax, overrides, params)

    automatic_legend = has_legend and params.get("legend_mode", "best") == "best"
    if has_legend and not automatic_legend:
        ink = params.get("ink_color", "#000000")
        legend_mode = params.get("legend_mode", "best")
        legend_kwargs = dict(
            frameon=False,
            fontsize=float(params.get("legend_size", 6.0)),
            labelcolor=ink,
        )
        if legend_mode == "above":
            legend = ax.legend(
                loc="lower left", bbox_to_anchor=(0.0, 1.01, 1.0, 0.05),
                mode=None, borderaxespad=0.0, **legend_kwargs,
            )
        else:
            legend = ax.legend(loc="best", **legend_kwargs)
        if legend is not None:
            for text in legend.get_texts():
                text.set_color(ink)
                text.set_fontfamily(params.get("font_family", "DejaVu Sans"))

    margins = _initial_margins(params)
    title_plan = plan_title(snapshot, overrides, params, width_mm)
    if automatic_legend:
        margins, overflow = layout_auto_legend(ax, params, margins, title_plan)
    else:
        margins, overflow = _fit_layout(
            fig, ax, None, width_mm, height_mm, margins, None, title_plan=title_plan
        )
    place_title(fig, title_plan, width_mm, height_mm, margins, None, overflow)
    apply_manual_annotation_positions(fig, overrides)
    return fig


# ---------------------------------------------------------------------------
# 3D 体渲染（独立 off-screen 场景 + matplotlib 排版合成）
# ---------------------------------------------------------------------------


def _apply_snapshot_camera(plotter, camera: Mapping[str, Any]) -> None:
    # camera_position 三元组一次性设置 position/focal/view-up
    plotter.camera_position = (
        tuple(float(v) for v in camera["position"]),
        tuple(float(v) for v in camera["focal_point"]),
        tuple(float(v) for v in camera["view_up"]),
    )
    cam = plotter.camera
    try:
        cam.parallel_projection = bool(camera.get("parallel_projection", False))
        if cam.parallel_projection and camera.get("parallel_scale"):
            cam.parallel_scale = float(camera["parallel_scale"])
        elif camera.get("view_angle"):
            cam.SetViewAngle(float(camera["view_angle"]))
        if camera.get("clipping_range"):
            cam.clipping_range = tuple(float(v) for v in camera["clipping_range"])
    except Exception:
        pass


def _apply_body_zoom(plotter, factor: float) -> None:
    """数据体大小微调：按 factor 缩放画面中的数据体（1.0 = 快照取景原样）。

    只改视角（透视）或平行缩放（正交），不移动相机位置：数据体始终以
    焦点（数据中心）为缩放中心，裁剪范围不受影响；坐标轴叠加使用的
    WorldToDisplay 投影与最终相机自动一致。
    """
    if abs(factor - 1.0) < 1e-9:
        return
    cam = plotter.camera
    try:
        if cam.GetParallelProjection():
            cam.SetParallelScale(cam.GetParallelScale() / factor)
        else:
            # 视角必须在 (0, 180) 内：极端缩小夹到 175°，极端放大夹到 1°
            angle = cam.GetViewAngle() / factor
            cam.SetViewAngle(min(max(angle, 1.0), 175.0))
    except Exception:
        pass


def _world_to_display(renderer, point) -> Tuple[float, float]:
    renderer.SetWorldPoint(float(point[0]), float(point[1]), float(point[2]), 1.0)
    renderer.WorldToDisplay()
    display = renderer.GetDisplayPoint()
    return float(display[0]), float(display[1])


def _orientation_camera_basis(camera) -> np.ndarray:
    """相机的右、上、朝观察者三个正交方向，均以世界坐标表示。"""
    outward = (np.asarray(camera.get("position", (1., 1., 1.)), dtype=float)
               - np.asarray(camera.get("focal_point", (0., 0., 0.)), dtype=float))
    length = np.linalg.norm(outward)
    if not np.isfinite(length) or length < 1e-12:
        outward = np.ones(3)
        length = np.linalg.norm(outward)
    outward = outward / length
    up = np.asarray(camera.get("view_up", (0., 0., 1.)), dtype=float)
    right = np.cross(up, outward)
    length = np.linalg.norm(right)
    if not np.isfinite(length) or length < 1e-12:
        # 处理与视线平行的 view-up，保持轴对齐视角也能生成方向标。
        up = np.eye(3)[int(np.argmin(np.abs(outward)))]
        right = np.cross(up, outward)
        length = np.linalg.norm(right)
    right = right / length
    return np.asarray((right, np.cross(outward, right), outward))


def _orientation_axis_order(camera) -> Tuple[int, int, int]:
    """将 X/Y/E 一对一分配给水平、竖直和纵深角色，不决定投影角度。"""
    screen_basis = _orientation_camera_basis(camera)
    # 等轴视角同分时优先水平 kx、竖直 E、纵深 ky。
    return max(
        permutations((0, 2, 1)),
        key=lambda order: round(sum(
            abs(screen_basis[slot][axis]) for slot, axis in enumerate(order)
        ), 12),
    )


def _orientation_axis_vectors(camera) -> np.ndarray:
    """保留各轴的相机投影，仅选横向朝右、竖向朝上、纵深朝观察者的一端。

    每行对应水平/竖直/纵深角色，每列对应屏幕右/上/朝观察者分量。
    不读取坐标数值；不单独归一化二维投影，以保留纵深缩短的比例。
    """
    basis = _orientation_camera_basis(camera)
    vectors = []
    for slot, axis in enumerate(_orientation_axis_order(camera)):
        vector = basis[:, axis].copy()
        if vector[slot] < 0.:
            vector = -vector
        vectors.append(vector)
    return np.asarray(vectors)


def orientation_rect(main_rect, width_mm, height_mm, overrides) -> Tuple[float, float, float, float]:
    """方向标的 figure 比例矩形；显式中心以整张画布百分比表示并防止越界。"""
    available = min(main_rect[2] - main_rect[0], main_rect[3] - main_rect[1])
    size_mm = min(15.0, available * 0.32, float(width_mm), float(height_mm))
    inset_mm = min(1.0, available * 0.02)
    centers = []
    for key, default, length in (
        ("orientation_cx", main_rect[0] + inset_mm + size_mm / 2., float(width_mm)),
        ("orientation_cy", main_rect[1] + inset_mm + size_mm / 2., float(height_mm)),
    ):
        center = default
        if key in overrides:
            try:
                requested = float(overrides[key]) / 100. * length
            except (TypeError, ValueError):
                requested = default
            if np.isfinite(requested):
                center = requested
        centers.append(min(max(center, size_mm / 2.), length - size_mm / 2.))
    return (
        (centers[0] - size_mm / 2.) / width_mm,
        (centers[1] - size_mm / 2.) / height_mm,
        size_mm / width_mm, size_mm / height_mm,
    )


def default_orientation_center(style_params, overrides, width_mm, height_mm) -> Tuple[float, float]:
    """按初始布局估算方向标自动中心（整张画布 %），不使用显式中心覆盖。

    实际轴名/标题排版可能增加边距；预览生成后以实际方向标矩形校准控件。
    """
    clean = {key: value for key, value in (overrides or {}).items()
             if key not in ("orientation_cx", "orientation_cy")}
    margins = _initial_margins(style_params)
    main_rect, _ = _compute_rects(
        float(width_mm), float(height_mm), margins,
        _colorbar_layout_for(style_params, clean, "3d"),
    )
    x, y, width, height = orientation_rect(main_rect, width_mm, height_mm, {})
    return ((x + width / 2.) * 100., (y + height / 2.) * 100.)


def _draw_3d_orientation(fig, snapshot, style_params, overrides, main_rect,
                         width_mm, height_mm):
    """三轴倾角跟随相机；只约束箭头朝右半边、上半边或观察者。"""
    rect = orientation_rect(main_rect, width_mm, height_mm, overrides)
    size_mm = rect[2] * width_mm
    ax = fig.add_axes(rect, label="orientation", zorder=10)
    ax.set_axis_off()
    ax.patch.set_visible(False)
    ax.set_xlim(0., 1.)
    ax.set_ylim(0., 1.)
    ax.set_aspect("equal")
    ink = style_params.get("ink_color", "#000000")
    scale = size_mm / 15.0
    vectors = _orientation_axis_vectors(snapshot.camera)
    projected = vectors[:, :2]
    points = np.vstack((np.zeros(2), projected))
    lower, upper = points.min(axis=0), points.max(axis=0)
    # 统一缩放和平移，不拉伸或单独旋转某条轴；四周留出轴名空间。
    fit = 0.56 / max(float(np.max(upper - lower)), 1e-12)
    origin = np.full(2, 0.5) - fit * (lower + upper) / 2.
    endpoints = origin + fit * projected
    lengths = np.linalg.norm(projected, axis=1)
    label_positions = np.asarray([
        endpoint + 0.10 * direction / length if length >= 1e-9
        else origin + np.asarray((-0.11, -0.11))
        for endpoint, direction, length in zip(endpoints, projected, lengths)
    ])
    # 某些视角的轴投影本来就重合；只把标签沿垂线分开，保持轴线不变。
    for first in range(3):
        for second in range(first + 1, 3):
            if np.linalg.norm(label_positions[first] - label_positions[second]) < 0.16:
                direction = projected[first] / max(lengths[first], 1e-12)
                perpendicular = np.asarray((-direction[1], direction[0]))
                label_positions[first] += 0.11 * perpendicular
                label_positions[second] -= 0.11 * perpendicular
    label_positions = np.clip(label_positions, 0.10, 0.90)
    symbols = (r"$k_x$", r"$k_y$", r"$E$")
    # 数值单位不属于方向示意；显式命名/清空则仍沿用现有轴标签规则。
    labels = resolve_axis_labels(snapshot, overrides)
    for slot, axis in enumerate(_orientation_axis_order(snapshot.camera)):
        direction = projected[slot]
        length = lengths[slot]
        if length < 1e-9:
            # 精确沿纵深轴正视时，投影为一点；圈点表示朝屏幕外，避免伪造斜角。
            arrow = Circle(origin, radius=0.032, facecolor="none",
                           edgecolor=ink, linewidth=0.9 * scale, zorder=3)
            ax.plot(*origin, marker=".", markersize=1.5 * scale,
                    markeredgewidth=0., color=ink, zorder=4,
                    gid="orientation-depth-dot")
        else:
            arrow = FancyArrowPatch(
                origin, endpoints[slot], arrowstyle="-|>",
                mutation_scale=7.0 * scale * min(1., fit * length / 0.18),
                linewidth=0.9 * scale, color=ink, shrinkA=0., shrinkB=0.,
            )
        arrow.set_gid(("orientation-horizontal", "orientation-vertical",
                       "orientation-depth")[slot])
        ax.add_patch(arrow)
        label = labels[axis]
        key = ("X", "Y", "E")[axis]
        override_key = ("xlabel_text", "ylabel_text", "zlabel_text")[axis]
        if override_key not in overrides and label in (
            snapshot.axis_label(key), ("kx", "ky", "E")[axis],
        ):
            label = symbols[axis]
        if label:
            ax.text(
                *label_positions[slot], label,
                ha="center", va="center",
                color=ink, fontsize=float(style_params.get("axis_label_size", 7.0)) * scale,
                fontfamily=style_params.get("font_family", "DejaVu Sans"),
            )
    # inset 后置于主布局；长的用户轴名也要收进标记内，避免越过图幅边界。
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    bounds = ax.get_window_extent(renderer)
    for text in list(ax.texts):
        extent = text.get_window_extent(renderer)
        x, y = text.get_position()
        available_w = (0.98 - x if text.get_ha() == "left"
                       else 2.0 * min(x - 0.02, 0.98 - x)) * bounds.width
        available_h = 2.0 * min(y - 0.02, 0.98 - y) * bounds.height
        factor = min(1.0, available_w / max(extent.width, 1.0),
                     available_h / max(extent.height, 1.0))
        if factor < 1.0:
            if text.get_fontsize() * factor >= 1.0:
                text.set_fontsize(text.get_fontsize() * factor)
            else:
                # Text 的字号下限是 1pt；极长自定义名用字形轮廓等比缩小，
                # 保留完整文字，不裁掉字符，也不受该下限影响。
                path = TextPath((0., 0.), text.get_text(),
                                prop=text.get_fontproperties())
                box = path.get_extents()
                shrink = min(available_w / max(box.width, 1e-6),
                             available_h / max(box.height, 1e-6))
                width = box.width * shrink / bounds.width
                height = box.height * shrink / bounds.height
                left = x if text.get_ha() == "left" else x - width / 2.0
                transform = (Affine2D().translate(-box.x0, -box.y0)
                             .scale(shrink / bounds.width, shrink / bounds.height)
                             .translate(left, y - height / 2.0))
                outline = PathPatch(path, transform=transform + ax.transAxes,
                                    facecolor=ink, linewidth=0.)
                outline.set_gid("orientation-label")
                ax.add_patch(outline)
                text.remove()
    return ax


def _box_geometry(snapshot) -> Tuple[np.ndarray, Tuple[float, float, float]]:
    """返回体数据包围盒的 8 个世界坐标角点与 spacing。"""
    bounds = snapshot.payload["data_bounds"]  # 6 个 inclusive 体素索引
    spacing = snapshot.payload["spacing"]
    xs = (bounds[0] * spacing[0], bounds[1] * spacing[0])
    ys = (bounds[2] * spacing[1], bounds[3] * spacing[1])
    zs = (bounds[4] * spacing[2], bounds[5] * spacing[2])
    corners = np.asarray(
        [[x, y, z] for x in xs for y in ys for z in zs], dtype=np.float64
    )
    return corners, spacing


# 12 条边：两端点仅一个坐标不同
_BOX_EDGES = [(0, 1), (0, 2), (0, 4), (1, 3), (1, 5), (2, 3),
              (2, 6), (4, 5), (4, 6), (3, 7), (5, 7), (6, 7)]


def _corner_bits(index: int) -> Tuple[int, int, int]:
    """corners 按 ``for x in xs for y in ys for z in zs`` 生成：
    index = xi*4 + yi*2 + zi，即 bit2=x、bit1=y、bit0=z。"""
    return ((index >> 2) & 1, (index >> 1) & 1, index & 1)


def _axis_edge_candidates(axis: int) -> List[Tuple[int, int]]:
    """指定轴向（0/1/2）的 4 条平行边。"""
    edges = []
    for a, b in _BOX_EDGES:
        bits_a, bits_b = _corner_bits(a), _corner_bits(b)
        diff = [i for i in range(3) if bits_a[i] != bits_b[i]]
        if diff == [axis]:
            edges.append((a, b))
    return edges


def _project_points(renderer, points: np.ndarray) -> np.ndarray:
    return np.asarray([_world_to_display(renderer, p) for p in points], dtype=np.float64)


def _axis_value_to_world(axis: int, value: float, snapshot) -> float:
    """物理坐标 → 该轴世界坐标（均匀网格，快照已校验）。"""
    coords = np.asarray(snapshot.coords[("X", "Y", "E")[axis]], dtype=np.float64)
    spacing = snapshot.payload["spacing"][axis]
    n = coords.size
    if n <= 1:
        return 0.0
    c0, c1 = float(coords[0]), float(coords[-1])
    if c1 == c0:
        return 0.0
    index = (float(value) - c0) / (c1 - c0) * (n - 1)
    return float(index) * spacing


def _draw_3d_grid(ax_img, renderer, snapshot, style_params, target_ticks):
    """在三个背向相机的包围盒面上叠加网格线（图像像素坐标系）。

    网格线取各轴物理坐标的整读刻度位置，与轴线刻度同源；线宽细于轴线、
    半透明，避免与数据体争夺视觉重心。
    """
    ink = style_params.get("ink_color", "#000000")
    lw = max(0.3, float(style_params.get("axes_linewidth", 0.6)) * 0.6)
    cam_pos = np.asarray(snapshot.camera["position"], dtype=np.float64)
    bounds = snapshot.payload["data_bounds"]
    spacing = snapshot.payload["spacing"]
    ranges = [
        (bounds[0] * spacing[0], bounds[1] * spacing[0]),
        (bounds[2] * spacing[1], bounds[3] * spacing[1]),
        (bounds[4] * spacing[2], bounds[5] * spacing[2]),
    ]
    axis_keys = ("X", "Y", "E")
    for axis in range(3):
        lo, hi = ranges[axis]
        # 背面：与相机所在侧相对的面（相机在中点哪侧，背面就取另一侧）
        face_value = lo if cam_pos[axis] > (lo + hi) / 2.0 else hi
        others = [a for a in range(3) if a != axis]
        for line_axis in others:
            tick_axis = next(a for a in others if a != line_axis)
            coords = np.asarray(snapshot.coords[axis_keys[tick_axis]], dtype=np.float64)
            # 与轴线刻度同源，网格线与刻度标签对齐
            ticks = nice_ticks(float(np.min(coords)), float(np.max(coords)), target_ticks)
            for value in ticks:
                world_v = _axis_value_to_world(tick_axis, value, snapshot)
                p0 = [0.0, 0.0, 0.0]
                p1 = [0.0, 0.0, 0.0]
                p0[axis] = p1[axis] = face_value
                p0[tick_axis] = p1[tick_axis] = world_v
                p0[line_axis] = ranges[line_axis][0]
                p1[line_axis] = ranges[line_axis][1]
                d0 = _world_to_display(renderer, p0)
                d1 = _world_to_display(renderer, p1)
                ax_img.plot(
                    [d0[0], d1[0]], [d0[1], d1[1]],
                    color=ink, linewidth=lw, alpha=0.35,
                    solid_capstyle="butt", zorder=2,
                )


def _draw_3d_axes(ax_img, renderer, snapshot, style_params, overrides):
    """按样式在图像坐标系叠加轴线/包围盒/刻度/轴名。"""
    ink = style_params.get("ink_color", "#000000")
    lw = float(style_params.get("axes_linewidth", 0.6))
    tick_len_pt = float(style_params.get("tick_length", 2.0))
    tick_size = float(style_params.get("tick_label_size", 6.0))
    label_size = float(style_params.get("axis_label_size", 7.0))
    family_font = style_params.get("font_family", "DejaVu Sans")
    dpi = ax_img.figure.get_dpi()
    tick_len_px = tick_len_pt / 72.0 * dpi
    target_ticks = int(overrides.get("axis_nticks", style_params.get("max_major_ticks", 3)))

    corners, spacing = _box_geometry(snapshot)
    projected = _project_points(renderer, corners)
    center = projected.mean(axis=0)
    # 轴名按绘制顺序 X / Y / E：用户覆盖优先，空串即不画该轴名
    axis_titles = resolve_axis_labels(snapshot, overrides)

    show_box = bool(overrides.get("show_box", style_params.get("show_box", False)))
    axes_mode = style_params.get("axes_mode", "tripod")

    if bool(overrides.get("show_grid", style_params.get("show_grid", False))):
        _draw_3d_grid(ax_img, renderer, snapshot, style_params, target_ticks)

    if show_box or axes_mode == "box":
        # 隐藏远离相机的角点相连的三条边（盒框剪影规则）
        view_dir = np.asarray(snapshot.camera["focal_point"]) - np.asarray(snapshot.camera["position"])
        box_center_world = corners.mean(axis=0)
        far_corner = int(np.argmax([(c - box_center_world) @ view_dir for c in corners]))
        hidden_edges = {tuple(sorted(e)) for e in _BOX_EDGES if far_corner in e}
        for a, b in _BOX_EDGES:
            if tuple(sorted((a, b))) in hidden_edges:
                continue
            xs = [projected[a][0], projected[b][0]]
            ys = [projected[a][1], projected[b][1]]
            ax_img.plot(xs, ys, color=ink, linewidth=lw, solid_capstyle="round", zorder=3)

    # 每个轴向选一条最外侧边绘制刻度与轴名
    for axis in range(3):
        edges = _axis_edge_candidates(axis)
        best, best_dist = None, -1.0
        for a, b in edges:
            mid = (projected[a] + projected[b]) / 2.0
            dist = float(np.hypot(*(mid - center)))
            if dist > best_dist:
                best, best_dist = (a, b), dist
        if best is None:
            continue
        a, b = best
        p0, p1 = projected[a], projected[b]
        edge_vec = p1 - p0
        edge_len = float(np.hypot(*edge_vec))
        if edge_len < 1e-6:
            continue
        direction = edge_vec / edge_len
        outward = np.asarray([-direction[1], direction[0]])
        mid = (p0 + p1) / 2.0
        if outward @ (mid - center) < 0:
            outward = -outward

        ax_img.plot([p0[0], p1[0]], [p0[1], p1[1]], color=ink, linewidth=lw,
                    solid_capstyle="round", zorder=4)

        coords = np.asarray(snapshot.coords[("X", "Y", "E")[axis]], dtype=np.float64)
        lo, hi = float(np.min(coords)), float(np.max(coords))
        ticks = nice_ticks(lo, hi, target_ticks)
        labels, offset = format_tick_labels(ticks, lo, hi)
        label_gap_px = (tick_len_pt + 2.0) / 72.0 * dpi
        name_gap_px = (tick_len_pt + 15.0) / 72.0 * dpi
        # 轴名沿边方向旋转，避免与刻度标签碰撞
        angle = math.degrees(math.atan2(direction[1], direction[0]))
        if angle > 90.0:
            angle -= 180.0
        elif angle < -90.0:
            angle += 180.0
        for value, label in zip(ticks, labels):
            world = _axis_value_to_world(axis, value, snapshot)
            world_point = corners[a].copy()
            world_point[axis] = world
            # 注意：corners[a] 在 axis 位可能不是最小端，直接用绝对世界坐标
            px = _world_to_display(renderer, world_point)
            tick_end = px + outward * tick_len_px
            ax_img.plot([px[0], tick_end[0]], [px[1], tick_end[1]],
                        color=ink, linewidth=float(style_params.get("tick_width", 0.6)), zorder=4)
            label_pos = px + outward * label_gap_px
            ha = "left" if outward[0] > 0.3 else ("right" if outward[0] < -0.3 else "center")
            va = "bottom" if outward[1] > 0.3 else ("top" if outward[1] < -0.3 else "center")
            ax_img.text(label_pos[0], label_pos[1], label, fontsize=tick_size,
                        color=ink, fontfamily=family_font, ha=ha, va=va, zorder=5)
        name_pos = mid + outward * name_gap_px
        ax_img.text(
            name_pos[0], name_pos[1], axis_titles[axis],
            fontsize=label_size, color=ink, fontfamily=family_font,
            ha="center", va="center", rotation=angle, rotation_mode="anchor", zorder=5,
            gid=f"publication-{('xlabel', 'ylabel', 'zlabel')[axis]}",
        )


def _content_bbox(image, pad_px: int):
    """截图中非背景内容的外接框（向外扩 pad_px）。

    返回数组行列索引 (r0, r1, c0, c1)（行自上而下）；无内容时返回 None。
    空白边来自主视图取景留白，裁掉后数据体才能真正充满导出图内容区。

    有 alpha 通道时按 alpha>0 判定：透明模式下留白是 alpha=0 而不是白色，
    用 alpha 判定比"近似白"阈值更准确（浅色数据体不会被误当留白裁掉）。
    """
    arr = np.asarray(image)
    if arr.ndim < 2:
        return None
    if arr.ndim == 3 and arr.shape[2] == 4:
        mask = arr[..., 3] > 0
    elif arr.ndim == 2:
        mask = arr < 252
    else:
        mask = np.any(arr[..., :3] < 252, axis=-1)
    rows = np.nonzero(mask.any(axis=1))[0]
    cols = np.nonzero(mask.any(axis=0))[0]
    if rows.size == 0 or cols.size == 0:
        return None
    h, w = mask.shape
    r0 = max(0, int(rows[0]) - pad_px)
    r1 = min(h, int(rows[-1]) + pad_px + 1)
    c0 = max(0, int(cols[0]) - pad_px)
    c1 = min(w, int(cols[-1]) + pad_px + 1)
    return r0, r1, c0, c1


def render_3d(snapshot, style, overrides, options, dpi: int) -> Figure:
    import pyvista as pv  # 延迟导入：模块本身保持轻量可测

    snapshot = figure_snapshot(snapshot, options.effective_language)
    params = _font_style_params(style, overrides)
    family = "3d"
    width_mm = float(options.width_mm)
    height_mm = options.resolved_height_mm(family)

    lattice = rotation_grid(snapshot.payload)
    volume = np.asarray(lattice.samples if lattice is not None else snapshot.payload["volume"],
                        dtype=np.float32)
    if volume.size == 0 or not np.any(np.isfinite(volume)):
        raise RenderError("数据为空或全部无效，不能生成图片。")
    level_info = snapshot.payload["level_info"]
    cmap = build_display_cmap(snapshot.cmap_name, level_info)
    data_range = actual_data_range(volume)

    fig = _new_figure(width_mm, height_mm, dpi, bool(options.transparent))
    ax_img = fig.add_axes([0.12, 0.12, 0.7, 0.7])
    ax_img.set_axis_off()

    cbar_layout = _colorbar_layout_for(params, overrides, family)
    margins = _initial_margins(params)
    title_plan = plan_title(snapshot, overrides, params, width_mm)
    # 先按初始边距得到内容区，决定离屏视口像素（保持主视图纵横比）
    main_rect, _ = _compute_rects(width_mm, height_mm, margins, cbar_layout)
    content_w_mm = main_rect[2] - main_rect[0]
    content_h_mm = main_rect[3] - main_rect[1]
    viewport_aspect = float(snapshot.payload["viewport_aspect"])
    if viewport_aspect <= 0:
        viewport_aspect = 1.0
    content_aspect = content_w_mm / content_h_mm
    if content_aspect >= viewport_aspect:
        view_h_mm = content_h_mm
        view_w_mm = view_h_mm * viewport_aspect
    else:
        view_w_mm = content_w_mm
        view_h_mm = view_w_mm / viewport_aspect
    vw_px = max(64, int(round(_mm(view_w_mm) * dpi)))
    vh_px = max(64, int(round(_mm(view_h_mm) * dpi)))

    # 数据体大小：100% = 裁掉取景白边后充满内容区；<100% 按比例缩小；
    # >100% 允许超出内容区向页边扩展（物理上限为图幅边界）。
    try:
        body_pct = int(overrides.get("body_size", 100))
    except (TypeError, ValueError):
        body_pct = 100
    # 0% 没有可渲染意义，且 factor 不能为 0；夹到 1%（数据体缩到近不可见）
    body_factor = max(body_pct, 1) / 100.0
    # >100% 时同步放大离屏视口像素，放大的数据体才不会被视口边界裁掉；
    # 8% 余量吸收透视投影的非线性（视角缩放 ≠ 严格的投影尺寸缩放）
    enlarge = 1.0 if body_factor <= 1.0 else body_factor * 1.08
    rw_px = max(64, int(round(vw_px * enlarge)))
    rh_px = max(64, int(round(vh_px * enlarge)))

    plotter = None
    try:
        plotter = pv.Plotter(off_screen=True, window_size=(rw_px, rh_px))
        plotter.set_background("white")
        from bandscope.rendering.render_core import (
            attach_volume_alpha,
            build_volume_grid,
            configure_volume_mask,
        )
        has_mask = not np.all(np.isfinite(volume))
        # 与主视图同源：掩膜路径必须零基 extent，否则这一页导出时会踩到同一个
        # 驱动崩溃（见 build_volume_grid）。
        bounds = tuple(int(v) for v in snapshot.payload["data_bounds"])
        spacing = tuple(float(v) for v in snapshot.payload["spacing"])
        if lattice is not None:
            bounds = lattice.source_bounds(bounds)
        grid = build_volume_grid(volume.shape, bounds, spacing, masked=has_mask)
        buffer = np.asfortranarray(np.nan_to_num(volume) if has_mask else volume)
        grid.point_data["values"] = buffer.ravel(order="F")
        opacity = mapped_opacity_values(snapshot.payload["opacity_mode"], level_info)
        volume_actor = plotter.add_volume(
            grid,
            scalars="values",
            cmap=cmap,
            opacity=opacity,
            clim=[float(level_info["black_value"]), float(level_info["white_value"])],
            show_scalar_bar=False,
            mapper="gpu" if has_mask else "smart",
            name="export_vol",
            render=False,
        )
        configure_volume_mask(volume_actor, grid, volume)
        if lattice is not None:
            set_volume_rotation(volume_actor, lattice.angle, bounds, spacing)
        # 扩展效果：快照里带着已对齐到体素的一维倍率时，走与主视图相同的二分量
        # alpha 通道；没有效果就保持原有单分量渲染，导出与屏幕一致。
        opacity_multiplier = snapshot.payload.get("opacity_multiplier")
        alpha_channel = None
        if opacity_multiplier is not None and float(level_info["gamma_power"]) == 1.:
            alpha_channel = attach_volume_alpha(
                volume_actor,
                grid,
                buffer.ravel(order="F"),
                opacity_multiplier,
                snapshot.payload["opacity_mode"],
                level_info,
            )
        enhancement = snapshot.payload.get("enhancement")
        display_style = (snapshot.payload.get("display") or {}).get("background_style")
        from bandscope.core.display_style import is_independent
        independent = is_independent(display_style)
        if ((enhancement is not None and (enhancement["active"] or independent))
                or float(level_info["gamma_power"]) != 1.):
            from bandscope.rendering.render_core import VolumeAlphaChannel
            from bandscope.rendering.local_enhancement import apply_volume_display
            from bandscope.processing.display_transfer import channels, opacity_reference_distance
            reference_distance = opacity_reference_distance(
                snapshot.payload["full_shape"], snapshot.payload["spacing"])
            if alpha_channel is not None:
                alpha_channel.detach()
            if enhancement is not None and (enhancement["active"] or independent):
                color, alpha = enhancement["color"], enhancement["alpha"]
            else:
                color, alpha = channels(
                    volume, level_info, snapshot.payload["opacity_mode"], style=display_style,
                    unit_distance=reference_distance,
                )
            alpha_channel = VolumeAlphaChannel(volume_actor, grid, color)
            apply_volume_display(alpha_channel, color, alpha, snapshot.cmap_name, opacity_multiplier)
            if independent:
                volume_actor.GetProperty().SetScalarOpacityUnitDistance(reference_distance)
        from bandscope.rendering.render_core import configure_volume_quality
        configure_volume_quality(
            volume_actor, plotter, "fine", snapshot.payload.get("render_quality"), publication=True,
        )
        clip = snapshot.payload.get("clip_render_bounds")
        if clip is not None:
            _apply_clipping_planes(plotter, clip)
        _apply_snapshot_camera(plotter, snapshot.camera)
        _apply_body_zoom(plotter, body_factor)
        plotter.render()
        # 透明背景由成像阶段处理：背景像素得到 alpha=0，体裁剪边缘保留 alpha。
        # 若后端不支持 alpha bit planes，pyvista 静默返回全不透明图，退化为白底
        # （即不勾选时的行为），不会产生错误产物。
        image = plotter.screenshot(
            None, return_img=True,
            transparent_background=bool(options.transparent),
        )
        show_axes = bool(snapshot.payload.get("show_axes", True))
        if show_axes:
            axes_artists = lambda: _draw_3d_axes(ax_img, plotter.renderer, snapshot, params, overrides)
        else:
            axes_artists = None
    except RenderError:
        if plotter is not None:
            plotter.close()
        raise
    except Exception as exc:
        if plotter is not None:
            plotter.close()
        raise RenderError(f"3D 离屏渲染失败：{exc}") from exc

    # 裁掉取景白边：数据体（外加坐标轴注记所需余量）成为放置内容，
    # 100% 时充满内容区，不再被主视图取景留白浪费空间
    if show_axes:
        # 余量需容纳轴线外的刻度/轴名：name_gap = tick_len + 15pt，再加轴名字高
        pad_px = max(8, int(round(
            (float(params.get("tick_length", 2.0)) + 15.0
             + 1.6 * float(params.get("axis_label_size", 7.0))) / 72.0 * dpi
        )))
    else:
        pad_px = max(6, int(round(0.01 * max(rw_px, rh_px))))
    bbox = _content_bbox(image, pad_px)
    if bbox is None:
        r0, r1, c0, c1 = 0, int(image.shape[0]), 0, int(image.shape[1])
    else:
        r0, r1, c0, c1 = bbox
    cropped = image[r0:r1, c0:c1]
    # 坐标系保持 VTK display 像素（y 自下而上），轴线叠加投影不用改
    cx0, cx1 = float(c0), float(c1)
    cy0, cy1 = float(int(image.shape[0]) - r1), float(int(image.shape[0]) - r0)

    # 放置：裁剪后纵横比适配内容区 × body_factor，居中（等比，不拉伸体渲染）
    crop_aspect = (cx1 - cx0) / max(cy1 - cy0, 1e-6)
    if content_w_mm / content_h_mm >= crop_aspect:
        place_h_mm = content_h_mm * body_factor
        place_w_mm = place_h_mm * crop_aspect
    else:
        place_w_mm = content_w_mm * body_factor
        place_h_mm = place_w_mm / crop_aspect
    view_x0 = (main_rect[0] + main_rect[2]) / 2.0 - place_w_mm / 2.0
    view_y0 = (main_rect[1] + main_rect[3]) / 2.0 - place_h_mm / 2.0
    ax_img.set_position(_fraction_rect(
        [view_x0, view_y0, view_x0 + place_w_mm, view_y0 + place_h_mm],
        width_mm, height_mm,
    ))
    ax_img.imshow(
        cropped, extent=(cx0, cx1, cy0, cy1), origin="upper",
        aspect="auto", interpolation="bilinear",
    )
    ax_img.set_xlim(cx0, cx1)
    ax_img.set_ylim(cy0, cy1)

    cbar_ax = None
    if cbar_layout is not None:
        cbar_ax = fig.add_axes([0.85, 0.15, 0.05, 0.7])
        _draw_colorbar(
            fig, cbar_ax, cmap, level_info, data_range,
            position=cbar_layout["position"],
            tick_mode=overrides.get("colorbar_tick_mode", "values"),
            target_ticks=int(overrides.get("colorbar_nticks", params.get("colorbar_ticks", 3))),
            outline=bool(overrides.get("colorbar_outline", params.get("colorbar_outline", False))),
            title=snapshot.payload.get("intensity_label", figure_label("Intensity (a.u.)", options.effective_language)),
            language=options.effective_language,
            style_params=params,
        )

    try:
        if axes_artists is not None:
            axes_artists()
    finally:
        plotter.close()

    # 3D 布局也做一遍实测防裁切；截图不叠加任何增强区域标注。
    overflow = _fit_layout_3d(
        fig, ax_img, cbar_ax, width_mm, height_mm, margins, cbar_layout,
        scale=body_factor, title_plan=title_plan,
    )
    place_title(fig, title_plan, width_mm, height_mm, margins, cbar_layout, overflow)
    _fit_manual_colorbar_to_canvas(fig, overrides)
    if overrides.get("show_orientation", False):
        main_rect, _ = _compute_rects(width_mm, height_mm, margins, cbar_layout)
        _draw_3d_orientation(
            fig, snapshot, params, overrides, main_rect, width_mm, height_mm,
        )
    apply_manual_annotation_positions(fig, overrides)
    return fig


def _apply_clipping_planes(plotter, clip_render_bounds) -> None:
    import vtk

    r = [float(v) for v in clip_render_bounds]
    planes = vtk.vtkPlaneCollection()
    specs = [
        ((r[0], 0, 0), (1, 0, 0)),
        ((r[1], 0, 0), (-1, 0, 0)),
        ((0, r[2], 0), (0, 1, 0)),
        ((0, r[3], 0), (0, -1, 0)),
        ((0, 0, r[4]), (0, 0, 1)),
        ((0, 0, r[5]), (0, 0, -1)),
    ]
    for origin, normal in specs:
        plane = vtk.vtkPlane()
        plane.SetOrigin(origin)
        plane.SetNormal(normal)
        planes.AddItem(plane)
    volume = plotter.renderer.GetVolumes()
    volume.InitTraversal()
    vol = volume.GetNextItem()
    if vol is not None:
        vol.mapper.SetClippingPlanes(planes)


def _fit_layout_3d(fig, ax_img, cbar_ax, width_mm, height_mm, margins_mm, cbar_layout,
                   scale: float = 1.0, title_plan: Optional[Mapping[str, Any]] = None):
    """3D 布局：主图位置由视口决定，仅根据色条/注释溢出微调位置。

    注释文字绘制在图像像素坐标系，向图外溢出时平移主图而不是缩放。
    scale 为数据体大小系数：放置尺寸 = 内容区适配 × scale，边距因注释
    溢出增大时按比例同步缩小，不会把 scale 重置回 1。

    返回最终布局下各侧注释溢出（figure 分数），供 place_title 使用。
    """
    axes_list = [ax_img] + ([cbar_ax] if cbar_ax is not None else [])
    for _ in range(2):
        main_rect, cbar_rect = _compute_rects(width_mm, height_mm, margins_mm, cbar_layout)
        # 视口在新内容区居中，保持纵横比与数据体缩放
        content_w = main_rect[2] - main_rect[0]
        content_h = main_rect[3] - main_rect[1]
        pos = ax_img.get_position()
        vw_mm = pos.width * width_mm
        vh_mm = pos.height * height_mm
        aspect = vw_mm / max(vh_mm, 1e-6)
        if content_w / content_h >= aspect:
            new_h = content_h * scale
            new_w = new_h * aspect
        else:
            new_w = content_w * scale
            new_h = new_w / aspect
        x0 = (main_rect[0] + main_rect[2]) / 2.0 - new_w / 2.0
        y0 = (main_rect[1] + main_rect[3]) / 2.0 - new_h / 2.0
        ax_img.set_position(_fraction_rect([x0, y0, x0 + new_w, y0 + new_h], width_mm, height_mm))
        if cbar_ax is not None and cbar_rect is not None:
            cbar_ax.set_position(_fraction_rect(cbar_rect, width_mm, height_mm))
        overflow = _measure_overflow(fig, axes_list)
        changed = False
        for side in ("left", "right", "bottom", "top"):
            over_mm = overflow[side] * (width_mm if side in ("left", "right") else height_mm)
            need = over_mm + 1.2
            if title_plan is not None and side == title_plan["side"]:
                need = max(need, title_margin_need_mm(title_plan, over_mm))
            if need > margins_mm[side] + 1e-6:
                margins_mm[side] = need
                changed = True
        if not changed:
            break
    # 实测即绘制：_measure_overflow 内部会 draw 一次
    return _measure_overflow(fig, axes_list)


# ---------------------------------------------------------------------------
# 分发与保存
# ---------------------------------------------------------------------------

def register_renderer(family):
    def decorator(fn):
        _FAMILY_RENDERERS[family] = fn
        return fn

    return decorator


#: 渲染族分派表：模块级字面量，导入期不执行更新调用。
_FAMILY_RENDERERS = {"2d": render_2d, "1d": render_1d, "3d": render_3d}


def render_snapshot(snapshot, style, overrides, options, dpi: Optional[int] = None, *, presentation=None) -> Figure:
    """预览与正式导出共用同一 renderer：仅 dpi 不同。"""
    if options.language is None:
        options = options.with_updates(language=resolve_language(
            restored=getattr(snapshot, "restored_publication", None)
        ))
    renderer = _FAMILY_RENDERERS.get(snapshot.view_family)
    if renderer is None:
        raise RenderError(f"不支持的视图族：{snapshot.view_family}")
    with RENDER_LOCK:
        if renderer is render_1d and presentation is not None:
            return renderer(snapshot, style, overrides, options, int(dpi or options.dpi),
                            presentation=presentation)
        return renderer(snapshot, style, overrides, options, int(dpi or options.dpi))


def background_kwargs(options, figure=None) -> Dict[str, Any]:
    """画布底色的 savefig 参数，供正式导出与预览共用。

    透明背景要两个条件同时成立：``transparent=True`` 让 axes 的 patch 透明，
    ``facecolor="none"`` 让 figure 底板透明。二者缺一不可——显式传入的
    facecolor 会盖掉 transparent 对 figure 底板的作用（实测 matplotlib 3.10）。
    关掉该选项时 facecolor="white"，与引入透明背景前的行为逐位一致。
    """
    transparent = bool(getattr(options, "transparent", False))
    color = figure.get_facecolor() if figure is not None else "white"
    return {"facecolor": "none" if transparent else color, "transparent": transparent}


def save_figure(fig: Figure, path: str, options) -> None:
    """原子保存：同目录临时文件 → 校验 → os.replace。失败保留旧文件。"""
    fmt = str(options.fmt).lower()
    if fmt not in ("png", "pdf", "svg", "ai"):
        raise RenderError(f"不支持的输出格式：{fmt}")
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    kwargs = background_kwargs(options, fig)
    temporary_suffix = ".ai" if fmt == "ai" else ".pubtmp"
    tmp_path = os.path.join(
        directory, f".{os.path.basename(path)}.{os.getpid()}{temporary_suffix}"
    )
    pdf_tmp_path = tmp_path + ".pdf"
    try:
        with RENDER_LOCK:
            if fmt in ("pdf", "ai"):
                target = pdf_tmp_path if fmt == "ai" else tmp_path
                with matplotlib.rc_context({"pdf.fonttype": 42}):
                    fig.savefig(target, format="pdf", **kwargs)
            elif fmt == "svg":
                with matplotlib.rc_context({"svg.fonttype": "none"}):
                    fig.savefig(tmp_path, format="svg", **kwargs)
            else:
                fig.savefig(tmp_path, format="png", dpi=int(options.dpi), **kwargs)
        if fmt == "ai":
            from bandscope.exporting.illustrator_export import convert_pdf_to_ai
            convert_pdf_to_ai(pdf_tmp_path, tmp_path)
        if not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) <= 0:
            raise RenderError("写入产物为空。")
        # Windows 上目标文件可能被杀毒/索引/预览短暂占用：有限次重试替换
        last_error = None
        for _ in range(5):
            try:
                os.replace(tmp_path, path)
                last_error = None
                break
            except PermissionError as exc:
                last_error = exc
                time.sleep(0.25)
        if last_error is not None:
            raise last_error
    except Exception:
        for temporary in (tmp_path, pdf_tmp_path):
            try:
                if os.path.isfile(temporary):
                    os.remove(temporary)
            except OSError:
                pass
        raise
    finally:
        try:
            if os.path.isfile(pdf_tmp_path):
                os.remove(pdf_tmp_path)
        except OSError:
            pass
