# -*- coding: utf-8 -*-
"""每视图渲染面与自定义页宿主。

包含：
- `ViewFrameHost`：圆角裁剪 + 聚焦描边容器（自定义页与内置渲染面共用）。
- `BuiltinSurface2D`：真实 `BandScopeFigureCanvas`（分数 DPI 修复、圆角裁剪、
  2D 色图 / 1D 曲线与 2D 叠加层绘制）。
- `BuiltinSurface3D`：几何/采样由纯数学 `VolumeGeometry` 提供；仅在原生桌面平台
  尝试嵌入 PyVista `QtInteractor` 做体渲染，`QT_QPA_PLATFORM=offscreen` 下绝不创建
  Win32 QVTK 原生窗口。
- `CanvasViewController`：`PageViewController` 实现，负责主题/焦点转发、状态导出
  恢复与销毁。
"""
from __future__ import annotations

import copy
import importlib.util
import logging
import math
import os
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from PyQt5.QtCore import QObject, QRectF, Qt
from PyQt5.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from matplotlib import transforms as mtransforms
from matplotlib.figure import Figure

import bandscope.ui.theme as theme
from bandscope.builtin.canvas.axis_title_controller import (
    AxisTitleController,
    AxisTitleDialog,
    AxisTitleState,
    RESTORE_DEFAULT_TEXT,
    axis_title_key,
)
from bandscope.builtin.canvas.geometry2d import Canvas2DMapper, Map2DTransform
from bandscope.builtin.canvas.plot_coordinate_tooltip import PlotCoordinateTooltip
from bandscope.builtin.canvas.geometry3d import VolumeGeometry
from bandscope.contracts.canvas import (
    Box3D,
    CurveOverlay2D,
    Handle2D,
    Handle3D,
    ImageOverlay2D,
    Label3D,
    Line2D,
    ParticleCloud3D,
    Plane3D,
    Point2D,
    Point3D,
    Polygon2D,
    Polyline2D,
    Polyline3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import Curve, DataKind, DataSnapshot, Map2D
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas
from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

_LOGGER = logging.getLogger("bandscope.canvas.surfaces")

_QT_APP = None


def ensure_qt_attributes() -> None:
    """在 QApplication 创建前补上 BandScope 的 Qt 属性（与旧启动顺序一致）。"""
    try:
        from PyQt5.QtCore import QCoreApplication, Qt as QtCore
    except Exception:
        return
    if QCoreApplication.instance() is not None:
        return
    for attribute_name in (
        "AA_EnableHighDpiScaling",
        "AA_UseHighDpiPixmaps",
        "AA_DontCreateNativeWidgetSiblings",
    ):
        attribute = getattr(QtCore, attribute_name, None)
        if attribute is not None:
            try:
                QCoreApplication.setAttribute(attribute, True)
            except Exception:
                pass


def ensure_qt_application():
    """需要创建 QWidget 时确保存在 QApplication（并保留引用）。"""
    global _QT_APP
    ensure_qt_attributes()
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    _QT_APP = app
    return app


def sync_figure_to_canvas(canvas) -> None:
    """让 figure 物理像素与画布逻辑尺寸 × devicePixelRatio 一致。

    与 `FigureCanvasQT.resizeEvent` 的换算一致；在 widget 尚未 show/resize 的离屏
    测试里也需要显式同步，否则 Qt 高 DPI 缩放下 figure 逻辑尺寸会与鼠标逻辑像素错位。
    """
    figure = getattr(canvas, "figure", None)
    if figure is None:
        return
    try:
        width = float(canvas.width())
        height = float(canvas.height())
        getter = getattr(canvas, "devicePixelRatioF", None)
        ratio = float(getter()) if callable(getter) else 1.0
        if ratio <= 0.0:
            ratio = 1.0
        dpi = float(figure.dpi)
        if width > 0.0 and height > 0.0 and dpi > 0.0:
            figure.set_size_inches(width * ratio / dpi, height * ratio / dpi, forward=False)
    except Exception:
        _LOGGER.debug("画布与 figure 尺寸同步失败", exc_info=True)


def _theme_color(token: str, fallback: str = "#808080"):
    from PyQt5.QtGui import QColor

    try:
        value = theme.token_color(token)
        return QColor(value)
    except Exception:
        return QColor(fallback)


class ViewFrameHost(QWidget):
    """视图画面区宿主：圆角裁剪 + 聚焦描边 + 主题刷新。"""

    def __init__(self, parent: Optional[QWidget] = None, *, radius: int = SURFACE_CORNER_RADIUS):
        super().__init__(parent)
        self.setObjectName("canvas_view_host")
        self._radius = max(0, int(radius))
        self._focused = False
        self._theme_name = ""
        self._content: Optional[QWidget] = None
        self._native_content = False
        self._overlay_frame: Any = None
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.setAttribute(Qt.WA_StyledBackground, False)

    # ---- 内容 ---------------------------------------------------------
    def set_content(self, widget: Optional[QWidget], *, native: bool = False) -> None:
        self._native_content = bool(native)
        if widget is None:
            return
        self._content = widget
        if self._layout.indexOf(widget) < 0:
            self._layout.addWidget(widget)
        widget.show()
        self._update_mask()

    def add_companion(self, widget: Optional[QWidget]) -> None:
        if widget is None or widget is self._content:
            return
        if self._layout.indexOf(widget) < 0:
            self._layout.addWidget(widget)
        widget.show()

    @property
    def content(self) -> Optional[QWidget]:
        return self._content

    @property
    def corner_radius(self) -> int:
        return self._radius

    # ---- 圆角遮罩 -----------------------------------------------------
    def _update_mask(self) -> None:
        if self._radius <= 0 or self._content is None or self._native_content:
            return
        try:
            from PyQt5.QtGui import QPainterPath, QRegion

            rect = QRectF(self.rect())
            if rect.width() <= 0.0 or rect.height() <= 0.0:
                return
            path = QPainterPath()
            path.addRoundedRect(rect, float(self._radius), float(self._radius))
            region = QRegion(path.toFillPolygon().toPolygon())
            if not region.isEmpty():
                self.setMask(region)
        except Exception:
            _LOGGER.debug("视图宿主圆角遮罩更新失败", exc_info=True)

    def resizeEvent(self, event):  # noqa: N802 - Qt 命名
        super().resizeEvent(event)
        self._update_mask()
        self._sync_companion_overlay()

    def showEvent(self, event):  # noqa: N802
        super().showEvent(event)
        self._sync_companion_overlay()

    # ---- 聚焦与主题 ---------------------------------------------------
    def set_focused(self, focused: bool) -> None:
        focused = bool(focused)
        if focused == self._focused:
            return
        self._focused = focused
        self.update()

    def is_focused(self) -> bool:
        return self._focused

    def focus_ring_width(self) -> int:
        return 2 if self._focused else 1

    def set_theme_name(self, name: str) -> None:
        self._theme_name = str(name or "")
        self.apply_theme()

    def theme_name(self) -> str:
        return self._theme_name

    def apply_theme(self) -> None:
        if self._overlay_frame is not None:
            try:
                self._overlay_frame.apply_theme()
            except Exception:
                pass
        self.update()

    def _sync_companion_overlay(self) -> None:
        if self._overlay_frame is not None:
            try:
                self._overlay_frame.sync()
            except Exception:
                pass

    # ---- 原生 3D 描边浮窗（仅原生平台使用） --------------------------
    def attach_native_overlay_frame(self) -> None:
        if self._overlay_frame is not None:
            return
        try:
            from bandscope.ui.frame_overlay import ViewFrameOverlay

            self._overlay_frame = ViewFrameOverlay(
                self, inset=0, ring_width=2, radius=self._radius
            )
        except Exception:
            _LOGGER.debug("原生描边浮窗创建失败", exc_info=True)
            self._overlay_frame = None

    def detach_native_overlay_frame(self) -> None:
        frame = self._overlay_frame
        self._overlay_frame = None
        if frame is None:
            return
        try:
            frame.hide()
            frame.setParent(None)
            frame.deleteLater()
        except Exception:
            pass

    # ---- 绘制 ---------------------------------------------------------
    def paintEvent(self, _event):  # noqa: N802
        try:
            from PyQt5.QtGui import QPainter, QPainterPath, QPen

            painter = QPainter(self)
            try:
                painter.setRenderHint(QPainter.Antialiasing, True)
                rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
                if rect.width() <= 0.0 or rect.height() <= 0.0:
                    return
                radius = float(max(0, self._radius))
                path = QPainterPath()
                path.addRoundedRect(rect, radius, radius)
                color = (
                    _theme_color("ACCENT", "#3b82f6")
                    if self._focused
                    else _theme_color("BORDER_HEX", "#3f3f46")
                )
                painter.setBrush(Qt.NoBrush)
                painter.setPen(QPen(color, self.focus_ring_width()))
                painter.drawPath(path)
            finally:
                painter.end()
        except Exception:
            _LOGGER.debug("视图宿主描边绘制失败", exc_info=True)


# --------------------------------------------------------------------------- Qt 输入桥接


def _qt_button(button: Any) -> str:
    try:
        from PyQt5.QtCore import Qt as QtCore

        if button == QtCore.LeftButton:
            return "left"
        if button == QtCore.RightButton:
            return "right"
        if button == QtCore.MiddleButton:
            return "middle"
    except Exception:
        pass
    return "none"


def _qt_modifiers(modifiers: Any) -> frozenset:
    names = set()
    try:
        from PyQt5.QtCore import Qt as QtCore

        if modifiers & QtCore.ShiftModifier:
            names.add("shift")
        if modifiers & QtCore.ControlModifier:
            names.add("ctrl")
        if modifiers & QtCore.AltModifier:
            names.add("alt")
    except Exception:
        pass
    return frozenset(names)


def _event_position(event: Any):
    for name in ("localPos", "position", "pos"):
        getter = getattr(event, name, None)
        if not callable(getter):
            continue
        try:
            point = getter()
            return float(point.x()), float(point.y())
        except Exception:
            continue
    return 0.0, 0.0


def _is_right_button_menu_event(event: Any) -> bool:
    """识别右键按下 / 上下文菜单请求事件。"""
    try:
        from PyQt5.QtCore import QEvent, Qt as QtCore

        event_type = event.type()
        if event_type == QEvent.ContextMenu:
            return True
        if event_type == QEvent.MouseButtonPress:
            return event.button() == QtCore.RightButton
    except Exception:
        pass
    return False


def _global_position(watched: Any, vx: float, vy: float) -> Any:
    """把控件局部坐标换算成屏幕全局坐标；无法换算时退回局部坐标。"""
    try:
        from PyQt5.QtCore import QPoint

        point = QPoint(int(round(float(vx))), int(round(float(vy))))
        mapper = getattr(watched, "mapToGlobal", None)
        if callable(mapper):
            return mapper(point)
        return point
    except Exception:
        return None


def _phase_from_mouse_event(event: Any) -> Optional[str]:
    try:
        from PyQt5.QtCore import QEvent

        event_type = event.type()
        if event_type == QEvent.MouseButtonPress:
            return "press"
        if event_type == QEvent.MouseButtonDblClick:
            return "double_click"
        if event_type == QEvent.MouseMove:
            return "move"
        if event_type == QEvent.MouseButtonRelease:
            return "release"
        if event_type == QEvent.Wheel:
            return "wheel"
    except Exception:
        pass
    return None


def _pressed_button_name(event: Any) -> str:
    getter = getattr(event, "buttons", None)
    if callable(getter):
        try:
            buttons = getter()
            for candidate in ("LeftButton", "RightButton", "MiddleButton"):
                from PyQt5.QtCore import Qt as QtCore

                value = getattr(QtCore, candidate, None)
                if value is not None and buttons & value:
                    return _qt_button(value)
        except Exception:
            pass
    return "none"


class _EventBridge(QObject):
    """把 QWidget 事件转给普通 Python 渲染面对象的过滤器适配器。"""

    def __init__(self, handler: Any) -> None:
        super().__init__()
        self._handler = handler

    def eventFilter(self, watched, event):  # noqa: N802 - Qt 命名
        try:
            return bool(self._handler(watched, event))
        except Exception:
            _LOGGER.exception("Qt 事件桥接失败")
            return False


# --------------------------------------------------------------------------- 2D 绘制辅助


def draw_map_image(ax, array, transform: Map2DTransform, *, cmap: str = "magma"):
    """在单位正方形坐标轴上画 2D 图（含 E 翻转与 Z 旋转）。"""
    from matplotlib.transforms import Affine2D

    data = np.asarray(array, dtype=np.float64)
    if data.ndim != 2:
        raise ValueError("2D 渲染需要二维数组")
    display_data = np.flipud(data) if transform.e_flipped else data
    image = ax.imshow(
        display_data,
        origin="lower",
        extent=(0.0, 1.0, 0.0, 1.0),
        aspect="auto",
        interpolation="nearest",
        resample=False,
        cmap=cmap,
    )
    theta = float(transform.rotation_deg) % 360.0
    if abs(theta) > 1e-12:
        image.set_transform(
            Affine2D().rotate_around(0.5, 0.5, math.radians(theta)) + ax.transData
        )
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(0.0, 1.0)
    ax.set_aspect("auto")
    return image


def draw_map_rgba(ax, rgba, transform: Map2DTransform):
    """用预映射的 RGBA 图像绘制 2D 图（保留 E 翻转与旋转）。"""
    from matplotlib.transforms import Affine2D

    display = np.asarray(rgba)
    if display.ndim != 3 or display.shape[2] != 4:
        raise ValueError("RGBA 渲染需要 (ny, nx, 4) 数组")
    if transform.e_flipped:
        display = np.flipud(display)
    image = ax.imshow(
        display,
        origin="lower",
        extent=(0.0, 1.0, 0.0, 1.0),
        aspect="auto",
        interpolation="nearest",
        resample=False,
    )
    theta = float(transform.rotation_deg) % 360.0
    if abs(theta) > 1e-12:
        image.set_transform(
            Affine2D().rotate_around(0.5, 0.5, math.radians(theta)) + ax.transData
        )
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(0.0, 1.0)
    ax.set_aspect("auto")
    return image


def draw_curve_into(ax, figure_canvas, x, y, *, x_label: str = "", y_label: str = "") -> None:
    """在坐标轴上画 1D 曲线。"""
    ax.clear()
    x_values = np.asarray(x, dtype=np.float64).reshape(-1)
    y_values = np.asarray(y, dtype=np.float64).reshape(-1)
    if x_values.size != y_values.size:
        raise ValueError("曲线 x / y 长度必须一致")
    ax.plot(x_values, y_values, color=theme.ACCENT, linewidth=1.5)
    if x_label:
        ax.set_xlabel(x_label)
    if y_label:
        ax.set_ylabel(y_label)
    ax.set_facecolor(theme.CANVAS_BG)
    try:
        ax.grid(True, color=theme.BORDER_HEX, linewidth=0.5, alpha=0.4)
    except Exception:
        pass
    if figure_canvas is not None:
        figure_canvas.draw_idle()


def _style_line_style(style) -> str:
    mapping = {"solid": "-", "dashed": "--", "dotted": ":", "dashdot": "-."}
    return mapping.get(str(getattr(style, "line_style", "solid") or "solid"), "-")


def _mapped_xy(transform: Optional[Map2DTransform], x: float, y: float) -> Tuple[float, float]:
    if transform is None:
        return float(x), float(y)
    return transform.display_unit_from_data(float(x), float(y))


def draw_overlay_items_2d(ax, items: Sequence[Any], transform: Optional[Map2DTransform]):
    """把 2D 叠加层原语画到坐标轴上，返回新建的 artist 列表。"""
    from matplotlib.colors import to_rgba
    from matplotlib.patches import Polygon as MplPolygon

    artists = []
    xlim = ax.get_xlim()
    ylim = ax.get_ylim()
    for item in items:
        style = getattr(item, "style", None)
        if style is None or not bool(getattr(style, "visible", True)):
            continue
        color = str(getattr(style, "color", "#ff8a00") or "#ff8a00")
        alpha = float(getattr(style, "alpha", 1.0))
        line_width = max(0.1, float(getattr(style, "line_width", 1.5)))
        line_style = _style_line_style(style)
        z_order = float(getattr(style, "z_order", 50))
        fill = bool(getattr(style, "fill", False))
        try:
            rgba = to_rgba(color, alpha=alpha)
        except Exception:
            rgba = (1.0, 0.54, 0.0, alpha)

        if isinstance(item, (Point2D, Handle2D)):
            ux, uy = _mapped_xy(transform, *item.data_xy)
            if isinstance(item, Handle2D):
                artist = ax.plot(
                    [ux],
                    [uy],
                    marker="o",
                    markersize=max(5.0, float(item.hit_radius_px) * 0.6),
                    markerfacecolor="none",
                    markeredgecolor=rgba,
                    markeredgewidth=line_width,
                    linestyle="None",
                    zorder=z_order,
                )[0]
            else:
                artist = ax.plot(
                    [ux],
                    [uy],
                    marker="o",
                    markersize=max(3.0, float(item.hit_radius_px) * 0.5),
                    color=rgba,
                    linestyle="None",
                    zorder=z_order,
                )[0]
            artists.append(artist)
        elif isinstance(item, (Polyline2D, Line2D)):
            if isinstance(item, Line2D):
                raw_points = [item.start, item.end]
                closed = False
            else:
                raw_points = list(item.points)
                closed = bool(item.closed)
            mapped = [_mapped_xy(transform, float(p[0]), float(p[1])) for p in raw_points]
            if closed and mapped:
                mapped = mapped + [mapped[0]]
            artist = ax.plot(
                [p[0] for p in mapped],
                [p[1] for p in mapped],
                color=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )[0]
            artists.append(artist)
        elif isinstance(item, Polygon2D):
            mapped = [_mapped_xy(transform, float(p[0]), float(p[1])) for p in item.points]
            patch = MplPolygon(
                mapped,
                closed=True,
                facecolor=rgba if fill else "none",
                edgecolor=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )
            ax.add_patch(patch)
            artists.append(patch)
        elif isinstance(item, Rect2D):
            x0, x1 = sorted((float(item.x0), float(item.x1)))
            y0, y1 = sorted((float(item.y0), float(item.y1)))
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
            mapped = [_mapped_xy(transform, cx, cy) for cx, cy in corners]
            patch = MplPolygon(
                mapped,
                closed=True,
                facecolor=rgba if fill else "none",
                edgecolor=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )
            ax.add_patch(patch)
            artists.append(patch)
        elif isinstance(item, Text2D):
            ux, uy = _mapped_xy(transform, *item.data_xy)
            artist = ax.text(
                ux,
                uy,
                str(item.text),
                color=rgba,
                fontsize=9,
                zorder=max(z_order, 100.0),
            )
            artists.append(artist)
        elif isinstance(item, CurveOverlay2D):
            if transform is not None:
                xs, ys = transform.display_units_for_arrays(item.x, item.y)
            else:
                xs = np.asarray(item.x, dtype=np.float64)
                ys = np.asarray(item.y, dtype=np.float64)
            artist = ax.plot(
                xs,
                ys,
                color=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )[0]
            artists.append(artist)
        elif isinstance(item, ImageOverlay2D):
            ux0, ux1, uy0, uy1 = (float(v) for v in item.extent)
            corners = [(ux0, uy0), (ux1, uy0), (ux1, uy1), (ux0, uy1)]
            mapped = [_mapped_xy(transform, cx, cy) for cx, cy in corners]
            xs = [p[0] for p in mapped]
            ys = [p[1] for p in mapped]
            artist = ax.imshow(
                np.asarray(item.array),
                extent=(min(xs), max(xs), min(ys), max(ys)),
                origin="lower",
                aspect="auto",
                alpha=alpha,
                interpolation="nearest",
                zorder=z_order,
            )
            artists.append(artist)
    try:
        ax.set_xlim(xlim)
        ax.set_ylim(ylim)
    except Exception:
        pass
    return artists


# --------------------------------------------------------------------------- 2D 渲染面


class BuiltinSurface2D:
    """内置 1D/2D 渲染面（真实 `BandScopeFigureCanvas`）。"""

    def __init__(
        self,
        *,
        view_id: str = "",
        parent: Optional[QWidget] = None,
        axis_title_state: Optional[AxisTitleState] = None,
    ) -> None:
        ensure_qt_application()
        self.view_id = str(view_id or "")
        self._closed = False
        self._focused = False
        self._focus_known = False
        self._page_id = ""
        self._snapshot_page_id = ""
        self._axis_keys: Optional[Tuple[str, str]] = None
        self._axis_title_state = (
            axis_title_state if isinstance(axis_title_state, AxisTitleState) else AxisTitleState()
        )
        self._slice_locator_host: Any = None
        self._e_flipped = False
        self._z_rotated = False
        self._rotation_deg = 0.0
        self._transform: Optional[Map2DTransform] = None
        self._mapper: Optional[Canvas2DMapper] = None
        self._map_record: Optional[Dict[str, Any]] = None
        self._curve_record: Optional[Dict[str, Any]] = None
        self._overlay_items: Tuple[Any, ...] = ()
        self._overlay_artists: list = []
        self._dispatch_sink: Any = None
        self._escape_sink: Any = None
        self._context_sink: Any = None
        self._event_bridge: Any = None

        self.figure = Figure(figsize=(5.0, 4.0), dpi=100.0, facecolor=theme.CANVAS_BG)
        self.canvas = BandScopeFigureCanvas(self.figure)
        self.canvas.setMinimumSize(0, 0)
        self.canvas.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        sync_figure_to_canvas(self.canvas)
        set_radius = getattr(self.canvas, "set_corner_radius", None)
        if callable(set_radius):
            try:
                set_radius(SURFACE_CORNER_RADIUS)
            except Exception:
                _LOGGER.debug("2D 画布圆角半径设置失败", exc_info=True)
        self.ax = self.figure.add_subplot(111)
        self.ax.set_facecolor(theme.CANVAS_BG)
        self._tooltip = PlotCoordinateTooltip(
            self.canvas,
            self.ax,
            context_provider=self._tooltip_context,
            active_provider=self._surface_active,
        )
        self._axis_title_controller = AxisTitleController(
            self.canvas,
            self.ax,
            self._axis_title_state,
            title_context=self._axis_title_context,
            edit_request=self._request_axis_title_edit,
            active_provider=self._surface_active,
            cursor_sink=self._set_axis_title_cursor,
            on_change=self._on_axis_title_changed,
            draw=self._redraw_axis_titles,
        )

    def widget(self) -> QWidget:
        return self.canvas

    @property
    def plot_coordinate_tooltip(self) -> PlotCoordinateTooltip:
        return self._tooltip

    @property
    def axis_title_controller(self) -> AxisTitleController:
        return self._axis_title_controller

    @property
    def axis_title_state(self) -> AxisTitleState:
        return self._axis_title_state

    @property
    def slice_locator(self) -> Any:
        host = self._slice_locator_host
        return None if host is None else host.widget

    def ensure_slice_locator_host(self, **kwargs: Any) -> Any:
        """懒创建本视图的切片定位器宿主（`SliceLocatorHost`）。"""
        if self._slice_locator_host is None:
            from bandscope.builtin.canvas.slice_locator_host import SliceLocatorHost

            self._slice_locator_host = SliceLocatorHost(self.canvas, **kwargs)
        return self._slice_locator_host

    def set_context_menu_sink(self, sink: Any) -> None:
        """安装右键菜单回调 ``sink(view_id, global_pos, viewport_xy)``。"""
        self._context_sink = sink
        try:
            self.canvas.setFocusPolicy(Qt.StrongFocus)
            if self._event_bridge is None:
                self._event_bridge = _EventBridge(self._filter_qt_event)
                self.canvas.installEventFilter(self._event_bridge)
        except Exception:
            _LOGGER.exception("2D 画布右键菜单桥接安装失败（view_id=%s）", self.view_id)

    def set_quality_config(self, quality_config: Any) -> None:
        """把 3D 渲染质量配置转交给本视图的切片定位器宿主。"""
        host = self._slice_locator_host
        setter = getattr(host, "set_quality_config", None)
        if callable(setter):
            try:
                setter(quality_config)
            except Exception:
                _LOGGER.debug("2D 视图转交渲染质量配置失败（view_id=%s）", self.view_id, exc_info=True)

    def set_page_context(self, page_id: Any) -> None:
        """宿主告知当前挂载的页面标识：轴标题按页面隔离，换页结束拖动并清气泡。"""
        page_id = str(page_id or "")
        if page_id == self._page_id:
            return
        self._page_id = page_id
        self._axis_title_controller.reset_interaction()
        self._tooltip.clear(redraw=False)
        if self._map_record is not None or self._curve_record is not None:
            self._apply_axis_titles()
            try:
                self.canvas.draw_idle()
            except Exception:
                pass

    @property
    def mapper(self) -> Optional[Canvas2DMapper]:
        return self._mapper

    @property
    def overlay_artists(self) -> Tuple[Any, ...]:
        return tuple(self._overlay_artists)

    # ---- 真实 Qt 输入 -> PointerEvent2D ------------------------------
    def set_event_sink(self, dispatch_sink: Any, escape_sink: Any = None) -> None:
        self._dispatch_sink = dispatch_sink
        self._escape_sink = escape_sink
        try:
            self.canvas.setFocusPolicy(Qt.StrongFocus)
            if self._event_bridge is None:
                self._event_bridge = _EventBridge(self._filter_qt_event)
                self.canvas.installEventFilter(self._event_bridge)
        except Exception:
            _LOGGER.exception("2D 画布输入桥接安装失败")

    def _pointer_event_2d_from_qt(self, event: Any, phase: str):
        from bandscope.contracts.canvas import PointerEvent2D

        vx, vy = _event_position(event)
        data_xy = None
        tolerance = (0.0, 0.0)
        in_axes = False
        if self._mapper is not None:
            data_xy = self._mapper.viewport_to_data(vx, vy, require_axes=True)
            in_axes = bool(self._mapper.in_axes(vx, vy))
            tolerance = self._mapper.pixel_tolerance_data(vx, vy)
        wheel_delta = 0.0
        if phase == "wheel":
            try:
                wheel_delta = float(event.angleDelta().y()) / 120.0
            except Exception:
                wheel_delta = 0.0
        if phase in ("press", "double_click", "release"):
            button = _qt_button(event.button())
        elif phase == "move":
            button = _pressed_button_name(event)
        else:
            button = "none"
        modifiers = _qt_modifiers(event.modifiers())
        return PointerEvent2D(
            view_id=self.view_id,
            page_id="",
            phase=phase,
            button=button,
            modifiers=modifiers,
            viewport_xy=(vx, vy),
            data_xy=data_xy,
            in_axes=in_axes,
            pixel_tolerance_data=tolerance,
            wheel_delta=wheel_delta,
        )

    def _filter_qt_event(self, watched, event) -> bool:
        try:
            if watched is not self.canvas:
                return False
            from PyQt5.QtCore import QEvent

            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if callable(self._escape_sink):
                    self._escape_sink()
                return True
            if _is_right_button_menu_event(event):
                if callable(self._context_sink):
                    vx, vy = _event_position(event)
                    self._context_sink(
                        self.view_id, _global_position(watched, vx, vy), (vx, vy)
                    )
                    return True
                return False
            phase = _phase_from_mouse_event(event)
            if phase is None or not callable(self._dispatch_sink):
                return False
            from bandscope.contracts.canvas import EventAction

            if phase in ("press", "double_click"):
                try:
                    self.canvas.setFocus()
                except Exception:
                    pass
            pointer_event = self._pointer_event_2d_from_qt(event, phase)
            action = self._dispatch_sink(self.view_id, pointer_event)
            return action is EventAction.CONSUME
        except Exception:
            _LOGGER.exception("2D 画布 Qt 事件转发失败（view_id=%s）", self.view_id)
            return False

    # ---- 渲染模型 -----------------------------------------------------
    def set_render_model(self, model: Any) -> None:
        if isinstance(model, DataSnapshot):
            kind = getattr(model, "kind", None)
            if kind is DataKind.MAP_2D:
                self.render_map_snapshot(model)
                return
            if kind is DataKind.CURVE_1D:
                array = np.asarray(model.array)
                axes = tuple(getattr(model, "axes", ()) or ())
                if array.ndim != 1:
                    raise ValueError("1D 曲线快照的 array 必须是一维")
                if axes:
                    x_values = np.asarray(axes[0].values, dtype=np.float64).reshape(-1)
                    x_label = self._axis_label(axes[0])
                else:
                    x_values = np.arange(array.size, dtype=np.float64)
                    x_label = ""
                y_label = self._axis_label(axes[1]) if len(axes) > 1 else ""
                self.render_curve(x_values, array, x_label=x_label, y_label=y_label)
                return
            raise ValueError(f"2D 渲染面不支持的数据快照类型：{kind!r}")
        if isinstance(model, Map2D):
            self.render_map_arrays(
                model.array,
                np.asarray(model.x.values, dtype=np.float64),
                np.asarray(model.y.values, dtype=np.float64),
                e_flipped=bool(getattr(model.x, "is_flipped_display", False)),
                x_label=self._axis_label(model.x),
                y_label=self._axis_label(model.y),
                name=str(getattr(model, "name", "") or ""),
                x_key=str(getattr(model.x, "role", "x") or "x"),
                y_key=str(getattr(model.y, "role", "y") or "y"),
            )
            return
        if isinstance(model, Curve):
            self.render_curve(
                model.x,
                model.y,
                x_label=self._axis_label(model, x=True),
                y_label=self._axis_label(model, x=False),
            )
            return
        array = getattr(model, "array", None)
        axes = tuple(getattr(model, "axes", ()) or ())
        if array is not None and len(axes) >= 2:
            self.set_render_model(
                DataSnapshot(
                    scope=model.scope if hasattr(model, "scope") else None,
                    kind=DataKind.MAP_2D,
                    source_id=getattr(model, "source_id", ""),
                    array=np.asarray(array),
                    axes=axes,
                    data_generation=int(getattr(model, "data_generation", 0)),
                )
            )
            return
        raise ValueError(f"无法在 2D 渲染面上呈现的渲染模型：{type(model).__name__}")

    # ---- 坐标提示 / 轴标题 / 切片定位器 --------------------------------
    def _surface_active(self) -> bool:
        if self._closed:
            return False
        if not self._focus_known:
            return True
        return bool(self._focused)

    def _tooltip_context(self) -> Optional[dict]:
        if self._closed:
            return None
        if self._map_record is not None:
            return {
                "view": "2d",
                "plot_axes": {
                    "x_label": str(self._map_record.get("x_label") or ""),
                    "y_label": str(self._map_record.get("y_label") or ""),
                },
            }
        if self._curve_record is not None:
            return {
                "view": "1d",
                "xlabel": str(self._curve_record.get("x_label") or ""),
                "ylabel": str(self._curve_record.get("y_label") or ""),
            }
        return None

    def _axis_title_context(self) -> Optional[dict]:
        if self._closed or self._map_record is None:
            return None
        page_id = self._page_id or self._snapshot_page_id
        if not page_id:
            return None
        keys = self._axis_keys or ("X", "Y")
        return {
            "key": axis_title_key(page_id, "2d", keys),
            "defaults": {
                "x": str(self._map_record.get("x_label") or ""),
                "y": str(self._map_record.get("y_label") or ""),
            },
        }

    def _request_axis_title_edit(self, axis, current_text, default_text):
        dialog = AxisTitleDialog(
            self.canvas,
            axis_label="横" if axis == "x" else "纵",
            text=current_text,
            default_text=default_text,
        )
        try:
            if dialog.exec_() != AxisTitleDialog.Accepted:
                return None
            if dialog.restored_default():
                return RESTORE_DEFAULT_TEXT
            return dialog.title_text()
        finally:
            dialog.deleteLater()

    def _set_axis_title_cursor(self, cursor) -> None:
        try:
            self.canvas.setCursor(cursor if cursor is not None else Qt.ArrowCursor)
        except Exception:
            pass

    def _on_axis_title_changed(self) -> None:
        self._redraw_axis_titles()

    def _redraw_axis_titles(self) -> None:
        self._apply_axis_titles()
        try:
            self.canvas.draw_idle()
        except Exception:
            pass

    _AUTO_LABEL_POSITIONS = {"x": (0.5, 0.0), "y": (0.0, 0.5)}

    def _reset_axis_label(self, axis_key: str) -> None:
        axis = self.ax.xaxis if axis_key == "x" else self.ax.yaxis
        if axis_key == "x":
            transform = mtransforms.blended_transform_factory(
                self.ax.transAxes, mtransforms.IdentityTransform()
            )
        else:
            transform = mtransforms.blended_transform_factory(
                mtransforms.IdentityTransform(), self.ax.transAxes
            )
        axis.label.set_transform(transform)
        axis.label.set_position(self._AUTO_LABEL_POSITIONS[axis_key])
        axis._autolabelpos = True

    def _apply_axis_titles(self) -> None:
        record = self._map_record if self._map_record is not None else self._curve_record
        if record is None:
            return
        context = self._axis_title_context()
        if context is None:
            titles = {
                "x": str(record.get("x_label") or ""),
                "y": str(record.get("y_label") or ""),
            }
            positions: Dict[str, Any] = {}
        else:
            titles = self._axis_title_state.resolve(context["key"], context["defaults"])
            positions = {
                axis: self._axis_title_state.position(context["key"], axis)
                for axis in ("x", "y")
                if self._axis_title_state.position(context["key"], axis) is not None
            }
        for axis_key in ("x", "y"):
            axis = self.ax.xaxis if axis_key == "x" else self.ax.yaxis
            axis.set_label_text(
                str(titles.get(axis_key) or ""),
                color=theme.TEXT_1,
                fontfamily=theme.MPL_FONT_FAMILIES,
            )
            position = positions.get(axis_key)
            if position is None:
                self._reset_axis_label(axis_key)
            else:
                axis.set_label_coords(float(position[0]), float(position[1]))

    @staticmethod
    def _axis_label(axis: Any, *, x: Optional[bool] = None) -> str:
        if x is not None:
            if x:
                base = str(getattr(axis, "x_label", "") or "")
                unit = str(getattr(axis, "x_unit", "") or "")
            else:
                base = str(getattr(axis, "y_label", "") or "")
                unit = str(getattr(axis, "y_unit", "") or "")
            if base and unit:
                return f"{base} ({unit})"
            return base or unit
        label = str(getattr(axis, "label", "") or "")
        unit = str(getattr(axis, "unit", "") or "")
        if label and unit:
            return f"{label} ({unit})"
        return label or unit

    def render_map_snapshot(self, snapshot: DataSnapshot) -> None:
        array = np.asarray(snapshot.array)
        if array.ndim != 2:
            raise ValueError("MAP_2D 快照的 array 必须是二维")
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 2:
            raise ValueError("MAP_2D 快照需要 x / y 两条轴")
        x_values = np.asarray(axes[0].values, dtype=np.float64).reshape(-1)
        y_values = np.asarray(axes[1].values, dtype=np.float64).reshape(-1)
        if array.shape != (y_values.size, x_values.size):
            raise ValueError(
                f"2D 数组形状 {array.shape} 与轴长度 ({y_values.size}, {x_values.size}) 不一致"
            )
        e_flipped = bool(getattr(snapshot, "e_flipped", False))
        z_rotated = bool(getattr(snapshot, "z_rotated", False))
        rotation_deg = float(getattr(snapshot, "rotation_deg", 0.0) or 0.0)
        self._snapshot = snapshot
        self._snapshot_page_id = str(getattr(snapshot, "page_id", "") or "")
        self._axis_keys = (
            str(getattr(axes[0], "role", "x") or "x").upper(),
            str(getattr(axes[1], "role", "y") or "y").upper(),
        )
        metadata = getattr(snapshot, "metadata", None)
        metadata = metadata if isinstance(metadata, Mapping) else {}
        self.render_metadata = dict(metadata)
        self.display_style = metadata.get("display_style")
        self.enhancement = metadata.get("enhancement") or metadata.get("local_enhancement")
        cmap = str(metadata.get("colormap") or "magma")
        rgba = None
        fields = metadata.get("enhancement") or metadata.get("local_enhancement")
        if isinstance(fields, Mapping):
            color = fields.get("color")
            alpha = fields.get("alpha")
            if color is not None and alpha is not None:
                try:
                    from bandscope.rendering.local_enhancement import display_rgba

                    candidate = display_rgba(np.asarray(color), np.asarray(alpha), cmap)
                    if tuple(np.asarray(candidate).shape[:2]) == tuple(array.shape):
                        rgba = candidate
                except Exception:
                    rgba = None
        self.render_map_arrays(
            array,
            x_values,
            y_values,
            e_flipped=e_flipped,
            z_rotated=z_rotated,
            rotation_deg=rotation_deg,
            cmap=cmap,
            rgba=rgba,
            metadata=metadata,
            x_label=self._axis_label(axes[0]),
            y_label=self._axis_label(axes[1]),
            x_key=self._axis_keys[0],
            y_key=self._axis_keys[1],
        )

    def render_map_arrays(
        self,
        array,
        x_values,
        y_values,
        *,
        e_flipped: bool = False,
        z_rotated: bool = False,
        rotation_deg: float = 0.0,
        cmap: str = "magma",
        rgba=None,
        metadata=None,
        x_label: str = "",
        y_label: str = "",
        name: str = "",
        x_key: Optional[str] = None,
        y_key: Optional[str] = None,
    ) -> None:
        data = np.asarray(array, dtype=np.float64)
        x_arr = np.asarray(x_values, dtype=np.float64).reshape(-1)
        y_arr = np.asarray(y_values, dtype=np.float64).reshape(-1)
        if data.ndim != 2 or data.shape != (y_arr.size, x_arr.size):
            raise ValueError("2D 数据形状必须为 (len(y_values), len(x_values))")
        effective_rotation = float(rotation_deg)
        if abs(effective_rotation) < 1e-12 and z_rotated:
            effective_rotation = 90.0
        transform = Map2DTransform(
            x_arr,
            y_arr,
            e_flipped=bool(e_flipped),
            rotation_deg=effective_rotation,
        )
        self._e_flipped = transform.e_flipped
        self._rotation_deg = transform.rotation_deg
        self._z_rotated = bool(z_rotated) or abs(transform.rotation_deg % 360.0 - 90.0) < 1e-9
        metadata_map = dict(metadata) if isinstance(metadata, Mapping) else {}
        axis_keys = (
            str(x_key if x_key is not None else (self._axis_keys or ("X", "Y"))[0]).upper(),
            str(y_key if y_key is not None else (self._axis_keys or ("X", "Y"))[1]).upper(),
        )
        self._axis_keys = axis_keys
        self._map_record = {
            "array": data.copy(),
            "x_values": x_arr.copy(),
            "y_values": y_arr.copy(),
            "cmap": cmap,
            "rgba": None if rgba is None else np.asarray(rgba).copy(),
            "metadata": metadata_map,
            "display_style": metadata_map.get("display_style"),
            "enhancement": metadata_map.get("enhancement") or metadata_map.get("local_enhancement"),
            "x_label": x_label,
            "y_label": y_label,
            "name": name,
            "x_key": axis_keys[0],
            "y_key": axis_keys[1],
        }
        self._curve_record = None
        self._transform = transform
        self._axis_title_controller.cancel_drag()
        self._tooltip.clear(redraw=False)
        self.ax.clear()
        self.ax.set_facecolor(theme.CANVAS_BG)
        if rgba is not None:
            draw_map_rgba(self.ax, rgba, transform)
        else:
            draw_map_image(self.ax, data, transform, cmap=cmap)
        if x_label:
            self.ax.set_xlabel(x_label)
        if y_label:
            self.ax.set_ylabel(y_label)
        if name:
            self.ax.set_title(name)
        try:
            self.ax.tick_params(colors=theme.TEXT_2)
        except Exception:
            pass
        self._apply_axis_titles()
        self._mapper = Canvas2DMapper(self.canvas, self.ax, transform)
        self._overlay_artists = []
        self.canvas.draw()
        self._redraw_overlays()

    def render_curve(
        self,
        x,
        y,
        *,
        x_label: str = "",
        y_label: str = "",
        name: str = "",
    ) -> None:
        x_arr = np.asarray(x, dtype=np.float64).reshape(-1)
        y_arr = np.asarray(y, dtype=np.float64).reshape(-1)
        if x_arr.size != y_arr.size:
            raise ValueError("曲线 x / y 长度必须一致")
        self._curve_record = {
            "x": x_arr.copy(),
            "y": y_arr.copy(),
            "x_label": x_label,
            "y_label": y_label,
            "name": name,
        }
        self._map_record = None
        self._transform = None
        self._mapper = None
        self._axis_title_controller.cancel_drag()
        self._tooltip.clear(redraw=False)
        self.ax.clear()
        self.ax.set_facecolor(theme.CANVAS_BG)
        self.ax.plot(x_arr, y_arr, color=theme.ACCENT, linewidth=1.5)
        if x_label:
            self.ax.set_xlabel(x_label)
        if y_label:
            self.ax.set_ylabel(y_label)
        if name:
            self.ax.set_title(name)
        try:
            self.ax.tick_params(colors=theme.TEXT_2)
        except Exception:
            pass
        self._apply_axis_titles()
        self._overlay_artists = []
        self.canvas.draw()
        self._redraw_overlays()

    # ---- 叠加层 -------------------------------------------------------
    def set_overlay_items(self, items: Sequence[Any]) -> None:
        self._overlay_items = tuple(items)
        self._redraw_overlays()

    def _clear_overlay_artists(self) -> None:
        for artist in self._overlay_artists:
            try:
                remove = getattr(artist, "remove", None)
                if callable(remove):
                    remove()
            except Exception:
                pass
        self._overlay_artists = []

    def _redraw_overlays(self) -> None:
        if self._closed:
            return
        self._clear_overlay_artists()
        if not self._overlay_items:
            return
        if self._map_record is None and self._curve_record is None:
            return
        if self._transform is not None:
            self._overlay_artists = draw_overlay_items_2d(
                self.ax, self._overlay_items, self._transform
            )
        else:
            self._overlay_artists = draw_overlay_items_2d(
                self.ax, self._overlay_items, None
            )
        try:
            self.canvas.draw_idle()
        except Exception:
            pass

    # ---- 坐标映射 -----------------------------------------------------
    def map_viewport_to_data(self, vx: float, vy: float) -> Optional[Tuple[float, float]]:
        if self._mapper is None:
            return None
        return self._mapper.viewport_to_data(vx, vy, require_axes=True)

    def map_data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        if self._mapper is None:
            return None
        return self._mapper.data_to_viewport(x, y)

    def pixel_tolerance_data(self, vx: float, vy: float) -> Tuple[float, float]:
        if self._mapper is None:
            return 0.0, 0.0
        return self._mapper.pixel_tolerance_data(vx, vy)

    # ---- 主题 / 聚焦 / 状态 -------------------------------------------
    def apply_theme(self, _theme_name: str = "") -> None:
        try:
            self.figure.set_facecolor(theme.CANVAS_BG)
            self.ax.set_facecolor(theme.CANVAS_BG)
            self.canvas.sync_background()
            self.canvas.draw_idle()
        except Exception:
            _LOGGER.debug("2D 画布主题刷新失败", exc_info=True)

    def set_focused(self, focused: bool) -> None:
        focused = bool(focused)
        self._focused = focused
        self._focus_known = True
        if not focused:
            self._axis_title_controller.reset_interaction()
            self._tooltip.clear()

    def export_view_state(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "surface": "2d",
            "e_flipped": bool(self._e_flipped),
            "z_rotated": bool(self._z_rotated),
            "rotation_deg": float(self._rotation_deg),
        }

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        e_flipped = bool(state.get("e_flipped", self._e_flipped))
        z_rotated = bool(state.get("z_rotated", self._z_rotated))
        rotation_deg = float(state.get("rotation_deg", self._rotation_deg) or 0.0)
        if self._map_record is not None:
            record = self._map_record
            self.render_map_arrays(
                record["array"],
                record["x_values"],
                record["y_values"],
                e_flipped=e_flipped,
                z_rotated=z_rotated,
                rotation_deg=rotation_deg,
                cmap=record["cmap"],
                rgba=record.get("rgba"),
                metadata=record.get("metadata"),
                x_label=record["x_label"],
                y_label=record["y_label"],
                name=record["name"],
                x_key=record.get("x_key"),
                y_key=record.get("y_key"),
            )
        else:
            self._e_flipped = e_flipped
            self._z_rotated = z_rotated
            self._rotation_deg = rotation_deg

    def dispose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._dispatch_sink = None
        self._escape_sink = None
        self._context_sink = None
        try:
            if self._event_bridge is not None:
                self.canvas.removeEventFilter(self._event_bridge)
                self._event_bridge.deleteLater()
        except Exception:
            pass
        self._event_bridge = None
        try:
            self._axis_title_controller.disconnect()
        except Exception:
            pass
        try:
            self._tooltip.disconnect()
            self._tooltip.clear(redraw=False)
        except Exception:
            pass
        host = self._slice_locator_host
        self._slice_locator_host = None
        if host is not None:
            try:
                host.shutdown()
            except Exception:
                pass
        self._clear_overlay_artists()
        self._overlay_items = ()
        try:
            self.ax.clear()
        except Exception:
            pass
        try:
            self.canvas.setParent(None)
            self.canvas.deleteLater()
        except Exception:
            pass
        try:
            self.figure.clear()
        except Exception:
            pass


# --------------------------------------------------------------------------- 3D 渲染面


def _native_3d_allowed() -> bool:
    """只有原生桌面 Qt 平台且存在 pyvistaqt 时才允许嵌入 QVTK 窗口。"""
    platform_env = str(os.environ.get("QT_QPA_PLATFORM", "") or "").strip().lower()
    if platform_env in ("offscreen", "minimal", "minimalegl"):
        return False
    try:
        from PyQt5.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            return False
        platform_name = str(app.platformName() or "").lower()
        if platform_name in ("offscreen", "minimal", "minimalegl"):
            return False
    except Exception:
        return False
    try:
        return importlib.util.find_spec("pyvistaqt") is not None
    except Exception:
        return False


class BuiltinSurface3D:
    """内置 3D 渲染面。

    交互与几何一律由 :class:`VolumeGeometry` 提供（离屏可用）；原生桌面平台上
    额外懒创建 PyVista `QtInteractor` + `VolumeRenderSession` 做真实体渲染。
    """

    def __init__(
        self,
        *,
        view_id: str = "",
        parent: Optional[QWidget] = None,
        viewport_size=(800.0, 600.0),
        axis_title_state: Optional[AxisTitleState] = None,
        show_axes: bool = True,
    ) -> None:
        ensure_qt_application()
        self.view_id = str(view_id or "")
        self._closed = False
        self._focused = False
        self.geometry = VolumeGeometry(viewport_size=viewport_size)
        self._snapshot: Optional[DataSnapshot] = None
        self._overlay_items: Tuple[Any, ...] = ()
        self._opacity_multiplier: Optional[np.ndarray] = None
        self._dispatch_sink: Any = None
        self._escape_sink: Any = None
        self._context_sink: Any = None
        self._event_bridge: Any = None
        self._quality_config: Any = None
        self._axis_title_state = (
            axis_title_state if isinstance(axis_title_state, AxisTitleState) else AxisTitleState()
        )
        self._page_id = ""
        self._show_axes = bool(show_axes)
        self._render_context_provider: Any = None
        self.native_backend = False
        self.plotter: Any = None
        self.volume_session: Any = None
        self.intro_overlay: Any = None
        self.camera_enabled = True
        self.display_scope = "static_3d"
        self.frame_index: Optional[int] = None
        self.time_interval: Optional[Tuple[float, float]] = None
        self.camera_pose: Optional[Dict[str, float]] = None
        self.rotation_deg: float = 0.0
        self._display_token: int = 0

        self._widget = QWidget()
        self._widget.setObjectName("canvas_3d_view")
        self._widget.setMinimumSize(1, 1)
        self._widget.setFocusPolicy(Qt.StrongFocus)
        self._layout = QVBoxLayout(self._widget)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        if _native_3d_allowed():
            try:
                self._create_native_backend()
                self.native_backend = True
            except Exception:
                _LOGGER.exception("原生 3D VTK 后端初始化失败，退回离屏数学后端")
                self._teardown_native_backend()
                self.native_backend = False

    def _create_native_backend(self) -> None:
        from pyvistaqt import QtInteractor

        from bandscope.rendering.render_core import VolumeRenderSession
        from bandscope.rendering.volume_intro import VolumeIntroOverlay

        plotter = QtInteractor(self._widget)
        self.plotter = plotter
        self._layout.addWidget(plotter)
        self.volume_session = VolumeRenderSession(plotter)
        self.intro_overlay = VolumeIntroOverlay(plotter, base_size=1.0)
        if self._event_bridge is not None:
            try:
                plotter.installEventFilter(self._event_bridge)
            except Exception:
                pass
        try:
            plotter.set_background(theme.CANVAS_BG)
        except Exception:
            pass

    def _teardown_native_backend(self) -> None:
        plotter = self.plotter
        self.plotter = None
        self.volume_session = None
        self.intro_overlay = None
        if plotter is None:
            return
        try:
            plotter.close()
        except Exception:
            pass
        try:
            plotter.setParent(None)
            plotter.deleteLater()
        except Exception:
            pass

    def widget(self) -> QWidget:
        return self._widget

    @property
    def overlay_items(self) -> Tuple[Any, ...]:
        return self._overlay_items

    @property
    def axis_title_state(self) -> AxisTitleState:
        return self._axis_title_state

    @property
    def show_axes(self) -> bool:
        return bool(self._show_axes)

    def set_page_context(self, page_id: Any) -> None:
        """宿主告知当前挂载的页面标识：3D 轴标题按页面隔离。"""
        page_id = str(page_id or "")
        if page_id == self._page_id:
            return
        self._page_id = page_id
        self._sync_native_volume()

    def set_show_axes(self, show_axes: Any) -> None:
        """切换 3D 坐标轴显示；原生后端立即重绘（离屏数学后端只记录状态）。"""
        value = bool(show_axes)
        if value == self._show_axes:
            return
        self._show_axes = value
        self._sync_native_volume()

    def refresh_axis_titles(self) -> None:
        """轴标题会话状态变化后重画坐标轴。"""
        self._sync_native_volume()

    def set_render_context_provider(self, provider: Any) -> None:
        """安装宿主提供的 3D 渲染上下文提供方（完整坐标 / 域 / 间距）。"""
        self._render_context_provider = provider if callable(provider) else None

    @property
    def volume_opacity_multiplier(self) -> Optional[np.ndarray]:
        return None if self._opacity_multiplier is None else self._opacity_multiplier.copy()

    # ---- 真实 Qt 输入 -> PointerEvent3D ------------------------------
    def set_event_sink(self, dispatch_sink: Any, escape_sink: Any = None) -> None:
        self._dispatch_sink = dispatch_sink
        self._escape_sink = escape_sink
        try:
            if self._event_bridge is None:
                self._event_bridge = _EventBridge(self._filter_qt_event)
            targets = [self._widget]
            if self.plotter is not None:
                targets.append(self.plotter)
            for target in targets:
                target.installEventFilter(self._event_bridge)
        except Exception:
            _LOGGER.exception("3D 画布输入桥接安装失败")

    def set_context_menu_sink(self, sink: Any) -> None:
        """安装 3D 面右键菜单回调 ``sink(view_id, global_pos, viewport_xy)``。"""
        self._context_sink = sink
        try:
            if self._event_bridge is None:
                self._event_bridge = _EventBridge(self._filter_qt_event)
            targets = [self._widget]
            if self.plotter is not None:
                targets.append(self.plotter)
            for target in targets:
                target.installEventFilter(self._event_bridge)
        except Exception:
            _LOGGER.exception("3D 画布右键菜单桥接安装失败（view_id=%s）", self.view_id)

    def set_quality_config(self, quality_config: Any) -> None:
        """更新 3D 渲染质量配置并立即重绘当前体渲染（预览/精确共用同一配置）。"""
        self._quality_config = quality_config
        if self.native_backend and self.volume_session is not None:
            self._sync_native_volume()

    def _pointer_event_3d_from_qt(self, event: Any, phase: str):
        from bandscope.contracts.canvas import PointerEvent3D

        vx, vy = _event_position(event)
        try:
            ray = self.geometry.pick_ray((vx, vy))
        except Exception:
            from bandscope.contracts.canvas import RaySegment3D

            ray = RaySegment3D(origin_world=(0.0, 0.0, 2.0), direction_world=(0.0, 0.0, -1.0))
        wheel_delta = 0.0
        if phase == "wheel":
            try:
                wheel_delta = float(event.angleDelta().y()) / 120.0
            except Exception:
                wheel_delta = 0.0
        if phase in ("press", "double_click", "release"):
            button = _qt_button(event.button())
        elif phase == "move":
            button = _pressed_button_name(event)
        else:
            button = "none"
        scope = str(getattr(self.geometry, "effective_scope", "static_3d") or "static_3d")
        if scope not in ("single_frame", "time_interval_sum", "static_3d"):
            scope = "static_3d"
        return PointerEvent3D(
            view_id=self.view_id,
            page_id="",
            phase=phase,
            button=button,
            modifiers=_qt_modifiers(event.modifiers()),
            viewport_xy=(vx, vy),
            ray=ray,
            display_scope=scope,
            frame_index=self.frame_index,
            time_interval=self.time_interval,
            wheel_delta=wheel_delta,
        )

    def _filter_qt_event(self, watched, event) -> bool:
        try:
            if watched is not self._widget and watched is not self.plotter:
                return False
            from PyQt5.QtCore import QEvent

            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if callable(self._escape_sink):
                    self._escape_sink()
                return True
            if _is_right_button_menu_event(event):
                if callable(self._context_sink):
                    vx, vy = _event_position(event)
                    self._context_sink(
                        self.view_id, _global_position(watched, vx, vy), (vx, vy)
                    )
                    return True
                return False
            phase = _phase_from_mouse_event(event)
            if phase is None or not callable(self._dispatch_sink):
                return False
            from bandscope.contracts.canvas import EventAction

            pointer_event = self._pointer_event_3d_from_qt(event, phase)
            action = self._dispatch_sink(self.view_id, pointer_event)
            return action is EventAction.CONSUME
        except Exception:
            _LOGGER.exception("3D 画布 Qt 事件转发失败（view_id=%s）", self.view_id)
            return False

    # ---- 渲染模型 -----------------------------------------------------
    def set_render_model(self, model: Any) -> None:
        if isinstance(model, DataSnapshot):
            kind = getattr(model, "kind", None)
            if kind is DataKind.VOLUME_3D or kind is DataKind.VOLUME_4D:
                self.set_snapshot(model)
                return
            raise ValueError(f"3D 渲染面不支持的数据快照类型：{kind!r}")
        # 通用对象：只要带 array / axes / kind 字段就按快照处理。
        array = getattr(model, "array", None)
        axes = tuple(getattr(model, "axes", ()) or ())
        kind = getattr(model, "kind", None)
        if array is not None and len(axes) >= 3 and kind in (DataKind.VOLUME_3D, DataKind.VOLUME_4D):
            self.set_snapshot(model)
            return
        raise ValueError(f"无法在 3D 渲染面上呈现的渲染模型：{type(model).__name__}")

    def set_snapshot(self, snapshot: DataSnapshot) -> None:
        kind = getattr(snapshot, "kind", None)
        display_scope = "static_3d"
        frame_index: Optional[int] = None
        time_interval: Optional[Tuple[float, float]] = None
        if kind is DataKind.VOLUME_4D:
            snapshot_frame = getattr(snapshot, "frame_index", None)
            snapshot_interval = getattr(snapshot, "time_interval", None)
            if snapshot_frame is not None:
                display_scope = "single_frame"
                frame_index = int(snapshot_frame)
            elif snapshot_interval is not None:
                display_scope = "time_interval_sum"
                time_interval = (float(snapshot_interval[0]), float(snapshot_interval[1]))
        self.geometry.set_volume(
            snapshot,
            display_scope=display_scope,
            frame_index=frame_index,
            time_interval=time_interval,
        )
        self._snapshot = snapshot
        metadata = getattr(snapshot, "metadata", None)
        self.render_metadata = dict(metadata) if isinstance(metadata, Mapping) else {}
        self.display_style = self.render_metadata.get("display_style")
        self.enhancement = (
            self.render_metadata.get("enhancement")
            or self.render_metadata.get("local_enhancement")
        )
        pose = self.render_metadata.get("camera_pose", self.render_metadata.get("camera"))
        self.camera_pose = dict(pose) if isinstance(pose, Mapping) else None
        try:
            rotation_value = self.render_metadata.get(
                "rotation_deg", getattr(snapshot, "rotation_deg", 0.0)
            )
            self.rotation_deg = float(rotation_value or 0.0)
        except (TypeError, ValueError):
            self.rotation_deg = 0.0
        self._display_token = int(getattr(self, "_display_token", 0) or 0) + 1
        self.display_scope = display_scope
        self.frame_index = self.geometry.frame_index
        self.time_interval = self.geometry.time_interval
        self._sync_native_volume()
        self._sync_native_overlays()

    def set_opacity_multiplier(self, multiplier) -> None:
        if multiplier is None:
            self._opacity_multiplier = None
        else:
            array = np.asarray(multiplier, dtype=np.float64).reshape(-1)
            energy = self.geometry.energy_values
            if energy is not None and array.size != int(energy.size):
                _LOGGER.warning(
                    "体渲染显示钩子倍率长度 %s 与能量轴长度 %s 不一致，已忽略",
                    array.size,
                    int(energy.size),
                )
                self._opacity_multiplier = None
            else:
                self._opacity_multiplier = np.ascontiguousarray(array, dtype=np.float64)
        if self.native_backend and self.volume_session is not None:
            self._sync_native_volume()

    def _voxel_edge(self) -> float:
        shape = self.geometry.shape
        if not shape:
            return 1.0
        largest = max(int(size) for size in shape)
        return 1.0 / float(max(largest, 1))

    def _rotate_display_volume(self, volume: np.ndarray) -> np.ndarray:
        if abs(float(self.rotation_deg or 0.0)) < 1e-6:
            return np.asarray(volume, dtype=np.float32)
        metadata = self.render_metadata if isinstance(self.render_metadata, Mapping) else {}
        if metadata.get("rotation_applied"):
            return np.asarray(volume, dtype=np.float32)
        try:
            from scipy.ndimage import rotate as ndimage_rotate

            source = np.asarray(volume, dtype=np.float32)
            if source.ndim != 3:
                return source
            return np.asfortranarray(
                ndimage_rotate(
                    source,
                    float(self.rotation_deg),
                    axes=(0, 1),
                    reshape=False,
                    order=1,
                    mode="constant",
                    cval=0.0,
                    prefilter=True,
                )
            )
        except Exception:
            _LOGGER.debug("3D 显示面旋转来源体失败，保留原始体素", exc_info=True)
            return np.asarray(volume, dtype=np.float32)

    def _enhancement_fields_for(self, volume: np.ndarray) -> Optional[Dict[str, Any]]:
        shape = tuple(int(size) for size in np.asarray(volume).shape)
        fields = self.enhancement
        if isinstance(fields, Mapping):
            color = np.asarray(fields.get("color")) if fields.get("color") is not None else None
            alpha = np.asarray(fields.get("alpha")) if fields.get("alpha") is not None else None
            if color is not None and alpha is not None and tuple(color.shape) == shape and tuple(alpha.shape) == shape:
                result = dict(fields)
                result.setdefault("active", bool(fields.get("regions")))
                return result
        style = self.display_style
        if not isinstance(style, Mapping):
            return None
        try:
            from bandscope.processing.local_enhancement import resolve_display

            snapshot = self._snapshot
            axes = tuple(getattr(snapshot, "axes", ()) or ())
            coords: Dict[str, np.ndarray] = {}
            for index, role in enumerate(("X", "Y", "E")):
                axis = axes[index] if index < len(axes) else None
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
                if values.size != shape[index]:
                    values = np.arange(shape[index], dtype=np.float64)
                coords[role] = values
            context = {
                "view": "3d",
                "data": np.asarray(volume),
                "coords": coords,
                "full_shape": shape,
                "data_bounds": tuple(value for size in shape for value in (0, size - 1)),
                "include_zero": False,
                "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
                "rotation_angle": float(self.rotation_deg or 0.0),
            }
            state = copy.deepcopy({"background": dict(style), "regions": [], "revision": 0})
            fields = resolve_display(context, state)
            if isinstance(fields, Mapping):
                return dict(fields)
        except Exception:
            _LOGGER.debug("3D 显示样式解析显示通道失败", exc_info=True)
        return None

    def _apply_camera_pose(self) -> None:
        pose = self.camera_pose
        plotter = self.plotter
        if not isinstance(pose, Mapping) or plotter is None:
            return
        camera = getattr(plotter, "camera", None)
        if camera is None:
            return
        try:
            from bandscope.core.camera_pose import vectors_from_pose

            try:
                focal_point = tuple(float(value) for value in camera.focal_point)
            except Exception:
                focal_point = (0.0, 0.0, 0.0)
            position, view_up = vectors_from_pose(
                float(pose.get("azimuth", 45.0)),
                float(pose.get("elevation", 35.264389682754654)),
                float(pose.get("roll", 0.0)),
                float(pose.get("distance", 300.0)),
                focal_point,
            )
            camera.position = position
            camera.up = view_up
            orthogonalize = getattr(camera, "OrthogonalizeViewUp", None)
            if callable(orthogonalize):
                orthogonalize()
        except Exception:
            _LOGGER.debug("3D 显示面应用相机位姿失败", exc_info=True)

    _THREE_D_AXIS_KEYS = ("X", "Y", "E")
    _THREE_D_AXIS_DEFAULTS = ("Kx", "Ky", "E (eV)")

    @staticmethod
    def _validated_domain(full_shape: Any, bounds: Any, shape: Tuple[int, ...]):
        """校验 (full_shape, data_bounds) 与当前渲染数组形状一致；无效返回 None。"""
        try:
            if full_shape is None or isinstance(full_shape, (str, bytes)):
                return None
            full = tuple(int(size) for size in full_shape)
            if len(full) != 3 or any(size <= 0 for size in full):
                return None
            if bounds is None:
                candidate = tuple(value for size in full for value in (0, size - 1))
            elif isinstance(bounds, (str, bytes)):
                return None
            else:
                candidate = tuple(int(value) for value in bounds)
                if len(candidate) != 6:
                    return None
            expected = tuple(
                candidate[2 * axis + 1] - candidate[2 * axis] + 1 for axis in range(3)
            )
            if any(
                candidate[2 * axis] < 0
                or candidate[2 * axis + 1] < candidate[2 * axis]
                or candidate[2 * axis + 1] >= full[axis]
                for axis in range(3)
            ):
                return None
            if expected != tuple(int(size) for size in shape):
                return None
            return candidate, full
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _snapshot_coords(snapshot: Any) -> Optional[Dict[str, np.ndarray]]:
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        coords: Dict[str, np.ndarray] = {}
        for index, role in enumerate(("X", "Y", "E")):
            axis = axes[index] if index < len(axes) else None
            if axis is None:
                continue
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
            except (TypeError, ValueError):
                continue
            if values.size:
                coords[role] = values
        return coords or None

    def _three_d_axis_titles_for_render(self) -> Tuple[str, str, str]:
        defaults = dict(zip(self._THREE_D_AXIS_KEYS, self._THREE_D_AXIS_DEFAULTS))
        try:
            from bandscope.rendering.render_core import VisualEngine

            titles = tuple(str(value) for value in VisualEngine.DEFAULT_3D_AXIS_TITLES)
            if len(titles) == len(self._THREE_D_AXIS_KEYS):
                defaults = dict(zip(self._THREE_D_AXIS_KEYS, titles))
        except Exception:
            pass
        page_id = str(self._page_id or "")
        if not page_id:
            return tuple(defaults[axis] for axis in self._THREE_D_AXIS_KEYS)
        try:
            key = axis_title_key(page_id, "3d", self._THREE_D_AXIS_KEYS)
            resolved = self._axis_title_state.resolve(key, defaults)
        except Exception:
            resolved = defaults
        return tuple(str(resolved.get(axis, defaults[axis])) for axis in self._THREE_D_AXIS_KEYS)

    @staticmethod
    def _normalise_spacing(raw: Any, full_shape: Tuple[int, ...]) -> Optional[Tuple[float, float, float]]:
        try:
            if raw is not None:
                values = tuple(float(value) for value in raw)
                if len(values) == 3 and all(np.isfinite(value) and value > 0.0 for value in values):
                    return values
        except (TypeError, ValueError):
            pass
        try:
            from bandscope.core.drawing_ratio import legacy_full_spacing

            values = tuple(float(value) for value in legacy_full_spacing(full_shape))
            if len(values) == 3 and all(np.isfinite(value) and value > 0.0 for value in values):
                return values
        except Exception:
            pass
        return None

    def _render_context_for(self, shape: Tuple[int, ...]) -> Dict[str, Any]:
        """组装 render 的 3D 轴参数：坐标 / 边界 / 完整形状 / 间距 / 标题。"""
        snapshot = self._snapshot
        metadata = self.render_metadata if isinstance(self.render_metadata, Mapping) else {}
        domain = None
        raw_source_shape = metadata.get("source_shape")
        if isinstance(raw_source_shape, (list, tuple, np.ndarray)) and len(raw_source_shape) >= 3:
            try:
                metadata_full = tuple(int(value) for value in raw_source_shape[:3])
            except (TypeError, ValueError):
                metadata_full = None
        else:
            metadata_full = None
        if metadata_full is not None:
            domain = self._validated_domain(
                metadata_full, metadata.get("crop_bounds"), shape
            )
        if domain is None:
            domain = (
                tuple(value for size in shape for value in (0, size - 1)),
                tuple(shape),
            )
        provided: Dict[str, Any] = {}
        provider = self._render_context_provider
        if callable(provider):
            try:
                result = provider(snapshot)
                if isinstance(result, Mapping):
                    provided = dict(result)
            except Exception:
                _LOGGER.debug("3D 渲染上下文提供方失败，退回快照字段", exc_info=True)
        if "data_bounds" in provided or "full_shape" in provided:
            raw_full = provided.get("full_shape")
            raw_bounds = provided.get("data_bounds")
            if raw_full is None and raw_bounds is None:
                validated = None
            else:
                candidate_full = raw_full if raw_full is not None else domain[1]
                candidate_bounds = raw_bounds
                if candidate_bounds is None and tuple(candidate_full) == tuple(domain[1]):
                    candidate_bounds = domain[0]
                validated = self._validated_domain(candidate_full, candidate_bounds, shape)
            if validated is not None:
                domain = validated
        data_bounds, full_shape = domain
        coords = provided.get("core_coords")
        if not isinstance(coords, Mapping) or not all(
            role in coords for role in self._THREE_D_AXIS_KEYS
        ):
            coords = self._snapshot_coords(snapshot)
        spacing = self._normalise_spacing(provided.get("spacing"), full_shape)
        return {
            "core_coords": dict(coords) if isinstance(coords, Mapping) else None,
            "data_bounds": data_bounds,
            "full_shape": full_shape,
            "spacing": spacing,
            "axis_titles": self._three_d_axis_titles_for_render(),
        }

    def _sync_native_volume(self) -> None:
        if not self.native_backend or self.volume_session is None or self._snapshot is None:
            return
        volume = self.geometry.volume
        if volume is None:
            return
        style = self.display_style if isinstance(self.display_style, Mapping) else {}
        raw_levels = style.get("levels", (0, 50, 100))
        try:
            levels = tuple(float(value) for value in raw_levels)
        except (TypeError, ValueError):
            levels = (0.0, 50.0, 100.0)
        if len(levels) != 3:
            levels = (0.0, 50.0, 100.0)
        opac_mode = str(style.get("opacity_mode") or "linear")
        cmap = str(self.render_metadata.get("colormap") or "magma")
        volume_data = self._rotate_display_volume(np.asarray(volume))
        display_fields = self._enhancement_fields_for(volume_data)
        render_context = self._render_context_for(tuple(int(size) for size in np.asarray(volume_data).shape))
        try:
            kwargs: Dict[str, Any] = {
                "show_axes": bool(self._show_axes),
                "core_coords": render_context.get("core_coords"),
                "axis_titles": render_context.get("axis_titles"),
                "cmap": cmap,
                "quality": "exact",
                "quality_config": self._quality_config,
                "data_bounds": render_context.get("data_bounds"),
                "full_shape": render_context.get("full_shape"),
                "spacing": render_context.get("spacing"),
                "include_zero": bool(display_fields.get("include_zero", False))
                if isinstance(display_fields, Mapping)
                else False,
                "opacity_multiplier": self._opacity_multiplier,
                "render": False,
            }
            if display_fields is not None:
                kwargs["display_fields"] = display_fields
                kwargs["display_token"] = int(getattr(self, "_display_token", 1) or 1)
            self.volume_session.render(volume_data, levels, opac_mode, **kwargs)
            self._apply_camera_pose()
            plotter = self.plotter
            renderer = getattr(plotter, "render", None) if plotter is not None else None
            if callable(renderer):
                renderer()
        except Exception:
            _LOGGER.exception("原生 3D 体渲染失败（保留几何状态）")

    def set_overlay_items(self, items: Sequence[Any]) -> None:
        self._overlay_items = tuple(items)
        self._sync_native_overlays()

    def _sync_native_overlays(self) -> None:
        if not self.native_backend or self.plotter is None:
            return
        try:
            if self.intro_overlay is not None:
                self.intro_overlay.base_size = self._voxel_edge()
                self.intro_overlay.clear(render=False)
                for item in self._overlay_items:
                    if isinstance(item, ParticleCloud3D):
                        self.intro_overlay.show_particle_cloud(
                            item, render=False, name=f"overlay:{item.id}"
                        )
            self.plotter.render()
        except Exception:
            _LOGGER.exception("原生 3D 叠加层同步失败")

    # ---- 几何委托 -----------------------------------------------------
    def pick_ray(self, viewport_xy: Tuple[float, float]):
        return self.geometry.pick_ray(viewport_xy)

    def sample_along_ray(self, ray, *, samples: int = 256):
        return self.geometry.sample_along_ray(ray, samples=samples)

    def map_world_to_data(self, xyz):
        return self.geometry.map_world_to_data(xyz)

    def map_data_to_world(self, data_xyz):
        return self.geometry.map_data_to_world(data_xyz)

    def map_world_to_display(self, xyz):
        return self.geometry.map_world_to_display(xyz)

    def map_data_to_display(self, data_xyz):
        return self.geometry.map_data_to_display(data_xyz)

    # ---- 相机锁（原生输入仲裁） --------------------------------------
    def apply_camera_lock(self, locked: bool) -> None:
        self.camera_enabled = not bool(locked)
        if not self.native_backend or self.plotter is None:
            return
        try:
            interactor_source = getattr(self.plotter, "iren", None)
            interactor = getattr(interactor_source, "interactor", None) if interactor_source else None
            if interactor is None:
                return
            if locked:
                interactor.Disable()
            else:
                interactor.Enable()
        except Exception:
            _LOGGER.debug("原生 3D 交互器相机锁切换失败", exc_info=True)

    # ---- 主题 / 聚焦 / 状态 -------------------------------------------
    def apply_theme(self, _theme_name: str = "") -> None:
        if self.native_backend and self.plotter is not None:
            try:
                self.plotter.set_background(theme.CANVAS_BG)
                self.plotter.render()
            except Exception:
                pass

    def set_focused(self, focused: bool) -> None:
        self._focused = bool(focused)

    def export_view_state(self) -> Dict[str, Any]:
        return {
            "schema_version": 1,
            "surface": "3d",
            "display_scope": self.display_scope,
            "frame_index": self.frame_index,
            "time_interval": list(self.time_interval) if self.time_interval is not None else None,
        }

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping) or self._snapshot is None:
            return
        display_scope = str(state.get("display_scope", self.display_scope) or "static_3d")
        frame_index = state.get("frame_index")
        interval = state.get("time_interval")
        time_interval = (
            (float(interval[0]), float(interval[1])) if interval is not None else None
        )
        self.geometry.set_volume(
            self._snapshot,
            display_scope=display_scope,
            frame_index=None if frame_index is None else int(frame_index),
            time_interval=time_interval,
        )
        self.display_scope = display_scope
        self.frame_index = self.geometry.frame_index
        self.time_interval = self.geometry.time_interval
        self._sync_native_volume()

    def dispose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._dispatch_sink = None
        self._escape_sink = None
        try:
            if self._event_bridge is not None:
                self._widget.removeEventFilter(self._event_bridge)
                if self.plotter is not None:
                    self.plotter.removeEventFilter(self._event_bridge)
                self._event_bridge.deleteLater()
        except Exception:
            pass
        self._event_bridge = None
        self._overlay_items = ()
        self._teardown_native_backend()
        try:
            self._widget.setParent(None)
            self._widget.deleteLater()
        except Exception:
            pass


# --------------------------------------------------------------------------- 视图控制器


class CanvasViewController:
    """`PageViewController` 实现：宿主内置渲染面或插件自定义页控制器。"""

    def __init__(
        self,
        *,
        view_id: str,
        page: Any,
        provider: Any,
        surface_kind: str,
        host: ViewFrameHost,
        surface: Any = None,
        controller: Any = None,
        mapper: Any = None,
        owner_plugin_id: str = "",
        dispatch_callback: Any = None,
        theme_name: str = "",
    ) -> None:
        self.view_id = str(view_id)
        self.page = page
        self.provider = provider
        self.surface_kind = str(surface_kind)
        self.host = host
        self.surface = surface
        self.controller = controller
        self.mapper = mapper
        self.owner_plugin_id = str(owner_plugin_id or "")
        self._dispatch_callback = dispatch_callback
        self._disposed = False
        self._focused = False
        self._theme_name = str(theme_name or "")
        self.render_error: Optional[BaseException] = None
        self.host.set_theme_name(self._theme_name)

    # ---- PageViewController 契约 -------------------------------------
    def widget(self) -> QWidget:
        return self.host

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        state: Dict[str, Any] = {"schema_version": 1, "surface_kind": self.surface_kind}
        if self.surface is not None and hasattr(self.surface, "export_view_state"):
            try:
                state["surface"] = self.surface.export_view_state()
            except Exception:
                _LOGGER.exception("内置渲染面导出状态失败（view_id=%s）", self.view_id)
        controller = self.controller
        if controller is not None and hasattr(controller, "export_view_state"):
            exporter = getattr(controller, "export_view_state", None)
            if callable(exporter):
                try:
                    state["controller"] = exporter()
                except Exception:
                    _LOGGER.exception("页控制器导出状态失败（view_id=%s）", self.view_id)
                    state["controller"] = None
        return state

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if state is None or not isinstance(state, Mapping):
            return
        surface_state = state.get("surface")
        if self.surface is not None and surface_state is not None and hasattr(
            self.surface, "restore_view_state"
        ):
            self.surface.restore_view_state(surface_state)
        controller = self.controller
        if controller is not None and "controller" in state:
            restorer = getattr(controller, "restore_view_state", None)
            if callable(restorer):
                restorer(state.get("controller"))

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        controller = self.controller
        if controller is not None:
            disposer = getattr(controller, "dispose", None)
            if callable(disposer):
                try:
                    disposer()
                except Exception:
                    _LOGGER.exception("页控制器 dispose 失败（view_id=%s）", self.view_id)
        surface = self.surface
        if surface is not None:
            disposer = getattr(surface, "dispose", None)
            if callable(disposer):
                try:
                    disposer()
                except Exception:
                    _LOGGER.exception("内置渲染面 dispose 失败（view_id=%s）", self.view_id)
        self.host.detach_native_overlay_frame()

    # ---- 可选钩子转发 -------------------------------------------------
    def on_theme_changed(self, theme_name: str) -> None:
        self._theme_name = str(theme_name or "")
        self.host.set_theme_name(self._theme_name)
        surface = self.surface
        if surface is not None:
            handler = getattr(surface, "apply_theme", None)
            if callable(handler):
                try:
                    handler(self._theme_name)
                except Exception:
                    _LOGGER.exception("内置渲染面主题刷新失败（view_id=%s）", self.view_id)
        controller = self.controller
        if controller is not None:
            handler = getattr(controller, "on_theme_changed", None)
            if callable(handler):
                try:
                    handler(self._theme_name)
                except Exception:
                    _LOGGER.exception("页控制器主题刷新失败（view_id=%s）", self.view_id)

    def on_view_focus_changed(self, focused: bool) -> None:
        focused = bool(focused)
        self._focused = focused
        self.host.set_focused(focused)
        surface = self.surface
        if surface is not None:
            handler = getattr(surface, "set_focused", None)
            if callable(handler):
                try:
                    handler(focused)
                except Exception:
                    pass
        controller = self.controller
        if controller is not None:
            handler = getattr(controller, "on_view_focus_changed", None)
            if callable(handler):
                try:
                    handler(focused)
                except Exception:
                    _LOGGER.exception("页控制器焦点转发失败（view_id=%s）", self.view_id)

    def on_page_updated(self, page: Any) -> None:
        self.page = page
        controller = self.controller
        if controller is not None:
            handler = getattr(controller, "on_page_updated", None)
            if callable(handler):
                try:
                    handler(page)
                except Exception:
                    _LOGGER.exception("页控制器页面更新转发失败（view_id=%s）", self.view_id)

    # ---- 测试/服务辅助 -------------------------------------------------
    def dispatch_pointer(self, event: Any):
        if self._dispatch_callback is None:
            from bandscope.contracts.canvas import EventAction

            return EventAction.PASS_THROUGH
        return self._dispatch_callback(self.view_id, event)

    @property
    def focused(self) -> bool:
        return self._focused

    @property
    def disposed(self) -> bool:
        return self._disposed


__all__ = [
    "BuiltinSurface2D",
    "BuiltinSurface3D",
    "CanvasViewController",
    "ViewFrameHost",
    "draw_curve_into",
    "draw_map_image",
    "draw_overlay_items_2d",
    "ensure_qt_application",
    "ensure_qt_attributes",
    "sync_figure_to_canvas",
]
