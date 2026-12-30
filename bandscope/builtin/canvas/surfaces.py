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
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from PyQt5.QtCore import QObject, QRectF, Qt
from PyQt5.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from matplotlib import transforms as mtransforms
from matplotlib.figure import Figure
from matplotlib.ticker import AutoLocator

import bandscope.ui.theme as theme
from bandscope.ui.curve_zoom_view import CurveZoomController
from bandscope.builtin.canvas.axis_title_controller import (
    AxisTitleController,
    AxisTitleDialog,
    AxisTitleState,
    RESTORE_DEFAULT_TEXT,
    axis_title_key,
    volume_axis_defaults,
)
from bandscope.builtin.canvas.geometry2d import (
    Canvas2DMapper, CurveCanvasMapper, Map2DTransform, axis_fraction_array,
    axis_value_from_fraction,
)
from bandscope.builtin.canvas.plot_coordinate_tooltip import PlotCoordinateTooltip
from bandscope.builtin.canvas.geometry3d import Camera3D, VolumeGeometry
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
from bandscope.core.camera_pose import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    MAX_DISTANCE as CAMERA_MAX_DISTANCE,
    MIN_DISTANCE as CAMERA_MIN_DISTANCE,
    clamp_elevation as camera_clamp_elevation,
    pose_from_vectors as camera_pose_from_vectors,
    vectors_from_pose as camera_vectors_from_pose,
    wrap_signed_degrees as camera_wrap_signed_degrees,
)
from bandscope.rendering.rotation_grid import rotation_grid, volume_clip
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


class _MapAxisLocator(AutoLocator):
    """在物理轴上选刻度，再映射到与拾取、叠加层共用的归一化坐标。"""

    def __init__(self, values):
        super().__init__()
        self.values = values

    def __call__(self):
        if self.values[0] == self.values[-1]:
            return np.array([0.5])
        lo, hi = sorted(axis_value_from_fraction(self.values, fraction)
                        for fraction in self.axis.get_view_interval())
        ticks = self.tick_values(lo, hi)
        return axis_fraction_array(self.values, ticks[(ticks >= lo) & (ticks <= hi)])

    def label(self, fraction, _position):
        value = axis_value_from_fraction(self.values, fraction)
        tolerance = abs(self.values[-1] - self.values[0]) * 1e-12
        return "0" if abs(value) <= tolerance else f"{value:.6g}"


def draw_map_image(ax, array, transform: Map2DTransform, *, cmap: str = "magma", aspect="auto", smoothing: str = "off"):
    """在归一化坐标轴上按可见域的高宽比画 2D 图（含 E 翻转与 Z 旋转）。"""
    from matplotlib.transforms import Affine2D
    from bandscope.core.display_style import smoothing_2d_params

    data = np.asarray(array, dtype=np.float64)
    if data.ndim != 2:
        raise ValueError("2D 渲染需要二维数组")
    display_data = np.flipud(data) if transform.e_flipped else data
    interpolation, resample = smoothing_2d_params(smoothing)
    image = ax.imshow(
        display_data,
        origin="lower",
        extent=(0.0, 1.0, 0.0, 1.0),
        aspect=aspect,
        interpolation=interpolation,
        resample=resample,
        cmap=cmap,
    )
    theta = float(transform.rotation_deg) % 360.0
    if abs(theta) > 1e-12:
        image.set_transform(
            Affine2D().rotate_around(0.5, 0.5, math.radians(theta)) + ax.transData
        )
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(0.0, 1.0)
    return image


def draw_map_rgba(ax, rgba, transform: Map2DTransform, *, aspect="auto", smoothing: str = "off"):
    """用预映射的 RGBA 图像绘制 2D 图（保留 E 翻转与旋转）。"""
    from matplotlib.transforms import Affine2D
    from bandscope.core.display_style import smoothing_2d_params

    display = np.asarray(rgba)
    if display.ndim != 3 or display.shape[2] != 4:
        raise ValueError("RGBA 渲染需要 (ny, nx, 4) 数组")
    if transform.e_flipped:
        display = np.flipud(display)
    interpolation, resample = smoothing_2d_params(smoothing)
    image = ax.imshow(
        display,
        origin="lower",
        extent=(0.0, 1.0, 0.0, 1.0),
        aspect=aspect,
        interpolation=interpolation,
        resample=resample,
    )
    theta = float(transform.rotation_deg) % 360.0
    if abs(theta) > 1e-12:
        image.set_transform(
            Affine2D().rotate_around(0.5, 0.5, math.radians(theta)) + ax.transData
        )
    ax.set_xlim(0.0, 1.0)
    ax.set_ylim(0.0, 1.0)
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
                    marker="s" if style.square_handle else "o",
                    markersize=(
                        (8 if style.square_handle else 6.5)
                        if style.outline_color
                        else max(5.0, float(item.hit_radius_px) * 0.6)
                    ),
                    markerfacecolor=rgba if fill else "none",
                    markeredgecolor=style.outline_color or rgba,
                    markeredgewidth=(
                        1.2 if (style.outline_color and style.square_handle) else line_width
                    ),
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
            if style.outline_color:
                from matplotlib import patheffects
                patch.set_path_effects([
                    patheffects.Stroke(linewidth=line_width + 2, foreground=style.outline_color),
                    patheffects.Normal(),
                ])
            ax.add_patch(patch)
            artists.append(patch)
        elif isinstance(item, Text2D):
            ux, uy = _mapped_xy(transform, *item.data_xy)
            artist = ax.text(
                ux,
                uy,
                str(item.text),
                color=rgba,
                fontsize=10 if style.outline_color else 9,
                fontweight="normal" if style.outline_color else "bold",
                fontfamily=theme.MPL_FONT_FAMILIES,
                va="bottom",
                zorder=max(z_order, 100.0),
            )
            if style.outline_color:
                from matplotlib import patheffects
                artist.set_path_effects([
                    patheffects.Stroke(linewidth=3, foreground=style.outline_color),
                    patheffects.Normal(),
                ])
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
                aspect=ax.get_aspect(),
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
        self.drawing_lengths = None
        self._axis_keys: Optional[Tuple[str, str]] = None
        self._axis_title_state = (
            axis_title_state if isinstance(axis_title_state, AxisTitleState) else AxisTitleState()
        )
        self._slice_locator_host: Any = None
        self._e_flipped = False
        self._display_smoothing = "off"
        self._z_rotated = False
        self._rotation_deg = 0.0
        self._transform: Optional[Map2DTransform] = None
        self._mapper: Optional[Canvas2DMapper] = None
        self._map_record: Optional[Dict[str, Any]] = None
        self._curve_record: Optional[Dict[str, Any]] = None
        #: 1D 曲线本体（不含叠加层图元）；主题切换时只改这条线的颜色。
        self._curve_line: Any = None
        self._overlay_items: Tuple[Any, ...] = ()
        self._overlay_artists: list = []
        self._dispatch_sink: Any = None
        self._escape_sink: Any = None
        self._context_sink: Any = None
        self._suppress_next_context_menu = False
        self._tool_cursor: Any = None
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
        margins = self.figure.subplotpars
        self._plot_margins = (margins.left, margins.bottom, margins.right, margins.top)
        self._resize_connection = self.canvas.mpl_connect("resize_event", self._fit_plot)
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
        #: 1D 曲线页缩放 / 平移 / 缩略图（2D 图页不启用，状态为空）。
        self._curve_zoom = CurveZoomController(self.canvas, self.ax)
        self._curve_zoom_page_key = ""
        self._curve_zoom_captured = False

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
                    return bool(self._escape_sink())
                return False
            if _is_right_button_menu_event(event):
                if callable(self._context_sink):
                    if event.type() == QEvent.ContextMenu and self._suppress_next_context_menu:
                        self._suppress_next_context_menu = False
                        return True
                    self._suppress_next_context_menu = event.type() == QEvent.MouseButtonPress
                    vx, vy = _event_position(event)
                    self._context_sink(
                        self.view_id, _global_position(watched, vx, vy), (vx, vy)
                    )
                    return True
                return False
            if event.type() == QEvent.MouseButtonPress:
                self._suppress_next_context_menu = False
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
                "data_from_display": self._transform.data_from_display_unit,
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

    def set_tool_cursor(self, cursor_shape: Any = None) -> None:
        """按活动工具声明设置/恢复画布光标（如路径选点/裁剪的十字光标）。"""
        mapping = {
            "cross": Qt.CrossCursor,
            "crosshair": Qt.CrossCursor,
            "hand": Qt.OpenHandCursor,
            "pointer": Qt.PointingHandCursor,
            "move": Qt.SizeAllCursor,
        }
        if isinstance(cursor_shape, str):
            qt_cursor = mapping.get(cursor_shape.strip().lower())
        else:
            qt_cursor = cursor_shape
        self._tool_cursor = qt_cursor
        try:
            if qt_cursor is not None:
                self.canvas.setCursor(qt_cursor)
            else:
                self.canvas.unsetCursor()
        except Exception:
            pass

    def _set_axis_title_cursor(self, cursor) -> None:
        try:
            if cursor is not None:
                self.canvas.setCursor(cursor)
            elif self._tool_cursor is not None:
                self.canvas.setCursor(self._tool_cursor)
            else:
                self.canvas.unsetCursor()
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
        self._fit_plot()

    def _fit_plot(self, _event=None) -> None:
        """刻度和轴标题的字号按点计算，缩小画布时按点留白，放大后恢复原边距。"""
        if self._closed:
            return
        width, height = self.figure.get_size_inches() * 72
        ticks = width >= 92 and height >= 56
        labels = width >= 130 and height >= 80
        # 过小的预览优先显示数据。保持轴范围、标题文本及自定义标题坐标不变。
        for axis in (self.ax.xaxis, self.ax.yaxis):
            axis.set_visible(ticks)
            axis.label.set_visible(labels)
        self.ax.title.set_visible(labels)
        if not ticks:
            self.figure.subplots_adjust(left=.04, bottom=.04, right=.96, top=.96)
            return
        left, bottom, right, top = self._plot_margins
        # 刻度、间距和一行文字所需的最小空间，含首尾刻度超出图框的部分。
        y_space = 50 if labels and self.ax.get_ylabel() else 32
        x_space = 36 if labels and self.ax.get_xlabel() else 21
        title_space = 20 if labels and self.ax.get_title() else 10
        self.figure.subplots_adjust(
            left=max(left, y_space / width), bottom=max(bottom, x_space / height),
            right=min(right, 1 - 14 / width), top=min(top, 1 - title_space / height),
        )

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

    def render_map_snapshot(self, snapshot: DataSnapshot, *, rotation_preview=False) -> None:
        from bandscope.rendering.drawing_geometry import display_map

        snapshot = display_map(snapshot)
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
        if metadata.get("rotation_applied"):
            rotation_deg = 0.0
            z_rotated = False
        from bandscope.core.display_style import normalize_display_smoothing

        smoothing = normalize_display_smoothing(metadata.get("display_smoothing"))
        self.render_metadata = dict(metadata)
        self.display_style = metadata.get("display_style")
        self.enhancement = metadata.get("enhancement") or metadata.get("local_enhancement")
        cmap = str(metadata.get("colormap") or "magma")
        rgba = None
        grid = rotation_grid(metadata)
        picture = grid.samples.T if grid is not None else array
        fields = metadata.get("enhancement") or metadata.get("local_enhancement")
        if grid is not None:
            fields = grid.display_fields(fields)
        if isinstance(fields, Mapping):
            color = fields.get("color")
            alpha = fields.get("alpha")
            if color is not None and alpha is not None:
                try:
                    from bandscope.rendering.local_enhancement import display_rgba

                    candidate = display_rgba(np.asarray(color), np.asarray(alpha), cmap)
                    if tuple(np.asarray(candidate).shape[:2]) == tuple(picture.shape):
                        rgba = candidate
                except Exception:
                    rgba = None
        # A resampled slice keeps its axes. Reuse the image and mapper during
        # drag, rebuilding ticks, labels and overlays normally on release.
        record = self._map_record
        if (rotation_preview and record is not None and len(self.ax.images) == 1
                and not rotation_deg and not z_rotated and not self._rotation_deg
                and self._e_flipped == e_flipped and record["cmap"] == cmap
                and self._display_smoothing == smoothing
                and (record["rgba"] is None) == (rgba is None)
                and np.array_equal(record["x_values"], x_values)
                and np.array_equal(record["y_values"], y_values)):
            image = self.ax.images[0]
            pixels = picture if rgba is None else rgba
            image.set_data(np.flipud(pixels) if e_flipped else pixels)
            fill = record.pop("corner_fill", None)
            if grid is not None:
                record["corner_fill"] = grid.transform_image(
                    image, flipped=e_flipped, cmap=cmap, fields=fields, fill=fill
                )
            else:
                if fill is not None:
                    fill.remove()
                image.set_transform(self.ax.transData)
            if rgba is None:
                image.autoscale()
            record.update(array=array.copy(), rgba=rgba, metadata=self.render_metadata,
                          display_style=self.display_style, enhancement=self.enhancement,
                          display_smoothing=smoothing)
            self._tooltip.clear(redraw=False)
            self.canvas.draw_idle()
            return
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
            smoothing=smoothing,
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
        smoothing: Optional[str] = None,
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
        from bandscope.core.display_style import normalize_display_smoothing

        metadata_map = dict(metadata) if isinstance(metadata, Mapping) else {}
        resolved_smoothing = normalize_display_smoothing(
            metadata_map.get("display_smoothing") if smoothing is None else smoothing
        )
        self._e_flipped = transform.e_flipped
        self._display_smoothing = resolved_smoothing
        self._rotation_deg = transform.rotation_deg
        self._z_rotated = bool(z_rotated) or abs(transform.rotation_deg % 360.0 - 90.0) < 1e-9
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
            "display_smoothing": resolved_smoothing,
            "enhancement": metadata_map.get("enhancement") or metadata_map.get("local_enhancement"),
            "x_label": x_label,
            "y_label": y_label,
            "name": name,
            "x_key": axis_keys[0],
            "y_key": axis_keys[1],
        }
        self._curve_record = None
        self._curve_line = None
        self._reset_curve_zoom()
        self._transform = transform
        self._axis_title_controller.cancel_drag()
        self._tooltip.clear(redraw=False)
        self.ax.clear()
        self.ax.set_facecolor(theme.CANVAS_BG)
        from bandscope.rendering.drawing_geometry import unit_box_aspect

        aspect = unit_box_aspect(metadata_map.get("drawing_aspect"), x_arr, y_arr)
        grid = rotation_grid(metadata_map)
        if rgba is not None:
            image = draw_map_rgba(self.ax, rgba, transform, aspect=aspect, smoothing=resolved_smoothing)
        else:
            picture = grid.samples.T if grid is not None else data
            image = draw_map_image(self.ax, picture, transform, cmap=cmap, aspect=aspect, smoothing=resolved_smoothing)
        if grid is not None:
            self._map_record["corner_fill"] = grid.transform_image(
                image, flipped=e_flipped, cmap=cmap, fields=self._map_record["enhancement"]
            )
        if aspect != "auto" or metadata_map.get("hide_x_ticks"):
            # 自定义横轴标签的图也要显示真实纵坐标。图像翻转时刻度随像素一起反向。旋转不改变图框的两根基轴。
            for axis, values in ((self.ax.xaxis, x_arr),
                                 (self.ax.yaxis, y_arr[::-1] if e_flipped else y_arr)):
                locator = _MapAxisLocator(values)
                axis.set_major_locator(locator)
                axis.set_major_formatter(locator.label)
        x_viewport = metadata_map.get("x_viewport")
        if (
            isinstance(x_viewport, (list, tuple))
            and len(x_viewport) == 2
            and x_arr.size >= 2
        ):
            try:
                y_mid = float(y_arr[0]) if y_arr.size else 0.0
                u0, _ = transform.display_unit_from_data(float(x_viewport[0]), y_mid)
                u1, _ = transform.display_unit_from_data(float(x_viewport[1]), y_mid)
                lo_u, hi_u = sorted((float(u0), float(u1)))
                if hi_u - lo_u > 1e-12:
                    self.ax.set_xlim(lo_u, hi_u)
            except Exception:
                pass
        if metadata_map.get("hide_x_ticks"):
            self.ax.set_xticks([])
        for position in metadata_map.get("x_axis_guides", ()):
            if x_arr.size and min(x_arr[0], x_arr[-1]) <= position <= max(x_arr[0], x_arr[-1]):
                ux, _ = transform.display_unit_from_data(float(position), float(y_arr[0]))
                self.ax.axvline(ux, color=theme.TEXT_2, alpha=0.72, lw=0.8, ls="--", zorder=5)
        x_axis_labels = metadata_map.get("x_axis_labels")
        if isinstance(x_axis_labels, (list, tuple)) and x_axis_labels:
            y_mid = float(y_arr[0]) if y_arr.size else 0.0
            x_trans = self.ax.get_xaxis_transform()
            for entry in x_axis_labels:
                if not isinstance(entry, (list, tuple)) or len(entry) != 2:
                    continue
                try:
                    ux, _ = transform.display_unit_from_data(float(entry[0]), y_mid)
                    self.ax.text(
                        float(ux),
                        -0.035,
                        str(entry[1]),
                        transform=x_trans,
                        ha="center",
                        va="top",
                        color=theme.TEXT_1,
                        fontsize=9,
                        fontfamily=theme.MPL_FONT_FAMILIES,
                        clip_on=False,
                        zorder=6,
                    )
                except Exception:
                    continue
        if x_label:
            pad = metadata_map.get("x_label_pad")
            if pad is not None:
                try:
                    self.ax.set_xlabel(x_label, labelpad=float(pad))
                except Exception:
                    self.ax.set_xlabel(x_label)
            else:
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
        # 曲线页按数据坐标绘制：提供视口↔数据映射，工具才能在 1D 页上拖动手柄与命中叠加层。
        self._mapper = CurveCanvasMapper(self.canvas, self.ax)
        self._axis_title_controller.cancel_drag()
        self._tooltip.clear(redraw=False)
        self._curve_line = None
        self.ax.clear()
        self.ax.set_facecolor(theme.CANVAS_BG)
        # 仅余一个有效采样时没有可连的线段，用圆点标出该采样的实际位置。
        single_point = np.count_nonzero(np.isfinite(x_arr) & np.isfinite(y_arr)) == 1
        self._curve_line = self.ax.plot(
            x_arr, y_arr, color=theme.ACCENT, linewidth=1.5,
            marker="o" if single_point else "None", markersize=4.0,
        )[0]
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
        self._capture_curve_zoom_baseline(x_arr, y_arr)
        self.canvas.draw()
        self._redraw_overlays()

    def _capture_curve_zoom_baseline(self, x_arr: Any, y_arr: Any) -> None:
        """采集 1D 曲线页的缩放基线（首次 / 换页复位，同页刷新保留倍率）。"""
        page_key = self._page_id or ""
        new_page = (not self._curve_zoom_captured) or page_key != self._curve_zoom_page_key
        self._curve_zoom_page_key = page_key
        self._curve_zoom_captured = True
        try:
            self._curve_zoom.capture_baseline(new_page=new_page, series=((x_arr, y_arr),))
        except Exception:  # noqa: BLE001 - 缩放不可用不得影响曲线绘制
            _LOGGER.debug(
                "1D 曲线缩放基线采集失败（view_id=%s）", self.view_id, exc_info=True
            )

    def _reset_curve_zoom(self) -> None:
        """离开曲线页：清空缩放状态与缩略图。"""
        self._curve_zoom_captured = False
        self._curve_zoom_page_key = ""
        try:
            self._curve_zoom.clear()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("1D 曲线缩放状态清理失败（view_id=%s）", self.view_id, exc_info=True)

    # ---- 曲线页缩放 / 平移 / 缩略图（可选能力；画布服务按 hasattr 探测） ----
    def curve_zoom_snapshot(self) -> Dict[str, Any]:
        return self._curve_zoom.snapshot()

    def set_curve_zoom_ratio(self, ratio_x: Any, ratio_y: Any) -> bool:
        """写入横 / 纵轴放大倍率；本视图当前不是曲线页时返回 False。"""
        if not self._curve_zoom.available():
            return False
        self._curve_zoom.set_ratio(ratio_x, ratio_y)
        return True

    def reset_curve_zoom(self) -> bool:
        """回到放大前的视图；本视图当前不是曲线页时返回 False。"""
        if not self._curve_zoom.available():
            return False
        self._curve_zoom.reset()
        return True

    def set_curve_zoom_listener(self, listener: Any) -> None:
        self._curve_zoom.set_listener(listener)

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
        had_artists = bool(self._overlay_artists)
        self._clear_overlay_artists()
        if not self._overlay_items:
            if had_artists:
                self.canvas.draw_idle()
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

    def map_viewport_to_data_unconstrained(self, vx: float, vy: float) -> Optional[Tuple[float, float]]:
        if self._mapper is None:
            return None
        return self._mapper.viewport_to_data(vx, vy, require_axes=False)

    def map_data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        if self._mapper is None:
            return None
        return self._mapper.data_to_viewport(x, y)

    def pixel_tolerance_data(self, vx: float, vy: float) -> Tuple[float, float]:
        if self._mapper is None:
            return 0.0, 0.0
        return self._mapper.pixel_tolerance_data(vx, vy)

    # ---- 主题 / 聚焦 / 状态 -------------------------------------------
    def _retheme_curve_view(self) -> None:
        """主题切换后把 1D 曲线视图改回当前主题配色（与新建曲线一致）。

        曲线线色、刻度与轴标题都在渲染时取主题令牌；只换底色会让旧主题的
        近白 / 近黑线留在新背景上变成灰线。叠加层图元自带样式，不在这里改色。
        """
        if self._curve_record is None:
            return
        line = self._curve_line
        if line is not None:
            line.set_color(theme.ACCENT)
        self.ax.tick_params(colors=theme.TEXT_2)
        self._apply_axis_titles()

    def apply_theme(self, _theme_name: str = "") -> None:
        try:
            bg = theme.CANVAS_BG
            if getattr(self, "_last_theme_bg", None) == bg:
                self.canvas.sync_background()
                return
            self._last_theme_bg = bg
            self.figure.set_facecolor(bg)
            self.ax.set_facecolor(bg)
            self._retheme_curve_view()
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
        state = {
            "schema_version": 1,
            "surface": "2d",
            "e_flipped": bool(self._e_flipped),
            "z_rotated": bool(self._z_rotated),
            "rotation_deg": float(self._rotation_deg),
        }
        if self._curve_zoom.available():
            state["curve_zoom"] = {**self._curve_zoom.snapshot(), "scale": self._curve_zoom.state.scale}
        return state

    def restore_curve_limits(self, xlim, ylim) -> bool:
        """旧配方只有轴限时也同步曲线缩放器，避免下一次滚轮跳回全窗。"""
        return self._curve_zoom.restore_window((*xlim, *ylim))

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
            zoom = state.get("curve_zoom")
            if isinstance(zoom, Mapping):
                self._curve_zoom.restore_window(
                    zoom.get("window"), requested=zoom.get("requested"), scale=zoom.get("scale")
                )

    def dispose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.canvas.mpl_disconnect(self._resize_connection)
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
            self._curve_zoom.dispose()
        except Exception:
            pass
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


_CAMERA_POSE_FIELDS = ("azimuth", "elevation", "roll", "distance")
_CAMERA_POSE_UNSET = object()
_DEFAULT_CAMERA_POSE: Dict[str, float] = {
    "azimuth": float(DEFAULT_AZIMUTH),
    "elevation": float(DEFAULT_ELEVATION),
    "roll": float(DEFAULT_ROLL),
    "distance": 300.0,
}


def _finite_camera_value(value: Any) -> Optional[float]:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numeric):
        return None
    return numeric


def _clamp_camera_distance(value: Any, fallback: float) -> float:
    numeric = _finite_camera_value(value)
    if numeric is None:
        numeric = fallback
    return max(float(CAMERA_MIN_DISTANCE), min(float(CAMERA_MAX_DISTANCE), numeric))


def _normalized_camera_pose(pose: Any, *, base: Optional[Mapping[str, Any]] = None) -> Dict[str, float]:
    """合并相机姿态字段并规范化（与显示控制插件同一坐标约定，G3-006 轻量路径）。"""
    current = dict(_DEFAULT_CAMERA_POSE)
    if isinstance(base, Mapping):
        for key in _CAMERA_POSE_FIELDS:
            if key not in base:
                continue
            numeric = _finite_camera_value(base.get(key))
            if numeric is not None:
                current[key] = numeric
    if isinstance(pose, Mapping):
        for key in _CAMERA_POSE_FIELDS:
            if key not in pose:
                continue
            numeric = _finite_camera_value(pose.get(key))
            if numeric is not None:
                current[key] = numeric
    return {
        "azimuth": float(camera_wrap_signed_degrees(current.get("azimuth", DEFAULT_AZIMUTH))),
        "elevation": float(camera_clamp_elevation(current.get("elevation", DEFAULT_ELEVATION))),
        "roll": float(camera_wrap_signed_degrees(current.get("roll", DEFAULT_ROLL))),
        "distance": _clamp_camera_distance(current.get("distance"), _DEFAULT_CAMERA_POSE["distance"]),
    }


def _camera_pose_signature(pose: Any) -> Any:
    """快照元数据相机位姿的稳定比较键：用于区分页面参数是否真的更新。"""
    if not isinstance(pose, Mapping):
        return None
    normalized = _normalized_camera_pose(pose)
    return tuple(round(float(normalized[key]), 9) for key in _CAMERA_POSE_FIELDS)


def _plain_vector3(value: Any) -> Optional[Tuple[float, float, float]]:
    try:
        values = value.to_list()
    except AttributeError:
        values = value
    try:
        result = tuple(float(component) for component in values)
    except (TypeError, ValueError):
        return None
    if len(result) != 3 or not all(math.isfinite(component) for component in result):
        return None
    return result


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
        self._axis_defaults = volume_axis_defaults()
        self._overlay_items: Tuple[Any, ...] = ()
        self._opacity_multiplier: Optional[np.ndarray] = None
        self._dispatch_sink: Any = None
        self._escape_sink: Any = None
        self._context_sink: Any = None
        self._suppress_next_context_menu = False
        self._event_bridge: Any = None
        self._quality_config: Any = None
        self._display_smoothing: str = "off"
        self._has_explicit_smoothing: bool = False
        self._axis_title_state = (
            axis_title_state if isinstance(axis_title_state, AxisTitleState) else AxisTitleState()
        )
        self._page_id = ""
        self._show_axes = bool(show_axes)
        self._render_context_provider: Any = None
        self.native_backend = False
        self.plotter: Any = None
        self._box_renderer = None
        self._box_props = {}
        self._handle_sources = {}
        self._hovered_handle_id: Optional[str] = None
        self._dimmed_opacity = None
        self.volume_session: Any = None
        self.intro_overlay: Any = None
        self.camera_enabled = True
        self.display_scope = "static_3d"
        self.frame_index: Optional[int] = None
        self.time_interval: Optional[Tuple[float, float]] = None
        self.camera_pose: Optional[Dict[str, float]] = None
        self._camera_initialized: bool = False
        self._camera_domain: Any = None
        self._last_drawing_lengths = None
        self._camera_sink: Any = None
        self._camera_observer_tag: Any = None
        self._pending_inherited_camera: Optional[Dict[str, Any]] = None
        self._e_flip_desired: bool = False
        self._e_flip_applied: bool = False
        self._stored_camera_pose_key: Any = _CAMERA_POSE_UNSET
        self.rotation_deg: float = 0.0
        self._rotation_preview_actor = None
        self._display_token: int = 0
        self._render_batch_depth: int = 0
        self._render_batch_pending_volume: bool = False
        self._render_batch_pending_overlays: bool = False
        self._render_batch_quality: str = "exact"
        self._volume_render_count: int = 0
        self._plotter_render_count: int = 0
        self._viewport_transform = None
        self._viewport_scale = 1.0
        self._viewport_resize_pending = False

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
        plotter.setMouseTracking(True)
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
        try:
            iren = getattr(plotter, "iren", None)
            add_observer = getattr(iren, "add_observer", None) if iren is not None else None
            if callable(add_observer):
                self._camera_observer_tag = add_observer(
                    "EndInteractionEvent", self._on_native_camera_interaction
                )
        except Exception:
            self._camera_observer_tag = None

    def _teardown_native_backend(self) -> None:
        self._clear_native_boxes()
        self._viewport_transform = None
        self._viewport_scale = 1.0
        plotter = self.plotter
        observer_tag = self._camera_observer_tag
        self._camera_observer_tag = None
        self._camera_initialized = False
        self._e_flip_applied = False
        self.plotter = None
        self.volume_session = None
        self.intro_overlay = None
        if plotter is None:
            return
        if observer_tag is not None:
            try:
                iren = getattr(plotter, "iren", None)
                remover = getattr(iren, "remove_observer", None) if iren is not None else None
                if callable(remover):
                    remover(observer_tag)
            except Exception:
                pass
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
        # 页面变化后需要重新取景（G3-003）：下一次渲染按新页参数或包围盒重置相机。
        self._camera_initialized = False
        self._camera_domain = None
        self._pending_inherited_camera = None
        # 新页首次出图从基础相机重新取景，翻转状态随新页快照重新判定（G3-008）。
        self._e_flip_desired = False
        self._e_flip_applied = False
        self._display_smoothing = "off"
        self._has_explicit_smoothing = False
        self._stored_camera_pose_key = _CAMERA_POSE_UNSET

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

    def set_camera_sink(self, sink: Any) -> None:
        """安装相机位姿变化回调 ``sink(view_id, pose_dict)``。"""
        self._camera_sink = sink if callable(sink) else None

    def _read_native_camera_pose(self) -> Optional[Dict[str, float]]:
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if camera is None:
            return None
        try:
            from bandscope.core.camera_pose import pose_from_vectors

            pose = pose_from_vectors(camera.position, camera.focal_point, camera.up)
            return {
                "azimuth": float(pose.azimuth),
                "elevation": float(pose.elevation),
                "roll": float(pose.roll),
                "distance": float(pose.distance),
            }
        except Exception:
            return None

    def read_camera_pose(self) -> Optional[Dict[str, float]]:
        """读取当前相机姿态（原生相机优先，否则返回最近应用的位姿）。"""
        native = self._read_native_camera_pose()
        if native is not None:
            return dict(native)
        if isinstance(self.camera_pose, Mapping):
            return _normalized_camera_pose(self.camera_pose)
        return None

    def apply_camera_pose(
        self, pose: Any, *, render: bool = True
    ) -> Optional[Dict[str, float]]:
        """轻量更新相机位姿：只改相机 + 裁剪范围 + 一次重绘 + 回读，不重算渲染模型。

        G3-006：显示控制卡片的提交走这里，绝不触发数据抓取 / 渲染模型计算 / 体素重建。
        """
        if not isinstance(pose, Mapping):
            return self.read_camera_pose()
        base = self.read_camera_pose()
        merged = _normalized_camera_pose(pose, base=base)
        self.camera_pose = dict(merged)
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if not self.native_backend or plotter is None or camera is None:
            return dict(merged)
        self._apply_camera_pose()
        self._camera_initialized = True
        if render:
            self._render_plotter()
        readback = self._read_native_camera_pose()
        if readback is None:
            return dict(merged)
        self.camera_pose = dict(readback)
        return dict(readback)

    def set_inherit_camera_snapshot(self, snapshot: Any) -> None:
        """登记父视图相机快照，由新页首次出体积时消费一次（G4-008）。"""
        self._pending_inherited_camera = dict(snapshot) if isinstance(snapshot, Mapping) else None

    @staticmethod
    def _read_camera_lens(
        camera: Any,
    ) -> Tuple[Optional[float], Optional[Tuple[float, float]]]:
        """读取原生相机的镜头视角（度）与近远裁剪范围；不支持或数值无效时返回 None。"""
        view_angle: Optional[float] = None
        clipping_range: Optional[Tuple[float, float]] = None
        try:
            angle = float(camera.GetViewAngle())
            if math.isfinite(angle) and angle > 0.0:
                view_angle = angle
        except Exception:
            view_angle = None
        try:
            values = tuple(float(value) for value in camera.GetClippingRange())
            if (
                len(values) == 2
                and all(math.isfinite(value) for value in values)
                and values[1] > values[0] >= 0.0
            ):
                clipping_range = (values[0], values[1])
        except Exception:
            clipping_range = None
        return view_angle, clipping_range

    def camera_lens(self) -> Optional[Dict[str, Any]]:
        """当前 3D 相机镜头视角与裁剪范围（只读，出版快照冻结用）。"""
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if camera is None:
            return None
        view_angle, clipping_range = self._read_camera_lens(camera)
        lens: Dict[str, Any] = {}
        if view_angle is not None:
            lens["view_angle"] = view_angle
        if clipping_range is not None:
            lens["clipping_range"] = clipping_range
        return lens or None

    def camera_snapshot(self) -> Optional[Dict[str, Any]]:
        """父视图相机快照（位姿/投影/镜头视角/裁剪范围/包围盒签名）。

        供 3D 子页继承（G4-008）与出版快照冻结真实镜头（G5-028）；相机不支持
        ``GetViewAngle`` / ``GetClippingRange`` 的测试替身仍保持既有键集合。
        """
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if camera is None:
            return None
        try:
            position = _plain_vector3(camera.position)
            focal_point = _plain_vector3(camera.focal_point)
            view_up = _plain_vector3(camera.up)
            if position is None or focal_point is None or view_up is None:
                return None
            distance = float(np.linalg.norm(np.asarray(position) - np.asarray(focal_point)))
            if not math.isfinite(distance) or distance <= 1e-9:
                return None
            try:
                parallel_projection = bool(camera.GetParallelProjection())
            except Exception:
                parallel_projection = False
            try:
                parallel_scale = float(camera.GetParallelScale())
            except Exception:
                parallel_scale = 1.0
            if not math.isfinite(parallel_scale) or parallel_scale <= 0.0:
                parallel_scale = 1.0
            view_angle, clipping_range = self._read_camera_lens(camera)
            snapshot = {
                "position": tuple(position),
                "focal_point": tuple(focal_point),
                "view_up": tuple(view_up),
                "parallel_projection": parallel_projection,
                "parallel_scale": parallel_scale,
                "bounds": self._current_bounds_signature(),
            }
            if view_angle is not None:
                snapshot["view_angle"] = view_angle
            if clipping_range is not None:
                snapshot["clipping_range"] = clipping_range
            if self._e_flip_applied:
                # 仅在翻转生效时附加：未翻转快照保持既有键集合。
                snapshot["e_flip_applied"] = True
            return snapshot
        except Exception:
            return None

    def _notify_native_camera(self) -> None:
        sink = self._camera_sink
        if not callable(sink):
            return
        pose = self._read_native_camera_pose()
        if pose is not None:
            try:
                sink(self.view_id, pose)
            except Exception:
                pass

    def _on_native_camera_interaction(self, *_args: Any) -> None:
        self._sync_projection_camera()
        # 用户拖动后把相机位姿记到本面，后续显示刷新不会把视角拉回旧值（G3-004/G3-006）。
        pose = self._read_native_camera_pose()
        if pose is not None:
            self.camera_pose = dict(pose)
        self._notify_native_camera()

    def _reset_camera_clipping_range(self) -> None:
        """相机变化后重设近/远裁剪面，避免 stored pose 距离过大时裁掉体积。"""
        plotter = self.plotter
        if plotter is None:
            return
        resetter = None
        renderer = getattr(plotter, "renderer", None)
        if renderer is not None:
            candidate = getattr(renderer, "ResetCameraClippingRange", None)
            if callable(candidate):
                resetter = candidate
        if resetter is None:
            candidate = getattr(plotter, "ResetCameraClippingRange", None)
            if callable(candidate):
                resetter = candidate
        if resetter is None:
            return
        try:
            resetter()
        except Exception:
            pass

    def _reset_camera_fit(self) -> None:
        """按当前包围盒重新取景（VTK reset_camera）；缺省测试替身可无此方法。"""
        plotter = self.plotter
        reset = getattr(plotter, "reset_camera", None) if plotter is not None else None
        if not callable(reset):
            return
        try:
            # A rotated actor's bounding box includes the invisible corners
            # outside the clipping planes. Fit only the displayed window.
            if rotation_grid(self.render_metadata) is not None:
                ctx = self._render_context_for(self.geometry.shape)
                reset(bounds=volume_clip(ctx["data_bounds"], ctx["spacing"]), render=False)
            else:
                reset()
        except Exception:
            pass

    def _apply_default_3d_camera_orientation(self) -> bool:
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if camera is None:
            return False
        try:
            from bandscope.core.camera_pose import (
                DEFAULT_AZIMUTH,
                DEFAULT_ELEVATION,
                DEFAULT_ROLL,
                vectors_from_pose,
            )

            focal_point = tuple(float(value) for value in camera.focal_point)
            distance = float(camera.distance)
            if not np.isfinite(distance) or distance <= 0.0:
                return False
            position, view_up = vectors_from_pose(
                DEFAULT_AZIMUTH,
                DEFAULT_ELEVATION,
                DEFAULT_ROLL,
                distance,
                focal_point,
            )
            camera.position = position
            camera.up = view_up
            orthogonalize = getattr(camera, "OrthogonalizeViewUp", None)
            if callable(orthogonalize):
                orthogonalize()
            self._reset_camera_clipping_range()
            return True
        except Exception:
            return False

    def reset_camera_to_default(self, *, notify: bool = True) -> None:
        """重置到默认等轴视角并重新取景。"""
        if not self.native_backend or self.plotter is None:
            self.camera_pose = None
            self._e_flip_applied = False
            return
        try:
            self._reset_camera_fit()
            self._apply_default_3d_camera_orientation()
            self._camera_initialized = True
            self.camera_pose = None
            # 刚设定的是未叠加翻转的默认姿态；与 1.x 一致再走一次翻转判定。
            self._e_flip_applied = False
            self._apply_pending_e_flip_camera()
            self._render_plotter()
            if notify:
                self._notify_native_camera()
        except Exception:
            _LOGGER.debug("3D 显示面重置默认相机失败", exc_info=True)

    @property
    def volume_render_count(self) -> int:
        """插桩：本面调用 `volume_session.render` 的次数（G3-017/G3-032 计数）。"""
        return int(self._volume_render_count)

    @property
    def plotter_render_count(self) -> int:
        """插桩：本面调用 `plotter.render()` 的次数。"""
        return int(self._plotter_render_count)

    def begin_render_batch(self, *, quality: Optional[str] = None) -> None:
        """合并一轮内的体积 / 叠加层同步；退出最外层批次时只渲染一帧。"""
        if self._render_batch_depth <= 0:
            self._render_batch_quality = (
                "preview" if str(quality or "").strip().lower() == "preview" else "exact"
            )
        self._render_batch_depth = int(self._render_batch_depth) + 1

    def end_render_batch(self) -> None:
        if self._render_batch_depth <= 0:
            return
        self._render_batch_depth = int(self._render_batch_depth) - 1
        if self._render_batch_depth > 0:
            return
        pending_volume = bool(self._render_batch_pending_volume)
        pending_overlays = bool(self._render_batch_pending_overlays)
        quality = str(self._render_batch_quality or "exact")
        self._render_batch_pending_volume = False
        self._render_batch_pending_overlays = False
        self._render_batch_quality = "exact"
        if not self.native_backend or self.plotter is None:
            return
        if pending_volume:
            self._apply_native_volume(render=False, quality=quality)
        if pending_overlays:
            self._apply_native_overlays(render=False)
        if pending_volume or pending_overlays:
            self._render_plotter()

    @contextmanager
    def render_batch(self, *, quality: Optional[str] = None):
        """上下文形式的一次逻辑更新渲染批处理。"""
        self.begin_render_batch(quality=quality)
        try:
            yield self
        finally:
            self.end_render_batch()

    def _render_plotter(self) -> None:
        plotter = self.plotter
        renderer = getattr(plotter, "render", None) if plotter is not None else None
        if not callable(renderer):
            return
        self._plotter_render_count += 1
        self._layout_native_viewport()
        self._sync_projection_camera()
        renderer()

    def _layout_native_viewport(self) -> None:
        """Leave room for labels without modifying pose, lens or the world-space box."""
        layout = getattr(getattr(self, "volume_session", None), "update_viewport_layout", None)
        if not callable(layout) or not self.native_backend:
            return
        camera = self.plotter.camera
        width, height = self.plotter.ren_win.GetSize()
        if min(width, height) < 32:
            return
        scale = layout(width, height)
        current = camera.GetUserTransform()
        if current is not None and current != self._viewport_transform:
            # Preserve transforms owned by the host or another tool.
            self._viewport_scale = 1.0
            self._viewport_transform = None
            return
        if scale == 1.0:
            if current is not None:
                camera.SetUserTransform(None)
                self._viewport_transform = None
        elif scale != self._viewport_scale or current is None:
            from vtkmodules.vtkCommonTransforms import vtkTransform

            transform = vtkTransform()
            transform.Scale(scale, scale, 1.0)
            camera.SetUserTransform(transform)
            self._viewport_transform = transform
        self._viewport_scale = scale

    def _finish_native_resize(self) -> None:
        self._viewport_resize_pending = False
        if not self._closed and self.native_backend and self.plotter is not None:
            try:
                self._render_plotter()
            except (AttributeError, RuntimeError, ValueError):
                _LOGGER.exception("更新 3D 视口布局失败（view_id=%s）", self.view_id)

    def _sync_projection_camera(self) -> None:
        """让插件投影和拾取使用当前体渲染相机和 Qt 的逻辑像素尺寸。"""
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return
        try:
            parallel = bool(camera.GetParallelProjection())
            scale = getattr(self, "_viewport_scale", 1.0)
            angle = float(camera.GetViewAngle())
            if scale != 1.0:
                # The VTK user transform multiplies both projected coordinates.
                # Match its focal length in the analytical picker, not in the lens.
                angle = math.degrees(2.0 * math.atan(math.tan(math.radians(angle) / 2.0) / scale))
            self.geometry.render_camera = Camera3D(
                position=tuple(camera.position),
                focal_point=tuple(camera.focal_point),
                up=tuple(camera.up),
                fov_deg=angle,
                projection="orthographic" if parallel else "perspective",
                ortho_scale=2.0 * float(camera.GetParallelScale()) / scale,
            )
            self.geometry.set_viewport_size(self._widget.width(), self._widget.height())
        except (AttributeError, TypeError, ValueError, RuntimeError):
            self.geometry.render_camera = None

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
            ray = self.pick_ray((vx, vy))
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
            from PyQt5.QtCore import QEvent, QTimer

            if event.type() == QEvent.Resize and self.native_backend and not self._viewport_resize_pending:
                # QVTK updates the render-window size after the event filter.
                self._viewport_resize_pending = True
                QTimer.singleShot(0, self._finish_native_resize)

            if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if callable(self._escape_sink):
                    return bool(self._escape_sink())
                return False
            if _is_right_button_menu_event(event):
                if callable(self._context_sink):
                    if event.type() == QEvent.ContextMenu and self._suppress_next_context_menu:
                        self._suppress_next_context_menu = False
                        return True
                    self._suppress_next_context_menu = event.type() == QEvent.MouseButtonPress
                    vx, vy = _event_position(event)
                    self._context_sink(
                        self.view_id, _global_position(watched, vx, vy), (vx, vy)
                    )
                    return True
                return False
            if event.type() == QEvent.MouseButtonPress:
                self._suppress_next_context_menu = False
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

    def _camera_domain_signature(self, snapshot: Any) -> Any:
        """相机取景域签名：页面 / 源 / 形状 / 裁剪包围盒变化时重新取景。"""
        metadata = getattr(snapshot, "metadata", None)
        meta = metadata if isinstance(metadata, Mapping) else {}
        try:
            array = np.asarray(getattr(snapshot, "array", ()))
            shape = tuple(int(size) for size in array.shape)
        except Exception:
            shape = ()

        def _int_tuple(raw: Any):
            if raw is None or isinstance(raw, (str, bytes)):
                return None
            try:
                return tuple(int(value) for value in raw)
            except (TypeError, ValueError):
                return None

        axis_ranges: List[Any] = []
        for axis in tuple(getattr(snapshot, "axes", ()) or ())[:3]:
            try:
                values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
                if values.size:
                    axis_ranges.append(
                        (int(values.size), round(float(values[0]), 9), round(float(values[-1]), 9))
                    )
                else:
                    axis_ranges.append(None)
            except Exception:
                axis_ranges.append(None)
        return (
            str(self._page_id or ""),
            str(getattr(snapshot, "source_id", "") or ""),
            shape,
            _int_tuple(meta.get("source_shape")),
            _int_tuple(meta.get("crop_bounds")),
            tuple(axis_ranges),
        )

    def set_snapshot(self, snapshot: DataSnapshot) -> None:
        kind = getattr(snapshot, "kind", None)
        display_scope = "static_3d"
        frame_index: Optional[int] = None
        time_interval: Optional[Tuple[float, float]] = None
        if kind is DataKind.VOLUME_4D:
            snapshot_frame = getattr(snapshot, "frame_index", None)
            snapshot_interval = getattr(snapshot, "time_interval", None)
            if snapshot_frame is not None and snapshot_interval is not None:
                raise ValueError("四维快照不能同时指定单帧和时间区间")
            if snapshot_frame is not None:
                display_scope = "single_frame"
                frame_index = snapshot_frame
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
        self._axis_defaults = volume_axis_defaults(getattr(snapshot, "axes", ()), self.render_metadata)
        self.display_style = self.render_metadata.get("display_style")
        self.enhancement = (
            self.render_metadata.get("enhancement")
            or self.render_metadata.get("local_enhancement")
        )
        pose = self.render_metadata.get("camera_pose", self.render_metadata.get("camera"))
        meta_pose = dict(pose) if isinstance(pose, Mapping) else None
        pose_key = _camera_pose_signature(meta_pose)
        if pose_key != self._stored_camera_pose_key:
            # 只有页面参数里的相机位姿真正变化时才接管保存位姿：翻转后保存的是
            # 翻转后的姿态，同一页的普通刷新不得把它覆盖回旧值（G3-008）。
            self._stored_camera_pose_key = pose_key
            self.camera_pose = meta_pose
        self._e_flip_desired = bool(getattr(snapshot, "e_flipped", False))
        from bandscope.core.display_style import DISPLAY_SMOOTHING_KEY, normalize_display_smoothing

        self._has_explicit_smoothing = DISPLAY_SMOOTHING_KEY in self.render_metadata
        self._display_smoothing = normalize_display_smoothing(
            self.render_metadata.get(DISPLAY_SMOOTHING_KEY)
        )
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
        domain = self._camera_domain_signature(snapshot)
        if domain != self._camera_domain:
            self._camera_domain = domain
            self._camera_initialized = False
            self._last_drawing_lengths = None
        if not self.native_backend and self.geometry.shape is not None:
            context = self._render_context_for(self.geometry.shape)
            self.geometry.set_render_domain(context["data_bounds"], context["spacing"])
        # 一次快照应用只提交一次体积渲染与一次 plotter.render（G3-017）。
        self.begin_render_batch()
        try:
            self._sync_native_volume()
            self._sync_native_overlays()
        finally:
            self.end_render_batch()

    @staticmethod
    def _multipliers_equal(left: Any, right: Any) -> bool:
        if left is None or right is None:
            return left is None and right is None
        try:
            left_array = np.asarray(left, dtype=np.float64)
            right_array = np.asarray(right, dtype=np.float64)
        except Exception:
            return False
        return left_array.shape == right_array.shape and bool(np.array_equal(left_array, right_array))

    def set_opacity_multiplier(self, multiplier) -> None:
        if multiplier is None:
            new_multiplier = None
        else:
            array = np.asarray(multiplier, dtype=np.float64).reshape(-1)
            energy = self.geometry.energy_values
            if energy is not None and array.size != int(energy.size):
                _LOGGER.warning(
                    "体渲染显示钩子倍率长度 %s 与能量轴长度 %s 不一致，已忽略",
                    array.size,
                    int(energy.size),
                )
                new_multiplier = None
            else:
                new_multiplier = np.ascontiguousarray(array, dtype=np.float64)
        # 倍率未变化时直接返回，不再重渲染（G3-032）。
        if self._multipliers_equal(self._opacity_multiplier, new_multiplier):
            return
        self._opacity_multiplier = new_multiplier
        if self.native_backend and self.volume_session is not None:
            self._sync_native_volume()

    def _voxel_edge(self) -> float:
        shape = self.geometry.shape
        if not shape:
            return 1.0
        return float(np.min(self.geometry.render_span / np.maximum(np.asarray(shape) - 1, 1)))

    def _rotate_display_volume(self, volume: np.ndarray) -> np.ndarray:
        if abs(float(self.rotation_deg or 0.0)) < 1e-6:
            return np.asarray(volume, dtype=np.float32)
        metadata = self.render_metadata if isinstance(self.render_metadata, Mapping) else {}
        if metadata.get("rotation_applied"):
            return np.asarray(volume, dtype=np.float32)
        from bandscope.processing.rotation import rotate_volume_xy

        return rotate_volume_xy(volume, self.rotation_deg)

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
            # 应用已保存位姿后重设裁剪范围（G3-003）。
            self._reset_camera_clipping_range()
        except Exception:
            _LOGGER.debug("3D 显示面应用相机位姿失败", exc_info=True)

    _THREE_D_AXIS_KEYS = ("X", "Y", "E")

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

    def volume_axis_titles(self) -> Dict[str, str]:
        """Defaults for the currently displayed coordinates, before user overrides."""
        return dict(self._axis_defaults)

    def _three_d_axis_titles_for_render(self) -> Tuple[str, str, str]:
        defaults = self.volume_axis_titles()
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
        axes = provided.get("core_axes")
        if not isinstance(coords, Mapping) or not all(
            role in coords for role in self._THREE_D_AXIS_KEYS
        ):
            coords = self._snapshot_coords(snapshot)
            axes = None
        self._axis_defaults = volume_axis_defaults(axes or getattr(snapshot, "axes", ()), metadata)
        spacing = self._normalise_spacing(provided.get("spacing"), full_shape)
        return {
            "core_coords": dict(coords) if isinstance(coords, Mapping) else None,
            "data_bounds": data_bounds,
            "full_shape": full_shape,
            "spacing": spacing,
            "drawing_lengths": provided.get("drawing_lengths"),
            "axis_titles": self._three_d_axis_titles_for_render(),
        }

    def _sync_native_volume(self) -> None:
        if not self.native_backend or self.volume_session is None or self._snapshot is None:
            return
        if self._render_batch_depth > 0:
            self._render_batch_pending_volume = True
            return
        self._apply_native_volume(render=True, quality="exact")

    def preview_volume_rotation(self, angle: float) -> bool:
        """Use the native lattice while dragging. Recompute moving masks when needed."""
        session = self.volume_session
        if not self.native_backend or not getattr(session, "active", False):
            return False
        if (self.render_metadata.get("crop_regions_applied")
                or (self.enhancement or {}).get("active")):
            return False
        actor = session.volume
        try:
            from bandscope.core.display_style import effective_volume_quality
            from bandscope.rendering.render_core import configure_volume_quality

            native_grid = rotation_grid(self.render_metadata) is not None or not self.rotation_deg
            if native_grid and hasattr(session, "rotate_grid"):
                session.rotate_grid(float(angle))
            else:
                if self._rotation_preview_actor is None:
                    self._rotation_preview_actor = (actor, actor.GetOrigin(), actor.GetOrientation())
                actor.SetOrigin(*session.grid.GetCenter())
                actor.SetOrientation(0.0, 0.0, float(angle) - self.rotation_deg)
            effective_quality = (
                effective_volume_quality(self._quality_config, self._display_smoothing)
                if self._has_explicit_smoothing
                else self._quality_config
            )
            configure_volume_quality(actor, self.plotter, "preview", effective_quality)
            self._render_plotter()
            return True
        except Exception:
            self._reset_rotation_preview()
            _LOGGER.debug("Volume rotation preview unavailable", exc_info=True)
            return False

    def _reset_rotation_preview(self) -> None:
        if self._rotation_preview_actor is not None:
            actor, origin, orientation = self._rotation_preview_actor
            self._rotation_preview_actor = None
            actor.SetOrientation(*orientation)
            actor.SetOrigin(*origin)

    def _apply_native_volume(self, *, render: bool = True, quality: str = "exact") -> None:
        if not self.native_backend or self.volume_session is None or self._snapshot is None:
            return
        self._reset_rotation_preview()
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
        grid = rotation_grid(self.render_metadata)
        render_context = self._render_context_for(tuple(int(size) for size in np.asarray(volume).shape))
        if grid is None:
            volume_data = self._rotate_display_volume(np.asarray(volume))
            display_fields = self._enhancement_fields_for(volume_data)
        else:
            volume_data = grid.samples
            display_fields = grid.display_fields(self.enhancement)
            if display_fields is None:
                display_fields = self._enhancement_fields_for(volume_data)
        from bandscope.core.display_style import effective_volume_quality

        effective_quality = (
            effective_volume_quality(self._quality_config, self._display_smoothing)
            if self._has_explicit_smoothing
            else self._quality_config
        )
        try:
            kwargs: Dict[str, Any] = {
                "show_axes": bool(self._show_axes),
                "core_coords": render_context.get("core_coords"),
                "axis_titles": render_context.get("axis_titles"),
                "cmap": cmap,
                "quality": str(quality or "exact"),
                "quality_config": effective_quality,
                "data_bounds": render_context.get("data_bounds"),
                "full_shape": render_context.get("full_shape"),
                "spacing": render_context.get("spacing"),
                "include_zero": bool(display_fields.get("include_zero", False))
                if isinstance(display_fields, Mapping)
                else False,
                "opacity_multiplier": self._opacity_multiplier,
                "render": False,
            }
            if grid is not None:
                bounds = render_context["data_bounds"]
                kwargs["data_bounds"] = grid.source_bounds(bounds)
                kwargs["clip_ranges"] = volume_clip(bounds, render_context["spacing"])
                kwargs["rotation_angle"] = grid.angle
            if display_fields is not None:
                kwargs["display_fields"] = display_fields
                kwargs["display_token"] = int(getattr(self, "_display_token", 1) or 1)
            self._volume_render_count += 1
            self._restore_box_opacity()
            self.volume_session.render(volume_data, levels, opac_mode, **kwargs)
            self.geometry.set_render_domain(render_context["data_bounds"], render_context["spacing"])
            if self._overlay_items:
                self._sync_native_boxes()
            lengths = render_context["drawing_lengths"]
            previous, self._last_drawing_lengths = self._last_drawing_lengths, lengths
            if self._rescale_camera_for_drawing_ratio(previous, lengths):
                self._apply_pending_e_flip_camera()
                self._notify_native_camera()
            else:
                self._apply_native_camera_framing()
            if render:
                self._render_plotter()
        except Exception:
            _LOGGER.exception("原生 3D 体渲染失败（保留几何状态）")

    def _current_bounds_signature(self) -> Dict[str, Any]:
        """当前数据体包围盒签名（与 1.x render_bounds_signature 同构）。"""
        snapshot = self._snapshot
        try:
            shape = tuple(int(size) for size in np.asarray(getattr(snapshot, "array", ())).shape)
        except Exception:
            shape = ()
        data_bounds: Tuple[int, ...] = ()
        full_shape: Tuple[int, ...] = ()
        try:
            metadata = self.render_metadata if isinstance(self.render_metadata, Mapping) else {}
            raw_source_shape = metadata.get("source_shape")
            if isinstance(raw_source_shape, (list, tuple, np.ndarray)) and len(raw_source_shape) >= 3:
                candidate_full = tuple(int(value) for value in raw_source_shape[:3])
            elif len(shape) == 3:
                candidate_full = shape
            else:
                candidate_full = ()
            if candidate_full:
                full_shape = candidate_full
                context = self._render_context_for(shape)
                data_bounds = tuple(int(value) for value in context.get("data_bounds", ()) or ())
                full_shape = tuple(int(value) for value in context.get("full_shape", full_shape) or full_shape)
        except Exception:
            data_bounds = ()
        return {"shape": shape, "data_bounds": data_bounds, "full_shape": full_shape}

    @staticmethod
    def _signature_tuple(raw: Any) -> Tuple[Any, ...]:
        if not isinstance(raw, Mapping):
            return ()
        try:
            shape = tuple(int(value) for value in raw.get("shape") or ())
            bounds = tuple(int(value) for value in raw.get("data_bounds") or ())
            full = tuple(int(value) for value in raw.get("full_shape") or ())
            return (shape, bounds, full)
        except (TypeError, ValueError):
            return ()

    def _apply_inherited_camera(self, inherited: Mapping[str, Any]) -> bool:
        """继承父视图相机：同包围盒沿用位置/焦点/up；不同则保留方向重新取景。"""
        plotter = self.plotter
        camera = getattr(plotter, "camera", None) if plotter is not None else None
        if camera is None or not isinstance(inherited, Mapping):
            return False
        try:
            position = _plain_vector3(inherited.get("position"))
            focal_point = _plain_vector3(inherited.get("focal_point"))
            view_up = _plain_vector3(inherited.get("view_up"))
            pose_only = position is None or focal_point is None or view_up is None
            if pose_only:
                # 兼容只携带姿态字段的快照：先由角度还原方向。
                if not any(key in inherited for key in ("azimuth", "elevation", "roll")):
                    return False
                normalized = _normalized_camera_pose(inherited)
                focal_point = tuple(float(value) for value in camera.focal_point)
                position, view_up = camera_vectors_from_pose(
                    normalized["azimuth"],
                    normalized["elevation"],
                    normalized["roll"],
                    normalized["distance"],
                    focal_point,
                )
                focal_point = tuple(float(value) for value in camera.focal_point)
            else:
                normalized = None
            parent_signature = self._signature_tuple(inherited.get("bounds"))
            current_signature = self._signature_tuple(self._current_bounds_signature())
            same_bounds = bool(parent_signature) and parent_signature == current_signature
            if same_bounds:
                target_position = tuple(position)
                target_focal = tuple(focal_point)
                target_up = tuple(view_up)
            else:
                self._reset_camera_fit()
                target_focal = tuple(float(value) for value in camera.focal_point)
                distance = float(camera.distance)
                direction = np.asarray(position, dtype=np.float64) - np.asarray(
                    focal_point, dtype=np.float64
                )
                length = float(np.linalg.norm(direction))
                if (
                    not math.isfinite(length)
                    or length <= 1e-12
                    or not math.isfinite(distance)
                    or distance <= 0.0
                ):
                    return False
                if pose_only and normalized is not None:
                    distance = float(normalized["distance"]) if distance <= 0.0 else distance
                target_position = tuple(
                    target_focal[index] + direction[index] / length * distance
                    for index in range(3)
                )
                target_up = tuple(view_up)
            camera.position = target_position
            try:
                camera.focal_point = target_focal
            except Exception:
                pass
            camera.up = target_up
            try:
                camera.SetParallelProjection(bool(inherited.get("parallel_projection")))
            except Exception:
                pass
            if same_bounds:
                try:
                    camera.SetParallelScale(float(inherited.get("parallel_scale", 1.0)))
                except Exception:
                    pass
            orthogonalize = getattr(camera, "OrthogonalizeViewUp", None)
            if callable(orthogonalize):
                orthogonalize()
            self._reset_camera_clipping_range()
            # 与父视图一致：新页首帧已经带着父视图的翻转姿态，不能再翻一次。
            self._e_flip_applied = bool(inherited.get("e_flip_applied"))
            return True
        except Exception:
            _LOGGER.debug("3D 显示面应用继承相机快照失败", exc_info=True)
            return False

    def _apply_pending_e_flip_camera(self) -> bool:
        """E 轴「图像翻转」：状态变化时只对相机施加一次 180° 仰角过渡（G3-008）。

        与 1.x ``_apply_pending_e_flip_camera`` 同语义：期望值与已施加状态一致时
        不重复翻转；过渡后把读回的相机姿态记为保存位姿（翻转两次回到用户原姿态）。
        体素、原始坐标、轴数组与选区均不在这里改动。
        """
        desired = bool(getattr(self, "_e_flip_desired", False))
        applied = bool(getattr(self, "_e_flip_applied", False))
        if desired == applied:
            return False
        camera = getattr(self.plotter, "camera", None) if self.plotter is not None else None
        elevate = getattr(camera, "Elevation", None) if camera is not None else None
        if not callable(elevate):
            return False
        had_saved_pose = isinstance(self.camera_pose, Mapping)
        try:
            elevate(180.0)
            orthogonalize = getattr(camera, "OrthogonalizeViewUp", None)
            if callable(orthogonalize):
                orthogonalize()
            self._reset_camera_clipping_range()
        except Exception:
            _LOGGER.debug("3D 显示面应用 E 轴翻转相机过渡失败", exc_info=True)
            return False
        self._e_flip_applied = desired
        if had_saved_pose:
            # 已保存位姿（页面参数或相机卡片）：把过渡后的姿态写回保存位姿，
            # 下一次刷新沿用翻转后的姿态，再次翻转时才能回到用户原姿态。
            # 无保存位姿时原生相机本身跨刷新保留，无需额外接管。
            saved = self._read_native_camera_pose()
            if saved is not None:
                self.camera_pose = dict(saved)
        return True

    def _rescale_camera_for_drawing_ratio(self, previous, lengths) -> bool:
        """沿用 1.x 改比例时的镜头方向，距离和正交视野随完整包围盒对角线缩放。"""
        if (not self._camera_initialized or self._pending_inherited_camera is not None
                or previous is None or lengths is None or previous == lengths):
            return False
        camera = getattr(self.plotter, "camera", None)
        if camera is None:
            return False
        try:
            scale = float(np.linalg.norm(lengths) / np.linalg.norm(previous))
            direction = np.asarray(camera.position) - np.asarray(camera.focal_point)
            if not np.linalg.norm(direction) > 0 or not math.isfinite(scale):
                return False
            center = np.asarray(lengths) * 0.5
            camera.focal_point = tuple(center)
            camera.position = tuple(center + direction * scale)
            if camera.GetParallelProjection():
                camera.SetParallelScale(float(camera.GetParallelScale()) * scale)
        except (AttributeError, TypeError, ValueError, RuntimeError):
            return False
        self._reset_camera_clipping_range()
        if self.camera_pose is not None:
            self.camera_pose = self._read_native_camera_pose()
        return True

    def _apply_native_camera_framing(self) -> None:
        """首帧 / 页面 / 源 / 包围盒变化时重新取景；已初始化后保留用户相机。"""
        plotter = self.plotter
        if plotter is None:
            return
        inherited = self._pending_inherited_camera
        if inherited is not None:
            self._pending_inherited_camera = None
            if self._apply_inherited_camera(inherited):
                self._camera_initialized = True
                self._apply_pending_e_flip_camera()
                self._notify_native_camera()
                return
        if self.camera_pose is not None:
            if not self._camera_initialized:
                self._reset_camera_fit()
                self._camera_initialized = True
            self._apply_camera_pose()
            self._apply_pending_e_flip_camera()
            return
        if not self._camera_initialized:
            self._reset_camera_fit()
            self._apply_default_3d_camera_orientation()
            self._camera_initialized = True
            self._e_flip_applied = False
            self._apply_pending_e_flip_camera()
            self._notify_native_camera()
            return
        self._apply_pending_e_flip_camera()

    def set_overlay_items(self, items: Sequence[Any]) -> None:
        self._overlay_items = tuple(items)
        self._sync_native_overlays()

    def _sync_native_overlays(self) -> None:
        if not self.native_backend or self.plotter is None:
            return
        if self._render_batch_depth > 0:
            self._render_batch_pending_overlays = True
            return
        self._apply_native_overlays(render=True)

    def _restore_box_opacity(self) -> None:
        if self._dimmed_opacity is None:
            return
        prop, original, lowered = self._dimmed_opacity
        self._dimmed_opacity = None
        try:
            if prop.GetScalarOpacity() is lowered:
                prop.SetScalarOpacity(original)
        except Exception:
            pass

    def _clear_native_boxes(self) -> None:
        self._restore_box_opacity()
        renderer = self._box_renderer
        self._box_renderer = None
        if renderer is not None:
            try:
                renderer.RemoveAllViewProps()
            except Exception:
                pass
            plotter = self.plotter
            window = getattr(plotter, "ren_win", None) if plotter is not None else None
            if window is not None:
                try:
                    window.RemoveRenderer(renderer)
                except Exception:
                    pass
        self._box_props.clear()
        self._handle_sources.clear()
        self._hovered_handle_id = None

    def _render_point_for_data(self, point: Sequence[float]) -> Optional[np.ndarray]:
        axes = self.geometry.axes_values
        if axes is None:
            return None
        from bandscope.builtin.canvas.geometry2d import axis_fraction_from_value

        world = np.array(
            [axis_fraction_from_value(axis, float(value)) - 0.5 for axis, value in zip(axes, point)],
            dtype=np.float64,
        )
        if not np.all(np.isfinite(world)):
            return None
        return self.geometry.render_center + world * self.geometry.render_span

    @staticmethod
    def _box_owner_prefix(hit_id: str) -> str:
        text = str(hit_id or "")
        if text.endswith(":box"):
            return text[:-4]
        if text.startswith("region:"):
            return text[len("region:"):]
        return text

    @staticmethod
    def _handle_owner_prefix(hit_id: str) -> str:
        text = str(hit_id or "")
        if ":handle:" in text:
            return text.split(":handle:", 1)[0]
        if text.startswith("handle3d:"):
            parts = text.split(":", 2)
            if len(parts) >= 2:
                return parts[1]
        return ""

    def _handle_world_radius(
        self,
        item: Handle3D,
        handle_pos: np.ndarray,
        box_diags: List[Tuple[str, np.ndarray, np.ndarray, float]],
    ) -> float:
        """按所属交互盒的对角线长度缩放手柄半径（与 1.x vtkBoxWidget 比例一致）。"""
        owner = self._handle_owner_prefix(item.hit_id)
        if owner:
            for prefix, _lo, _hi, diag in box_diags:
                if prefix == owner and diag > 0.0:
                    return max(diag * 0.015, 1e-4)
        matching = []
        for _prefix, lo, hi, diag in box_diags:
            if diag <= 0.0:
                continue
            pad = diag * 0.05
            if np.all(handle_pos >= lo - pad) and np.all(handle_pos <= hi + pad):
                matching.append(diag)
        if matching:
            return max(min(matching) * 0.015, 1e-4)
        span_diag = float(np.linalg.norm(self.geometry.render_span))
        return max(span_diag * 0.015, 1e-4)

    def handle_hit_radius_px(self, item: Handle3D) -> float:
        """返回手柄在屏幕逻辑像素中的拾取半径：不小于渲染球体投影半径加 4px。"""
        base = float(getattr(item, "radius_px", 8.0) or 8.0)
        entry = self._handle_sources.get(item.hit_id)
        if entry is None:
            return base
        _source, _actor, world_radius, center = entry
        if world_radius <= 0.0:
            return base
        try:
            width, height = self.geometry.viewport_size
            camera, _c, _s = self.geometry._projection_frame()
            _pos, _fwd, right, _up = camera.basis()
            p0 = camera.project(tuple(float(v) for v in center), width, height)
            p1 = camera.project(
                tuple(float(v) for v in (center + right * float(world_radius))),
                width,
                height,
            )
            if p0 is not None and p1 is not None:
                projected_r = math.hypot(p1[0] - p0[0], p1[1] - p0[1])
                if math.isfinite(projected_r):
                    return max(base, projected_r + 4.0)
        except Exception:
            pass
        return base

    def set_hovered_handle(self, handle_id: Optional[str]) -> None:
        """悬停高亮当前 3D 手柄球体（与 1.x vtkBoxWidget 选中高亮一致）。"""
        target = str(handle_id) if handle_id else None
        if target == self._hovered_handle_id:
            return
        self._hovered_handle_id = target
        if not self.native_backend or self.plotter is None or not self._handle_sources:
            return
        changed = False
        for hid, (_source, actor, _radius, _center) in self._handle_sources.items():
            try:
                prop = actor.GetProperty()
                if hid == target:
                    prop.SetColor(0.0, 1.0, 0.0)
                else:
                    prop.SetColor(1.0, 1.0, 1.0)
                changed = True
            except Exception:
                continue
        if changed:
            try:
                self._render_plotter()
            except Exception:
                pass

    def _primitive_mesh(self, item):
        """点、折线和裁到体边界的平面共用当前体的物理轴、中心与间距。"""
        import vtk

        if isinstance(item, Plane3D):
            boundary = self.geometry.plane_boundary(item.origin, item.normal)
            if len(boundary) < 3:
                return None
            positions = self.geometry.render_center + boundary * self.geometry.render_span
        else:
            points = (item.data_xyz,) if isinstance(item, Point3D) else item.points
            positions = [self._render_point_for_data(point) for point in points]
            if any(point is None for point in positions):
                return None
        mesh = vtk.vtkPolyData()
        vertices = vtk.vtkPoints()
        vertices.SetDataTypeToDouble()
        for position in positions:
            vertices.InsertNextPoint(*position)
        mesh.SetPoints(vertices)
        count = len(positions)
        cells = vtk.vtkCellArray()
        if count == 1:
            cells.InsertNextCell(1, (0,))
            mesh.SetVerts(cells)
        elif isinstance(item, Plane3D) and item.style.fill:
            for i in range(1, count - 1):
                cells.InsertNextCell(3, (0, i, i + 1))
            mesh.SetPolys(cells)
        else:
            indices = list(range(count))
            if isinstance(item, Plane3D):
                indices.append(0)
            cells.InsertNextCell(len(indices), indices)
            mesh.SetLines(cells)
        return mesh

    def _sync_native_boxes(self) -> None:
        # 复用 VTK 盒框线框与按盒框尺寸缩放的球体手柄；输入仍由画布统一分派。
        items = [
            item
            for item in self._overlay_items
            if isinstance(item, (Box3D, Handle3D, Label3D, Point3D, Polyline3D, Plane3D))
            and item.style.visible and item.style.alpha > 0
        ]
        if not items or self.plotter is None:
            self._clear_native_boxes()
            return
        import vtk
        from matplotlib.colors import to_rgb

        main = self.plotter.renderer
        window = self.plotter.ren_win
        if self._box_renderer is None:
            renderer = vtk.vtkRenderer()
            renderer.SetLayer(main.GetLayer() + 1)
            renderer.InteractiveOff()
            window.SetNumberOfLayers(max(window.GetNumberOfLayers(), renderer.GetLayer() + 1))
            window.AddRenderer(renderer)
            self._box_renderer = renderer
        renderer = self._box_renderer
        renderer.SetActiveCamera(main.GetActiveCamera())
        renderer.SetViewport(*main.GetViewport())

        current: Dict[Any, Any] = {}
        new_handle_sources: Dict[str, Any] = {}
        box_diags: List[Tuple[str, np.ndarray, np.ndarray, float]] = []
        dim_requested = False

        for item in items:
            if not isinstance(item, Box3D):
                continue
            color = to_rgb(item.style.color)
            low = self._render_point_for_data(
                (item.bounds_data[0][0], item.bounds_data[1][0], item.bounds_data[2][0])
            )
            high = self._render_point_for_data(
                (item.bounds_data[0][1], item.bounds_data[1][1], item.bounds_data[2][1])
            )
            if low is None or high is None:
                continue
            lo_vec = np.minimum(low, high)
            hi_vec = np.maximum(low, high)
            diag = float(np.linalg.norm(hi_vec - lo_vec))
            box_diags.append((self._box_owner_prefix(item.hit_id), lo_vec, hi_vec, diag))
            if getattr(item.style, "dim_volume", False):
                dim_requested = True
            key = (Box3D, item.hit_id)
            actor = self._box_props.get(key)
            if actor is None:
                actor = vtk.vtkBoxRepresentation()
                actor.SetRenderer(renderer)
                actor.SetPlaceFactor(1.0)
                actor.SetPickingManaged(False)
                # 关闭 vtkBoxRepresentation 固定像素大小的内置手柄；手柄由 Handle3D 球体按盒框比例绘制。
                actor.HandlesOff()
            actor.GetOutlineProperty().SetColor(*color)
            actor.GetOutlineProperty().SetLineWidth(item.style.line_width)
            actor.PlaceWidget(
                [
                    float(lo_vec[0]),
                    float(hi_vec[0]),
                    float(lo_vec[1]),
                    float(hi_vec[1]),
                    float(lo_vec[2]),
                    float(hi_vec[2]),
                ]
            )
            if key not in self._box_props:
                renderer.AddViewProp(actor)
            current[key] = actor

        for item in items:
            if isinstance(item, (Point3D, Polyline3D, Plane3D)):
                mesh = self._primitive_mesh(item)
                if mesh is None:
                    continue
                key = (type(item), item.id)
                actor = self._box_props.get(key)
                if actor is None:
                    actor = vtk.vtkActor()
                    actor.SetMapper(vtk.vtkPolyDataMapper())
                    actor.PickableOff()
                    renderer.AddViewProp(actor)
                actor.GetMapper().SetInputData(mesh)
                prop = actor.GetProperty()
                prop.LightingOff()
                prop.SetColor(*to_rgb(item.style.color))
                prop.SetOpacity(item.style.alpha)
                prop.SetLineWidth(item.style.line_width)
                if isinstance(item, Point3D):
                    prop.SetPointSize(max(1., 2. * item.hit_radius_px))
                    prop.RenderPointsAsSpheresOn()
                current[key] = actor
            elif isinstance(item, Handle3D):
                point = self._render_point_for_data(item.data_xyz)
                if point is None:
                    continue
                radius = self._handle_world_radius(item, point, box_diags)
                key = (Handle3D, item.hit_id)
                existing = self._handle_sources.get(item.hit_id)
                if existing is not None and key in self._box_props:
                    sphere, actor, _old_r, _old_c = existing
                else:
                    sphere = vtk.vtkSphereSource()
                    sphere.SetThetaResolution(16)
                    sphere.SetPhiResolution(16)
                    mapper = vtk.vtkPolyDataMapper()
                    mapper.SetInputConnection(sphere.GetOutputPort())
                    actor = vtk.vtkActor()
                    actor.SetMapper(mapper)
                    prop = actor.GetProperty()
                    prop.SetAmbient(0.35)
                    prop.SetDiffuse(0.65)
                    prop.SetSpecular(0.25)
                sphere.SetCenter(float(point[0]), float(point[1]), float(point[2]))
                sphere.SetRadius(float(radius))
                sphere.Update()
                if item.hit_id == self._hovered_handle_id:
                    actor.GetProperty().SetColor(0.0, 1.0, 0.0)
                else:
                    actor.GetProperty().SetColor(1.0, 1.0, 1.0)
                if key not in self._box_props:
                    renderer.AddViewProp(actor)
                current[key] = actor
                new_handle_sources[item.hit_id] = (sphere, actor, radius, point)
            elif isinstance(item, Label3D):
                color = to_rgb(item.style.color)
                point = self._render_point_for_data(item.data_xyz)
                if point is None:
                    continue
                key = (Label3D, item.id)
                actor = self._box_props.get(key)
                if actor is None:
                    actor = vtk.vtkBillboardTextActor3D()
                    actor.GetTextProperty().SetFontSize(18)
                    actor.GetTextProperty().BoldOn()
                actor.GetTextProperty().SetColor(*color)
                actor.SetInput(item.text)
                actor.SetPosition(*point)
                if key not in self._box_props:
                    renderer.AddViewProp(actor)
                current[key] = actor

        for key in self._box_props.keys() - current.keys():
            renderer.RemoveViewProp(self._box_props[key])
        self._box_props = current
        self._handle_sources = new_handle_sources
        if self._hovered_handle_id not in self._handle_sources:
            self._hovered_handle_id = None
        volume = getattr(self.volume_session, "volume", None)
        if not dim_requested:
            self._restore_box_opacity()
        elif volume is not None and self._dimmed_opacity is None:
            prop = volume.GetProperty()
            original = prop.GetScalarOpacity()
            lowered = vtk.vtkPiecewiseFunction()
            for index in range(original.GetSize()):
                node = [0.0] * 4
                original.GetNodeValue(index, node)
                lowered.AddPoint(node[0], node[1] * 0.15, node[2], node[3])
            prop.SetScalarOpacity(lowered)
            self._dimmed_opacity = prop, original, lowered

    def _apply_native_overlays(self, *, render: bool = True) -> None:
        if not self.native_backend or self.plotter is None:
            return
        try:
            self._sync_native_boxes()
            if self.intro_overlay is not None:
                self.intro_overlay.base_size = self._voxel_edge()
                self.intro_overlay.clear(render=False)
                for item in self._overlay_items:
                    if isinstance(item, ParticleCloud3D) and item.style.visible and item.style.alpha > 0:
                        center = self.geometry.render_center.astype(np.float32)
                        span = self.geometry.render_span.astype(np.float32)
                        cloud = replace(
                            item, positions=center + item.positions * span,
                            landing=None if item.landing is None else center + item.landing * span,
                        )
                        self.intro_overlay.show_particle_cloud(
                            cloud, render=False, name=f"overlay:{item.id}"
                        )
            if render:
                self._render_plotter()
        except Exception:
            _LOGGER.exception("原生 3D 叠加层同步失败")

    # ---- 几何委托 -----------------------------------------------------
    def pick_ray(self, viewport_xy: Tuple[float, float]):
        if self.native_backend:
            self._sync_projection_camera()
        return self.geometry.pick_ray(viewport_xy)

    def sample_along_ray(self, ray, *, samples: int = 256):
        return self.geometry.sample_along_ray(ray, samples=samples)

    def map_world_to_data(self, xyz):
        return self.geometry.map_world_to_data(xyz)

    def map_world_to_data_unbounded(self, xyz):
        return self.geometry.map_world_to_data_unbounded(xyz)

    def map_data_to_world(self, data_xyz):
        return self.geometry.map_data_to_world(data_xyz)

    def map_data_to_world_unbounded(self, data_xyz):
        return self.geometry.map_data_to_world_unbounded(data_xyz)

    def map_world_to_display(self, xyz):
        return self.geometry.map_world_to_display(xyz)

    def map_data_to_display(self, data_xyz):
        return self.geometry.map_data_to_display(data_xyz)

    def map_data_to_display_unbounded(self, data_xyz):
        return self.geometry.map_data_to_display_unbounded(data_xyz)

    def data_depth_from_camera(self, data_xyz):
        return self.geometry.data_depth_from_camera(data_xyz)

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
                bg = theme.CANVAS_BG
                if getattr(self, "_last_theme_bg", None) == bg:
                    return
                self._last_theme_bg = bg
                self.plotter.set_background(bg)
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
