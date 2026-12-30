# -*- coding: utf-8 -*-
"""插件结果页的出版图：曲线组与二维图，与页面、数值文件共用同一份快照。

零 Qt。只画快照里声明的坐标与数值，不重算、不读数据源。曲线组保留每条曲线自己
的标签和图例；二维图带自己的两条坐标轴、轴名与色条标题（物理量及其单位），
NaN 是声明过的缺失点，画成中性的空白格，不当作零值。
"""
from __future__ import annotations

from matplotlib.colors import Colormap
from matplotlib.figure import Figure
from matplotlib.ticker import MaxNLocator
import numpy as np

from bandscope.rendering.path_slice import axis_edges
from bandscope.exporting.publication_text import figure_payload, label as figure_label

#: 与页面曲线配色一致的循环；同一索引在不同样式里仍得到同一种身份色。
CURVE_PALETTE = ("#1f77b4", "#d62728", "#2ca02c", "#9467bd", "#ff7f0e", "#17becf")
CURVE_STYLES = ("-", "--", "-.", ":")
FONT_FAMILY = ["DejaVu Sans", "Microsoft YaHei", "SimHei", "sans-serif"]
MISSING_COLOR = "#d9d9d9"
AXIS_LABEL_SIZE = 7.0
TICK_LABEL_SIZE = 6.0
LEGEND_SIZE = 6.0
TITLE_SIZE = 7.0
TITLE_PAD = 4.0
EDGE_WIDTH = 0.6


def render_curves_png(payload, *, dpi: int = 130) -> bytes:
    """Agent 预览用的曲线组 PNG（全部曲线与标签）。"""
    return _png(lambda options: render_curve_group_figure(payload, options, dpi=dpi), dpi=dpi)


def render_map_png(payload, *, dpi: int = 130) -> bytes:
    """Agent 预览用的二维 PNG（坐标轴、轴名与色条）。"""
    return _png(lambda options: render_map_figure(payload, options, dpi=dpi), dpi=dpi)


def _png(builder, *, dpi: int) -> bytes:
    from io import BytesIO

    from matplotlib.backends.backend_agg import FigureCanvasAgg

    from bandscope.exporting.publication_models import OutputOptions

    options = OutputOptions(width_mm=190.0, height_mm=120.0, dpi=dpi)
    figure = builder(options)
    try:
        stream = BytesIO()
        FigureCanvasAgg(figure).print_png(stream)
        return stream.getvalue()
    finally:
        figure.clear()


def render_curve_group_figure(payload, options, dpi=None) -> Figure:
    """曲线组出版图：全部曲线、各自的标签与图例。"""
    payload = figure_payload(payload, options.effective_language)
    width, height = options.size_inches("1d")
    figure = Figure(
        figsize=(width, height),
        dpi=int(dpi or options.dpi),
        facecolor="white",
    )
    axes = figure.add_axes([0.18, 0.18, 0.68, 0.64 if payload.get("title") else 0.70])
    shared_x = payload.get("x")
    curves = list(payload.get("curves") or ())
    if not curves:
        raise ValueError("曲线组没有可导出的曲线。")
    for index, curve in enumerate(curves):
        x = np.asarray(curve.get("x", shared_x), dtype=np.float64)
        y = np.asarray(curve["y"], dtype=np.float64)
        if x.ndim != 1 or y.ndim != 1 or x.size != y.size or not np.isfinite(x).all():
            raise ValueError("曲线组的坐标与数值点数不一致。")
        axes.plot(
            x,
            y,
            color=CURVE_PALETTE[index % len(CURVE_PALETTE)],
            linestyle=CURVE_STYLES[(index // len(CURVE_PALETTE)) % len(CURVE_STYLES)],
            linewidth=0.8,
            label=str(curve.get("label") or f"{figure_label('Curve', options.effective_language)} {index + 1}"),
        )
    _style_axes(axes, payload.get("xlabel", ""), payload.get("ylabel", ""))
    axes.margins(x=0.02, y=0.08)
    if payload.get("title"):
        axes.set_title(
            str(payload["title"]),
            fontsize=TITLE_SIZE,
            fontfamily=FONT_FAMILY,
            pad=TITLE_PAD,
        )
    if len(curves) > 1:
        from .publication_renderers import MM_PER_INCH, layout_auto_legend

        bounds = axes.get_position()
        margins = dict(left=bounds.x0 * width * MM_PER_INCH, right=(1-bounds.x1) * width * MM_PER_INCH,
                       bottom=bounds.y0 * height * MM_PER_INCH, top=(1-bounds.y1) * height * MM_PER_INCH)
        layout_auto_legend(axes, dict(font_family=FONT_FAMILY, legend_size=LEGEND_SIZE), margins)
    return figure


def render_map_figure(payload, options, dpi=None) -> Figure:
    """二维结果出版图：自己的坐标轴、轴名与色条（物理量及其单位）。"""
    payload = figure_payload(payload, options.effective_language)
    x = np.asarray(payload["x"], dtype=np.float64)
    y = np.asarray(payload["y"], dtype=np.float64)
    data = np.asarray(payload["data"], dtype=np.float64)
    if data.ndim != 2 or data.shape != (x.size, y.size):
        raise ValueError("二维结果的形状与坐标不一致。")
    finite = data[np.isfinite(data)]
    if not finite.size:
        raise ValueError("二维结果全部无效，不能生成图片。")

    width, height = options.size_inches("2d")
    figure = Figure(
        figsize=(width, height),
        dpi=int(dpi or options.dpi),
        facecolor="white",
    )
    axes = figure.add_axes([0.17, 0.16, 0.58, 0.70])
    cmap = _display_cmap("magma")
    # data[x_index, y_index]：pcolormesh 的 C[i, j] 对应 (Y[i], X[j])，因此转置。
    mesh = axes.pcolormesh(
        axis_edges(x),
        axis_edges(y),
        data.T,
        shading="flat",
        cmap=cmap,
        vmin=float(finite.min()),
        vmax=float(finite.max()),
    )
    axes.set_xlim(float(x[0]), float(x[-1]))
    axes.set_ylim(float(y[0]), float(y[-1]))
    _style_axes(axes, payload.get("xlabel", ""), payload.get("ylabel", ""))
    if payload.get("title"):
        axes.set_title(
            str(payload["title"]),
            fontsize=TITLE_SIZE,
            fontfamily=FONT_FAMILY,
            pad=TITLE_PAD,
        )
    colorbar = figure.colorbar(mesh, ax=axes, fraction=0.06, pad=0.04)
    colorbar.set_label(
        str(payload.get("colorbar_label") or ""),
        fontsize=AXIS_LABEL_SIZE,
        fontfamily=FONT_FAMILY,
    )
    colorbar.ax.tick_params(labelsize=TICK_LABEL_SIZE, width=EDGE_WIDTH)
    for label in colorbar.ax.get_yticklabels():
        label.set_fontfamily(FONT_FAMILY)
    return figure


def _display_cmap(name: str) -> Colormap:
    """缺失点用中性灰，不显成色带最暗端（那会把 NaN 读成零值）。"""
    from matplotlib import colormaps

    colormap = colormaps[name].copy()
    colormap.set_bad(MISSING_COLOR)
    return colormap


def _style_axes(axes, xlabel, ylabel) -> None:
    axes.set_xlabel(str(xlabel or ""), fontsize=AXIS_LABEL_SIZE, fontfamily=FONT_FAMILY)
    axes.set_ylabel(str(ylabel or ""), fontsize=AXIS_LABEL_SIZE, fontfamily=FONT_FAMILY)
    axes.tick_params(labelsize=TICK_LABEL_SIZE, width=EDGE_WIDTH)
    for spine in axes.spines.values():
        spine.set_linewidth(EDGE_WIDTH)
    for label in axes.get_xticklabels() + axes.get_yticklabels():
        label.set_fontfamily(FONT_FAMILY)
    axes.xaxis.set_major_locator(MaxNLocator(nbins=4))
    axes.yaxis.set_major_locator(MaxNLocator(nbins=4))
