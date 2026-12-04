# -*- coding: utf-8 -*-
"""三维入场叠加层：把插件交回的纯数据点集画成体素方块或点精灵。

宿主独占这一层：插件只给位置、标量、不透明度、尺寸与形状，场景对象、配色与
actor 生命周期都在这里。叠加层用固定名字登记，不参与相机取景
（`reset_camera=False`）——粒子出发的散开范围比数据体大得多，参与取景会把
视角拉远。

每帧只更新顶点与颜色：立方体的拓扑在点数不变时复用同一个网格，避免逐帧重新
生成几十万个面片。点数变化（换了一份数据）时重建网格并替换 actor。
"""
from __future__ import annotations

from typing import Dict, Optional

import numpy as np
import pyvista as pv
from matplotlib import colormaps

from bandscope.rendering.color_mapping import LeveledColormap

#: 叠加层 actor 的固定名字。
OVERLAY_NAME = "volume_intro_overlay"

#: 点数据的颜色数组名；以 `_rgba` 结尾，PyVista 会按 RGBA 解释。
COLOR_ARRAY = "intro_rgba"

#: 超过这个点数就不再逐个画立方体：面片数是点数的六倍，点精灵更稳。
MAX_CUBE_POINTS = 60000

#: 点精灵降级时的像素大小（再乘插件给的尺寸倍数）。
BASE_POINT_PIXELS = 6.0

#: 立方体用的环境光 / 漫反射 / 高光：保留一点明暗才有体素的立体感，又不至于压暗颜色。
CUBE_AMBIENT = 0.55
CUBE_DIFFUSE = 0.6
CUBE_SPECULAR = 0.15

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


def cube_faces(count: int) -> np.ndarray:
    """`count` 个立方体的面片连接表（每个立方体六个四边面）。"""
    offsets = (np.arange(int(count), dtype=np.int64) * _CUBE_VERTEX_COUNT)[:, None, None]
    quads = (_CUBE_QUADS[None, :, :] + offsets).reshape(-1, 4)
    faces = np.empty((quads.shape[0], 5), dtype=np.int64)
    faces[:, 0] = 4
    faces[:, 1:] = quads
    return faces


class VolumeIntroOverlay:
    """绑定到一个 plotter 的入场叠加层。"""

    def __init__(self, plotter, *, base_size: float = 1.0):
        self.plotter = plotter
        self.base_size = float(base_size) if float(base_size) > 0.0 else 1.0
        self.active = False
        self._meshes: Dict[str, pv.PolyData] = {}
        self._actors: Dict[str, object] = {}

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
    ) -> None:
        """画一帧。点集非法时抛 `ValueError`，由宿主结束本次入场。"""
        points = np.ascontiguousarray(positions, dtype=np.float32)
        colors = np.ascontiguousarray(rgba, dtype=np.float32)
        if points.ndim != 2 or points.shape[1] != 3 or points.shape[0] == 0:
            raise ValueError("叠加层需要 (N, 3) 的点集。")
        if colors.ndim != 2 or colors.shape[0] != points.shape[0]:
            raise ValueError("叠加层颜色数量与点数不一致。")
        use_cubes = str(shape) == "cube" and points.shape[0] <= MAX_CUBE_POINTS
        key = "cube" if use_cubes else "point"
        if use_cubes:
            edge = np.float32(max(self.base_size * float(size), 1e-3))
            vertices = points[:, None, :] + _CUBE_VERTS[None, :, :] * edge
            points = np.ascontiguousarray(vertices.reshape(-1, 3))
            colors = np.ascontiguousarray(np.repeat(colors, _CUBE_VERTEX_COUNT, axis=0))
        mesh = self._mesh_for(key, points)
        mesh.points = points
        mesh.point_data[COLOR_ARRAY] = colors
        mesh.Modified()
        actor = self._actor_for(key, mesh, opacity, size)
        try:
            actor.GetProperty().SetOpacity(float(opacity))
            if not use_cubes:
                actor.GetProperty().SetPointSize(
                    max(2.0, BASE_POINT_PIXELS * float(size))
                )
        except Exception:
            pass
        self.active = True
        if render:
            self.plotter.render()

    def clear(self, *, render: bool = False) -> None:
        try:
            self.plotter.remove_actor(OVERLAY_NAME, render=False)
        except Exception:
            pass
        self._meshes.clear()
        self._actors.clear()
        self.active = False
        if render:
            self.plotter.render()

    # ------------------------------------------------------------------ 内部
    def _mesh_for(self, key: str, points: np.ndarray) -> pv.PolyData:
        """点数不变时复用网格；变了就丢掉旧 actor 与旧网格，按新点数重建。"""
        cached = self._meshes.get(key)
        if cached is not None and cached.n_points == int(points.shape[0]):
            return cached
        self._drop_actor(key)
        if key == "cube":
            count = int(points.shape[0]) // _CUBE_VERTEX_COUNT
            mesh = pv.PolyData(points, cube_faces(count))
        else:
            mesh = pv.PolyData(points)
        self._meshes[key] = mesh
        return mesh

    def _actor_for(self, key: str, mesh: pv.PolyData, opacity: float, size: float):
        actor = self._actors.get(key)
        if actor is not None:
            return actor
        # 两种形状共用一个 actor 名字：换形状时先移除另一种。
        self._drop_actor("point" if key == "cube" else "cube")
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
                name=OVERLAY_NAME,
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
                point_size=max(2.0, BASE_POINT_PIXELS * float(size)),
                render_points_as_spheres=False,
                name=OVERLAY_NAME,
                reset_camera=False,
                show_scalar_bar=False,
                render=False,
            )
        self._actors[key] = actor
        return actor

    def _drop_actor(self, key: str) -> None:
        if self._actors.pop(key, None) is None:
            return
        self._meshes.pop(key, None)
        try:
            self.plotter.remove_actor(OVERLAY_NAME, render=False)
        except Exception:
            pass


__all__ = [
    "BASE_POINT_PIXELS",
    "COLOR_ARRAY",
    "MAX_CUBE_POINTS",
    "OVERLAY_NAME",
    "VolumeIntroOverlay",
    "cube_faces",
    "intro_rgba",
]
