# -*- coding: utf-8 -*-
"""三维入场叠加层：把插件交回的纯数据点集画成体素方块或点精灵。

宿主独占这一层：插件只给位置、标量、不透明度、尺寸与形状，场景对象、配色与
actor 生命周期都在这里。叠加层按命名槽登记，不参与相机取景
（`reset_camera=False`）——粒子出发的散开范围比数据体大得多，参与取景会把
视角拉远。默认槽用于入场、单向过渡与吸回，第二槽用于双向过渡的退场粒子。

每帧只更新顶点与颜色：网格按本次入场的粒子总数建一次，之后在场粒子变少（落位
淡出）时只改写缓冲里还活着的那一段，已经淡出的粒子折叠成一个不可见的点，不再
逐帧重建网格和 actor——粒子开始落位后每帧在场数都在变，逐帧重建会让揭示窗口
里的每一帧都多花几十毫秒。
"""
from __future__ import annotations

from typing import Dict, Optional

import numpy as np
import pyvista as pv
from matplotlib import colormaps
from matplotlib.colors import to_rgba

from bandscope.rendering.color_mapping import LeveledColormap

#: 叠加层 actor 的默认槽：入场、单向过渡与吸回粒子。
OVERLAY_NAME = "volume_intro_overlay"

#: 双向过渡里退场粒子的第二槽：与默认槽同画布共存，互不覆盖。
EXIT_OVERLAY_NAME = "volume_exit_overlay"

#: 点数据的颜色数组名；以 `_rgba` 结尾，PyVista 会按 RGBA 解释。
COLOR_ARRAY = "intro_rgba"

#: 超过这个点数就不再逐个画立方体：面片数是点数的六倍，点精灵更稳。
MAX_CUBE_POINTS = 60000

#: 读不到相机时点精灵的像素大小（再乘插件给的尺寸倍数）。
BASE_POINT_PIXELS = 6.0

#: 点精灵的像素大小下限：再小就看不见粒子在动。
MIN_POINT_PIXELS = 2.0

#: 立方体用的环境光 / 漫反射 / 高光。体渲染本身不受光，粒子落位后要接成同一个
#: 体素，所以光照压得很弱：背光面也保留 85% 的颜色，只留一点明暗维持立体感。
CUBE_AMBIENT = 0.85
CUBE_DIFFUSE = 0.3
CUBE_SPECULAR = 0.0

#: 单位立方体：顶点与六个四边面，入场期间只按边长缩放、不旋转。
_UNIT_CUBE = pv.Cube(center=(0.0, 0.0, 0.0), x_length=1.0, y_length=1.0, z_length=1.0)
_CUBE_VERTS = np.ascontiguousarray(_UNIT_CUBE.points, dtype=np.float32)
_CUBE_QUADS = np.ascontiguousarray(
    _UNIT_CUBE.faces.reshape(-1, 5)[:, 1:], dtype=np.int64
)
_CUBE_VERTEX_COUNT = int(_CUBE_VERTS.shape[0])


def intro_rgba(scalars, cmap, level_info) -> np.ndarray:
    """显示位置（0~1）→ RGBA，与体渲染同一条色带。

    输入已经是套过 Gamma 的显示位置，所以这里用 `gamma_power=1.0` 的色带，只做
    色带区间映射；与体渲染的取色逐点一致。
    """
    palette = colormaps.get_cmap(cmap) if isinstance(cmap, str) else cmap
    palette = LeveledColormap(palette, dict(level_info, gamma_power=1.0))
    values = np.clip(np.asarray(scalars, dtype=np.float64).reshape(-1), 0.0, 1.0)
    return np.ascontiguousarray(palette(values), dtype=np.float32)


def voxel_pixel_size(plotter, voxel_size) -> Optional[float]:
    """一个体素在屏幕上的像素边长；读不到相机或窗口尺寸时返回 None。

    点精灵没有世界尺寸，只能按相机换算成像素，粒子落位后才能和体素一样大。
    """
    try:
        camera = plotter.camera
        height = float(plotter.window_size[1])
        edge = float(voxel_size)
        if height <= 0.0 or edge <= 0.0:
            return None
        if bool(camera.parallel_projection):
            scale = float(camera.parallel_scale)
            return edge * height / (2.0 * scale) if scale > 0.0 else None
        distance = float(
            np.linalg.norm(
                np.asarray(camera.position, dtype=np.float64)
                - np.asarray(camera.focal_point, dtype=np.float64)
            )
        )
        angle = float(camera.view_angle)
        if distance <= 0.0 or angle <= 0.0:
            return None
        return edge * height / (2.0 * distance * float(np.tan(np.radians(angle) / 2.0)))
    except Exception:
        return None


def cube_faces(count: int) -> np.ndarray:
    """`count` 个立方体的面片连接表（每个立方体六个四边面）。"""
    offsets = (np.arange(int(count), dtype=np.int64) * _CUBE_VERTEX_COUNT)[:, None, None]
    quads = (_CUBE_QUADS[None, :, :] + offsets).reshape(-1, 4)
    faces = np.empty((quads.shape[0], 5), dtype=np.int64)
    faces[:, 0] = 4
    faces[:, 1:] = quads
    return faces


def particle_cloud_positions(cloud, progress=None) -> np.ndarray:
    """ParticleCloud3D 的粒子位置；给出 progress 时从 positions 线性插值到 landing。"""
    positions = np.ascontiguousarray(getattr(cloud, "positions", None), dtype=np.float32)
    if positions.ndim != 2 or positions.shape[1] != 3:
        raise ValueError("ParticleCloud3D 需要 (N, 3) 的 positions。")
    landing = getattr(cloud, "landing", None)
    if landing is not None:
        target = np.ascontiguousarray(landing, dtype=np.float32)
        if target.shape != positions.shape:
            raise ValueError("ParticleCloud3D 的 landing 必须与 positions 同形。")
        if progress is not None:
            amount = float(progress)
            if not np.isfinite(amount):
                raise ValueError("progress 必须是有限值。")
            positions = positions + np.float32(amount) * (target - positions)
    return np.ascontiguousarray(positions, dtype=np.float32)


def particle_cloud_rgba(cloud, *, cmap="magma", level_info=None) -> np.ndarray:
    """ParticleCloud3D -> RGBA（逐体素 alpha 揭示通道）。

    ``scalars`` 视为 0~1 显示位置，与体渲染走同一条色带；缺省时取 ``style.color``。
    逐粒子透明度取 ``cloud.alpha``（缺省全 1），再乘 ``style.alpha``。
    """
    positions = np.ascontiguousarray(getattr(cloud, "positions", None), dtype=np.float32)
    if positions.ndim != 2 or positions.shape[1] != 3:
        raise ValueError("ParticleCloud3D 需要 (N, 3) 的 positions。")
    count = int(positions.shape[0])
    if count == 0:
        return np.zeros((0, 4), dtype=np.float32)
    style = getattr(cloud, "style", None)
    style_alpha = float(getattr(style, "alpha", 1.0) if style is not None else 1.0)
    scalars = getattr(cloud, "scalars", None)
    if scalars is not None:
        scalar_array = np.asarray(scalars, dtype=np.float64).reshape(-1)
        if scalar_array.shape[0] != count:
            raise ValueError("ParticleCloud3D 的 scalars 数量必须与 positions 一致。")
        info = {"gamma_power": 1.0, "colormap_start": 0.0, "colormap_end": 1.0}
        if level_info is not None:
            info["colormap_start"] = float(level_info.get("colormap_start", 0.0))
            info["colormap_end"] = float(level_info.get("colormap_end", 1.0))
        rgba = np.asarray(intro_rgba(scalar_array, cmap, info), dtype=np.float64)
    else:
        color = getattr(style, "color", "#ff8a00") if style is not None else "#ff8a00"
        base = np.asarray(to_rgba(color), dtype=np.float64)
        rgba = np.tile(base, (count, 1))
    alpha_channel = np.ones((count,), dtype=np.float64)
    raw_alpha = getattr(cloud, "alpha", None)
    if raw_alpha is not None:
        alpha_array = np.asarray(raw_alpha, dtype=np.float64).reshape(-1)
        if alpha_array.shape[0] != count:
            raise ValueError("ParticleCloud3D 的 alpha 数量必须与 positions 一致。")
        alpha_channel = np.clip(alpha_array, 0.0, 1.0)
    rgba[:, 3] = np.clip(rgba[:, 3] * alpha_channel * style_alpha, 0.0, 1.0)
    return np.ascontiguousarray(rgba, dtype=np.float32)

class VolumeIntroOverlay:
    """绑定到一个 plotter 的入场叠加层，可同时管理多个命名槽。

    默认槽 :data:`OVERLAY_NAME` 用于入场、单向过渡与吸回粒子；双向过渡的退场粒子
    画在 :data:`EXIT_OVERLAY_NAME` 槽里，两套粒子同画布共存、互不覆盖。每个槽有
    自己的网格与 actor，``clear()`` 不给 ``name`` 时清掉这个叠加层关联的全部 actor。
    """

    def __init__(self, plotter, *, base_size: float = 1.0):
        self.plotter = plotter
        self.base_size = float(base_size) if float(base_size) > 0.0 else 1.0
        self.active = False
        #: 键是 ``(槽名, 形状)``：退场与吸回粒子各用一套网格，互不覆盖。
        self._meshes: Dict[tuple, pv.PolyData] = {}
        self._actors: Dict[tuple, object] = {}
        #: 每种形状的容量（粒子数）与复用的顶点、颜色缓冲。
        self._capacity: Dict[tuple, int] = {}
        self._vertices: Dict[tuple, np.ndarray] = {}
        self._colors: Dict[tuple, np.ndarray] = {}

    # ------------------------------------------------------------------ 绘制
    def show(
        self,
        positions,
        rgba,
        *,
        opacity: float = 1.0,
        size: float = 1.0,
        shape: str = "cube",
        render: bool = True,
        total: Optional[int] = None,
        name: str = OVERLAY_NAME,
    ) -> None:
        """画一帧。点集非法时抛 `ValueError`，由宿主结束本次入场。

        `total` 是本次入场的粒子总数：形状与网格容量按它决定，在场粒子变少时不再
        重建网格，也不会因为在场数跌破立方体上限而中途从点精灵翻成立方体。
        `name` 选择命名槽：不同槽的粒子同画布共存，互不覆盖。
        """
        slot = str(name or OVERLAY_NAME)
        points = np.ascontiguousarray(positions, dtype=np.float32)
        colors = np.ascontiguousarray(rgba, dtype=np.float32)
        if points.ndim != 2 or points.shape[1] != 3 or points.shape[0] == 0:
            raise ValueError("叠加层需要 (N, 3) 的点集。")
        if colors.ndim != 2 or colors.shape[0] != points.shape[0]:
            raise ValueError("叠加层颜色数量与点数不一致。")
        count = int(points.shape[0])
        capacity = max(count, int(total) if total else count)
        use_cubes = str(shape) == "cube" and capacity <= MAX_CUBE_POINTS
        key = (slot, "cube" if use_cubes else "point")
        mesh = self._mesh_for(slot, key[1], capacity)
        self._fill(slot, key[1], points, colors, float(size))
        mesh.points = self._vertices[key]
        mesh.point_data[COLOR_ARRAY] = self._colors[key]
        mesh.Modified()
        actor = self._actor_for(slot, key[1], mesh, opacity, size)
        try:
            actor.GetProperty().SetOpacity(float(opacity))
            if not use_cubes:
                actor.GetProperty().SetPointSize(self._point_pixels(float(size)))
        except Exception:
            pass
        self.active = True
        if render:
            self.plotter.render()

    def clear(self, *, render: bool = False, name: Optional[str] = None) -> None:
        """清掉叠加层的 actor 与缓冲。

        不给 ``name`` 时清掉这个叠加层关联的**全部**命名槽；给出时只清那一槽，
        双向过渡可以在一侧先完成时单独收掉该侧粒子。
        """
        slots = list({slot for slot, _shape in self._actors})
        slots += [slot for slot, _shape in self._meshes if slot not in slots]
        if name is not None:
            slots = [slot for slot in slots if slot == str(name)]
        for slot in slots:
            try:
                self.plotter.remove_actor(slot, render=False)
            except Exception:
                pass
        keep = None if name is None else str(name)
        def drop(mapping: Dict[tuple, object]) -> None:
            for key in [key for key in mapping if key[0] == keep or keep is None]:
                mapping.pop(key, None)
        drop(self._meshes)
        drop(self._actors)
        drop(self._capacity)
        drop(self._vertices)
        drop(self._colors)
        self.active = bool(self._actors)
        if render:
            self.plotter.render()

    # ------------------------------------------------------------------ 粒子云叠加层
    def show_particle_cloud(
        self,
        cloud,
        *,
        render: bool = True,
        progress: Optional[float] = None,
        name: Optional[str] = None,
        cmap: str = "magma",
        level_info: Optional[dict] = None,
    ) -> None:
        """按声明式 ``ParticleCloud3D`` 叠加层画一帧（逐体素 alpha 揭示通道）。

        与 ``show`` 共用命名槽网格缓存；``positions`` 为空时只清掉该槽。
        ``progress`` 给出时在 ``positions`` 与 ``landing`` 之间线性插值。
        """
        points = particle_cloud_positions(cloud, progress=progress)
        slot = str(name) if name else f"particle_cloud:{getattr(cloud, 'id', 'cloud')}"
        count = int(points.shape[0])
        if count == 0:
            self.clear(render=render, name=slot)
            return
        rgba = particle_cloud_rgba(cloud, cmap=cmap, level_info=level_info)
        raw_size = getattr(cloud, "size", 1.0)
        size = float(1.0 if raw_size is None else raw_size)
        if not np.isfinite(size) or size <= 0.0:
            raise ValueError("ParticleCloud3D.size 必须为正。")
        shape = "cube" if str(getattr(cloud, "shape", "point")) == "cube" else "point"
        self.show(
            points,
            rgba,
            opacity=1.0,
            size=size,
            shape=shape,
            render=render,
            total=count,
            name=slot,
        )

    # ------------------------------------------------------------------ 内部
    def _point_pixels(self, size: float) -> float:
        """点精灵的像素大小：按当前相机把体素边长换算到屏幕，读不到时退回固定值。"""
        pixels = voxel_pixel_size(self.plotter, self.base_size)
        base = pixels if pixels is not None and pixels > 0.0 else BASE_POINT_PIXELS
        return max(MIN_POINT_PIXELS, base * float(size))

    def _mesh_for(self, name: str, key: str, capacity: int) -> pv.PolyData:
        """容量够用就复用网格；第一次或容量变大时才丢掉旧 actor、按新容量重建。"""
        slot = (name, key)
        cached = self._meshes.get(slot)
        if cached is not None and self._capacity.get(slot, 0) >= capacity:
            return cached
        self._drop_actor(slot)
        per_particle = _CUBE_VERTEX_COUNT if key == "cube" else 1
        vertices = np.zeros((capacity * per_particle, 3), dtype=np.float32)
        if key == "cube":
            mesh = pv.PolyData(vertices, cube_faces(capacity))
        else:
            mesh = pv.PolyData(vertices)
        self._meshes[slot] = mesh
        self._capacity[slot] = int(capacity)
        self._vertices[slot] = vertices
        self._colors[slot] = np.zeros((capacity * per_particle, 4), dtype=np.float32)
        return mesh

    def _fill(self, name: str, key: str, points: np.ndarray, colors: np.ndarray, size: float) -> None:
        """把还活着的粒子写进缓冲的前一段，其余折叠成一个不可见的点。"""
        slot = (name, key)
        count = int(points.shape[0])
        vertices = self._vertices[slot]
        palette = self._colors[slot]
        if key == "cube":
            edge = np.float32(max(self.base_size * size, 1e-3))
            cubes = vertices.reshape(-1, _CUBE_VERTEX_COUNT, 3)
            alive = cubes[:count]
            np.multiply(_CUBE_VERTS[None, :, :], edge, out=alive)
            alive += points[:, None, :]
            cubes[count:] = points[0]
            shades = palette.reshape(-1, _CUBE_VERTEX_COUNT, 4)
            shades[:count] = colors[:, None, :]
            shades[count:] = 0.0
        else:
            vertices[:count] = points
            vertices[count:] = points[0]
            palette[:count] = colors
            palette[count:] = 0.0

    def _actor_for(self, name: str, key: str, mesh: pv.PolyData, opacity: float, size: float):
        slot = (name, key)
        actor = self._actors.get(slot)
        if actor is not None:
            return actor
        # 每个命名槽同一时刻只画一种形状：换形状时先移除这一槽的另一种。
        self._drop_actor((name, "point" if key == "cube" else "cube"))
        if key == "cube":
            actor = self.plotter.add_mesh(
                mesh,
                scalars=COLOR_ARRAY,
                rgb=True,
                opacity=float(opacity),
                lighting=True,
                ambient=CUBE_AMBIENT,
                diffuse=CUBE_DIFFUSE,
                specular=CUBE_SPECULAR,
                smooth_shading=False,
                name=name,
                reset_camera=False,
                show_scalar_bar=False,
                render=False,
            )
        else:
            actor = self.plotter.add_points(
                mesh,
                scalars=COLOR_ARRAY,
                rgb=True,
                opacity=float(opacity),
                point_size=self._point_pixels(float(size)),
                render_points_as_spheres=False,
                name=name,
                reset_camera=False,
                show_scalar_bar=False,
                render=False,
            )
        self._actors[slot] = actor
        return actor

    def _drop_actor(self, slot: tuple) -> None:
        if self._actors.pop(slot, None) is None:
            return
        self._meshes.pop(slot, None)
        self._capacity.pop(slot, None)
        self._vertices.pop(slot, None)
        self._colors.pop(slot, None)
        try:
            self.plotter.remove_actor(slot[0], render=False)
        except Exception:
            pass


__all__ = [
    "BASE_POINT_PIXELS",
    "COLOR_ARRAY",
    "EXIT_OVERLAY_NAME",
    "MAX_CUBE_POINTS",
    "MIN_POINT_PIXELS",
    "OVERLAY_NAME",
    "VolumeIntroOverlay",
    "cube_faces",
    "intro_rgba",
    "particle_cloud_positions",
    "particle_cloud_rgba",
    "voxel_pixel_size",
]
