# -*- coding: utf-8 -*-
"""3D 体数据几何：相机投影、视线射线与包围盒求交、三向坐标变换与三线性采样。

坐标约定：
- 体素连续索引 `(i, j, k)`：与数组形状 `(nx, ny, nE)` 对齐，取值 0..n-1
  表示体素中心。
- 世界坐标：单位立方体 [-0.5, 0.5]³，轴分数 0..1 映射到 -0.5..0.5。
- 物理坐标：轴值数组按分段线性插值（支持非均匀与降序轴）。
- 显示坐标：逻辑像素，左上角原点，y 向下。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import product
from typing import Any, Optional, Tuple

import numpy as np

from bandscope.contracts.canvas import RayProfile3D, RaySegment3D
from bandscope.contracts.data import DataKind, DataScope
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.builtin.canvas.geometry2d import (
    axis_fraction_from_value,
    axis_value_from_fraction,
)

_WORLD_MIN = -0.5
_WORLD_MAX = 0.5


def _normalize(vector: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vector))
    if not math.isfinite(norm) or norm <= 1e-15:
        raise ValueError("向量长度为零或非有限值")
    return vector / norm


@dataclass
class Camera3D:
    """测试面与离屏数学 3D 面使用的确定性相机。"""

    position: Tuple[float, float, float] = (1.4, -2.6, 1.3)
    focal_point: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    up: Tuple[float, float, float] = (0.0, 0.0, 1.0)
    fov_deg: float = 40.0
    projection: str = "perspective"
    ortho_scale: float = 1.9

    def basis(self) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        position = np.asarray(self.position, dtype=np.float64)
        focal = np.asarray(self.focal_point, dtype=np.float64)
        up = np.asarray(self.up, dtype=np.float64)
        forward = _normalize(focal - position)
        right = np.cross(forward, up)
        if float(np.linalg.norm(right)) <= 1e-12:
            # up 与视线平行时退回一个稳定的备用上方向。
            fallback_up = np.array([0.0, 1.0, 0.0]) if abs(forward[1]) < 0.9 else np.array([1.0, 0.0, 0.0])
            right = np.cross(forward, fallback_up)
        right = _normalize(right)
        true_up = _normalize(np.cross(right, forward))
        return position, forward, right, true_up

    def project(
        self, world_xyz: Tuple[float, float, float], width: float, height: float
    ) -> Optional[Tuple[float, float]]:
        if width <= 0.0 or height <= 0.0:
            return None
        point = np.asarray(world_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            return None
        try:
            position, forward, right, up = self.basis()
        except ValueError:
            return None
        delta = point - position
        x_cam = float(np.dot(delta, right))
        y_cam = float(np.dot(delta, up))
        z_cam = float(np.dot(delta, forward))
        if self.projection == "orthographic":
            if self.ortho_scale <= 0.0:
                return None
            pixels_per_unit = height / self.ortho_scale
            sx = width / 2.0 + pixels_per_unit * x_cam
            sy = height / 2.0 - pixels_per_unit * y_cam
        else:
            if z_cam <= 1e-9:
                return None
            half_fov = math.radians(float(self.fov_deg)) / 2.0
            if half_fov <= 0.0 or half_fov >= math.pi / 2.0:
                return None
            focal_px = (height / 2.0) / math.tan(half_fov)
            sx = width / 2.0 + focal_px * x_cam / z_cam
            sy = height / 2.0 - focal_px * y_cam / z_cam
        if not (math.isfinite(sx) and math.isfinite(sy)):
            return None
        return float(sx), float(sy)

    def unproject_ray(
        self, viewport_xy: Tuple[float, float], width: float, height: float
    ) -> Tuple[Tuple[float, float, float], Tuple[float, float, float]]:
        if width <= 0.0 or height <= 0.0:
            raise ValueError("视口尺寸必须为正")
        position, forward, right, up = self.basis()
        vx, vy = float(viewport_xy[0]), float(viewport_xy[1])
        if self.projection == "orthographic":
            if self.ortho_scale <= 0.0:
                raise ValueError("正交投影比例必须为正")
            pixels_per_unit = height / self.ortho_scale
            origin = (
                position
                + right * ((vx - width / 2.0) / pixels_per_unit)
                + up * (-(vy - height / 2.0) / pixels_per_unit)
            )
            direction = forward
        else:
            half_fov = math.radians(float(self.fov_deg)) / 2.0
            focal_px = (height / 2.0) / math.tan(half_fov)
            x_dir = (vx - width / 2.0) / focal_px
            y_dir = -(vy - height / 2.0) / focal_px
            origin = position
            direction = _normalize(x_dir * right + y_dir * up + forward)
        return (
            tuple(float(v) for v in origin),
            tuple(float(v) for v in direction),
        )


def sample_display_profile(
    geometry: Any, view_id: str, ray: RaySegment3D, *, samples: int, scope: str
) -> RayProfile3D:
    """正式视图和离屏面都只持有当前显示体，不能将其标为页面或源原值。"""
    try:
        data_scope = DataScope(scope)
    except ValueError:
        raise ContractError(ErrorCode.INVALID_PARAMS, f"未知数据口径：{scope!r}") from None
    if data_scope is not DataScope.DISPLAYED_CURRENT:
        raise ContractError(
            ErrorCode.INPUT_UNAVAILABLE,
            f"当前画布只支持 displayed_current 射线采样，无法提供 {data_scope.value}。",
            details={"view_id": view_id, "scope": data_scope.value},
        )
    world, voxel, data, intensity = geometry.sample_along_ray(ray, samples=samples)
    return RayProfile3D(
        view_id=view_id,
        sample_count=int(intensity.shape[0]),
        world_xyz=world,
        voxel_ijk=voxel,
        data_xyz=data,
        intensity=intensity,
        scope=data_scope,
        frame_index=getattr(geometry, "frame_index", None),
        time_interval=getattr(geometry, "time_interval", None),
    )


def _lerp(a: np.ndarray, b: np.ndarray, weight: np.ndarray) -> np.ndarray:
    # 在体素中心，零权重的缺测邻点不能污染当前点。中间位置不跨越缺口插值。
    return np.where(weight == 0., a, np.where(weight == 1., b, a * (1. - weight) + b * weight))


def trilinear_sample(volume: np.ndarray, voxel_ijk: np.ndarray) -> np.ndarray:
    """在体数据上按连续体素坐标做三线性插值，返回一维 float64 数组。"""
    data = np.asarray(volume, dtype=np.float64)
    coords = np.asarray(voxel_ijk, dtype=np.float64)
    if coords.ndim != 2 or coords.shape[1] != 3:
        raise ValueError("体素坐标形状必须为 (N, 3)")
    if coords.shape[0] == 0:
        return np.zeros((0,), dtype=np.float64)
    if data.ndim != 3:
        raise ValueError("体数据必须是三维数组")
    shape = np.asarray(data.shape, dtype=np.int64)
    upper = np.maximum(shape - 1, 0).astype(np.float64)
    clipped = np.clip(coords, 0.0, upper)
    lower_idx = np.floor(clipped).astype(np.int64)
    upper_idx = np.minimum(lower_idx + 1, np.maximum(shape - 1, 0))
    frac = clipped - lower_idx.astype(np.float64)
    tx = frac[:, 0]
    ty = frac[:, 1]
    tz = frac[:, 2]
    x0, y0, z0 = lower_idx[:, 0], lower_idx[:, 1], lower_idx[:, 2]
    x1, y1, z1 = upper_idx[:, 0], upper_idx[:, 1], upper_idx[:, 2]
    c000 = data[x0, y0, z0]
    c100 = data[x1, y0, z0]
    c010 = data[x0, y1, z0]
    c110 = data[x1, y1, z0]
    c001 = data[x0, y0, z1]
    c101 = data[x1, y0, z1]
    c011 = data[x0, y1, z1]
    c111 = data[x1, y1, z1]
    c00 = _lerp(c000, c100, tx)
    c10 = _lerp(c010, c110, tx)
    c01 = _lerp(c001, c101, tx)
    c11 = _lerp(c011, c111, tx)
    c0 = _lerp(c00, c10, ty)
    c1 = _lerp(c01, c11, ty)
    return np.ascontiguousarray(_lerp(c0, c1, tz), dtype=np.float64)


def _display_volume(array: np.ndarray, mask: Optional[np.ndarray]) -> np.ndarray:
    """单帧保留缺口，多帧只累加对应帧的有效体素，整段无样本时仍为缺测。"""
    valid = np.isfinite(array)
    if mask is not None:
        valid &= mask
    if array.ndim == 4:
        volume = np.sum(array, axis=3, where=valid, dtype=np.float64)
        volume[~np.any(valid, axis=3)] = np.nan
    else:
        volume = np.ascontiguousarray(array, dtype=np.float64)
        if not valid.all():
            volume = np.where(valid, volume, np.nan)
    return np.ascontiguousarray(volume)


class VolumeGeometry:
    """一个 3D 视图的纯数学体几何与显示口径状态。"""

    def __init__(
        self,
        *,
        viewport_size: Tuple[float, float] = (800.0, 600.0),
        camera: Optional[Camera3D] = None,
    ) -> None:
        self.camera = camera or Camera3D()
        # 插件 API 使用居中的单位立方体，VTK 相机则工作在有间距和偏移的网格中。
        self.render_camera: Optional[Camera3D] = None
        self.render_center = np.zeros(3)
        self.render_span = np.ones(3)
        self._viewport_size = (800.0, 600.0)
        self.set_viewport_size(*viewport_size)
        self.volume: Optional[np.ndarray] = None
        self.axes_values: Optional[Tuple[np.ndarray, np.ndarray, np.ndarray]] = None
        self.shape: Optional[Tuple[int, int, int]] = None
        self.original_shape: Optional[Tuple[int, ...]] = None
        self.display_scope: str = "static_3d"
        self.effective_scope: str = "static_3d"
        self.frame_index: Optional[int] = None
        self.time_interval: Optional[Tuple[float, float]] = None
        self.snapshot: Any = None

    # ---- 视口与相机 ---------------------------------------------------
    def set_viewport_size(self, width: float, height: float) -> None:
        width = float(width)
        height = float(height)
        if not (math.isfinite(width) and math.isfinite(height)) or width <= 0.0 or height <= 0.0:
            raise ValueError("视口尺寸必须为正的有限值")
        self._viewport_size = (width, height)

    @property
    def viewport_size(self) -> Tuple[float, float]:
        return self._viewport_size

    def set_camera(self, camera: Camera3D) -> None:
        self.camera = camera

    # ---- 体数据装载与显示口径 ----------------------------------------
    def set_volume(
        self,
        snapshot: Any,
        *,
        display_scope: str = "static_3d",
        frame_index: Optional[int] = None,
        time_interval: Optional[Tuple[float, float]] = None,
    ) -> None:
        if display_scope not in ("single_frame", "time_interval_sum", "static_3d"):
            raise ValueError(f"未知的 3D 显示口径：{display_scope!r}")
        kind = getattr(snapshot, "kind", None)
        array = np.asarray(snapshot.array)
        if (kind, array.ndim) not in ((DataKind.VOLUME_3D, 3), (DataKind.VOLUME_4D, 4)):
            raise ValueError("3D 几何需要 VOLUME_3D 或 VOLUME_4D 快照")
        order = (getattr(snapshot, "metadata", None) or {}).get("array_axis_order")
        if order is not None and (
            not isinstance(order, (tuple, list))
            or any(type(i) is not int for i in order)
            or tuple(order) != tuple(range(array.ndim))
        ):
            raise ValueError("体数据必须按轴顺序排列，扫描轴在最后一维")
        valid = getattr(snapshot, "mask", None)
        if valid is not None:
            valid = np.asarray(valid, dtype=bool)
            if valid.shape != array.shape:
                raise ValueError("体数据掩膜形状必须与数组一致")
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 3:
            raise ValueError("三维快照需要 x / y / E 三条轴")
        axis_values = tuple(
            np.asarray(axes[index].values, dtype=np.float64).reshape(-1) for index in range(3)
        )
        nx, ny, ne = int(array.shape[0]), int(array.shape[1]), int(array.shape[2])
        if not array.size or tuple(axis.size for axis in axis_values) != (nx, ny, ne):
            raise ValueError("轴值长度必须与体数据形状 (nx, ny, nE) 一致")
        if not all(np.isfinite(axis).all() for axis in axis_values):
            raise ValueError("体数据坐标必须为有限值")

        resolved_scope = "static_3d"
        resolved_frame: Optional[int] = None
        resolved_interval: Optional[Tuple[float, float]] = None
        if array.ndim == 3:
            if display_scope != "static_3d":
                raise ValueError("三维体数据只支持 static_3d 显示口径")
            # 数据服务可能已从扫描源提取一帧或合成区间，回执必须保留该来源。
            resolved_frame = getattr(snapshot, "frame_index", None)
            resolved_interval = getattr(snapshot, "time_interval", None)
            if ((frame_index is not None and frame_index != resolved_frame)
                    or (time_interval is not None and time_interval != resolved_interval)):
                raise ValueError("三维快照已确定帧或区间，无法从当前体重新选帧")
            volume = _display_volume(array, valid)
        else:
            scan = getattr(snapshot, "scan", None)
            frame_count = int(array.shape[3])
            if scan is not None and getattr(scan, "values", None) is not None:
                scan_values = np.asarray(scan.values, dtype=np.float64).reshape(-1)
                if scan_values.size != frame_count:
                    raise ValueError("扫描轴值长度必须与帧数一致")
                if not np.isfinite(scan_values).all():
                    raise ValueError("扫描轴值必须为有限值")
            else:
                scan_values = np.arange(frame_count, dtype=np.float64)

            if frame_index is not None and time_interval is not None:
                raise ValueError("不能同时指定单帧和时间区间")
            if display_scope == "single_frame" and frame_index is None:
                raise ValueError("single_frame 口径需要 frame_index")
            if display_scope == "time_interval_sum" and time_interval is None:
                raise ValueError("time_interval_sum 口径需要 (lo, hi) 时间区间")
            if frame_index is not None:
                if isinstance(frame_index, bool) or not isinstance(frame_index, (int, np.integer)):
                    raise ValueError("frame_index 必须是整数")
                index = int(frame_index)
                if index < 0 or index >= frame_count:
                    raise ValueError("frame_index 超出帧范围")
                volume = _display_volume(array[..., index], None if valid is None else valid[..., index])
                resolved_scope = "single_frame"
                resolved_frame = index
            elif time_interval is not None:
                if len(time_interval) != 2:
                    raise ValueError("time_interval_sum 口径需要 (lo, hi) 时间区间")
                low, high = float(time_interval[0]), float(time_interval[1])
                if not (math.isfinite(low) and math.isfinite(high)) or low > high:
                    raise ValueError("时间区间必须满足 lo <= hi")
                frames = (scan_values >= low) & (scan_values <= high)
                if not bool(frames.any()):
                    raise ValueError("时间区间不包含任何扫描帧")
                volume = _display_volume(array[..., frames], None if valid is None else valid[..., frames])
                resolved_scope = "time_interval_sum"
                resolved_interval = (low, high)
            else:
                volume = _display_volume(array, valid)

        self.volume = volume
        self.axes_values = axis_values
        self.shape = (int(volume.shape[0]), int(volume.shape[1]), int(volume.shape[2]))
        self.original_shape = tuple(int(size) for size in array.shape)
        self.snapshot = snapshot
        self.display_scope = display_scope
        self.effective_scope = resolved_scope
        self.frame_index = resolved_frame
        self.time_interval = resolved_interval

    def volume_bounds_data(
        self,
    ) -> Optional[Tuple[Tuple[float, float], Tuple[float, float], Tuple[float, float]]]:
        if self.axes_values is None:
            return None
        return tuple(
            (float(np.min(values)), float(np.max(values))) for values in self.axes_values
        )  # type: ignore[return-value]

    def plane_boundary(self, origin, normal) -> np.ndarray:
        """物理坐标平面与数据盒的有序交点，映射到与拾取射线相同的单位立方体。"""
        bounds = self.volume_bounds_data()
        if bounds is None:
            return np.empty((0, 3))
        center = np.asarray(origin, dtype=float)
        direction = _normalize(np.asarray(normal, dtype=float))
        vertices = []
        # 每次固定两轴端点，求平面在第三轴上的截距，去掉经过顶点时的重复解。
        for axis in range(3):
            if abs(direction[axis]) <= 1e-14:
                continue
            other = [i for i in range(3) if i != axis]
            for pair in product(*(bounds[i] for i in other)):
                point = center.copy()
                point[other] = pair
                point[axis] -= np.dot(direction, point - center) / direction[axis]
                world = self.map_data_to_world(tuple(point))
                if world is not None and not any(np.allclose(world, v, atol=1e-10, rtol=0) for v in vertices):
                    vertices.append(world)
        if len(vertices) < 3:
            return np.empty((0, 3))
        world = np.asarray(vertices)
        # 略去法向分量最大的轴，沿截面边缘排序。降序坐标轴也按映射后的位置处理。
        projected = np.delete(world, np.argmax(np.abs(direction)), axis=1)
        u, v = (projected - projected.mean(axis=0)).T
        return world[np.argsort(np.arctan2(v, u))]

    @property
    def energy_values(self) -> Optional[np.ndarray]:
        return None if self.axes_values is None else self.axes_values[2]

    # ---- 坐标变换 -----------------------------------------------------
    def map_world_to_voxel(
        self, world_xyz: Tuple[float, float, float]
    ) -> Tuple[float, float, float]:
        if self.shape is None:
            raise ValueError("未设置三维体数据")
        point = np.asarray(world_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            raise ValueError("世界坐标必须是三个有限数")
        fractions = point - _WORLD_MIN  # +0.5
        result = []
        for axis, fraction in enumerate(fractions):
            size = int(self.shape[axis])
            if size <= 1:
                result.append(0.0)
            else:
                result.append(float(fraction) * float(size - 1))
        return tuple(result)  # type: ignore[return-value]

    def map_voxel_to_world(
        self, voxel_ijk: Tuple[float, float, float]
    ) -> Tuple[float, float, float]:
        if self.shape is None:
            raise ValueError("未设置三维体数据")
        coords = np.asarray(voxel_ijk, dtype=np.float64)
        if coords.shape != (3,) or not np.all(np.isfinite(coords)):
            raise ValueError("体素坐标必须是三个有限数")
        result = []
        for axis, coordinate in enumerate(coords):
            size = int(self.shape[axis])
            fraction = 0.5 if size <= 1 else float(coordinate) / float(size - 1)
            result.append(fraction - 0.5)
        return tuple(result)  # type: ignore[return-value]

    def map_world_to_data(
        self, world_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        if self.axes_values is None:
            return None
        point = np.asarray(world_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            return None
        fractions = point - _WORLD_MIN
        if np.any(fractions < -1e-9) or np.any(fractions > 1.0 + 1e-9):
            return None
        clipped = np.clip(fractions, 0.0, 1.0)
        return tuple(
            axis_value_from_fraction(self.axes_values[axis], float(clipped[axis]))
            for axis in range(3)
        )  # type: ignore[return-value]

    def map_world_to_data_unbounded(
        self, world_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        """允许域外线性外推的世界坐标 → 物理数据坐标（用于无界 3D 交互盒）。"""
        if self.axes_values is None:
            return None
        point = np.asarray(world_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            return None
        fractions = point - _WORLD_MIN
        return tuple(
            axis_value_from_fraction(self.axes_values[axis], float(fractions[axis]))
            for axis in range(3)
        )  # type: ignore[return-value]

    def map_data_to_world(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        if self.axes_values is None:
            return None
        point = np.asarray(data_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            return None
        world = []
        for axis in range(3):
            values = self.axes_values[axis]
            low = float(np.min(values))
            high = float(np.max(values))
            tolerance = max(1e-12, 1e-9 * max(abs(low), abs(high), 1.0))
            if float(point[axis]) < low - tolerance or float(point[axis]) > high + tolerance:
                return None
            fraction = axis_fraction_from_value(values, float(point[axis]))
            world.append(fraction - 0.5)
        return tuple(world)  # type: ignore[return-value]

    def map_data_to_world_unbounded(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        """允许域外线性外推的物理数据坐标 → 世界坐标（用于无界 3D 叠加层绘制与拾取）。"""
        if self.axes_values is None:
            return None
        point = np.asarray(data_xyz, dtype=np.float64)
        if point.shape != (3,) or not np.all(np.isfinite(point)):
            return None
        world = [
            axis_fraction_from_value(self.axes_values[axis], float(point[axis])) - 0.5
            for axis in range(3)
        ]
        if not all(math.isfinite(v) for v in world):
            return None
        return tuple(float(v) for v in world)  # type: ignore[return-value]

    def map_voxel_to_data(
        self, voxel_ijk: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        return self.map_world_to_data(self.map_voxel_to_world(voxel_ijk))

    def map_data_to_voxel(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float, float]]:
        world = self.map_data_to_world(data_xyz)
        return None if world is None else self.map_world_to_voxel(world)

    def set_render_domain(self, bounds, spacing) -> None:
        limits = np.asarray(bounds, dtype=np.float64).reshape(3, 2)
        step = np.asarray(spacing, dtype=np.float64)
        span = (limits[:, 1] - limits[:, 0]) * step
        self.render_center = limits.mean(axis=1) * step
        self.render_span = np.where(span > 0, span, step)

    def _projection_frame(self):
        if self.render_camera is not None:
            return self.render_camera, self.render_center, self.render_span
        # 离屏相机原点和距离沿用单位盒，仅按相同倍数缩小三个方向。
        return self.camera, 0.0, self.render_span / self.render_span.max()

    def map_world_to_display(
        self, world_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        width, height = self._viewport_size
        camera, center, scale = self._projection_frame()
        return camera.project(center + np.asarray(world_xyz) * scale, width, height)

    def map_data_to_display(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        world = self.map_data_to_world(data_xyz)
        if world is None:
            return None
        return self.map_world_to_display(world)

    def map_data_to_display_unbounded(
        self, data_xyz: Tuple[float, float, float]
    ) -> Optional[Tuple[float, float]]:
        world = self.map_data_to_world_unbounded(data_xyz)
        if world is None:
            return None
        return self.map_world_to_display(world)

    def data_depth_from_camera(self, data_xyz: Tuple[float, float, float]) -> Optional[float]:
        """返回物理点沿相机前向轴的深度（越小离镜头越近，用于 3D 重叠手柄择优）。"""
        world = self.map_data_to_world_unbounded(data_xyz)
        if world is None:
            return None
        try:
            camera, center, scale = self._projection_frame()
            position, forward, _right, _up = camera.basis()
            render_point = center + np.asarray(world, dtype=np.float64) * scale
            depth = float(np.dot(render_point - position, forward))
            return depth if math.isfinite(depth) else None
        except Exception:
            return None

    # ---- 射线与采样 ---------------------------------------------------
    def box_intersection(
        self, origin_world: Any, direction_world: Any
    ) -> Optional[Tuple[float, float]]:
        """射线与 [-0.5, 0.5]³ 包围盒求交，返回 (t_entry, t_exit)。"""
        origin = np.asarray(origin_world, dtype=np.float64)
        direction = np.asarray(direction_world, dtype=np.float64)
        if origin.shape != (3,) or direction.shape != (3,):
            raise ValueError("射线起点与方向必须是三维向量")
        if not (np.all(np.isfinite(origin)) and np.all(np.isfinite(direction))):
            raise ValueError("射线坐标必须是有限值")
        norm = float(np.linalg.norm(direction))
        if norm <= 1e-15:
            raise ValueError("射线方向长度为零")
        direction = direction / norm
        t_min = -math.inf
        t_max = math.inf
        for axis in range(3):
            origin_axis = float(origin[axis])
            dir_axis = float(direction[axis])
            if abs(dir_axis) <= 1e-15:
                if origin_axis < _WORLD_MIN or origin_axis > _WORLD_MAX:
                    return None
                continue
            t1 = (_WORLD_MIN - origin_axis) / dir_axis
            t2 = (_WORLD_MAX - origin_axis) / dir_axis
            near = min(t1, t2)
            far = max(t1, t2)
            t_min = max(t_min, near)
            t_max = min(t_max, far)
            if t_min > t_max:
                return None
        start = max(t_min, 0.0)
        if t_max < start:
            return None
        return float(start), float(t_max)

    def pick_ray(self, viewport_xy: Tuple[float, float]) -> RaySegment3D:
        width, height = self._viewport_size
        camera, center, scale = self._projection_frame()
        origin, direction = camera.unproject_ray(viewport_xy, width, height)
        origin = tuple((np.asarray(origin) - center) / scale)
        direction = tuple(_normalize(np.asarray(direction) / scale))
        if self.volume is None:
            return RaySegment3D(origin_world=origin, direction_world=direction)
        hit = self.box_intersection(origin, direction)
        if hit is None:
            return RaySegment3D(origin_world=origin, direction_world=direction)
        t_entry, t_exit = hit
        origin_arr = np.asarray(origin, dtype=np.float64)
        dir_arr = np.asarray(direction, dtype=np.float64)
        entry_world_arr = origin_arr + t_entry * dir_arr
        exit_world_arr = origin_arr + t_exit * dir_arr
        entry_world = tuple(float(v) for v in entry_world_arr)
        exit_world = tuple(float(v) for v in exit_world_arr)
        entry_voxel = self.map_world_to_voxel(entry_world)
        exit_voxel = self.map_world_to_voxel(exit_world)
        entry_data = self.map_world_to_data(entry_world)
        exit_data = self.map_world_to_data(exit_world)
        return RaySegment3D(
            origin_world=origin,
            direction_world=direction,
            entry_world=entry_world,
            exit_world=exit_world,
            entry_voxel=entry_voxel,
            exit_voxel=exit_voxel,
            entry_data=entry_data,
            exit_data=exit_data,
        )

    def sample_along_ray(
        self, ray: RaySegment3D, *, samples: int = 256
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        if self.volume is None or self.axes_values is None:
            raise ValueError("未设置三维体数据")
        if isinstance(samples, bool) or not isinstance(samples, (int, np.integer)) or int(samples) <= 0:
            raise ValueError("samples 必须是正整数")
        count = int(samples)
        origin = np.asarray(ray.origin_world, dtype=np.float64)
        direction = np.asarray(ray.direction_world, dtype=np.float64)
        norm = float(np.linalg.norm(direction))
        if norm <= 1e-15:
            raise ValueError("射线方向长度为零")
        direction = direction / norm
        t_entry: Optional[float]
        t_exit: Optional[float]
        if ray.entry_world is not None and ray.exit_world is not None:
            entry = np.asarray(ray.entry_world, dtype=np.float64)
            exit_point = np.asarray(ray.exit_world, dtype=np.float64)
            t_entry = float(np.dot(entry - origin, direction))
            t_exit = float(np.dot(exit_point - origin, direction))
            if t_exit < t_entry:
                t_entry, t_exit = t_exit, t_entry
        else:
            hit = self.box_intersection(origin, direction)
            if hit is None:
                empty3 = np.zeros((0, 3), dtype=np.float64)
                empty1 = np.zeros((0,), dtype=np.float64)
                return empty3, empty3.copy(), empty3.copy(), empty1
            t_entry, t_exit = hit
        t_values = np.linspace(float(t_entry), float(t_exit), count, dtype=np.float64)
        world = origin[None, :] + t_values[:, None] * direction[None, :]
        voxel = np.empty((count, 3), dtype=np.float64)
        for index in range(count):
            voxel[index] = self.map_world_to_voxel(
                (float(world[index, 0]), float(world[index, 1]), float(world[index, 2]))
            )
        data = np.empty((count, 3), dtype=np.float64)
        for index in range(count):
            fraction = np.clip(world[index] - _WORLD_MIN, 0.0, 1.0)
            for axis in range(3):
                data[index, axis] = axis_value_from_fraction(
                    self.axes_values[axis], float(fraction[axis])
                )
        intensity = trilinear_sample(self.volume, voxel)
        return (
            np.ascontiguousarray(world, dtype=np.float64),
            np.ascontiguousarray(voxel, dtype=np.float64),
            np.ascontiguousarray(data, dtype=np.float64),
            np.ascontiguousarray(intensity, dtype=np.float64),
        )


__all__ = [
    "Camera3D",
    "VolumeGeometry",
    "sample_display_profile",
    "trilinear_sample",
]
