# -*- coding: utf-8 -*-
"""2D 切片页左上角数据体小图与切片范围标记的宿主接线。

只覆盖 axis_integral / axis_integral_crop 与带 home_slice_info 的单层切片页；
范围真值始终是 AxisInterval（区间控制器持有），标记只读它，不参与交互。
拖动小图只旋转观察方向，标记按同一台相机投影跟随。
"""
from __future__ import annotations

import time

import numpy as np
from PyQt5.QtCore import QTimer

from bandscope.core.analyzer_core import AnalyzerCore
from bandscope.rendering.render_core import VisualEngine
from bandscope.rendering.slice_locator import (
    MAX_AXIS, camera_from_orientation, parallel_projection, prepare_locator_volume,
    render_mini_volume,
)


class SliceLocatorMixin:
    """主窗口的切片定位器接线：页面判定、取数与缓存、显隐与重绘。"""

    #: 需要显示定位器的页面类型。
    LOCATOR_PAGE_KINDS = ("axis_integral", "axis_integral_crop")
    #: 连续预览时小图重渲染的最小间隔（秒）。
    LOCATOR_MIN_INTERVAL_S = 0.12
    #: 拖动旋转时小图重渲染的最小间隔（秒）。
    LOCATOR_CAMERA_MIN_INTERVAL_S = 0.03

    # ------------------------------------------------------------------
    # 装配
    # ------------------------------------------------------------------
    def _init_slice_locator(self):
        """会话级状态与计时器；每个视图的定位器控件由 _bind_view_slice_locator 创建。"""
        self._slice_locator_cache = None
        self._slice_locator_volume_cache = None
        self._slice_locator_last_render = 0.0
        self._slice_locator_timer = QTimer(self)
        self._slice_locator_timer.setSingleShot(True)
        self._slice_locator_timer.setInterval(int(self.LOCATOR_MIN_INTERVAL_S * 1000) + 10)
        self._slice_locator_timer.timeout.connect(self._flush_slice_locator_render)
        self._slice_locator_camera_timer = QTimer(self)
        self._slice_locator_camera_timer.setSingleShot(True)
        self._slice_locator_camera_timer.setInterval(
            int(self.LOCATOR_CAMERA_MIN_INTERVAL_S * 1000)
        )
        self._slice_locator_camera_timer.timeout.connect(self._flush_slice_locator_camera)
        controller = self.__dict__.get("axis_interval_controller")
        if controller is not None:
            controller.intervalChanged.connect(self._refresh_slice_locator_marker)
            controller.intervalCommitted.connect(self._refresh_slice_locator_marker)
            controller.lockChanged.connect(self._on_slice_locator_lock_changed)

    def _bind_view_slice_locator(self, surfaces):
        """每个视图的二维画布各挂一个切片定位器控件。"""
        from bandscope.ui.slice_locator import SliceLocatorWidget

        widget = SliceLocatorWidget(surfaces.canvas_2d)
        widget.cameraChanged.connect(self._on_locator_camera_changed)
        widget.cameraCommitted.connect(self._on_locator_camera_committed)
        widget.collapsedChanged.connect(self._on_locator_collapsed_changed)
        surfaces.slice_locator = widget

    def _on_slice_locator_lock_changed(self, _locked):
        self._refresh_slice_locator_marker()

    def _bind_slice_locator_page(self, spec):
        """页面切换时把定位器绑到这一页：页变了就恢复展开（见 ``bind_page``）。

        每个视图有自己的定位器：同一页重新绑定（切视图回来）保持收起，
        换页才恢复展开。
        """

        locator = getattr(self, "slice_locator", None)
        bind = getattr(locator, "bind_page", None)
        if callable(bind):
            bind(getattr(spec, "page_id", None))

    # ------------------------------------------------------------------
    # 页面判定
    # ------------------------------------------------------------------
    def _host_drawing_lengths(self):
        """宿主没有绘制比例钩子时（独立使用的 mixin）回退历史世界长度。"""

        hook = getattr(self, "_drawing_lengths", None)
        if hook is None:
            return None
        try:
            return hook()
        except Exception:
            return None

    def _locator_spec_state(self, spec, context):
        """当前页面是否需要定位器；需要时返回轴向、轴空间与区间。"""

        if spec is None or not isinstance(context, dict):
            return None
        if context.get("view") != "2d" or context.get("crop_empty"):
            return None
        kind = getattr(spec, "page_kind", None)
        if kind in self.LOCATOR_PAGE_KINDS:
            params = getattr(spec, "params", None) or {}
            try:
                axis = int(params.get("axis_index", 0))
            except (TypeError, ValueError):
                return None
        elif kind == "home":
            axis = self._spec_slice_axis(spec)
            if axis is None:
                return None
        else:
            return None
        if axis not in (0, 1, 2):
            return None
        space = self.__dict__.get("axis_space")
        interval = self.__dict__.get("axis_interval")
        if space is None or interval is None:
            return None
        if str(getattr(space, "key", "")) != AnalyzerCore.AXIS_INDEX_MAP.get(int(axis), "X"):
            return None
        return {"axis": int(axis), "space": space, "interval": interval}

    # ------------------------------------------------------------------
    # 取数与缓存
    # ------------------------------------------------------------------
    def _locator_data_signature(self, spec, *, exact=True):
        """不取体数据就能算出的数据签名；签名不变时不必重新取数与降采样。"""

        try:
            raw_data, _coords = self._get_display_state_for_spec(spec)
        except Exception:
            return None, None
        if raw_data is None:
            return None, None
        params = getattr(spec, "params", None) or {}
        key = (
            str(getattr(spec, "page_id", "")),
            self._raw_data_identity(raw_data),
            int(getattr(self, "shared_denoise_version", 0) or 0),
            self._denoise_signature(self._get_spec_denoise_methods(spec)),
            self._time_indices_for_spec(spec),
            round(float(self._rotation_angle_for_spec(spec)), 2),
            repr(params.get("source_3d")),
            str(getattr(spec, "data_scope_id", "full")),
            "mean" if exact else "stride",
            int(MAX_AXIS),
        )
        return raw_data, key

    def _locator_volume_for_spec(self, spec, *, exact=True, raw_data=None, data_key=None):
        """页面 2D 结果同源的三维数据体（面内裁剪之前）；取不到时返回 None。"""

        if raw_data is None or data_key is None:
            raw_data, data_key = self._locator_data_signature(spec, exact=exact)
            if raw_data is None:
                return None
        kind = getattr(spec, "page_kind", None)
        include_zero = False
        try:
            if kind in self.LOCATOR_PAGE_KINDS:
                context = self._get_3d_source_context_for_axis(spec, raw_data)
                if context is None:
                    return None
                data = context.get("data")
                include_zero = bool(context.get("include_zero", False))
            elif kind == "home":
                data = self._get_rotated_time_range_for_spec(raw_data, spec)
            else:
                return None
        except Exception:
            return None
        if data is None:
            return None
        mode = "mean" if exact else "stride"
        try:
            small, frame = prepare_locator_volume(
                data, mode=mode, max_axis=MAX_AXIS, lengths=self._host_drawing_lengths())
        except Exception:
            return None
        if small.size == 0:
            return None
        return small, frame, data_key, include_zero

    def _locator_display_state(self, spec):
        try:
            levels = tuple(float(value) for value in self._get_display_levels())
            cmap = str(self.page_render.get_selected_cmap())
            enhancement = self._enhancement_state(spec)
            opacity_mode = (
                enhancement["background"]["opacity_mode"] if enhancement
                else self.page_render.get_display_style()["opacity_mode"]
            )
        except Exception:
            return None
        return levels, cmap, str(opacity_mode)

    def _locator_flip_desired(self) -> bool:
        """宿主的「图像翻转」开关当前状态。"""

        bar = self.__dict__.get("timeline_bar")
        switch = getattr(bar, "switch_flip", None) if bar is not None else None
        if switch is None:
            return False
        try:
            return bool(switch.isChecked())
        except Exception:
            return False

    def _locator_camera(self, frame):
        """小图相机：控件里的观察方向 / up / 缩放 + 宿主的「图像翻转」开关。

        开关每变一次就在控件的相机上翻一次（绕到对侧并把 up 向量取反），之后
        拖拽作用在真实的观察方向上，与主 3D 视图一致。
        """

        locator = getattr(self, "slice_locator", None)
        if locator is None or frame is None:
            return None
        locator.apply_flip(self._locator_flip_desired())
        return camera_from_orientation(
            frame, locator.direction, locator.view_up, zoom=locator.zoom
        )

    @staticmethod
    def _locator_camera_key(camera):
        """相机签名：任何一项变了都要重新渲染小图。"""

        key = []
        for name in ("position", "focal_point", "view_up", "parallel_scale"):
            value = camera[name]
            if isinstance(value, (int, float)):
                key.append(round(float(value), 6))
            else:
                key.extend(round(float(item), 6) for item in value)
        return tuple(key)

    def _locator_size_px(self):
        from bandscope.ui.slice_locator import SliceLocatorWidget

        canvas = getattr(self, "canvas_2d", None)
        getter = getattr(canvas, "devicePixelRatioF", None) if canvas is not None else None
        try:
            ratio = float(getter()) if getter is not None else 1.0
        except Exception:
            ratio = 1.0
        if ratio <= 0.0:
            ratio = 1.0
        size = int(round(SliceLocatorWidget.IMAGE_SIZE * ratio))
        return (max(32, size), max(32, size))

    @staticmethod
    def _locator_quality_is_exact(quality) -> bool:
        return str(getattr(quality, "value", quality)).lower() != "preview"

    def _locator_throttled(self, interval) -> bool:
        last = float(self.__dict__.get("_slice_locator_last_render", 0.0) or 0.0)
        return (time.monotonic() - last) < float(interval)

    def _render_locator_image(self, small, frame, size_px, display, include_zero, camera):
        levels, cmap, opacity_mode = display
        return render_mini_volume(
            small, frame,
            levels_params=levels,
            opacity_mode=opacity_mode,
            cmap=cmap,
            size_px=size_px,
            quality_config=getattr(self, "render_quality", None),
            include_zero=bool(include_zero),
            camera=camera,
        )

    @staticmethod
    def _locator_image(rendered):
        from PyQt5.QtGui import QImage

        rgba = np.ascontiguousarray(rendered.rgba)
        height, width = int(rgba.shape[0]), int(rgba.shape[1])
        image = QImage(rgba.data, width, height, 4 * width, QImage.Format_RGBA8888)
        # 立刻拷贝：QImage 不持有 numpy 缓冲区，渲染结果返回后原数组会被回收。
        return image.copy(), rendered.projection

    # ------------------------------------------------------------------
    # 同步 / 显隐
    # ------------------------------------------------------------------
    def _sync_slice_locator(self, spec, context, quality=None):
        locator = getattr(self, "slice_locator", None)
        if locator is None:
            return
        state = self._locator_spec_state(spec, context)
        if state is None or not self._reads_2d_canvas():
            self._hide_slice_locator()
            return
        if locator.collapsed:
            # 收起时只留左上角的展开按钮：不取数、不渲染；展开时再补一次同步。
            locator.show_collapsed()
            return
        exact = self._locator_quality_is_exact(quality)
        raw_data, data_key = self._locator_data_signature(spec, exact=exact)
        if raw_data is None:
            self._hide_slice_locator()
            return
        volume_cache = self.__dict__.get("_slice_locator_volume_cache")
        if volume_cache is not None and volume_cache.get("key") == data_key:
            small = volume_cache["small"]
            frame = volume_cache["frame"]
            include_zero = volume_cache["include_zero"]
        else:
            prepared = self._locator_volume_for_spec(
                spec, exact=exact, raw_data=raw_data, data_key=data_key
            )
            if prepared is None:
                self._hide_slice_locator()
                return
            small, frame, data_key, include_zero = prepared
            self._slice_locator_volume_cache = {
                "key": data_key,
                "small": small,
                "frame": frame,
                "include_zero": include_zero,
                "page_id": str(getattr(spec, "page_id", "")),
            }
        size_px = self._locator_size_px()
        display = self._locator_display_state(spec)
        if display is None:
            self._hide_slice_locator()
            return
        camera = self._locator_camera(frame)
        key = (
            data_key, display, VisualEngine.locked_data_range(), tuple(size_px),
            bool(include_zero), self._locator_camera_key(camera),
        )
        cache = self.__dict__.get("_slice_locator_cache")
        image = None
        projection = None
        if cache is not None and cache.get("key") == key:
            image, projection = cache.get("image"), cache.get("projection")
        elif not exact and self._locator_throttled(self.LOCATOR_MIN_INTERVAL_S):
            # 连续预览：沿用上一帧小图，只重绘标记，到期再补渲染。
            if cache is not None and cache.get("frame") == frame:
                image, projection = cache.get("image"), cache.get("projection")
            self._schedule_slice_locator_render()
        else:
            rendered = self._render_locator_image(
                small, frame, size_px, display, include_zero, camera
            )
            self._slice_locator_last_render = time.monotonic()
            if rendered is not None:
                image, projection = self._locator_image(rendered)
                self._slice_locator_cache = {
                    "key": key,
                    "image": image,
                    "projection": projection,
                    "frame": frame,
                    "page_id": str(getattr(spec, "page_id", "")),
                    "residual": float(rendered.residual),
                    "fallback_deviation": float(rendered.fallback_deviation),
                }
            elif cache is not None and cache.get("frame") == frame:
                image, projection = cache.get("image"), cache.get("projection")
        if projection is None:
            # 没有 VTK 小图（离屏平台 / 渲染失败）：线框立方体 + 标记，投影自行计算。
            projection = parallel_projection(camera, size_px)
        locator.set_scene(
            axis=state["axis"],
            space=state["space"],
            interval=state["interval"],
            frame=frame,
            projection=projection,
            image=image,
        )
        locator.reposition()

    def _resync_slice_locator(self):
        """按当前页面与上下文重新同步一次（旋转拖动、预览补渲染都用它）。"""

        workspace = self.__dict__.get("left_workspace")
        context = self.__dict__.get("current_render_context")
        if workspace is None or not isinstance(context, dict):
            return
        spec = workspace.current_spec()
        if spec is None:
            return
        self._sync_slice_locator(spec, context, quality="exact")

    def _schedule_slice_locator_render(self):
        timer = self.__dict__.get("_slice_locator_timer")
        if timer is None or timer.isActive():
            return
        timer.start()

    def _flush_slice_locator_render(self):
        self._resync_slice_locator()

    def _schedule_slice_locator_camera(self):
        timer = self.__dict__.get("_slice_locator_camera_timer")
        if timer is not None and not timer.isActive():
            timer.start()

    def _flush_slice_locator_camera(self):
        self._resync_slice_locator()

    def _on_locator_camera_changed(self):
        if self._locator_throttled(self.LOCATOR_CAMERA_MIN_INTERVAL_S):
            self._schedule_slice_locator_camera()
            return
        self._resync_slice_locator()

    def _on_locator_camera_committed(self):
        timer = self.__dict__.get("_slice_locator_camera_timer")
        if timer is not None:
            timer.stop()
        self._resync_slice_locator()

    def _on_locator_collapsed_changed(self, collapsed):
        """展开时补一次渲染：收起期间宿主没有取数也没有渲染。"""

        if not collapsed:
            self._resync_slice_locator()

    def _hide_slice_locator(self):
        locator = getattr(self, "slice_locator", None)
        if locator is not None:
            locator.clear_scene()

    def _refresh_slice_locator_marker(self):
        locator = getattr(self, "slice_locator", None)
        if locator is not None and locator.scene_ready:
            locator.refresh()

    def _forget_slice_locator_page(self, page_id):
        for name in ("_slice_locator_cache", "_slice_locator_volume_cache"):
            cache = self.__dict__.get(name)
            if cache is not None and str(cache.get("page_id", "")) == str(page_id):
                self.__dict__[name] = None
        workspace = self.__dict__.get("left_workspace")
        if workspace is None:
            return
        current = workspace.current_spec()
        if current is None or str(getattr(current, "page_id", "")) == str(page_id):
            self._hide_slice_locator()


__all__ = ["SliceLocatorMixin"]
