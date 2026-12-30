# -*- coding: utf-8 -*-
"""曲线页缩放 / 平移 / 缩略图的 Qt 薄壳（matplotlib 画布 + axes）。

宿主把 :class:`CurveZoomController` 装到自己的 matplotlib 画布与坐标轴上：

- 滚轮以光标位置为锚点缩放；左键在绘图区内拖动平移；
- 窗口由纯逻辑 :class:`bandscope.core.curve_zoom.CurveZoomState` 给出，本模块只负责
  采集基线、写回 ``set_xlim / set_ylim`` 与维护左上角缩略图；
- 事件走 matplotlib 回调，因此宿主事件过滤器吞掉事件（路由工具 ``CONSUME``）时
  缩放 / 平移自然不介入，轴标题拖动（按在绘图区外）也不受影响。

本模块属于共享界面库：只依赖 ``bandscope.core`` 与 ``bandscope.ui.theme``。
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np
from PyQt5.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PyQt5.QtWidgets import QWidget

import bandscope.ui.theme as theme
from bandscope.core.curve_zoom import CurveZoomState, wheel_factor

_LOGGER = logging.getLogger("bandscope.ui.curve_zoom")

#: 缩略图尺寸与边距（对齐 2D 切片页的 SliceLocatorWidget）。
THUMBNAIL_IMAGE_SIZE = 148
THUMBNAIL_PADDING = 6
THUMBNAIL_MARGIN = 12

Series = Tuple[np.ndarray, np.ndarray]


def _finite_series(x: Any, y: Any) -> Optional[Series]:
    try:
        xs = np.asarray(x, dtype=np.float64).reshape(-1)
        ys = np.asarray(y, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError):
        return None
    if xs.size != ys.size or xs.size == 0:
        return None
    mask = np.isfinite(xs) & np.isfinite(ys)
    if not bool(mask.all()):
        xs, ys = xs[mask], ys[mask]
    if xs.size == 0:
        return None
    return xs, ys


def _decimate(series: Series, buckets: int) -> Series:
    """按桶取最小 / 最大值降采样，保留尖峰包络。"""
    xs, ys = series
    count = int(xs.size)
    if buckets < 2 or count <= 2 * buckets:
        return xs, ys
    edges = np.linspace(0, count, buckets + 1).astype(int)
    out_x: List[float] = []
    out_y: List[float] = []
    for index in range(buckets):
        low, high = int(edges[index]), int(edges[index + 1])
        if high <= low:
            continue
        seg_x, seg_y = xs[low:high], ys[low:high]
        first = int(np.argmin(seg_y))
        second = int(np.argmax(seg_y))
        if first > second:
            first, second = second, first
        out_x.extend((float(seg_x[first]), float(seg_x[second])))
        out_y.extend((float(seg_y[first]), float(seg_y[second])))
    return np.asarray(out_x, dtype=np.float64), np.asarray(out_y, dtype=np.float64)


class CurveThumbnailWidget(QWidget):
    """左上角缩略图：整条曲线（降采样）+ 标出当前可见范围的矩形框。

    面板本身对鼠标透明（缩放 / 平移照常落到画布上）；只有右下角的收起按钮与收起后
    左上角的展开按钮会拦截画布上的按下事件，外观与行为对齐 2D 切片页的缩略图。
    收起状态只属于当前页。小画布上默认收起，手动选择优先。
    悬停只做按钮高亮：不改画布光标（宿主工具自己管光标），也不弹提示。
    """

    IMAGE_SIZE = THUMBNAIL_IMAGE_SIZE
    PADDING = THUMBNAIL_PADDING
    MARGIN = THUMBNAIL_MARGIN
    #: 右下角收起按钮的边长，以及它到面板边缘的间距（逻辑像素）。
    COLLAPSE_BUTTON_SIZE = 22
    COLLAPSE_BUTTON_INSET = 3
    #: 收起后左上角展开按钮的边长。
    EXPAND_BUTTON_SIZE = 26

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("curve_zoom_thumbnail")
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._series: List[Series] = []
        self._baseline: Optional[Tuple[float, float, float, float]] = None
        self._window: Optional[Tuple[float, float, float, float]] = None
        self._active = False
        self._collapsed = False
        self._manual_size = False
        #: 鼠标悬停的按钮：None / "collapse" / "expand"。
        self._hover: Optional[str] = None
        if parent is not None:
            parent.installEventFilter(self)
        self.setFixedSize(self.sizeHint())
        self.hide()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt 命名
        if self._collapsed:
            return QSize(self.EXPAND_BUTTON_SIZE, self.EXPAND_BUTTON_SIZE)
        return QSize(
            self.IMAGE_SIZE + 2 * self.PADDING,
            self.IMAGE_SIZE + 2 * self.PADDING,
        )

    # ---- 场景 ---------------------------------------------------------
    def set_scene(
        self,
        series: Sequence[Series],
        baseline: Optional[Sequence[float]],
        window: Optional[Sequence[float]],
    ) -> None:
        if baseline is None or window is None or not series:
            self.clear()
            return
        self._series = list(series)
        self._baseline = tuple(float(value) for value in baseline)  # type: ignore[assignment]
        self._window = tuple(float(value) for value in window)  # type: ignore[assignment]
        self._active = True
        self.reposition()
        self.update()

    def clear(self) -> None:
        self._active = False
        self._manual_size = False
        self._series = []
        self._baseline = None
        self._window = None
        self._hover = None
        if self._collapsed:
            self._collapsed = False
            self.setFixedSize(self.sizeHint())
        self.hide()

    @property
    def active(self) -> bool:
        return bool(self._active)

    @property
    def window_rect(self) -> Optional[Tuple[float, float, float, float]]:
        """当前矩形框在小图坐标系里的 (left, top, width, height)；未激活或已收起时为 None。"""
        if not self._active or self._collapsed or self._baseline is None or self._window is None:
            return None
        rect = self._window_rect(QRectF(self.PADDING, self.PADDING, self.IMAGE_SIZE, self.IMAGE_SIZE))
        return (rect.left(), rect.top(), rect.width(), rect.height())

    def reposition(self) -> None:
        parent = self.parentWidget()
        if parent is None or not self._active:
            return
        if not self._manual_size:
            # Keep the existing, tighter limit for overlapping traces. For a
            # single trace, reserve at least three quarters of the inner area.
            extent = self.IMAGE_SIZE + 2 * self.PADDING
            w, h = parent.width() - 2 * self.MARGIN, parent.height() - 2 * self.MARGIN
            compact = (min(parent.width(), parent.height()) < 3 * extent if len(self._series) > 1
                       else min(w, h) >= extent and w * h < 4 * extent ** 2)
            if compact != self._collapsed:
                self._collapsed = compact
                self._hover = None
                self.setFixedSize(self.sizeHint())
                self.update()
        if (
            parent.width() < self.width() + 2 * self.MARGIN
            or parent.height() < self.height() + 2 * self.MARGIN
        ):
            # 画布太小：宁可不给缩略图，也不要盖住整幅图。
            self._update_hover(None)
            self.hide()
            return
        self.move(self.MARGIN, self.MARGIN)
        self.show()
        self.raise_()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt 命名
        parent = self.parentWidget()
        if watched is parent and parent is not None:
            event_type = event.type()
            if event_type == QEvent.Resize:
                self.reposition()
            elif event_type == QEvent.MouseButtonPress:
                # 面板对鼠标透明，按下事件落在画布上：只有未被隐藏且命中按钮时才拦截。
                if (
                    event.button() == Qt.LeftButton
                    and self._active
                    and not self.isHidden()
                    and self.toggle_collapsed_at(self._local_position(event))
                ):
                    return True
            elif event_type == QEvent.MouseMove:
                # 已隐藏（画布太小）时不换光标、不亮按钮。
                self._update_hover(self._local_position(event) if not self.isHidden() else None)
            elif event_type == QEvent.Leave:
                self._update_hover(None)
        return super().eventFilter(watched, event)

    # ---- 绘制 ---------------------------------------------------------
    def _window_rect(self, image_rect: QRectF) -> QRectF:
        baseline = self._baseline
        window = self._window
        assert baseline is not None and window is not None
        bx0, bx1, by0, by1 = baseline
        wx0, wx1, wy0, wy1 = window
        span_x = bx1 - bx0
        span_y = by1 - by0
        if span_x == 0.0 or span_y == 0.0:
            return QRectF(image_rect)
        fx0, fx1 = (wx0 - bx0) / span_x, (wx1 - bx0) / span_x
        fy0, fy1 = (wy0 - by0) / span_y, (wy1 - by0) / span_y
        left = image_rect.left() + min(fx0, fx1) * image_rect.width()
        right = image_rect.left() + max(fx0, fx1) * image_rect.width()
        top = image_rect.top() + (1.0 - max(fy0, fy1)) * image_rect.height()
        bottom = image_rect.top() + (1.0 - min(fy0, fy1)) * image_rect.height()
        return QRectF(left, top, max(right - left, 0.0), max(bottom - top, 0.0))

    def paintEvent(self, _event):  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        try:
            self._paint_panel(painter)
            if self._collapsed:
                # 展开按钮在左上角：箭头指向右下角，表示面板从角落向外展开。
                self._paint_corner_glyph(
                    painter, QRectF(self.rect()), towards="bottom_right",
                    hovered=self._hover == "expand",
                )
                return
            if not self._active or self._baseline is None or self._window is None:
                return
            image_rect = QRectF(self.PADDING, self.PADDING, self.IMAGE_SIZE, self.IMAGE_SIZE)
            painter.save()
            painter.setClipRect(image_rect)
            self._paint_series(painter, image_rect)
            self._paint_window(painter, image_rect)
            painter.restore()
            self._paint_collapse_button(painter)
        except Exception:  # noqa: BLE001 - 缩略图绘制失败不得影响曲线本体
            _LOGGER.debug("曲线缩略图绘制失败", exc_info=True)

    def _paint_panel(self, painter: QPainter) -> None:
        panel = QPainterPath()
        panel.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 7, 7)
        background = QColor(theme.BG_2)
        background.setAlpha(232)
        border = QColor(theme.TEXT_2 if self._hover == "expand" else theme.BORDER_HEX)
        painter.setPen(QPen(border, 1))
        painter.setBrush(background)
        painter.drawPath(panel)

    def _paint_series(self, painter: QPainter, image_rect: QRectF) -> None:
        baseline = self._baseline
        assert baseline is not None
        bx0, bx1, by0, by1 = baseline
        span_x = bx1 - bx0
        span_y = by1 - by0
        if span_x == 0.0 or span_y == 0.0:
            return
        many = len(self._series) > 6
        pen = QPen(QColor(theme.TEXT_2 if many else theme.ACCENT), 1.0)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        buckets = 64 if many else self.IMAGE_SIZE
        for series in self._series:
            xs, ys = _decimate(series, buckets)
            fx = (xs - bx0) / span_x
            fy = (ys - by0) / span_y
            points = [
                (image_rect.left() + float(a) * image_rect.width(),
                 image_rect.top() + (1.0 - float(b)) * image_rect.height())
                for a, b in zip(fx, fy)
            ]
            if len(points) < 2:
                continue
            polygon = QPolygonF([QPointF(px, py) for px, py in points])
            painter.drawPolyline(polygon)

    def _paint_window(self, painter: QPainter, image_rect: QRectF) -> None:
        rect = self._window_rect(image_rect)
        fill = QColor(theme.ACCENT)
        fill.setAlpha(40)
        painter.setPen(QPen(QColor(theme.ACCENT), 1.5))
        painter.setBrush(fill)
        painter.drawRect(rect)

    # ---- 收起 / 展开按钮 ------------------------------------------------
    @property
    def collapsed(self) -> bool:
        """小图是否已收起（只剩左上角的展开按钮）。"""
        return bool(self._collapsed)

    def set_collapsed(self, collapsed: bool) -> None:
        """收起 / 展开。收起时只留左上角的展开按钮，曲线与窗口状态原样保留。"""
        self._manual_size = True
        collapsed = bool(collapsed)
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self._hover = None
        self.setFixedSize(self.sizeHint())
        self.reposition()
        self.update()

    def reset_size_preference(self) -> None:
        """Let the next scene choose its initial overview size from the available space."""
        self._manual_size = False

    def _collapse_button_rect(self) -> QRectF:
        """展开状态下右下角收起按钮的命中区。"""
        size = self.COLLAPSE_BUTTON_SIZE
        inset = self.COLLAPSE_BUTTON_INSET
        return QRectF(
            self.width() - size - inset, self.height() - size - inset, size, size
        )

    def toggle_button_at(self, position: Any) -> bool:
        """位置（控件坐标）是否落在收起 / 展开按钮上。"""
        if self._collapsed:
            # 收起后整个控件就是左上角的展开按钮。
            return QRectF(self.rect()).contains(QPointF(position))
        return self._collapse_button_rect().contains(QPointF(position))

    def toggle_collapsed_at(self, position: Any) -> bool:
        """位置在收起 / 展开按钮上就切换一次；返回是否切换了。"""
        if not self.toggle_button_at(position):
            return False
        self.set_collapsed(not self._collapsed)
        return True

    def _local_position(self, event: Any) -> QPointF:
        """画布事件的位置换算到本控件坐标（面板是画布的子控件）。"""
        try:
            return QPointF(event.pos()) - QPointF(self.pos())
        except (AttributeError, TypeError):
            return QPointF(-1.0, -1.0)

    def _update_hover(self, position: Optional[QPointF]) -> None:
        if position is None:
            target: Optional[str] = None
        elif self._collapsed:
            target = "expand"
        elif self._active and self._collapse_button_rect().contains(position):
            target = "collapse"
        else:
            target = None
        if target == self._hover:
            return
        self._hover = target
        self.update()

    @staticmethod
    def _corner_glyph_points(rect: QRectF, towards: str):
        """对角箭头的 (尾, 尖, 两个倒钩)；``towards`` 指箭头指向矩形的哪个角。"""
        margin = rect.width() * 0.30
        barb = rect.width() * 0.26
        if towards == "top_left":
            tail = QPointF(rect.right() - margin, rect.bottom() - margin)
            tip = QPointF(rect.left() + margin, rect.top() + margin)
            barbs = (QPointF(tip.x() + barb, tip.y()), QPointF(tip.x(), tip.y() + barb))
        else:
            tail = QPointF(rect.left() + margin, rect.top() + margin)
            tip = QPointF(rect.right() - margin, rect.bottom() - margin)
            barbs = (QPointF(tip.x() - barb, tip.y()), QPointF(tip.x(), tip.y() - barb))
        return tail, tip, barbs

    def _paint_collapse_button(self, painter: QPainter) -> None:
        """右下角的收起图标：半透明底 + 指向左上角的对角箭头（缩回角落）。"""
        rect = self._collapse_button_rect()
        hovered = self._hover == "collapse"
        background = QColor(theme.BG_4 if hovered else theme.BG_3)
        background.setAlpha(236 if hovered else 208)
        border = QColor(theme.TEXT_2 if hovered else theme.BORDER_HEX)
        painter.setPen(QPen(border, 1))
        painter.setBrush(background)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)
        self._paint_corner_glyph(painter, rect, towards="top_left", hovered=hovered)

    def _paint_corner_glyph(self, painter: QPainter, rect: QRectF, *, towards: str, hovered: bool) -> None:
        """对角箭头。收起：指向左上角（缩回角落）；展开：指向右下角（从角落展开）。"""
        pen = QPen(QColor(theme.TEXT_1 if hovered else theme.TEXT_2), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        tail, tip, barbs = self._corner_glyph_points(rect, towards)
        painter.drawLine(tail, tip)
        for point in barbs:
            painter.drawLine(tip, point)


class CurveZoomController(QObject):
    """装在 matplotlib 画布 + axes 上的曲线缩放 / 平移 / 缩略图控制器。"""

    def __init__(
        self,
        canvas: Any,
        axes: Any,
        *,
        state: Optional[CurveZoomState] = None,
        thumbnail: bool = True,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        super().__init__(canvas)
        self._canvas = canvas
        self._axes = axes
        self._state = state if isinstance(state, CurveZoomState) else CurveZoomState()
        self._logger = logger or _LOGGER
        self._listener: Optional[Callable[[Dict[str, Any]], None]] = None
        self._series: List[Series] = []
        self._panning = False
        self._pan_anchor: Optional[Tuple[float, float]] = None
        self._disposed = False
        self._thumbnail: Optional[CurveThumbnailWidget] = None
        if thumbnail:
            try:
                self._thumbnail = CurveThumbnailWidget(canvas)
            except Exception:  # noqa: BLE001 - 没有缩略图也必须能用
                self._logger.debug("曲线缩略图创建失败", exc_info=True)
                self._thumbnail = None
        self._cids: List[int] = []
        try:
            self._cids = [
                canvas.mpl_connect("scroll_event", self._on_scroll),
                canvas.mpl_connect("button_press_event", self._on_press),
                canvas.mpl_connect("motion_notify_event", self._on_motion),
                canvas.mpl_connect("button_release_event", self._on_release),
            ]
        except Exception:  # noqa: BLE001
            self._logger.debug("曲线缩放事件连接失败", exc_info=True)
            self._cids = []

    # ---- 对外接口 -----------------------------------------------------
    @property
    def state(self) -> CurveZoomState:
        return self._state

    @property
    def thumbnail(self) -> Optional[CurveThumbnailWidget]:
        return self._thumbnail

    @property
    def panning(self) -> bool:
        return bool(self._panning)

    def available(self) -> bool:
        return bool(self._state.available)

    def set_series(self, series: Any) -> None:
        """登记缩略图要画的整条曲线：``[(x, y), ...]``。"""
        items: List[Series] = []
        for entry in series or ():
            try:
                x, y = entry
            except (TypeError, ValueError):
                continue
            cleaned = _finite_series(x, y)
            if cleaned is not None:
                items.append(cleaned)
        self._series = items

    def capture_baseline(self, *, new_page: bool = False, series: Any = None) -> bool:
        """从当前 axes 的自动范围采集基线并应用窗口。

        宿主须在画完曲线、设置好自动范围之后调用；``new_page`` 为真时复位设定倍率与
        滚轮缩放，否则按同页数据刷新处理（保留倍率与窗口相对位置）。
        """
        if self._disposed:
            return False
        if series is not None:
            self.set_series(series)
        try:
            x0, x1 = self._axes.get_xlim()
            y0, y1 = self._axes.get_ylim()
        except Exception:  # noqa: BLE001
            self._logger.debug("曲线基线采集失败", exc_info=True)
            self.clear()
            return False
        if not self._state.capture_baseline(x0, x1, y0, y1, new_page=new_page):
            self.clear()
            return False
        if new_page and self._thumbnail is not None:
            self._thumbnail.reset_size_preference()
        self.apply(notify=True)
        return True

    def clear(self) -> None:
        """离开曲线页：清空状态与缩略图（收起状态一并恢复展开）。"""
        was_available = self._state.available
        self._cancel_pan()
        self._state.on_new_page()
        self._series = []
        if self._thumbnail is not None:
            self._thumbnail.set_collapsed(False)
        self._refresh_thumbnail()
        if was_available:
            self._notify()

    def snapshot(self) -> Dict[str, Any]:
        return self._state.snapshot()

    def restore_window(self, window: Any, *, requested: Any = None, scale: Any = None) -> bool:
        """从视图状态或旧配方轴限恢复，先验证整个窗口，再同步缩略图和手势状态。"""
        if self._disposed or not self._state.available:
            return False
        baseline = np.asarray(self._state.baseline, dtype=float)
        try:
            wanted = np.asarray(window, dtype=float)
            if wanted.shape != (4,) or not np.all(np.isfinite(wanted)):
                return False
            span = wanted[1::2] - wanted[::2]
            extent = baseline[1::2] - baseline[::2]
            if np.any(span == 0) or np.any(np.sign(span) != np.sign(extent)):
                return False
            if requested is None:
                # 新配方会先还原视图状态，再应用一次同样的轴限。保留原设定与滚轮尺度。
                if np.allclose(wanted, self._state.window(), rtol=1e-12, atol=1e-14):
                    return True
                # 旧配方只有可见窗口，以两个有效倍率中较小者恢复共同尺度。
                effective = extent / span
                scale = float(min(effective))
                requested = effective / scale
            x, y = (float(value) for value in requested)
            scale = float(scale)
            if not np.all(np.isfinite([x, y, scale])) or x < 1 or y < 1 or scale <= 0:
                return False
        except (TypeError, ValueError, OverflowError):
            return False

        def restore(state: CurveZoomState) -> None:
            state.capture_baseline(*baseline, new_page=True)
            state.set_ratio(x, y)
            state.wheel(scale)
            left, _, bottom, _ = state.window()
            state.pan(wanted[0] - left, wanted[2] - bottom)

        candidate = CurveZoomState()
        restore(candidate)
        if not np.allclose(candidate.window(), wanted, rtol=1e-12, atol=1e-14):
            return False
        self._cancel_pan()
        restore(self._state)
        return self.apply(notify=True)

    def set_ratio(self, ratio_x: Any, ratio_y: Any) -> bool:
        """写入用户设定的横 / 纵轴倍率（各夹到 ≥ 1.0）并立即应用。"""
        if not self._state.available:
            return False
        changed = self._state.set_ratio(ratio_x, ratio_y)
        self.apply(notify=True)
        return bool(changed)

    def reset(self) -> bool:
        """回到放大前的视图；不清除用户设定倍率。"""
        if not self._state.available:
            return False
        changed = self._state.reset_view()
        self.apply(notify=True)
        return bool(changed)

    def set_listener(self, listener: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        self._listener = listener if not self._disposed and callable(listener) else None
        if self._listener is not None and self._state.available:
            self._notify()

    def apply(self, *, notify: bool = False) -> bool:
        """把状态里的窗口写回 axes 并刷新缩略图。"""
        window = self._state.window()
        if window is None:
            return False
        try:
            self._axes.set_xlim(window[0], window[1])
            self._axes.set_ylim(window[2], window[3])
        except Exception:  # noqa: BLE001 - 失败关闭：回退到基线窗口
            self._logger.exception("曲线缩放窗口应用失败，回退到基线窗口")
            self._state.reset_view()
            fallback = self._state.window()
            if fallback is not None:
                try:
                    self._axes.set_xlim(fallback[0], fallback[1])
                    self._axes.set_ylim(fallback[2], fallback[3])
                except Exception:  # noqa: BLE001
                    self._logger.debug("曲线基线窗口应用失败", exc_info=True)
        self._refresh_thumbnail()
        try:
            self._canvas.draw_idle()
        except Exception:  # noqa: BLE001
            self._logger.debug("曲线画布重绘请求失败", exc_info=True)
        if notify:
            self._notify()
        return True

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._cancel_pan()
        canvas = self._canvas
        for cid in list(self._cids):
            try:
                canvas.mpl_disconnect(cid)
            except Exception:  # noqa: BLE001
                pass
        self._cids = []
        self._listener = None
        self._state.on_new_page()
        self._series = []
        thumbnail = self._thumbnail
        self._thumbnail = None
        if thumbnail is not None:
            try:
                thumbnail.clear()
                thumbnail.setParent(None)
                thumbnail.deleteLater()
            except (RuntimeError, TypeError):
                pass

    # ---- 内部 ---------------------------------------------------------
    def _notify(self) -> None:
        listener = self._listener
        if listener is None:
            return
        try:
            listener(self.snapshot())
        except Exception:  # noqa: BLE001 - 监听方异常不得打断交互
            self._logger.debug("曲线缩放监听回调失败", exc_info=True)

    def _refresh_thumbnail(self) -> None:
        thumbnail = self._thumbnail
        if thumbnail is None:
            return
        try:
            if not self._state.available or not self._series:
                thumbnail.clear()
                return
            thumbnail.set_scene(self._series, self._state.baseline, self._state.window())
        except Exception:  # noqa: BLE001
            self._logger.debug("曲线缩略图刷新失败", exc_info=True)

    def _cancel_pan(self) -> None:
        self._panning = False
        self._pan_anchor = None

    def _data_from_display(self, event: Any) -> Optional[Tuple[float, float]]:
        try:
            inverse = self._axes.transData.inverted()
            x, y = inverse.transform((float(event.x), float(event.y)))
            return float(x), float(y)
        except Exception:  # noqa: BLE001
            return None

    def _on_scroll(self, event: Any) -> None:
        if self._disposed or not self._state.available or event.inaxes is not self._axes:
            return
        try:
            steps = float(getattr(event, "step", 0.0) or 0.0)
        except (TypeError, ValueError):
            steps = 0.0
        if not steps:
            button = str(getattr(event, "button", "") or "")
            steps = 1.0 if button == "up" else (-1.0 if button == "down" else 0.0)
        if self._state.wheel(
            wheel_factor(steps), getattr(event, "xdata", None), getattr(event, "ydata", None)
        ):
            self.apply(notify=True)

    def _on_press(self, event: Any) -> None:
        if self._disposed or not self._state.available:
            return
        if getattr(event, "button", None) != 1 or event.inaxes is not self._axes:
            return
        anchor = self._data_from_display(event)
        if anchor is None:
            return
        self._pan_anchor = anchor
        self._panning = True

    def _on_motion(self, event: Any) -> None:
        if self._disposed or not self._panning or self._pan_anchor is None:
            return
        if not self._state.available:
            self._cancel_pan()
            return
        current = self._data_from_display(event)
        if current is None:
            return
        dx = self._pan_anchor[0] - current[0]
        dy = self._pan_anchor[1] - current[1]
        if self._state.pan(dx, dy):
            self.apply(notify=True)

    def _on_release(self, event: Any) -> None:
        if getattr(event, "button", None) == 1:
            self._cancel_pan()


__all__ = [
    "THUMBNAIL_IMAGE_SIZE",
    "THUMBNAIL_MARGIN",
    "THUMBNAIL_PADDING",
    "CurveThumbnailWidget",
    "CurveZoomController",
]
