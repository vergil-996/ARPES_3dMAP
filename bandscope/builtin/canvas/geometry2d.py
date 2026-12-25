# -*- coding: utf-8 -*-
"""2D 原图物理坐标与视图逻辑像素之间的变换。

约定：
- 数据轴值数组按图像数组顺序排列：`x_values[i]` 对应第 i 列，`y_values[j]` 对应第 j 行；
  轴可以非均匀、升序或降序。轴分数 `u` 在 0..1 上对相邻轴值做分段线性插值
  （超出两端时按端段斜率线性外推）。
- 显示空间定义在单位正方形 [0,1]²（基坐标 u 向右、v 向上，与 Matplotlib 的
  origin="lower" 一致）：先做 E 轴翻转（v -> 1 - v），再绕中心逆时针旋转
  `rotation_deg` 度。
- 视图逻辑像素坐标以画布左上角为原点、y 向下；转换由 :class:`Canvas2DMapper`
  结合真实 Matplotlib 坐标轴完成，因此与 `BandScopeFigureCanvas` 的分数 DPI
  和布局变换保持一致。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Optional, Tuple

import numpy as np


def axis_value_from_fraction(values: np.ndarray, fraction: float) -> float:
    """轴分数（0..1 对应首末元素）转物理值；非均匀轴分段线性，越界按端段外推。"""
    v = np.asarray(values, dtype=np.float64).reshape(-1)
    if v.size == 0:
        raise ValueError("轴值数组不能为空")
    if v.size == 1:
        return float(v[0])
    idx = float(fraction) * float(v.size - 1)
    if idx <= 0.0:
        return float(v[0] + idx * (v[1] - v[0]))
    if idx >= float(v.size - 1):
        return float(v[-1] + (idx - (v.size - 1)) * (v[-1] - v[-2]))
    i0 = int(math.floor(idx))
    i1 = min(i0 + 1, v.size - 1)
    t = idx - i0
    return float(v[i0] + t * (v[i1] - v[i0]))


def axis_fraction_from_value(values: np.ndarray, value: float) -> float:
    """物理值转轴分数；非均匀轴分段线性求逆，越界按端段外推。"""
    v = np.asarray(values, dtype=np.float64).reshape(-1)
    if v.size == 0:
        raise ValueError("轴值数组不能为空")
    if v.size == 1:
        return 0.0
    x = float(value)
    n = int(v.size)
    ascending = bool(v[0] <= v[-1])
    for i in range(n - 1):
        a = float(v[i])
        b = float(v[i + 1])
        if a == b:
            continue
        t = (x - a) / (b - a)
        if 0.0 <= t <= 1.0:
            return float(i + t) / float(n - 1)
    # 越界：按首段/末段斜率外推（降序轴同样适用）。
    if ascending:
        if x < float(v[0]):
            span = float(v[1] - v[0])
            if span == 0.0:
                return 0.0
            return ((x - float(v[0])) / span) / float(n - 1)
        span = float(v[-1] - v[-2])
        if span == 0.0:
            return 1.0
        return (float(n - 2) + (x - float(v[-2])) / span) / float(n - 1)
    if x > float(v[0]):
        span = float(v[1] - v[0])
        if span == 0.0:
            return 0.0
        return ((x - float(v[0])) / span) / float(n - 1)
    span = float(v[-1] - v[-2])
    if span == 0.0:
        return 1.0
    return (float(n - 2) + (x - float(v[-2])) / span) / float(n - 1)


def axis_fraction_array(values: np.ndarray, data: np.ndarray) -> np.ndarray:
    """向量化：物理值数组转轴分数（越界按端点夹持，用于叠加层曲线绘制）。"""
    v = np.asarray(values, dtype=np.float64).reshape(-1)
    d = np.asarray(data, dtype=np.float64)
    if v.size <= 1:
        return np.zeros_like(d)
    grid = np.linspace(0.0, 1.0, int(v.size))
    if v[0] <= v[-1]:
        return np.interp(d, v, grid)
    return np.interp(d, v[::-1], grid[::-1])


@dataclass
class Map2DTransform:
    """2D 显示变换：物理数据坐标 <-> 显示单位坐标。"""

    x_values: np.ndarray
    y_values: np.ndarray
    e_flipped: bool = False
    rotation_deg: float = 0.0

    def __post_init__(self) -> None:
        self.x_values = np.asarray(self.x_values, dtype=np.float64).reshape(-1)
        self.y_values = np.asarray(self.y_values, dtype=np.float64).reshape(-1)
        if self.x_values.size == 0 or self.y_values.size == 0:
            raise ValueError("2D 轴值不能为空")
        self.e_flipped = bool(self.e_flipped)
        self.rotation_deg = float(self.rotation_deg)
        if not math.isfinite(self.rotation_deg):
            raise ValueError("旋转角度必须是有限值")

    # ---- 单位正方形内的显示变换 -------------------------------------
    def _cos_sin(self) -> Tuple[float, float]:
        angle = self.rotation_deg % 360.0
        if abs(angle) < 1e-12 or abs(angle - 360.0) < 1e-12:
            return 1.0, 0.0
        if abs(angle - 90.0) < 1e-12:
            return 0.0, 1.0
        if abs(angle - 180.0) < 1e-12:
            return -1.0, 0.0
        if abs(angle - 270.0) < 1e-12:
            return 0.0, -1.0
        rad = math.radians(angle)
        cos_a = math.cos(rad)
        sin_a = math.sin(rad)
        if abs(cos_a) < 1e-15:
            cos_a = 0.0
        if abs(sin_a) < 1e-15:
            sin_a = 0.0
        return cos_a, sin_a

    def display_unit_from_base(self, u: float, v: float) -> Tuple[float, float]:
        """基坐标（未翻转未旋转）-> 显示单位坐标。"""
        v1 = (1.0 - v) if self.e_flipped else v
        if self.rotation_deg % 360.0 == 0.0:
            return float(u), float(v1)
        cos_a, sin_a = self._cos_sin()
        a = float(u) - 0.5
        b = float(v1) - 0.5
        return 0.5 + a * cos_a - b * sin_a, 0.5 + a * sin_a + b * cos_a

    def base_from_display_unit(self, u2: float, v2: float) -> Tuple[float, float]:
        """显示单位坐标 -> 基坐标。"""
        if self.rotation_deg % 360.0 == 0.0:
            u = float(u2)
            v1 = float(v2)
        else:
            cos_a, sin_a = self._cos_sin()
            a = float(u2) - 0.5
            b = float(v2) - 0.5
            u = 0.5 + a * cos_a + b * sin_a
            v1 = 0.5 - a * sin_a + b * cos_a
        v = (1.0 - v1) if self.e_flipped else v1
        return u, v

    # ---- 物理坐标 <-> 显示单位 ---------------------------------------
    def display_unit_from_data(self, x: float, y: float) -> Tuple[float, float]:
        u = axis_fraction_from_value(self.x_values, x)
        v = axis_fraction_from_value(self.y_values, y)
        return self.display_unit_from_base(u, v)

    def data_from_display_unit(self, u2: float, v2: float) -> Tuple[float, float]:
        u, v = self.base_from_display_unit(u2, v2)
        return (
            axis_value_from_fraction(self.x_values, u),
            axis_value_from_fraction(self.y_values, v),
        )

    def display_units_for_arrays(
        self, x: np.ndarray, y: np.ndarray
    ) -> Tuple[np.ndarray, np.ndarray]:
        """向量化数据坐标 -> 显示单位坐标（用于曲线叠加层）。"""
        x_arr = np.asarray(x, dtype=np.float64)
        y_arr = np.asarray(y, dtype=np.float64)
        u = axis_fraction_array(self.x_values, x_arr)
        v = axis_fraction_array(self.y_values, y_arr)
        v1 = (1.0 - v) if self.e_flipped else v
        if self.rotation_deg % 360.0 == 0.0:
            return u, v1
        cos_a, sin_a = self._cos_sin()
        a = u - 0.5
        b = v1 - 0.5
        return 0.5 + a * cos_a - b * sin_a, 0.5 + a * sin_a + b * cos_a


class Canvas2DMapper:
    """把 :class:`Map2DTransform` 绑定到真实 Matplotlib 画布/坐标轴上的映射器。

    `canvas` 需为 `FigureCanvas` 系（提供 `draw()`、`width()`、`height()`、
    `figure`、`devicePixelRatioF()` 与 `get_renderer()`）；`ax` 的 `transData`
    的坐标空间是单位正方形 [0,1]²。
    """

    def __init__(self, canvas: Any, ax: Any, transform: Map2DTransform) -> None:
        self.canvas = canvas
        self.ax = ax
        self.transform = transform

    # ---- 像素/坐标换算 ------------------------------------------------
    def dpr(self) -> float:
        getter = getattr(self.canvas, "devicePixelRatioF", None)
        try:
            ratio = float(getter()) if callable(getter) else 1.0
        except Exception:
            ratio = 1.0
        return ratio if ratio > 0.0 else 1.0

    def figure_size_px(self) -> Tuple[float, float]:
        figure = getattr(self.canvas, "figure", None)
        if figure is not None:
            try:
                width_in, height_in = figure.get_size_inches()
                dpi = float(figure.dpi)
                if float(width_in) > 0 and float(height_in) > 0 and dpi > 0:
                    return float(width_in) * dpi, float(height_in) * dpi
            except Exception:
                pass
        ratio = self.dpr()
        try:
            return float(self.canvas.width()) * ratio, float(self.canvas.height()) * ratio
        except Exception:
            return 0.0, 0.0

    def display_from_viewport(self, vx: float, vy: float) -> Tuple[float, float]:
        ratio = self.dpr()
        _width, height = self.figure_size_px()
        return float(vx) * ratio, height - float(vy) * ratio

    def viewport_from_display(self, px: float, py: float) -> Tuple[float, float]:
        ratio = self.dpr()
        _width, height = self.figure_size_px()
        return float(px) / ratio, (height - float(py)) / ratio

    def ensure_renderer(self) -> Any:
        renderer = None
        getter = getattr(self.canvas, "get_renderer", None)
        try:
            if callable(getter):
                renderer = getter()
        except Exception:
            renderer = None
        if renderer is None:
            self.canvas.draw()
            if callable(getter):
                renderer = getter()
            else:
                renderer = getattr(self.canvas, "renderer", None)
        return renderer

    def axes_bbox(self) -> Any:
        renderer = self.ensure_renderer()
        return self.ax.get_window_extent(renderer)

    def in_axes(self, vx: float, vy: float) -> bool:
        px, py = self.display_from_viewport(vx, vy)
        try:
            bbox = self.axes_bbox()
        except Exception:
            return False
        eps = 1e-7
        return bool(
            bbox.x0 - eps <= px <= bbox.x1 + eps
            and bbox.y0 - eps <= py <= bbox.y1 + eps
        )

    # ---- 公开映射 -----------------------------------------------------
    def viewport_to_data(
        self, vx: float, vy: float, *, require_axes: bool = True
    ) -> Optional[Tuple[float, float]]:
        if self.transform is None:
            return None
        try:
            if require_axes and not self.in_axes(vx, vy):
                return None
            px, py = self.display_from_viewport(vx, vy)
            inverse = self.ax.transData.inverted()
            u2, v2 = inverse.transform((px, py))
            x, y = self.transform.data_from_display_unit(float(u2), float(v2))
        except Exception:
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        return float(x), float(y)

    def data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        if self.transform is None:
            return None
        try:
            u2, v2 = self.transform.display_unit_from_data(float(x), float(y))
            px, py = self.ax.transData.transform((u2, v2))
            vx, vy = self.viewport_from_display(float(px), float(py))
        except Exception:
            return None
        if not (math.isfinite(vx) and math.isfinite(vy)):
            return None
        return float(vx), float(vy)

    def pixel_tolerance_data(
        self, vx: float, vy: float, *, half_pixel: float = 0.5
    ) -> Tuple[float, float]:
        """0.5 逻辑像素位移对应的数据容差（旋转/翻转后取各方向最大变化）。"""
        base = self.viewport_to_data(vx, vy, require_axes=False)
        along_x = self.viewport_to_data(vx + float(half_pixel), vy, require_axes=False)
        along_y = self.viewport_to_data(vx, vy + float(half_pixel), require_axes=False)
        if base is None or along_x is None or along_y is None:
            return 0.0, 0.0
        dx = max(abs(along_x[0] - base[0]), abs(along_y[0] - base[0]))
        dy = max(abs(along_x[1] - base[1]), abs(along_y[1] - base[1]))
        if not (math.isfinite(dx) and math.isfinite(dy)):
            return 0.0, 0.0
        return float(dx), float(dy)


class CurveCanvasMapper(Canvas2DMapper):
    """曲线页映射器：坐标轴 ``transData`` 就是显示数据坐标。

    2D 原图的坐标轴固定在单位正方形里，物理值经 :class:`Map2DTransform` 换算；
    曲线页直接按数据坐标绘制（横轴可能是 E 翻转后的镜像值），因此这里只做视口
    逻辑像素与 Matplotlib 数据坐标之间的互转，不做单位正方形变换。
    """

    def __init__(self, canvas: Any, ax: Any) -> None:
        super().__init__(canvas, ax, None)

    def viewport_to_data(
        self, vx: float, vy: float, *, require_axes: bool = True
    ) -> Optional[Tuple[float, float]]:
        try:
            if require_axes and not self.in_axes(vx, vy):
                return None
            px, py = self.display_from_viewport(vx, vy)
            x, y = self.ax.transData.inverted().transform((px, py))
        except Exception:
            return None
        if not (math.isfinite(x) and math.isfinite(y)):
            return None
        return float(x), float(y)

    def data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        try:
            px, py = self.ax.transData.transform((float(x), float(y)))
            vx, vy = self.viewport_from_display(float(px), float(py))
        except Exception:
            return None
        if not (math.isfinite(vx) and math.isfinite(vy)):
            return None
        return float(vx), float(vy)


__all__ = [
    "Canvas2DMapper",
    "CurveCanvasMapper",
    "Map2DTransform",
    "axis_fraction_array",
    "axis_fraction_from_value",
    "axis_value_from_fraction",
]
