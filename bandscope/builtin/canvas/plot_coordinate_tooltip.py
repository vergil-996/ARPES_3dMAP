import math

from matplotlib.transforms import Bbox

import bandscope.ui.theme as theme


class PlotCoordinateTooltip:
    """Show data coordinates in a floating annotation above a Matplotlib plot.

    The bubble is drawn unclipped, so it regularly reaches past the axes box.
    A blit pass only repaints what it knows about: whatever it paints outside
    the cached axes background stays in the Agg buffer and piles up, one
    fragment per mouse event, until the whole canvas is repainted. Every pass
    therefore restores the area the previous pass touched and blits the union
    of the axes box, that area and what the current pass painted.
    """

    SUPPORTED_VIEWS = {"2d", "1d", "1d_comparison", "waterfall"}

    #: Antialiasing slack around a measured extent, in display pixels.
    _MARGIN = 2.0
    #: Extents at or below this are un-laid-out artists, not real paint area.
    _MIN_EXTENT = 2.0

    def __init__(
        self,
        canvas,
        axes,
        context_provider,
        active_provider=None,
        external_blit_provider=None,
        overlay_artists_provider=None,
    ):
        self.canvas = canvas
        self.axes = axes
        self.context_provider = context_provider
        self.active_provider = active_provider
        self.external_blit_provider = external_blit_provider
        self.overlay_artists_provider = overlay_artists_provider
        self.annotation = None
        self._background = None
        #: Whole-figure background: the only clean source for the margins,
        #: where the bubble is painted but the axes background has no pixels.
        self._figure_background = None
        #: Area the last overlay pass touched; the next pass has to restore it.
        self._painted = None
        self.motion_cid = canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.leave_cid = canvas.mpl_connect("figure_leave_event", self._on_leave)
        self.draw_cid = canvas.mpl_connect("draw_event", self._on_draw)
        self.resize_cid = canvas.mpl_connect("resize_event", self._on_resize)

    def disconnect(self):
        """断开绑定的 matplotlib 事件回调（渲染面销毁时调用）。"""
        for attribute in ("motion_cid", "leave_cid", "draw_cid", "resize_cid"):
            cid = getattr(self, attribute, None)
            if cid is None:
                continue
            try:
                self.canvas.mpl_disconnect(cid)
            except Exception:
                pass
            setattr(self, attribute, None)

    @staticmethod
    def _format_value(value):
        numeric_value = float(value)
        if abs(numeric_value) < 5e-13:
            numeric_value = 0.0
        return f"{numeric_value:.6g}"

    @staticmethod
    def _axis_labels(context):
        view = context.get("view")
        if view == "2d":
            plot_axes = context.get("plot_axes") or {}
            return (
                str(plot_axes.get("x_label") or "x"),
                str(plot_axes.get("y_label") or "y"),
            )
        if view == "waterfall":
            return (
                str(context.get("xlabel") or "x"),
                str(context.get("ylabel") or "y"),
            )
        return (
            str(context.get("xlabel") or "x"),
            str(context.get("ylabel") or "Intensity (a.u.)"),
        )

    def _is_active(self):
        if self.active_provider is None:
            return True
        try:
            return bool(self.active_provider())
        except (AttributeError, RuntimeError):
            return False

    def _current_context(self):
        try:
            context = self.context_provider()
        except (AttributeError, RuntimeError):
            return None
        if not isinstance(context, dict) or context.get("view") not in self.SUPPORTED_VIEWS:
            return None
        return context

    def _ensure_annotation(self):
        if self.annotation is not None and self.annotation in self.axes.texts:
            return self.annotation

        self.annotation = self.axes.annotate(
            "",
            xy=(0.0, 0.0),
            xytext=(14, 14),
            textcoords="offset points",
            color=theme.TEXT_1,
            fontsize=10,
            ha="left",
            va="bottom",
            bbox={
                "boxstyle": "round,pad=0.45",
                "facecolor": theme.BG_3,
                "edgecolor": theme.BORDER_HEX,
                "linewidth": 0.8,
                "alpha": 0.96,
            },
            arrowprops={
                "arrowstyle": "->",
                "color": theme.TEXT_1,
                "linewidth": 0.8,
            },
            annotation_clip=False,
            zorder=1000,
        )
        self.annotation.set_animated(self._supports_blit())
        self.annotation.set_visible(False)
        return self.annotation

    def _supports_blit(self):
        return bool(
            getattr(self.canvas, "supports_blit", False)
            and hasattr(self.canvas, "copy_from_bbox")
            and hasattr(self.canvas, "restore_region")
            and hasattr(self.canvas, "blit")
        )

    def _figure_box(self):
        """Figure extent in display coordinates, or None when it is unknown."""
        figure = None
        getter = getattr(self.axes, "get_figure", None)
        if callable(getter):
            try:
                figure = getter()
            except (AttributeError, RuntimeError):
                figure = None
        if figure is None:
            figure = getattr(self.canvas, "figure", None)
        box = getattr(figure, "bbox", None)
        if box is None or getattr(box, "width", 0.0) <= 0 or getattr(box, "height", 0.0) <= 0:
            return None
        return box

    def _renderer(self):
        getter = getattr(self.canvas, "get_renderer", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except (AttributeError, RuntimeError):
            return None

    def _artist_extent(self, artist):
        """Display area an artist actually paints.

        ``get_window_extent`` covers the text itself but not the bubble box or
        the arrow, so both are measured as well. Only meaningful once the
        artist has been drawn: before that the box patch still sits at the
        origin with a unit extent.
        """
        renderer = self._renderer()
        targets = [artist]
        patch_getter = getattr(artist, "get_bbox_patch", None)
        if callable(patch_getter):
            try:
                targets.append(patch_getter())
            except (AttributeError, RuntimeError):
                pass
        targets.append(getattr(artist, "arrow_patch", None))
        boxes = []
        for target in targets:
            if target is None:
                continue
            try:
                box = target.get_window_extent(renderer)
                if box is None or box.width <= self._MIN_EXTENT or box.height <= self._MIN_EXTENT:
                    continue
            except (AttributeError, RuntimeError, TypeError, ValueError):
                continue
            boxes.append(box)
        if not boxes:
            return None
        return Bbox.union(boxes)

    def _overlay_region(self, artists):
        """Area this pass has to blit, clipped to the figure.

        Call it after the artists are painted: their real extents only exist
        then.
        """
        boxes = [self.axes.bbox]
        if self._painted is not None:
            boxes.append(self._painted)
        for artist in artists:
            box = self._artist_extent(artist)
            if box is not None:
                boxes.append(box)
        region = Bbox.union(boxes)
        region = Bbox.from_extents(
            region.x0 - self._MARGIN,
            region.y0 - self._MARGIN,
            region.x1 + self._MARGIN,
            region.y1 + self._MARGIN,
        )
        figure_box = self._figure_box()
        if figure_box is None:
            return region
        clipped = Bbox.intersection(region, figure_box)
        return clipped if clipped is not None else self.axes.bbox

    def _touches_margins(self, region):
        """Did ``region`` reach outside the axes box, where the bubble lands?"""
        axes_box = self.axes.bbox
        return bool(
            region.x0 < axes_box.x0
            or region.x1 > axes_box.x1
            or region.y0 < axes_box.y0
            or region.y1 > axes_box.y1
        )

    def _on_draw(self, _event):
        # A full draw repaints the whole buffer: nothing is left to restore.
        self._painted = None
        if not self._supports_blit():
            self._background = None
            self._figure_background = None
            return
        try:
            self._background = self.canvas.copy_from_bbox(self.axes.bbox)
        except (AttributeError, RuntimeError):
            self._background = None
        figure_box = self._figure_box()
        if figure_box is None:
            self._figure_background = None
            return
        try:
            self._figure_background = self.canvas.copy_from_bbox(figure_box)
        except (AttributeError, RuntimeError):
            self._figure_background = None

    def _on_resize(self, _event):
        self._background = None
        self._figure_background = None
        self._painted = None

    def _external_blit_will_draw(self, event):
        if self.external_blit_provider is None:
            return False
        try:
            return bool(self.external_blit_provider(event))
        except (AttributeError, RuntimeError, TypeError):
            return False

    def _visible_artists(self, annotation):
        artists = list(self.overlay_artists_provider() if self.overlay_artists_provider else ())
        if annotation is not None:
            artists.append(annotation)
        unique = {id(artist): artist for artist in artists if artist is not None
                  and artist.axes is self.axes and artist.get_visible()}
        return sorted(unique.values(), key=lambda artist: artist.get_zorder())

    def _redraw_overlay(self):
        if not self._supports_blit() or self._background is None:
            self.canvas.draw_idle()
            return False

        artists = self._visible_artists(self.annotation)
        previous = self._painted
        margins_dirty = previous is not None and self._touches_margins(previous)
        if margins_dirty and self._figure_background is None:
            # Restoring outside the axes needs a clean margin background;
            # without one a full redraw is the only way to drop the residue.
            self.canvas.draw_idle()
            return False

        try:
            if margins_dirty:
                # The bubble reached past the axes box last pass. Restore the
                # whole figure, then lay the shared axes background on top so a
                # freshly blitted preview still wins inside the axes.
                self.canvas.restore_region(self._figure_background)
            self.canvas.restore_region(self._background)
            # The cached backgrounds exclude animated crop artists. Every
            # tooltip-only refresh must repaint them too, including hide/leave.
            for artist in artists:
                self.axes.draw_artist(artist)
            region = self._overlay_region(artists)
            self.canvas.blit(region)
            self._painted = region
            return True
        except (AttributeError, RuntimeError):
            self._background = None
            self._figure_background = None
            self._painted = None
            self.canvas.draw_idle()
            return False

    def _position_annotation(self, annotation, event):
        axes_bounds = self.axes.get_window_extent()
        place_left = event.x > axes_bounds.x0 + axes_bounds.width * 0.62
        place_below = event.y > axes_bounds.y0 + axes_bounds.height * 0.72
        annotation.set_position(((-14 if place_left else 14), (-14 if place_below else 14)))
        annotation.set_ha("right" if place_left else "left")
        annotation.set_va("top" if place_below else "bottom")

    def _on_motion(self, event):
        context = self._current_context()
        if (
            context is None
            or not self._is_active()
            or event.inaxes is not self.axes
            or event.xdata is None
            or event.ydata is None
            or not math.isfinite(float(event.xdata))
            or not math.isfinite(float(event.ydata))
        ):
            self.hide()
            return

        annotation = self._ensure_annotation()
        x_label, y_label = self._axis_labels(context)
        annotation.xy = (float(event.xdata), float(event.ydata))
        converter = context.get("data_from_display")
        x, y = converter(*annotation.xy) if callable(converter) else annotation.xy
        annotation.set_text(
            f"{x_label}: {self._format_value(x)}\n"
            f"{y_label}: {self._format_value(y)}"
        )
        self._position_annotation(annotation, event)
        annotation.set_visible(True)
        if self._external_blit_will_draw(event):
            # A crop selector restores only the axes box and paints the bubble
            # for us: mark the whole figure so the next pass of ours restores
            # the margins and repaints every overlay artist on top of them.
            figure_box = self._figure_box()
            if figure_box is not None:
                self._painted = figure_box
            return
        self._redraw_overlay()

    def _on_leave(self, _event):
        self.hide()

    def hide(self, redraw=True):
        if self.annotation is None or not self.annotation.get_visible():
            return
        self.annotation.set_visible(False)
        if redraw:
            self._redraw_overlay()

    def clear(self, redraw=True):
        """Drop the bubble and the pixels it painted, visible or not.

        ``hide`` returns early once the bubble is already hidden, which leaves
        whatever it painted in the buffer. View blur and surface hand-over use
        this: the cell must not stay on the last hover bubble.
        """
        if self.annotation is not None:
            self.annotation.set_visible(False)
        if redraw and self._painted is not None:
            self._redraw_overlay()
