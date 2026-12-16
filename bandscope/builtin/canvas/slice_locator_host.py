# -*- coding: utf-8 -*-
"""2D 切片页左上角数据体小图与切片范围标记的 2.0 宿主接线。

由 1.x 的 ``bandscope.app.slice_locator_integration`` 迁入 ``builtin.canvas``：
保留缩略体降采样缓存、相机状态 / 翻转、连续预览节流与收起显隐语义，去掉对
1.x 主窗口私有字段与 ``page_kind`` 特判的依赖——场景数据（轴向、轴空间、
区间、来源体积与显示参数）由调用方显式传入。画布服务 / 切片页型按元数据
决定何时调用 :meth:`SliceLocatorHost.sync_scene`。
"""
from __future__ import annotations

import time
from typing import Any, Callable, Optional, Sequence, Tuple

import numpy as np
from PyQt5.QtCore import QObject, QTimer
from PyQt5.QtGui import QImage

from bandscope.builtin.canvas.slice_locator import SliceLocatorWidget
from bandscope.rendering.slice_locator import (
    MAX_AXIS,
    camera_from_orientation,
    parallel_projection,
    prepare_locator_volume,
    render_mini_volume,
)

__all__ = ["SliceLocatorHost"]


def _image_from_render(rendered: Any) -> Tuple[QImage, Any]:
    rgba = np.ascontiguousarray(rendered.rgba)
    height, width = int(rgba.shape[0]), int(rgba.shape[1])
    image = QImage(rgba.data, width, height, 4 * width, QImage.Format_RGBA8888)
    # 立刻拷贝：QImage 不持有 numpy 缓冲区，渲染结果返回后原数组会被回收。
    return image.copy(), rendered.projection


class SliceLocatorHost(QObject):
    """每视图的切片定位器宿主：缩略体缓存、节流、相机翻转与显隐。"""

    #: 连续预览时小图重渲染的最小间隔（秒）。
    LOCATOR_MIN_INTERVAL_S = 0.12
    #: 拖动旋转时小图重渲染的最小间隔（秒）。
    LOCATOR_CAMERA_MIN_INTERVAL_S = 0.03

    def __init__(
        self,
        parent_widget: Any,
        *,
        quality_config: Any = None,
        drawing_lengths: Optional[Callable[[], Any]] = None,
    ) -> None:
        super().__init__(parent_widget)
        self.widget = SliceLocatorWidget(parent_widget)
        self._quality_config = quality_config
        self._drawing_lengths = drawing_lengths
        self._resync: Optional[Callable[[], None]] = None
        self._volume_cache: Optional[dict] = None
        self._image_cache: Optional[dict] = None
        self._last_render = 0.0
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(int(self.LOCATOR_MIN_INTERVAL_S * 1000) + 10)
        self._timer.timeout.connect(self._flush_render)
        self._camera_timer = QTimer(self)
        self._camera_timer.setSingleShot(True)
        self._camera_timer.setInterval(int(self.LOCATOR_CAMERA_MIN_INTERVAL_S * 1000))
        self._camera_timer.timeout.connect(self._flush_camera)
        self.widget.cameraChanged.connect(self._on_camera_changed)
        self.widget.cameraCommitted.connect(self._on_camera_committed)
        self.widget.collapsedChanged.connect(self._on_collapsed_changed)

    # ------------------------------------------------------------------
    # 装配 / 生命周期
    # ------------------------------------------------------------------
    def set_resync_callback(self, callback: Optional[Callable[[], None]]) -> None:
        """设置「需要重新同步场景」的回调（相机变化、预览补渲染、展开时触发）。"""
        self._resync = callback

    def bind_page(self, page_id: Any) -> None:
        """页面切换时绑定页标识：同页保持收起，换页 / 解绑恢复展开。"""
        self.widget.bind_page(page_id)

    def clear(self) -> None:
        """隐藏场景（同一页切到别的视图再切回来时保留收起状态）。"""
        self.widget.clear_scene()

    def set_quality_config(self, quality_config: Any) -> None:
        """更新小图渲染的 3D 质量配置（预览与精确路径共用）。"""
        self._quality_config = quality_config

    def refresh_marker(self) -> None:
        if self.widget.scene_ready:
            self.widget.refresh()

    def forget_page(self, page_id: Any) -> None:
        """关页时丢掉对应缓存并隐藏当前定位器。"""
        target = str(page_id or "")
        for name in ("_volume_cache", "_image_cache"):
            cache = getattr(self, name)
            if cache is not None and str(cache.get("page_id", "")) == target:
                setattr(self, name, None)
        if target and str(self.widget.page_key) == target:
            self.clear()

    def shutdown(self) -> None:
        self._timer.stop()
        self._camera_timer.stop()
        self._resync = None
        try:
            self.widget.clear_scene()
        except Exception:
            pass
        try:
            self.widget.setParent(None)
            self.widget.deleteLater()
        except Exception:
            pass

    # ------------------------------------------------------------------
    # 相机 / 显示辅助
    # ------------------------------------------------------------------
    def _drawing_lengths_value(self) -> Any:
        if self._drawing_lengths is None:
            return None
        try:
            return self._drawing_lengths()
        except Exception:
            return None

    def _size_px(self, canvas: Any = None) -> Tuple[int, int]:
        target = canvas if canvas is not None else self.widget.parentWidget()
        getter = getattr(target, "devicePixelRatioF", None) if target is not None else None
        try:
            ratio = float(getter()) if callable(getter) else 1.0
        except Exception:
            ratio = 1.0
        if ratio <= 0.0:
            ratio = 1.0
        size = int(round(SliceLocatorWidget.IMAGE_SIZE * ratio))
        return (max(32, size), max(32, size))

    def _camera(self, frame: Any, flip_desired: bool) -> Optional[dict]:
        if self.widget is None or frame is None:
            return None
        self.widget.apply_flip(bool(flip_desired))
        return camera_from_orientation(
            frame, self.widget.direction, self.widget.view_up, zoom=self.widget.zoom
        )

    @staticmethod
    def _camera_key(camera: Any) -> tuple:
        if not isinstance(camera, dict):
            return ()
        key = []
        for name in ("position", "focal_point", "view_up", "parallel_scale"):
            value = camera.get(name)
            if isinstance(value, (int, float)):
                key.append(round(float(value), 6))
            elif value is not None:
                key.extend(round(float(item), 6) for item in value)
        return tuple(key)

    @staticmethod
    def _quality_is_exact(exact: Any) -> bool:
        if isinstance(exact, bool):
            return exact
        return str(getattr(exact, "value", exact)).lower() != "preview"

    def _throttled(self, interval: float) -> bool:
        return (time.monotonic() - self._last_render) < float(interval)

    # ------------------------------------------------------------------
    # 同步场景
    # ------------------------------------------------------------------
    def sync_scene(
        self,
        *,
        page_id: Any,
        axis: int,
        space: Any,
        interval: Any,
        volume: Any,
        display: Optional[Sequence[Any]],
        include_zero: bool = False,
        flip_desired: bool = False,
        exact: Any = True,
        size_px: Optional[Tuple[int, int]] = None,
        data_key: Any = None,
        quality_config: Any = None,
    ) -> bool:
        """用当前页面的体积、区间与显示参数重组定位器场景。

        成功显示返回 True；体积 / 显示参数不可用返回 False（并清空场景）。
        收起状态下只保留展开按钮，不取数不渲染。
        """
        if self.widget.collapsed:
            self.widget.show_collapsed()
            return False
        if volume is None or display is None or space is None or interval is None:
            self.clear()
            return False
        display_values = tuple(display)
        if len(display_values) < 3:
            self.clear()
            return False
        levels, cmap, opacity_mode = display_values[:3]
        try:
            levels_tuple = tuple(float(value) for value in levels)
        except Exception:
            self.clear()
            return False
        exact_flag = self._quality_is_exact(exact)
        mode = "mean" if exact_flag else "stride"
        lengths = self._drawing_lengths_value()
        cache_id = (
            str(page_id or ""),
            data_key if data_key is not None else ("volume", id(volume)),
            mode,
            int(MAX_AXIS),
            None if lengths is None else tuple(lengths),
        )
        cache = self._volume_cache
        if cache is not None and cache.get("key") == cache_id:
            small, frame = cache["small"], cache["frame"]
        else:
            try:
                small, frame = prepare_locator_volume(
                    volume, mode=mode, max_axis=MAX_AXIS, lengths=lengths
                )
            except Exception:
                self.clear()
                return False
            if small.size == 0:
                self.clear()
                return False
            self._volume_cache = {
                "key": cache_id,
                "small": small,
                "frame": frame,
                "page_id": str(page_id or ""),
            }
        size = tuple(int(value) for value in (size_px or self._size_px()))
        camera = self._camera(frame, flip_desired)
        if camera is None:
            self.clear()
            return False
        key = (
            cache_id,
            (levels_tuple, str(cmap), str(opacity_mode)),
            size,
            bool(include_zero),
            self._camera_key(camera),
        )
        image = None
        projection = None
        cache = self._image_cache
        if cache is not None and cache.get("key") == key:
            image, projection = cache.get("image"), cache.get("projection")
        elif not exact_flag and self._throttled(self.LOCATOR_MIN_INTERVAL_S):
            # 连续预览：沿用上一帧小图，只重绘标记，到期再补渲染。
            if cache is not None and cache.get("frame") == frame:
                image, projection = cache.get("image"), cache.get("projection")
            self._schedule_render()
        else:
            try:
                rendered = render_mini_volume(
                    small,
                    frame,
                    levels_params=levels_tuple,
                    opacity_mode=str(opacity_mode),
                    cmap=str(cmap),
                    size_px=size,
                    quality_config=quality_config if quality_config is not None else self._quality_config,
                    include_zero=bool(include_zero),
                    camera=camera,
                )
            except Exception:
                rendered = None
            self._last_render = time.monotonic()
            if rendered is not None:
                image, projection = _image_from_render(rendered)
                self._image_cache = {
                    "key": key,
                    "image": image,
                    "projection": projection,
                    "frame": frame,
                    "page_id": str(page_id or ""),
                    "residual": float(getattr(rendered, "residual", 0.0)),
                    "fallback_deviation": float(getattr(rendered, "fallback_deviation", 0.0)),
                }
            elif cache is not None and cache.get("frame") == frame:
                image, projection = cache.get("image"), cache.get("projection")
        if projection is None:
            # 没有 VTK 小图（离屏平台 / 渲染失败）：线框立方体 + 标记，投影自行计算。
            projection = parallel_projection(camera, size)
        self.widget.set_scene(
            axis=int(axis),
            space=space,
            interval=interval,
            frame=frame,
            projection=projection,
            image=image,
        )
        self.widget.reposition()
        return True

    # ------------------------------------------------------------------
    # 节流 / 相机 / 收起
    # ------------------------------------------------------------------
    def _resync_now(self) -> None:
        if self._resync is None:
            return
        try:
            self._resync()
        except Exception:
            pass

    def _schedule_render(self) -> None:
        if not self._timer.isActive():
            self._timer.start()

    def _flush_render(self) -> None:
        self._resync_now()

    def _schedule_camera(self) -> None:
        if not self._camera_timer.isActive():
            self._camera_timer.start()

    def _flush_camera(self) -> None:
        self._resync_now()

    def _on_camera_changed(self) -> None:
        if self._throttled(self.LOCATOR_CAMERA_MIN_INTERVAL_S):
            self._schedule_camera()
            return
        self._resync_now()

    def _on_camera_committed(self) -> None:
        self._camera_timer.stop()
        self._resync_now()

    def _on_collapsed_changed(self, collapsed: bool) -> None:
        if not collapsed:
            self._resync_now()
