# -*- coding: utf-8 -*-
"""离屏自测画布测试面（`ext.canvas_test_surfaces` 贡献项）。

- `OffscreenCanvas2DTestSurface`：真实 `BandScopeFigureCanvas` + Matplotlib Agg，
  提供 2D 映射、叠加层状态机与输入路由。
- `OffscreenCanvas3DTestSurface`：纯数学射线/包围盒投影 + 叠加层状态机，不创建任何
  QWidget，更不会在 `offscreen` 平台嵌入原生 Win32 QVTK 窗口。
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Optional, Sequence, Tuple

import numpy as np

from bandscope.builtin.canvas.geometry2d import Canvas2DMapper, Map2DTransform
from bandscope.builtin.canvas.geometry3d import VolumeGeometry
from bandscope.builtin.canvas.overlays import OverlayEngine
from bandscope.builtin.canvas.router import InputRouter
from bandscope.builtin.canvas.surfaces import (
    draw_map_image,
    draw_overlay_items_2d,
    ensure_qt_application,
    sync_figure_to_canvas,
)
from bandscope.contracts.canvas import (
    CanvasTestSurface,
    EventAction,
    OffscreenCanvas2DTestSurface as OffscreenCanvas2DProtocol,
    OffscreenCanvas3DTestSurface as OffscreenCanvas3DProtocol,
    PointerEvent2D,
    PointerEvent3D,
    RayProfile3D,
    RaySegment3D,
)
from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode

__all__ = [
    "Offscreen2DTestSurfaceProvider",
    "Offscreen3DTestSurfaceProvider",
    "OffscreenCanvas2DTestSurface",
    "OffscreenCanvas3DTestSurface",
]


class OffscreenCanvas2DTestSurface:
    """2D 离屏测试面：真实 `BandScopeFigureCanvas`（Agg）。"""

    def __init__(
        self,
        *,
        view_id: str = "selftest-view",
        size: Tuple[int, int] = (800, 600),
    ) -> None:
        ensure_qt_application()
        from matplotlib.figure import Figure

        from bandscope.ui.mpl_canvas import BandScopeFigureCanvas
        from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

        self.view_id = str(view_id or "selftest-view")
        self._closed = False
        self.backend = "agg-offscreen"
        self._size = (int(size[0]), int(size[1]))
        self.snapshot: Optional[DataSnapshot] = None
        self.transform: Optional[Map2DTransform] = None
        self._mapper: Optional[Canvas2DMapper] = None
        self._overlay_engine = OverlayEngine(on_changed=self._on_overlays_changed)
        self._router = InputRouter(self.view_id, surface_kind="2d")
        self._overlay_artists: list = []
        self.last_event: Any = None
        self.camera_events = self._router.camera_events

        self.figure = Figure(
            figsize=(self._size[0] / 100.0, self._size[1] / 100.0),
            dpi=100.0,
            facecolor="#ffffff",
        )
        self.canvas = BandScopeFigureCanvas(self.figure)
        self.canvas.resize(self._size[0], self._size[1])
        sync_figure_to_canvas(self.canvas)
        set_radius = getattr(self.canvas, "set_corner_radius", None)
        if callable(set_radius):
            try:
                set_radius(SURFACE_CORNER_RADIUS)
            except Exception:
                pass
        self.ax = self.figure.add_axes([0.1, 0.1, 0.8, 0.8])
        self.ax.set_facecolor("#ffffff")
        self.figure.canvas = self.canvas

    # ---- 映射设置 -----------------------------------------------------
    def set_map(
        self,
        snapshot: DataSnapshot,
        *,
        e_flipped: bool = False,
        z_rotated: bool = False,
    ) -> None:
        kind = getattr(snapshot, "kind", None)
        array = np.asarray(snapshot.array)
        if kind is not DataKind.MAP_2D or array.ndim != 2:
            raise ValueError("OffscreenCanvas2DTestSurface.set_map 需要 MAP_2D 快照")
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 2:
            raise ValueError("2D 快照需要 x / y 两条轴")
        x_values = np.asarray(axes[0].values, dtype=np.float64).reshape(-1)
        y_values = np.asarray(axes[1].values, dtype=np.float64).reshape(-1)
        if array.shape != (y_values.size, x_values.size):
            raise ValueError(
                f"2D 数组形状 {array.shape} 与轴长度 ({y_values.size}, {x_values.size}) 不一致"
            )
        effective_flip = bool(e_flipped or getattr(snapshot, "e_flipped", False))
        effective_z_rotated = bool(z_rotated or getattr(snapshot, "z_rotated", False))
        rotation_deg = float(getattr(snapshot, "rotation_deg", 0.0) or 0.0)
        if (getattr(snapshot, "metadata", None) or {}).get("rotation_applied"):
            rotation_deg = 0.0
            effective_z_rotated = False
        if abs(rotation_deg) < 1e-12 and effective_z_rotated:
            rotation_deg = 90.0
        transform = Map2DTransform(
            x_values,
            y_values,
            e_flipped=effective_flip,
            rotation_deg=rotation_deg,
        )
        self.snapshot = snapshot
        self.transform = transform
        self.ax.clear()
        draw_map_image(self.ax, array, transform, cmap="magma")
        self.ax.set_xlim(0.0, 1.0)
        self.ax.set_ylim(0.0, 1.0)
        self._mapper = Canvas2DMapper(self.canvas, self.ax, transform)
        self.canvas.draw()
        self._redraw_overlays()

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

    # ---- 叠加层 -------------------------------------------------------
    def _on_overlays_changed(self, view_id: str) -> None:
        if view_id == self.view_id and not self._closed:
            self._redraw_overlays()

    def _redraw_overlays(self) -> None:
        for artist in self._overlay_artists:
            try:
                remove = getattr(artist, "remove", None)
                if callable(remove):
                    remove()
            except Exception:
                pass
        self._overlay_artists = []
        if self._closed or self.transform is None:
            return
        from bandscope.builtin.canvas.surfaces import draw_overlay_items_2d as _draw

        self._overlay_artists = list(
            _draw(self.ax, self._overlay_engine.overlays(self.view_id), self.transform)
        )
        try:
            self.canvas.draw_idle()
        except Exception:
            pass

    @property
    def overlay_artists(self) -> Tuple[Any, ...]:
        return tuple(self._overlay_artists)

    def overlay_layer(self, layer_id: str, *, z_order: int = 50, owner_plugin_id: str = "selftest"):
        return self._overlay_engine.acquire(
            self.view_id, layer_id, owner_plugin_id=owner_plugin_id, z_order=z_order
        )

    def overlays(self) -> Sequence[Any]:
        return self._overlay_engine.overlays(self.view_id)

    # ---- 工具与指针事件 -----------------------------------------------
    def set_active_tool(self, tool: Any) -> None:
        self._router.set_tool(tool)

    def cancel_active_tool(self, reason: str) -> None:
        self._router.deactivate(str(reason or "preempted"))

    @property
    def active_tool(self) -> Any:
        return self._router.active_tool

    @property
    def camera_locked(self) -> bool:
        return self._router.camera_locked

    def dispatch_pointer(self, event: Any) -> EventAction:
        if self._closed:
            return EventAction.PASS_THROUGH
        if isinstance(event, PointerEvent2D):
            base_changes = {}
            if not event.view_id:
                base_changes["view_id"] = self.view_id
            if self._mapper is not None:
                pointer_data = event.data_xy
                if pointer_data is None:
                    pointer_data = self._mapper.viewport_to_data(
                        event.viewport_xy[0], event.viewport_xy[1], require_axes=True
                    )
                    base_changes["data_xy"] = pointer_data
                    base_changes["in_axes"] = bool(
                        self._mapper.in_axes(event.viewport_xy[0], event.viewport_xy[1])
                    )
                if tuple(event.pixel_tolerance_data) == (0.0, 0.0):
                    base_changes["pixel_tolerance_data"] = self._mapper.pixel_tolerance_data(
                        event.viewport_xy[0], event.viewport_xy[1]
                    )
                tolerance = base_changes.get("pixel_tolerance_data", event.pixel_tolerance_data)
                hit_overlay, hit_handle = (None, None)
                if event.hit_overlay_id is None and event.hit_handle_id is None:
                    hit_overlay, hit_handle = self._overlay_engine.hit_test_2d(
                        self.view_id,
                        event.viewport_xy,
                        data_to_viewport=self._mapper.data_to_viewport,
                        pointer_data_xy=pointer_data,
                        tolerance_data=tolerance,
                    )
                if hit_overlay is not None:
                    base_changes["hit_overlay_id"] = hit_overlay
                if hit_handle is not None:
                    base_changes["hit_handle_id"] = hit_handle
            if base_changes:
                event = replace(event, **base_changes)
        self.last_event = event
        return self._router.dispatch(event)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._router.deactivate("view_closed")
        except Exception:
            pass
        self._overlay_engine.clear_view(self.view_id)
        for artist in self._overlay_artists:
            try:
                remove = getattr(artist, "remove", None)
                if callable(remove):
                    remove()
            except Exception:
                pass
        self._overlay_artists = []
        try:
            self.canvas.setParent(None)
            self.canvas.deleteLater()
        except Exception:
            pass


class OffscreenCanvas3DTestSurface:
    """3D 离屏测试面：纯数学射线/包围盒投影 + 叠加层状态机（无原生 QVTK）。"""

    def __init__(
        self,
        *,
        view_id: str = "selftest-view",
        viewport_size: Tuple[float, float] = (800.0, 600.0),
    ) -> None:
        self.view_id = str(view_id or "selftest-view")
        self._closed = False
        self.backend = "math-offscreen"
        self.native_backend = False
        self.widget = None
        self.geometry = VolumeGeometry(viewport_size=viewport_size)
        self._overlay_engine = OverlayEngine(on_changed=self._on_overlays_changed)
        self._router = InputRouter(self.view_id, surface_kind="3d")
        self.snapshot: Optional[DataSnapshot] = None
        self.display_scope = "static_3d"
        self.frame_index: Optional[int] = None
        self.time_interval: Optional[Tuple[float, float]] = None
        self.last_event: Any = None
        self.camera_events = self._router.camera_events

    # ---- 体数据与口径 -------------------------------------------------
    def set_volume(
        self,
        snapshot: DataSnapshot,
        *,
        display_scope: str = "static_3d",
        frame_index: Optional[int] = None,
        time_interval: Optional[Tuple[float, float]] = None,
    ) -> None:
        self.geometry.set_volume(
            snapshot,
            display_scope=display_scope,
            frame_index=frame_index,
            time_interval=time_interval,
        )
        self.snapshot = snapshot
        self.display_scope = display_scope
        self.frame_index = self.geometry.frame_index
        self.time_interval = self.geometry.time_interval

    def set_viewport_size(self, width: float, height: float) -> None:
        self.geometry.set_viewport_size(width, height)

    # ---- 几何 ---------------------------------------------------------
    def pick_ray(self, viewport_xy: Tuple[float, float]) -> RaySegment3D:
        return self.geometry.pick_ray(viewport_xy)

    def sample_along_ray(
        self,
        ray: RaySegment3D,
        *,
        samples: int = 256,
        scope: str = "displayed_current",
    ) -> RayProfile3D:
        try:
            data_scope = DataScope(scope)
        except ValueError:
            raise ContractError(ErrorCode.INVALID_PARAMS, f"未知数据口径：{scope!r}") from None
        world, voxel, data, intensity = self.geometry.sample_along_ray(ray, samples=samples)
        return RayProfile3D(
            view_id=self.view_id,
            sample_count=int(intensity.shape[0]),
            world_xyz=world,
            voxel_ijk=voxel,
            data_xyz=data,
            intensity=intensity,
            scope=data_scope,
            frame_index=self.frame_index,
            time_interval=self.time_interval,
        )

    def map_world_to_data(
        self, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        return self.geometry.map_world_to_data(xyz)

    def map_data_to_world(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        return self.geometry.map_data_to_world(data_xyz)

    def map_world_to_display(
        self, xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        return self.geometry.map_world_to_display(xyz)

    def map_data_to_display(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        return self.geometry.map_data_to_display(data_xyz)

    # ---- 叠加层 -------------------------------------------------------
    def _on_overlays_changed(self, view_id: str) -> None:
        # 离屏数学面没有像素绘制；状态由 overlays() 直接读取。
        return None

    def overlay_layer(self, layer_id: str, *, z_order: int = 50, owner_plugin_id: str = "selftest"):
        return self._overlay_engine.acquire(
            self.view_id, layer_id, owner_plugin_id=owner_plugin_id, z_order=z_order
        )

    def overlays(self) -> Sequence[Any]:
        return self._overlay_engine.overlays(self.view_id)

    # ---- 工具与指针事件 -----------------------------------------------
    def set_active_tool(self, tool: Any) -> None:
        self._router.set_tool(tool)

    def cancel_active_tool(self, reason: str) -> None:
        self._router.deactivate(str(reason or "preempted"))

    @property
    def active_tool(self) -> Any:
        return self._router.active_tool

    @property
    def camera_locked(self) -> bool:
        return self._router.camera_locked

    def dispatch_pointer(self, event: Any) -> EventAction:
        if self._closed:
            return EventAction.PASS_THROUGH
        if isinstance(event, PointerEvent3D):
            if not event.view_id:
                event = replace(event, view_id=self.view_id)
            if event.hit_overlay_id is None and event.hit_handle_id is None and self.geometry.volume is not None:
                hit_overlay, hit_handle, hit_world = self._overlay_engine.hit_test_3d(
                    self.view_id,
                    event.viewport_xy,
                    ray=event.ray,
                    data_to_world=self.geometry.map_data_to_world,
                    world_to_display=self.geometry.map_world_to_display,
                    data_to_display=self.geometry.map_data_to_display,
                )
                changes = {}
                if hit_overlay is not None:
                    changes["hit_overlay_id"] = hit_overlay
                if hit_handle is not None:
                    changes["hit_handle_id"] = hit_handle
                if event.hit_world_xyz is None:
                    if hit_world is not None:
                        changes["hit_world_xyz"] = hit_world
                    elif event.ray.entry_world is not None:
                        changes["hit_world_xyz"] = event.ray.entry_world
                if changes:
                    event = replace(event, **changes)
        self.last_event = event
        return self._router.dispatch(event)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._router.deactivate("view_closed")
        except Exception:
            pass
        self._overlay_engine.clear_view(self.view_id)


class Offscreen2DTestSurfaceProvider:
    """`ext.canvas_test_surfaces` 的 2D 提供者。"""

    surface_kind = "2d"

    def create(self, *, view_id: str = "selftest-view") -> CanvasTestSurface:
        return OffscreenCanvas2DTestSurface(view_id=view_id)


class Offscreen3DTestSurfaceProvider:
    """`ext.canvas_test_surfaces` 的 3D 提供者。"""

    surface_kind = "3d"

    def create(self, *, view_id: str = "selftest-view") -> CanvasTestSurface:
        return OffscreenCanvas3DTestSurface(view_id=view_id)
