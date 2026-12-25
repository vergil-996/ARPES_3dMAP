# -*- coding: utf-8 -*-
"""2D 切片页左上角数据体小图的纯计算部分：降采样、世界坐标、薄板几何与迷你离屏体渲染。

只依赖 numpy；VTK / pyvista 与出版渲染器的色阶助手都在函数内部延迟导入，
离屏平台（无 OpenGL）下 render_mini_volume 直接返回 None，
由调用方降级成线框立方体（投影用 parallel_projection 自行计算）。
"""
from __future__ import annotations

import math
import os
import warnings
from dataclasses import dataclass

import numpy as np

#: 与 VolumeRenderSession._build_scene 一致：完整数据域在每根轴上跨 200 个世界单位。
WORLD_SPAN = 200.0
#: 小图里每根轴最多保留的体素数。
MAX_AXIS = 64
#: 仿射拟合残差超过这个像素数就认为投影不可信（平行投影下应当接近 0）。
MAX_PROJECTION_RESIDUAL = 1.5
#: 默认观察方向：与主窗口默认等轴视角一致（方位 45 度、仰角 asin(1/sqrt(3))、E 轴朝上）。
DEFAULT_AZIMUTH = 45.0
DEFAULT_ELEVATION = math.degrees(math.asin(1.0 / math.sqrt(3.0)))

# ---------------------------------------------------------------------------
# 主 3D 视图的拖拽手感（VTK 默认轨迹球 vtkInteractorStyleTrackballCamera）
#
# 小图不依赖 VTK，下面这组常量与公式按 VTK 9.6 的源码与实测用 numpy 复刻：
# 左键拖动 = Rotate：Azimuth(dx * -20 / 宽 * MotionFactor)
#            + Elevation(dy * -20 / 高 * MotionFactor) + OrthogonalizeViewUp。
#            仰角不夹紧；Elevation 会把 up 向量一起转过去，所以越极点时画面连续、不翻面。
# Ctrl+左键 = Spin：光标绕视口中心的极角变化作为滚转角（Roll + OrthogonalizeViewUp）。
# 滚轮      = 每累计 120 滚轮量走一步推拉（Dolly），平行投影下改的是 parallel_scale。
# 坐标一律用 VTK 显示坐标：原点在左下角、y 向上。
# tests/rendering/test_slice_locator.py 在装有 VTK 时会逐步与 vtkCamera 对比。
# ---------------------------------------------------------------------------
#: 轨迹球每像素角度的分子：``-20 / 窗口边长 * MotionFactor``。
TRACKBALL_DEGREES_PER_PIXEL = 20.0
#: vtkInteractorStyle 的 MotionFactor 默认值。
TRACKBALL_MOTION_FACTOR = 10.0
#: 触发一步滚轮推拉所需的累计滚轮量（QVTK 的阈值）。
WHEEL_STEP_DELTA = 120
#: 滚轮前推一格的推拉倍数：``pow(1.1, MotionFactor * 0.2 * MouseWheelMotionFactor)``。
WHEEL_DOLLY_FACTOR = 1.1 ** (TRACKBALL_MOTION_FACTOR * 0.2)
#: 小图缩放（等价于相机距离）的下限与上限，避免滚轮把画面推到不可用。
MIN_ZOOM = 0.25
MAX_ZOOM = 8.0


def offscreen_platform() -> bool:
    """当前 Qt 平台是否没有可用的 OpenGL 上下文。"""

    return os.environ.get("QT_QPA_PLATFORM", "").strip().lower() in {"offscreen", "minimal"}


def volume_spacing(full_shape) -> tuple:
    """完整数据域每个采样点在世界坐标里的间距。"""

    return tuple(
        WORLD_SPAN / (int(size) - 1) if int(size) > 1 else 1.0 for size in full_shape
    )


def downsample_volume(volume, *, max_axis: int = MAX_AXIS, mode: str = "mean"):
    """把三维体数据降到每轴不超过 max_axis；返回 (small, strides)。

    mode="mean" 用分块均值（nanmean 保留掩膜语义，全 NaN 块仍是 NaN），
    mode="stride" 用步进切片（几乎零开销，供连续预览使用）。
    """

    source = np.asarray(volume)
    if source.ndim != 3:
        raise ValueError("降采样只接受三维体数据。")
    strides = tuple(
        max(1, int(math.ceil(int(size) / float(max_axis)))) for size in source.shape
    )
    if all(stride == 1 for stride in strides):
        return np.asarray(source, dtype=np.float32), strides
    if mode == "stride":
        small = source[::strides[0], ::strides[1], ::strides[2]]
        return np.asarray(small, dtype=np.float32), strides
    trimmed = source[
        : source.shape[0] - source.shape[0] % strides[0],
        : source.shape[1] - source.shape[1] % strides[1],
        : source.shape[2] - source.shape[2] % strides[2],
    ]
    if trimmed.size == 0:
        return np.zeros((0, 0, 0), dtype=np.float32), strides
    reshaped = trimmed.reshape(
        trimmed.shape[0] // strides[0], strides[0],
        trimmed.shape[1] // strides[1], strides[1],
        trimmed.shape[2] // strides[2], strides[2],
    )
    if np.all(np.isfinite(trimmed)):
        small = reshaped.mean(axis=(1, 3, 5), dtype=np.float64)
    else:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", category=RuntimeWarning)
            small = np.nanmean(reshaped, axis=(1, 3, 5))
    return np.asarray(small, dtype=np.float32), strides


@dataclass(frozen=True)
class LocatorFrame:
    """小图的世界坐标系：全局逻辑下标到世界坐标。

    ``bounds`` 是渲染体在完整数据域里的绝对边界（X/Y/E 各一对闭区间下标），
    缺省时按完整形状取整块。裁剪 / ROI 页的渲染体只是完整域里的一块：取景与
    参考框都按完整域算，与父页 3D 视图的坐标轴盒同范围。
    """

    origin_index: tuple
    spacing: tuple
    small_shape: tuple
    strides: tuple
    full_shape: tuple
    bounds: tuple = ()

    @property
    def scope_bounds(self) -> tuple:
        """渲染体在完整数据域里的绝对边界（闭区间下标，六元组）。"""

        if len(self.bounds) == 6:
            return tuple(int(value) for value in self.bounds)
        return tuple(value for size in self.full_shape for value in (0, int(size) - 1))

    @property
    def domain_index(self) -> tuple:
        """完整数据域在每根轴上的下标上界（含）。"""

        return tuple(int(size) - 1 for size in self.full_shape)

    @property
    def is_cropped(self) -> bool:
        """渲染体是否只是完整数据域里的一块（裁剪 / ROI）。"""

        bounds = self.scope_bounds
        return any(
            bounds[2 * axis] != 0 or bounds[2 * axis + 1] != int(self.full_shape[axis]) - 1
            for axis in range(3)
        )

    @property
    def extent_index(self) -> tuple:
        """渲染范围在每根轴上的全局下标上界（含）。"""

        return tuple(
            int(self.origin_index[axis])
            + (int(self.small_shape[axis]) - 1) * int(self.strides[axis])
            for axis in range(3)
        )

    def world(self, index) -> tuple:
        return tuple(
            (float(index[axis]) - float(self.origin_index[axis])) * float(self.spacing[axis])
            for axis in range(3)
        )

    def box_corners(self) -> np.ndarray:
        low = tuple(int(value) for value in self.origin_index)
        high = self.extent_index
        corners = []
        for x in (low[0], high[0]):
            for y in (low[1], high[1]):
                for z in (low[2], high[2]):
                    corners.append(self.world((x, y, z)))
        return np.asarray(corners, dtype=np.float64)

    def domain_corners(self) -> np.ndarray:
        """完整数据域盒子的八个角（与 box_corners 同一套世界坐标换算）。"""

        low = (0, 0, 0)
        high = self.domain_index
        corners = []
        for x in (low[0], high[0]):
            for y in (low[1], high[1]):
                for z in (low[2], high[2]):
                    corners.append(self.world((x, y, z)))
        return np.asarray(corners, dtype=np.float64)

    def framing_corners(self) -> np.ndarray:
        """取景用的盒子。

        裁剪 / ROI 页取完整数据域（与父页 3D 视图的坐标轴盒同范围），渲染体因此
        保持真实比例与位置；未裁剪的页沿用渲染体自身的盒子，不因降采样裁掉尾
        样本而改变取景。
        """

        return self.domain_corners() if self.is_cropped else self.box_corners()

    def axis_endpoints(self, axis) -> tuple:
        """沿法向 axis 的那条棱：起点是原点角，终点只把该轴换成渲染范围上界。

        拖动与命中都按这条棱上的参数换算，薄板的近角正好落在这条棱上。
        """

        axis = int(axis)
        start = [float(value) for value in self.origin_index]
        end = list(start)
        end[axis] = float(self.extent_index[axis])
        return (
            np.asarray(self.world(start), dtype=np.float64),
            np.asarray(self.world(end), dtype=np.float64),
        )

    def slab_corners(self, axis, low, up) -> np.ndarray:
        """法向 axis 上 [low, up] 这段厚度的整块：前 4 个角在 low，后 4 个角在 up。

        厚度为零（单层切片）时两端面重合，调用方画成一个面即可。
        """

        return np.concatenate([
            self.plate_corners(axis, low),
            self.plate_corners(axis, up),
        ], axis=0)

    def plate_corners(self, axis, position) -> np.ndarray:
        """法向 axis 上位置 position（全局下标，可为小数）处的整幅面内矩形。"""

        axis = int(axis)
        others = [index for index in range(3) if index != axis]
        low = [float(value) for value in self.origin_index]
        high = [float(value) for value in self.extent_index]
        corners = []
        for u_value, v_value in (
            (low[others[0]], low[others[1]]),
            (high[others[0]], low[others[1]]),
            (high[others[0]], high[others[1]]),
            (low[others[0]], high[others[1]]),
        ):
            index = [0.0, 0.0, 0.0]
            index[axis] = float(position)
            index[others[0]] = float(u_value)
            index[others[1]] = float(v_value)
            corners.append(self.world(index))
        return np.asarray(corners, dtype=np.float64)


def prepare_locator_volume(data, *, mode: str = "mean", max_axis: int = MAX_AXIS,
                           lengths=None):
    """从（可能带作用域的）三维数组算出 (small, frame)。

    lengths 是绘制比例给出的三轴世界长度；小图必须与主视图用同一份世界坐标，
    否则标记与数据体对不上。缺省时退回历史「每轴跨 WORLD_SPAN」。
    """

    from bandscope.core.data_scope import scoped_descriptor_from_array

    source = np.asarray(data)
    if source.ndim != 3:
        raise ValueError("数据体小图只接受三维数组。")
    descriptor = scoped_descriptor_from_array(data)
    if descriptor is not None:
        bounds = tuple(int(value) for value in descriptor.spatial_bounds)
        full_shape = tuple(int(value) for value in descriptor.full_shape[:3])
    else:
        full_shape = tuple(int(size) for size in source.shape)
        bounds = tuple(value for size in full_shape for value in (0, size - 1))
    if lengths is None:
        frame_spacing = volume_spacing(full_shape)
    else:
        from bandscope.core.drawing_ratio import world_spacing

        frame_spacing = world_spacing(full_shape, lengths)
    small, strides = downsample_volume(source, max_axis=max_axis, mode=mode)
    frame = LocatorFrame(
        origin_index=(bounds[0], bounds[2], bounds[4]),
        spacing=frame_spacing,
        small_shape=tuple(int(size) for size in small.shape),
        strides=tuple(int(stride) for stride in strides),
        full_shape=full_shape,
        bounds=bounds,
    )
    return small, frame


class MiniProjection:
    """世界坐标到小图像素坐标的仿射映射（平行投影下严格仿射；像素第 0 行在上）。"""

    __slots__ = ("matrix", "size")

    def __init__(self, matrix, size):
        self.matrix = np.asarray(matrix, dtype=np.float64).reshape(2, 4)
        self.size = (int(size[0]), int(size[1]))

    def project(self, points) -> np.ndarray:
        world = np.asarray(points, dtype=np.float64).reshape(-1, 3)
        hom = np.concatenate([world, np.ones((world.shape[0], 1), dtype=np.float64)], axis=1)
        return hom @ self.matrix.T

    def __repr__(self):  # pragma: no cover - 仅调试
        return "MiniProjection(size=%r)" % (self.size,)


def fit_affine_projection(world_points, pixel_points):
    """由采样点最小二乘拟合仿射投影；返回 (matrix(2x4), 最大残差像素)。"""

    world = np.asarray(world_points, dtype=np.float64).reshape(-1, 3)
    pixels = np.asarray(pixel_points, dtype=np.float64).reshape(-1, 2)
    if world.shape[0] < 4:
        raise ValueError("拟合仿射投影至少需要四个采样点。")
    hom = np.concatenate([world, np.ones((world.shape[0], 1), dtype=np.float64)], axis=1)
    solution, *_ = np.linalg.lstsq(hom, pixels, rcond=None)
    residual = float(np.max(np.abs(hom @ solution - pixels)))
    return np.asarray(solution, dtype=np.float64).T, residual


def _unit(vector) -> np.ndarray:
    values = np.asarray(vector, dtype=np.float64).reshape(3)
    norm = float(np.linalg.norm(values))
    return values / norm if norm > 0.0 else values


def rotate_about(vector, axis, degrees: float) -> np.ndarray:
    """Rodrigues 旋转：``axis`` 为任意非零向量，角度为度，右手定则。"""

    values = np.asarray(vector, dtype=np.float64).reshape(3)
    unit_axis = _unit(axis)
    if float(np.linalg.norm(unit_axis)) <= 0.0 or float(degrees) == 0.0:
        return values.copy()
    rad = math.radians(float(degrees))
    return (
        values * math.cos(rad)
        + np.cross(unit_axis, values) * math.sin(rad)
        + unit_axis * float(np.dot(unit_axis, values)) * (1.0 - math.cos(rad))
    )


def _any_perpendicular(direction) -> np.ndarray:
    """与 ``direction`` 垂直的任一单位向量（up 与视线平行时的兜底）。"""

    unit_direction = _unit(direction)
    for axis in ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)):
        candidate = np.cross(unit_direction, np.asarray(axis, dtype=np.float64))
        if float(np.linalg.norm(candidate)) > 1e-6:
            return _unit(candidate)
    return np.array([0.0, 0.0, 1.0], dtype=np.float64)


def orthogonalize_view_up(direction, view_up) -> np.ndarray:
    """把 up 向量正交到视线方向（等价于 vtkCamera.OrthogonalizeViewUp）。

    ``direction`` 是从观察中心指向相机的单位向量。up 与视线平行时投影退化为零
    向量，这时取任意一条垂直方向，保证结果始终是单位向量。
    """

    direction = _unit(direction)
    up = np.asarray(view_up, dtype=np.float64).reshape(3)
    projected = up - float(np.dot(up, direction)) * direction
    if float(np.linalg.norm(projected)) > 1e-9:
        return _unit(projected)
    return _any_perpendicular(direction)


def default_orientation(*, azimuth: float = DEFAULT_AZIMUTH,
                        elevation: float = DEFAULT_ELEVATION):
    """默认观察方向：E 轴朝上的 (direction, view_up)，与主窗口默认等轴视角一致。"""

    azimuth_rad = math.radians(float(azimuth))
    elevation_rad = math.radians(float(elevation))
    direction = np.array([
        math.cos(elevation_rad) * math.cos(azimuth_rad),
        math.cos(elevation_rad) * math.sin(azimuth_rad),
        math.sin(elevation_rad),
    ], dtype=np.float64)
    return direction, orthogonalize_view_up(direction, (0.0, 0.0, 1.0))


def trackball_drag_angles(dx: float, dy: float, size) -> tuple:
    """左键拖动一步的 (方位角增量, 仰角增量)，单位度。

    ``dx`` / ``dy`` 是 VTK 显示坐标（y 向上）下的像素位移，``size`` 是渲染窗口
    的 (宽, 高)。与 vtkInteractorStyleTrackballCamera 的 Rotate 一致：拖满整个
    窗口宽度转 200°，仰角不夹紧，所以可以越极点翻面。
    """

    width = max(float(size[0]), 1.0)
    height = max(float(size[1]), 1.0)
    azimuth = float(dx) * (-TRACKBALL_DEGREES_PER_PIXEL / width) * TRACKBALL_MOTION_FACTOR
    elevation = float(dy) * (-TRACKBALL_DEGREES_PER_PIXEL / height) * TRACKBALL_MOTION_FACTOR
    return azimuth, elevation


def trackball_rotate(direction, view_up, azimuth_deg: float, elevation_deg: float):
    """轨迹球一步旋转：等价于 vtkCamera.Azimuth + Elevation + OrthogonalizeViewUp。

    返回新的 (direction, view_up)。``direction`` 是从观察中心指向相机的单位向量。
    Elevation 把方向与 up 一起绕「仰角轴」转过去（VTK 内部临时把 up 一起变换，
    随后的 OrthogonalizeViewUp 取到的就是转过去的 up），所以仰角越过 ±90° 时
    画面连续、不会突然翻面。
    """

    direction = _unit(direction)
    up = np.asarray(view_up, dtype=np.float64).reshape(3)
    rotated = rotate_about(direction, up, azimuth_deg)
    axis = np.cross(rotated, up)
    if float(np.linalg.norm(axis)) <= 1e-12:
        # up 与视线平行：没有可用的仰角轴，只做方位角旋转。
        return rotated, orthogonalize_view_up(rotated, up)
    rotated = rotate_about(rotated, axis, elevation_deg)
    turned_up = rotate_about(up, axis, elevation_deg)
    return rotated, orthogonalize_view_up(rotated, turned_up)


def trackball_roll_angle(previous, current, center) -> float:
    """光标绕窗口中心的极角变化（度，折进 (-180°, 180°]）。

    ``previous`` / ``current`` / ``center`` 都是 VTK 显示坐标（y 向上）。
    """

    before = math.atan2(float(previous[1]) - float(center[1]),
                        float(previous[0]) - float(center[0]))
    after = math.atan2(float(current[1]) - float(center[1]),
                       float(current[0]) - float(center[0]))
    delta = math.degrees(after - before)
    wrapped = (delta + 180.0) % 360.0 - 180.0
    return 180.0 if wrapped <= -180.0 else wrapped


def trackball_roll(direction, view_up, degrees: float):
    """绕视线方向滚转：等价于 vtkCamera.Roll + OrthogonalizeViewUp（相机位置不动）。"""

    direction = _unit(direction)
    up = np.asarray(view_up, dtype=np.float64).reshape(3)
    rolled = rotate_about(up, -direction, degrees)
    return direction, orthogonalize_view_up(direction, rolled)


def trackball_zoom(zoom: float, *, forward: bool,
                   min_zoom: float = MIN_ZOOM, max_zoom: float = MAX_ZOOM) -> float:
    """滚轮一格的缩放：前推放大（平行缩放除以推拉倍数），后拉缩小。"""

    value = float(zoom)
    value = value * WHEEL_DOLLY_FACTOR if forward else value / WHEEL_DOLLY_FACTOR
    return min(max(value, float(min_zoom)), float(max_zoom))


def camera_from_orientation(frame: LocatorFrame, direction, view_up, *,
                            zoom: float = 1.0, margin: float = 1.12) -> dict:
    """由观察方向、up 向量与缩放算出相机：平行投影、按取景盒的包围球留边。

    平行投影下滚轮改的是 ``parallel_scale``（与 VTK 轨迹球的 Dolly 一致），
    相机到观察中心的距离保持不变；``zoom`` 越大画面越大。取景盒见
    :meth:`LocatorFrame.framing_corners`：裁剪 / ROI 页按完整数据域取景，
    渲染体保持真实比例与位置，不会被拉成填满整个盒框。
    """

    corners = frame.framing_corners()
    low = corners.min(axis=0)
    high = corners.max(axis=0)
    center = (low + high) / 2.0
    radius = float(np.linalg.norm(high - low)) / 2.0
    if not math.isfinite(radius) or radius <= 0.0:
        radius = 1.0
    scale = max(float(zoom), 1e-6)
    return {
        "position": center + _unit(direction) * radius * 4.0,
        "focal_point": center,
        "view_up": _unit(view_up),
        "parallel_scale": radius * float(margin) / scale,
        "radius": radius,
    }


def camera_spec(frame: LocatorFrame, *, azimuth: float = DEFAULT_AZIMUTH,
                elevation: float = DEFAULT_ELEVATION, margin: float = 1.12,
                flipped: bool = False) -> dict:
    """按方位角 / 仰角给出的等轴相机：E 轴朝上、平行投影、按包围球留边。

    flipped 对应宿主的「图像翻转」：只换观察点——相机绕到对侧并把 up 向量取反，
    数据、坐标与切片范围标记都不动。
    """

    direction, view_up = default_orientation(azimuth=azimuth, elevation=elevation)
    if flipped:
        direction = -direction
        view_up = -view_up
    return camera_from_orientation(frame, direction, view_up, margin=margin)


def parallel_projection(camera: dict, size) -> MiniProjection:
    """与 VTK 平行投影同构的仿射矩阵（像素坐标，y 向下）。"""

    position = np.asarray(camera["position"], dtype=np.float64).reshape(3)
    focal = np.asarray(camera["focal_point"], dtype=np.float64).reshape(3)
    up = np.asarray(camera["view_up"], dtype=np.float64).reshape(3)
    width = float(size[0])
    height = float(size[1])
    direction = focal - position
    norm = float(np.linalg.norm(direction))
    direction = direction / norm if norm > 0.0 else np.array([0.0, 0.0, -1.0])
    right = np.cross(direction, up)
    right_norm = float(np.linalg.norm(right))
    right = right / right_norm if right_norm > 0.0 else np.array([1.0, 0.0, 0.0])
    true_up = np.cross(right, direction)
    scale = float(camera.get("parallel_scale", 1.0)) or 1.0
    aspect = width / height if height else 1.0
    axis_x = right / (scale * aspect) * 0.5 * width
    offset_x = 0.5 * width - float(focal @ axis_x)
    axis_y = -true_up / scale * 0.5 * height
    offset_y = 0.5 * height - float(focal @ axis_y)
    matrix = np.array([
        [axis_x[0], axis_x[1], axis_x[2], offset_x],
        [axis_y[0], axis_y[1], axis_y[2], offset_y],
    ], dtype=np.float64)
    return MiniProjection(matrix, size)


@dataclass(frozen=True)
class MiniVolumeRender:
    """一次迷你体渲染的结果。"""

    rgba: np.ndarray
    projection: MiniProjection
    residual: float
    fallback_deviation: float


def _display_points(renderer, world_points, height: int) -> np.ndarray:
    pixels = []
    for point in np.asarray(world_points, dtype=np.float64).reshape(-1, 3):
        renderer.SetWorldPoint(float(point[0]), float(point[1]), float(point[2]), 1.0)
        renderer.WorldToDisplay()
        display = renderer.GetDisplayPoint()
        pixels.append((float(display[0]), float(height) - float(display[1])))
    return np.asarray(pixels, dtype=np.float64)


def render_mini_volume(small, frame: LocatorFrame, *, levels_params, opacity_mode, cmap,
                       size_px, quality_config=None, include_zero: bool = False,
                       max_residual: float = MAX_PROJECTION_RESIDUAL,
                       azimuth: float = DEFAULT_AZIMUTH, elevation: float = DEFAULT_ELEVATION,
                       flipped: bool = False, camera: dict = None):
    """离屏渲染数据体小图；不可用（离屏平台、VTK 异常、投影不可信）时返回 None。

    ``camera`` 给出时直接用它（见 :func:`camera_from_orientation`），否则按
    ``azimuth`` / ``elevation`` / ``flipped`` 现算。
    """

    if offscreen_platform():
        return None
    data = np.asarray(small, dtype=np.float32)
    if data.ndim != 3 or data.size == 0 or not np.any(np.isfinite(data)):
        return None
    try:
        import pyvista as pv

        from bandscope.exporting.publication_renderers import (
            RENDER_LOCK, build_display_cmap, compute_level_info, mapped_opacity_values,
        )
        from bandscope.rendering.render_core import (
            VisualEngine, build_volume_grid, configure_volume_mask, configure_volume_quality,
        )
    except Exception:
        return None

    spacing_small = tuple(
        float(frame.spacing[axis]) * int(frame.strides[axis]) for axis in range(3)
    )
    bounds_small = tuple(value for size in data.shape for value in (0, int(size) - 1))
    if camera is None:
        camera = camera_spec(frame, azimuth=azimuth, elevation=elevation, flipped=flipped)
    plotter = None
    try:
        with RENDER_LOCK:
            level_info = compute_level_info(
                data, tuple(float(value) for value in levels_params),
                include_zero=bool(include_zero),
                locked_range=VisualEngine.locked_data_range(),
            )
            display_cmap = build_display_cmap(cmap, level_info)
            opacity = mapped_opacity_values(str(opacity_mode), level_info)
            has_mask = not np.all(np.isfinite(data))
            plotter = pv.Plotter(
                off_screen=True, window_size=(int(size_px[0]), int(size_px[1]))
            )
            bg_color = "white"
            try:
                from bandscope.ui import theme

                bg_color = theme.CANVAS_BG
            except Exception:
                pass
            plotter.set_background(bg_color)
            grid = build_volume_grid(data.shape, bounds_small, spacing_small, masked=has_mask)
            buffer = np.asfortranarray(np.nan_to_num(data) if has_mask else data)
            grid.point_data["values"] = buffer.ravel(order="F")
            actor = plotter.add_volume(
                grid,
                scalars="values",
                cmap=display_cmap,
                opacity=opacity,
                clim=[float(level_info["black_value"]), float(level_info["white_value"])],
                show_scalar_bar=False,
                mapper="gpu" if has_mask else "smart",
                name="slice_locator_volume",
                render=False,
            )
            configure_volume_mask(actor, grid, data)
            configure_volume_quality(actor, plotter, "exact", quality_config, publication=False)
            # 直接用 VTK 设值方法：不同 pyvista 版本的 Camera 包装属性并不一致。
            vtk_camera = plotter.camera
            vtk_camera.SetPosition(*[float(value) for value in camera["position"]])
            vtk_camera.SetFocalPoint(*[float(value) for value in camera["focal_point"]])
            vtk_camera.SetViewUp(*[float(value) for value in camera["view_up"]])
            vtk_camera.SetParallelProjection(True)
            vtk_camera.SetParallelScale(float(camera["parallel_scale"]))
            try:
                plotter.reset_camera_clipping_range()
            except Exception:
                pass
            plotter.render()
            image = plotter.screenshot(None, return_img=True, transparent_background=True)
            height = int(np.asarray(image).shape[0])
            corners = frame.box_corners()
            extra = np.concatenate([
                corners.mean(axis=0, keepdims=True),
                *[frame.axis_endpoints(axis)[0][None, :] for axis in range(3)],
                *[frame.axis_endpoints(axis)[1][None, :] for axis in range(3)],
            ], axis=0)
            samples_world = np.concatenate([corners, extra], axis=0)
            samples_pixels = _display_points(plotter.renderer, samples_world, height)
            matrix, residual = fit_affine_projection(corners, samples_pixels[: corners.shape[0]])
            projection = MiniProjection(matrix, (int(size_px[0]), height))
            deviation = float(np.max(np.abs(
                projection.project(samples_world) - samples_pixels
            )))
            if residual > float(max_residual) or deviation > float(max_residual):
                return None
            rgba = np.asarray(image)
            if rgba.ndim != 3:
                return None
            if rgba.shape[2] == 3:
                alpha = np.full(rgba.shape[:2] + (1,), 255, dtype=np.uint8)
                rgba = np.concatenate([rgba, alpha], axis=2)
            return MiniVolumeRender(
                rgba=np.ascontiguousarray(rgba[:, :, :4].astype(np.uint8)),
                projection=projection,
                residual=float(residual),
                fallback_deviation=float(deviation),
            )
    except Exception:
        return None
    finally:
        if plotter is not None:
            try:
                plotter.close()
            except Exception:
                pass


__all__ = [
    "DEFAULT_AZIMUTH",
    "DEFAULT_ELEVATION",
    "MAX_AXIS",
    "MAX_PROJECTION_RESIDUAL",
    "MAX_ZOOM",
    "MIN_ZOOM",
    "TRACKBALL_DEGREES_PER_PIXEL",
    "TRACKBALL_MOTION_FACTOR",
    "WHEEL_DOLLY_FACTOR",
    "WHEEL_STEP_DELTA",
    "LocatorFrame",
    "MiniProjection",
    "MiniVolumeRender",
    "WORLD_SPAN",
    "camera_from_orientation",
    "camera_spec",
    "default_orientation",
    "downsample_volume",
    "fit_affine_projection",
    "offscreen_platform",
    "orthogonalize_view_up",
    "parallel_projection",
    "prepare_locator_volume",
    "render_mini_volume",
    "rotate_about",
    "trackball_drag_angles",
    "trackball_roll",
    "trackball_roll_angle",
    "trackball_rotate",
    "trackball_zoom",
    "volume_spacing",
]
