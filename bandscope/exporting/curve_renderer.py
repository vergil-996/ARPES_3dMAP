"""1D 外观配置渲染；线条次序、图例与标签不参与科学数值计算。"""
from __future__ import annotations

import textwrap

import numpy as np
from matplotlib import colormaps
from matplotlib.backends.backend_agg import RendererAgg
from matplotlib.ticker import AutoMinorLocator
from matplotlib.transforms import Bbox

from bandscope.exporting.curve_presentation import Figure1DPresentation, ordered_curves
from bandscope.exporting.publication_models import PUB_CURVE_PALETTE, PUB_LINESTYLES, resolve_axis_labels
from bandscope.exporting.publication_text import label as figure_label


def curve_style(curve, presentation, params, waterfall=False, count=1):
    slot = curve.palette_slot
    policy = presentation.figure.get("palette", "legacy")
    color = params.get("ink_color", "#000000") if waterfall else PUB_CURVE_PALETTE[slot % len(PUB_CURVE_PALETTE)]
    linestyle = "-" if waterfall else PUB_LINESTYLES[(slot // len(PUB_CURVE_PALETTE)) % len(PUB_LINESTYLES)]
    if policy == "uniform":
        color = presentation.figure.get("uniform_color", "#000000")
    elif policy == "categorical":
        color = PUB_CURVE_PALETTE[slot % len(PUB_CURVE_PALETTE)]
        linestyle = PUB_LINESTYLES[(slot // len(PUB_CURVE_PALETTE)) % len(PUB_LINESTYLES)]
    elif policy == "gray":
        color = "#333333"
        linestyle = PUB_LINESTYLES[slot % len(PUB_LINESTYLES)]
    elif policy == "gradient":
        color = colormaps["viridis"](slot / max(1, count - 1))
    width = float(params.get("curve_linewidth", 0.8))
    if curve.is_base and presentation.figure.get("base_emphasis", True):
        width *= 1.5
    result = dict(color=color, linestyle=linestyle, linewidth=width, alpha=1.0,
                  marker="", markersize=3.0, marker_filled=True, markevery=1,
                  visible=True, legend=not waterfall, label=curve.label)
    result.update(presentation.defaults)
    result.update(presentation.curves.get(curve.curve_id, {}))
    return result


def _draw_annotations(ax, presentation, params):
    bounds = ax.viewLim.frozen()
    for item in presentation.annotations:
        kind = item["kind"]
        x, y = item.get("x", 0), item.get("y", 0)
        x2, y2 = item.get("x2", 1), item.get("y2", 1)
        color = item.get("color", params.get("ink_color", "#000000"))
        kwargs = dict(color=color, alpha=item.get("alpha", 1),
                      linewidth=item.get("linewidth", 0.6), linestyle=item.get("linestyle", "--"))
        if kind in ("text", "arrow"):
            coords = item.get("coordinates", "data")
            # Matplotlib 给被 annotation_clip 隐去的注记返回原点处的 1×1 像素框。
            # 缩放后若把它算进留白，排版会误以为标签始终贴在画布左下角。
            if not (bounds if coords == "data" else Bbox.unit()).contains(x, y):
                continue
            arrow = dict(arrowstyle="->", **kwargs) if kind == "arrow" else None
            ax.annotate(item.get("text", ""), xy=(x, y), xytext=(x2, y2) if arrow else (x, y),
                        xycoords=coords, textcoords=coords, arrowprops=arrow,
                        fontsize=item.get("size", 7), color=color,
                        alpha=item.get("alpha", 1), fontfamily=params["font_family"],
                        annotation_clip=True, clip_on=True)
        elif kind == "hline":
            ax.axhline(y, **kwargs)
        elif kind == "vline":
            ax.axvline(x, **kwargs)
        elif kind == "hspan":
            ax.axhspan(min(y, y2), max(y, y2), **kwargs)
        elif kind == "vspan":
            ax.axvspan(min(x, x2), max(x, x2), **kwargs)


def _waterfall_labels(ax, curves, presentation, params):
    figure = presentation.figure
    mode = figure.get("waterfall_labels", "all")
    if mode == "none":
        return []
    texts = []
    for i, curve in enumerate(sorted(curves, key=lambda c: c.palette_slot)):
        if mode == "every" and i % figure.get("waterfall_every", 1):
            continue
        text = ax.annotate(f"{curve.k_value:.4g}", xy=(curve.offset + 0.5, 1.01),
                           xycoords=("data", "axes fraction"),
                           xytext=(0, figure.get("waterfall_label_gap", 0)), textcoords="offset points",
                           fontsize=figure.get("waterfall_label_size", params.get("tick_label_size", 6)),
                           rotation=figure.get("waterfall_label_rotation", 0),
                           fontfamily=params["font_family"],
                           color=figure.get("waterfall_label_color", params.get("ink_color", "#000000")),
                           ha="center", va="bottom", annotation_clip=False)
        texts.append(text)
    return texts


def _thin_labels(fig, texts):
    if not texts:
        return
    for text in texts:
        text.set_visible(True)
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    bounds = [t.get_window_extent(renderer).expanded(1.12, 1.1) for t in texts]
    keep = [0]
    if len(texts) > 1 and not bounds[0].overlaps(bounds[-1]):
        keep.append(len(texts) - 1)
    for i in range(1, len(texts) - 1):
        if not any(bounds[i].overlaps(bounds[j]) for j in keep):
            keep.append(i)
    for i, text in enumerate(texts):
        text.set_visible(i in keep)


def _legend_overlaps(ax, box):
    box = box.expanded(1.03, 1.03)
    for line in ax.lines:
        if not line.get_visible():
            continue
        path = line.get_transform().transform_path(line.get_path())
        # Path intersection includes crossing segments, not just sampled points.
        if path.intersects_bbox(box, filled=False):
            return True
    return False


class _CurveLayout:
    """以毫米计算画布。图例单独预留空间，避免图例挤占轴框后破坏锁定的宽高比。"""

    def __init__(self, ax, width, height, ratio, margins, title, base, export_dpi):
        self.ax, self.fig = ax, ax.figure
        self.width, self.height = width, height
        self.ratio = ratio
        self.margins, self.title = margins, title
        self.base = base
        self.export_dpi = export_dpi

    def _size(self, margins):
        plot_width = self.width - margins["left"] - margins["right"]
        vertical = margins["bottom"] + margins["top"]
        plot_height = plot_width / self.ratio if self.ratio else self.height - vertical
        return plot_width, plot_height, plot_height + vertical

    def _place_axes(self, margins):
        _, _, height = self._size(margins)
        if height < 20:
            margins["top"] += 20 - height
            height = 20.0
        self.margins, self.height = margins, height
        self.fig.set_size_inches(self.width / self.base.MM_PER_INCH, height / self.base.MM_PER_INCH)
        rect, _ = self.base._compute_rects(self.width, height, margins, None)
        self.ax.set_position(self.base._fraction_rect(rect, self.width, height))

    def fit_axes(self):
        # 在图例出现前量取刻度、轴名、公共指数和标题的留白。调整左右边距时
        # 必须重新计算整图高度；不能直接把轴框宽高比套在整张图上。
        for _ in range(6):
            w, h, height = self._size(self.margins)
            if min(w, h) < 10:
                raise self.base.RenderError("绘图区不足 10 mm，请增大图片宽度或减小留白。")
            if height > 300:
                raise self.base.RenderError("按当前轴框比例计算的图片高度超过 300 mm，请减小图片宽度或留白。")
            self._place_axes(self.margins)
            self.overflow = self.base._measure_overflow(self.fig, [self.ax])
            changed = False
            for side, fraction in self.overflow.items():
                over = fraction * (self.width if side in ("left", "right") else self.height)
                need = over + 1.2
                if self.title and side == self.title["side"]:
                    need = max(need, self.base.title_margin_need_mm(self.title, over))
                if need > self.margins[side] + 0.01:
                    self.margins[side] = need
                    changed = True
            if not changed:
                return
        raise self.base.RenderError("坐标轴标签无法在当前尺寸内排下，请增大图片宽度或减小字号。")

    def place_external(self, legend, side, size):
        """按实测文字边界放置图外图例。无法容纳时不改动轴框，留给下一候选布局。"""
        vertical = side in ("top", "bottom")
        mm = self.base.MM_PER_INCH / self.fig.dpi
        legend_w, legend_h = size * mm
        if legend_w > self.width - 2.4:
            return False
        gap = 2 * self.base.MM_PER_INCH / 72
        offset = self.overflow[side] * (self.height if vertical else self.width) + gap
        over = offset + (legend_h if vertical else legend_w)
        margins = self.margins.copy()
        margins[side] = max(margins[side], over + 1.2)
        if self.title and side == self.title["side"]:
            margins[side] = max(margins[side], self.base.title_margin_need_mm(self.title, over))
        w, h, height = self._size(margins)
        if min(w, h) < 10 or height > 300 or (not vertical and legend_h > h):
            return False
        self._place_axes(margins)
        x, y = margins["left"], self.height - margins["top"]
        if vertical:
            x = min(x, self.width - 1.2 - legend_w)
            y = y + offset if side == "top" else margins["bottom"] - offset
        else:
            x = x - offset if side == "left" else x + w + offset
        legend.set_bbox_to_anchor((x / self.width, y / self.height), transform=self.fig.transFigure)
        self.overflow = self.base._measure_overflow(self.fig, [self.ax])
        self.overflow[side] = max(self.overflow[side], over / (self.height if vertical else self.width))
        return True


def _legend_size(legend, renderers):
    # 不同分辨率的字体行高取整误差在多行图例中会累积。只用 1×1 的渲染器
    # 测各输出档的文字，不为高清导出重复分配整幅画布。
    # Matplotlib 3.11 的多行文本还会读取 Figure 的 DPI。两者不一致时行距会重复缩放。
    fig = legend.figure
    dpi = fig.dpi
    sizes = []
    try:
        for renderer in renderers:
            fig.set_dpi(renderer.dpi)
            sizes.append(legend.get_window_extent(renderer).size * (dpi / renderer.dpi))
    finally:
        fig.set_dpi(dpi)
    return np.max(sizes, axis=0)


def _wrap_to_fit(legend, labels, wrap, renderers, width_px):
    """字数只作上限；按真实字体宽度收窄超长中英文图例。"""
    width, height = _legend_size(legend, renderers)
    while width > width_px and wrap > 4:
        wrap = max(4, int(wrap * min(0.8, width_px / width)))
        for text, label in zip(legend.get_texts(), labels):
            text.set_text(textwrap.fill(label, width=wrap))
        width, height = _legend_size(legend, renderers)
    return np.array([width, height])


def _legend(layout, presentation, params, handles):
    ax = layout.ax
    figure = presentation.figure
    position = figure.get("legend_position", "template")
    if position == "none" or not handles:
        return None
    rank = {key: i for i, key in enumerate(presentation.legend_order)}
    handles = sorted(handles, key=lambda item: rank.get(item[0], len(rank) + item[3]))
    kwargs = dict(labelcolor=params.get("ink_color", "#000000"),
                  prop={"family": params["font_family"], "size": params.get("legend_size", 6)},
                  frameon=figure.get("legend_frame", False),
                  facecolor=figure.get("legend_background", "#FFFFFF"), framealpha=figure.get("legend_alpha", 0.8),
                  labelspacing=figure.get("legend_spacing", 0.5),
                  handlelength=figure.get("legend_handlelength", 2))
    lines = [v[1] for v in handles]
    labels = [v[2] for v in handles]
    wrap = figure.get("legend_wrap", 32)
    wrapped = [textwrap.fill(label, width=wrap) for label in labels]
    columns = min(figure.get("legend_columns", 1), len(handles))
    renderer = ax.figure.canvas.get_renderer()
    renderers = [RendererAgg(1, 1, d) for d in sorted({72, 80, 300, 600, layout.export_dpi})] + [renderer]
    if position == "template":
        position = "outside_top" if params.get("legend_mode") == "above" else "auto"
    if not position.startswith("outside_"):
        auto = position == "auto"
        locations = ("upper right", "upper left", "lower right", "lower left", "center") if auto else (position,)
        anchors = {"upper right": "NE", "upper left": "NW", "lower right": "SE",
                   "lower left": "SW", "center": "C"}
        for count in ((columns,) if auto else dict.fromkeys((columns, 1))):
            legend = ax.legend(lines, wrapped, loc=locations[0], ncols=count, **kwargs)
            size = _legend_size(legend, renderers) if auto else _wrap_to_fit(
                legend, labels, wrap, renderers, ax.bbox.width - params.get("legend_size", 6) * ax.figure.dpi / 72)
            for location in locations:
                legend.set_loc(location)
                box = legend.get_window_extent(renderer)
                # 跨 DPI 取最大尺寸时保持定位点不动。例如右上角图例只向左下扩展。
                box = Bbox.from_bounds(0, 0, *np.maximum(size, box.size)).anchored(anchors[location], box)
                if not ax.bbox.contains(*box.min) or not ax.bbox.contains(*box.max):
                    continue
                if not auto or not _legend_overlaps(ax, box):
                    return legend

    # 优先保留指定位置、列数和换行设置。图外下方可沿用全宽，长图例无需缩小字体。
    locations = {"top": "lower left", "bottom": "upper left", "right": "upper left", "left": "upper right"}
    preferred = position.removeprefix("outside_") if position.startswith("outside_") else "bottom"
    width_px = (layout.width - 2.4) * ax.figure.dpi / layout.base.MM_PER_INCH
    for side in dict.fromkeys((preferred, "bottom")):
        for count in dict.fromkeys((columns, 1, 2, 3, 4, 6, 8, 12)):
            if count > len(handles):
                continue
            legend = ax.legend(lines, wrapped, loc=locations[side], borderaxespad=0, ncols=count, **kwargs)
            size = _wrap_to_fit(legend, labels, wrap, renderers, width_px)
            if layout.place_external(legend, side, size):
                return legend
            if side in ("left", "right") and size[0] > width_px * 0.4:
                size = _wrap_to_fit(legend, labels, wrap, renderers, width_px * 0.4)
                if layout.place_external(legend, side, size):
                    return legend
    raise layout.base.RenderError("图例无法在当前画布内排下，请增大图片宽度、缩短图例或减小图例字号。")


def render_presentation(snapshot, style, overrides, options, dpi, presentation):
    from bandscope.exporting import publication_renderers as base
    p = Figure1DPresentation.from_dict(presentation.to_dict() if isinstance(presentation, Figure1DPresentation)
                                      else presentation)
    params = base._font_style_params(style, overrides)
    params.update(p.figure)
    width = float(options.width_mm)
    height = options.resolved_height_mm("1d")
    ratio = (snapshot.payload.get("curve_view") or {}).get("width_over_height")
    if ratio is not None and (not np.isfinite(ratio) or ratio <= 0):
        raise base.RenderError("当前绘图区宽高比无效，请重置视图后重新导出。")
    fig = base._new_figure(width, height, dpi, bool(options.transparent))
    # 缩略图、主预览、位图及矢量文件采用相同的字形度量和图例避让结果。
    fig.set_dpi(base.LAYOUT_DPI)
    if not options.transparent:
        fig.set_facecolor(params.get("canvas_color", "#FFFFFF"))
    ax = fig.add_axes([0.18, 0.18, 0.68, 0.68])
    ax.set_facecolor("none" if options.transparent else params.get("canvas_color", "#FFFFFF"))
    curves = ordered_curves(snapshot, p)
    waterfall = snapshot.view == "waterfall"
    visible, handles = [], []
    for curve in curves:
        config = curve_style(curve, p, params, waterfall, snapshot.payload.get("palette_span", len(curves)))
        x, y = np.asarray(curve.x), np.asarray(curve.y)
        if not config["visible"] or not np.any(np.isfinite(x) & np.isfinite(y)):
            continue
        if config["linestyle"] == "none" and not config["marker"]:
            raise base.RenderError("可见曲线必须显示线条或标记，请选择一种绘制方式。")
        line, = ax.plot(x, y, color=config["color"], linestyle=config["linestyle"],
                        linewidth=config["linewidth"], alpha=config["alpha"], marker=config["marker"],
                        markersize=config["markersize"], markevery=config["markevery"],
                        markerfacecolor=config["color"] if config["marker_filled"] else "none",
                        markeredgecolor=config["color"], gid=curve.curve_id)
        visible.append(curve)
        label = config["label"]
        explicit = p.curves.get(curve.curve_id, {})
        if curve.is_base and snapshot.view == "1d_comparison" and "label" not in explicit:
            label = f"{figure_label('Reference', options.effective_language)} - {label}"
        meaningful_single = snapshot.view != "1d" or bool(snapshot.payload["curve"].get("label"))
        meaningful_single |= "label" in explicit or explicit.get("legend", False)
        if config["legend"] and label and meaningful_single:
            handles.append((curve.curve_id, line, label, len(handles)))
    if not visible:
        fig.clear()
        raise base.RenderError("至少显示一条有有效数据的曲线才能导出。")
    ax.margins(x=0.02, y=0.08)
    if waterfall:
        step = float(snapshot.payload["offset_step"])
        ax.set_xlim(-0.1, max(1.25, (len(curves) - 1) * step + 1.1))
    # E 轴翻转是画面镜像：与外观里的轴反向合成一次方向，刻度按最终方向定。
    flip_axis = snapshot.payload.get("flip_axis")
    for name in ("x", "y"):
        if f"{name}lim" in p.figure:
            getattr(ax, f"set_{name}lim")(p.figure[f"{name}lim"])
        if bool(p.figure.get(f"{name}_reverse", False)) ^ (flip_axis == name):
            getattr(ax, f"invert_{name}axis")()
        lo, hi = getattr(ax, f"get_{name}lim")()
        axis = getattr(ax, f"{name}axis")
        default_ticks = int(overrides.get("axis_nticks", params.get("max_major_ticks", 5)))
        base._apply_formatter(axis, base.nice_ticks(lo, hi, p.figure.get(f"{name}_ticks", default_ticks)), lo, hi)
        if p.figure.get(f"{name}_minor", False):
            axis.set_minor_locator(AutoMinorLocator())
    base._style_axes_frame(ax, params, overrides, "1d")
    ax.tick_params(which="both", direction=params.get("tick_direction", "out"),
                   color=p.figure.get("tick_color", params.get("ink_color", "#000000")))
    ax.tick_params(axis="x", labelbottom=p.figure.get("x_ticklabels", True))
    ax.tick_params(axis="y", labelleft=p.figure.get("y_ticklabels", True))
    ax.xaxis.get_offset_text().set_visible(p.figure.get("x_ticklabels", True))
    ax.yaxis.get_offset_text().set_visible(p.figure.get("y_ticklabels", True))
    if p.figure.get("major_grid", False):
        ax.grid(True, which="major", color=params.get("ink_color", "#000000"), alpha=0.18, linewidth=0.4)
    if p.figure.get("minor_grid", False):
        ax.xaxis.set_minor_locator(AutoMinorLocator())
        ax.yaxis.set_minor_locator(AutoMinorLocator())
        ax.grid(True, which="minor", color=params.get("ink_color", "#000000"), alpha=0.1, linewidth=0.3)
    base._style_axis_labels(ax, params, *resolve_axis_labels(snapshot, overrides))
    ax.xaxis.labelpad = ax.yaxis.labelpad = p.figure.get("labelpad", 2)
    base._add_panel_label(ax, overrides, params)
    labels = _waterfall_labels(ax, visible, p, params) if waterfall else []
    # References must not enlarge data limits or change automatic scientific ranges.
    xlim, ylim = ax.get_xlim(), ax.get_ylim()
    _draw_annotations(ax, p, params)
    ax.set_xlim(xlim)
    ax.set_ylim(ylim)
    title_plan = base.plan_title(snapshot, overrides, params, width)
    layout = _CurveLayout(ax, width, height, ratio, base._initial_margins(params), title_plan, base, options.dpi)
    try:
        layout.fit_axes()
        if labels and p.figure.get("waterfall_labels") == "auto":
            _thin_labels(fig, labels)
            layout.fit_axes()
            _thin_labels(fig, labels)
        legend = _legend(layout, p, params, handles)
    except base.RenderError:
        fig.clear()
        raise
    base.place_title(fig, title_plan, width, layout.height, layout.margins, None, layout.overflow)
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    canvas = Bbox.from_bounds(0, 0, fig.bbox.width, fig.bbox.height)
    artists = ([legend] if legend is not None else []) + [v for v in labels if v.get_visible()]
    for artist in artists:
        box = artist.get_window_extent(renderer)
        if box.x0 < canvas.x0 - 1 or box.x1 > canvas.x1 + 1 or box.y0 < canvas.y0 - 1 or box.y1 > canvas.y1 + 1:
            fig.clear()
            if artist is legend:
                raise base.RenderError("图例超出画布，请增大图片宽度或减小图例字号。")
            raise base.RenderError("瀑布图标签超出画布，请减少标签、减小字号或增大图片尺寸。")
    base.apply_manual_annotation_positions(fig, overrides)
    fig.set_dpi(dpi)
    return fig
