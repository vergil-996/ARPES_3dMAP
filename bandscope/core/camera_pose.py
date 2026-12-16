# -*- coding: utf-8 -*-
"""「视角」面板 —— 相机姿态与「方位角 / 仰角 / 滚转角 / 距离」的往返换算。

坐标与旋转约定（固定世界向上轴 = +Z，即数据体的 E 轴，也是 VTK 的默认竖直轴）

3D 场景来自 :class:`render_core.VolumeRenderSession`：体数据按 spacing 缩放成
0~200 的立方体，X = Kx、Y = Ky、Z = E（能量）。应用初次展示 3D 数据时用的是
``pyvistaqt.QtInteractor`` 构造阶段调用的 ``Renderer.view_isometric()``：方向取
主题默认的 ``camera['position'] = (1, 1, 1)``、``viewup = (0, 0, 1)``。换算到本
约定就是方位角 45°、仰角 ``asin(1/√3) ≈ 35.264°``、滚转 0°（见
:data:`DEFAULT_AZIMUTH` / :data:`DEFAULT_ELEVATION` / :data:`DEFAULT_ROLL`）。

* 观察中心 ``F`` = 相机 ``focal_point``。鼠标平移会改变它，本模块只读取、
  从不把它拉回数据中心。
* ``offset = position - F``，距离 ``d = |offset|``。
* **仰角** ``e = asin(offset·Ẑ / d)``，范围 ``[-90°, +90°]``。0° 表示相机落在
  Kx-Ky 平面内平视（E 轴在屏幕上竖直），+90° 表示相机转到 +Z 正上方俯视
  Kx-Ky 平面。±90° 是极点：那里方位角不再改变相机位置，只相当于绕视线自转。
* **方位角** ``a = atan2(offset·Ŷ, offset·X̂)``，范围 ``(-180°, 180°]``。
  0° 表示相机在 +X 一侧，+90° 表示绕 +Z 轴逆时针（从 +Z 俯视）转到 +Y 一侧。
* **滚转角** ``r``：像平面内的旋转角，0° 表示画面的“上”取世界 +Z 轴在像平面内
  的投影；正值表示按右手定则绕视线方向 ``d̂ = -offset/d`` 逆时针旋转，范围
  ``(-180°, 180°]``。
* 极点处世界 +Z 的投影退化为零，此时 0° 参考取 ``e → ±90°`` 的极限方向，
  且读写两端共用同一条公式，因此极点附近往返仍然精确。

读、写两端都由同一组向量公式导出，不依赖 ``vtkCamera`` 的 ``Azimuth()`` /
``Elevation()`` / ``Roll()`` 这些增量式接口，所以「读 → 写 → 读」不会累积
误差：鼠标在任意位置松手后，输入框显示的都是相机的真实姿态。
"""
import math
from dataclasses import dataclass

import numpy as np

__all__ = [
    "WORLD_UP",
    "DEGENERATE_THRESHOLD",
    "MIN_DISTANCE",
    "MAX_DISTANCE",
    "DEFAULT_AZIMUTH",
    "DEFAULT_ELEVATION",
    "DEFAULT_ROLL",
    "CameraPose",
    "wrap_signed_degrees",
    "clamp_elevation",
    "pose_from_vectors",
    "vectors_from_pose",
]

#: 固定世界向上轴：数据体的 E 轴，也是 VTK 的默认竖直轴。
WORLD_UP = np.array([0.0, 0.0, 1.0])

#: 判断向量退化（平行 / 零长）的阈值。
DEGENERATE_THRESHOLD = 1e-12

#: 距离的合法区间：必须大于零，上限避免极端输入把场景推到裁剪面之外。
MIN_DISTANCE = 0.01
MAX_DISTANCE = 1e6

#: 默认观察方向 = 应用初次展示 3D 数据时的等轴视图方向。
#: pyvistaqt 构造 QtInteractor 时会调用 ``Renderer.view_isometric()``，它取主题
#: 默认的 ``camera['position'] = (1, 1, 1)``、``viewup = (0, 0, 1)``：
#: 方位角 atan2(1, 1) = 45°，仰角 asin(1/√3)，滚转 0°。
#: ``tests/test_camera_view_controls.py`` 会拿 ``get_default_cam_pos()`` 核对这组
#: 常量，pyvista 主题若改动会立刻暴露。
DEFAULT_AZIMUTH = 45.0
DEFAULT_ELEVATION = math.degrees(math.asin(1.0 / math.sqrt(3.0)))
DEFAULT_ROLL = 0.0


@dataclass(frozen=True)
class CameraPose:
    """相机姿态读数：角度单位为度，距离为渲染坐标单位（场景为 200³ 立方体）。"""

    azimuth: float
    elevation: float
    roll: float
    distance: float


def wrap_signed_degrees(value):
    """把角度折进 ``(-180°, 180°]``，``-0.0`` 归一为 ``0.0``。"""
    wrapped = math.fmod(float(value), 360.0)
    if wrapped <= -180.0:
        wrapped += 360.0
    elif wrapped > 180.0:
        wrapped -= 360.0
    return 0.0 if wrapped == 0.0 else wrapped


def clamp_elevation(value):
    """仰角是极角，直接夹紧到 ``[-90°, 90°]``，不做环绕。"""
    clamped = max(-90.0, min(90.0, float(value)))
    return 0.0 if clamped == 0.0 else clamped


def _image_up_reference(view_dir, azimuth, elevation):
    """像平面内滚转为 0° 时的向上方向（单位向量，必然垂直于 ``view_dir``）。"""
    projected = WORLD_UP - float(np.dot(WORLD_UP, view_dir)) * view_dir
    length = float(np.linalg.norm(projected))
    if length > DEGENERATE_THRESHOLD:
        return projected / length

    # 极点：世界向上轴与视线共线，投影退化为零。取 e→±90° 的极限方向
    # (-cos a, -sin a, 0)/(+cos a, +sin a, 0)，读写两端共用，保证往返一致。
    az = math.radians(azimuth)
    horizontal = np.array([math.cos(az), math.sin(az), 0.0])
    return horizontal if math.sin(math.radians(elevation)) < 0.0 else -horizontal


def _signed_angle(from_vector, to_vector, axis):
    """``from_vector`` 到 ``to_vector`` 绕单位轴 ``axis`` 的带符号夹角（度）。"""
    start = from_vector - float(np.dot(from_vector, axis)) * axis
    end = to_vector - float(np.dot(to_vector, axis)) * axis
    start_length = float(np.linalg.norm(start))
    end_length = float(np.linalg.norm(end))
    if start_length <= DEGENERATE_THRESHOLD or end_length <= DEGENERATE_THRESHOLD:
        return 0.0
    start = start / start_length
    end = end / end_length
    sine = float(np.dot(np.cross(start, end), axis))
    cosine = float(np.clip(np.dot(start, end), -1.0, 1.0))
    return math.degrees(math.atan2(sine, cosine))


def _rotate_about_axis(vector, axis, angle):
    """Rodrigues 旋转：``axis`` 为单位向量。"""
    cosine = math.cos(angle)
    sine = math.sin(angle)
    return (
        vector * cosine
        + np.cross(axis, vector) * sine
        + axis * float(np.dot(axis, vector)) * (1.0 - cosine)
    )


def _as_vector(values):
    return np.asarray(values, dtype=np.float64).reshape(3)


def pose_from_vectors(position, focal_point, view_up):
    """由真实相机的三个向量读出姿态；输入退化（距离为零或非有限）时返回 ``None``。"""
    offset = _as_vector(position) - _as_vector(focal_point)
    distance = float(np.linalg.norm(offset))
    if not math.isfinite(distance) or distance <= 0.0:
        return None

    view_dir = -offset / distance
    elevation = math.degrees(
        math.asin(max(-1.0, min(1.0, float(offset[2]) / distance)))
    )
    azimuth = math.degrees(math.atan2(float(offset[1]), float(offset[0])))
    roll = _signed_angle(
        _image_up_reference(view_dir, azimuth, elevation),
        _as_vector(view_up),
        view_dir,
    )
    return CameraPose(
        wrap_signed_degrees(azimuth),
        clamp_elevation(elevation),
        wrap_signed_degrees(roll),
        distance,
    )


def vectors_from_pose(azimuth, elevation, roll, distance, focal_point):
    """由姿态参数与观察中心算出 ``(position, view_up)``，与 :func:`pose_from_vectors` 互逆。

    只改变相机姿态：观察中心 ``focal_point`` 原样保留，距离是相机到观察中心的距离。
    """
    azimuth = wrap_signed_degrees(azimuth)
    elevation = clamp_elevation(elevation)
    roll = wrap_signed_degrees(roll)
    distance = float(distance)
    if not math.isfinite(distance) or distance <= 0.0:
        raise ValueError("相机距离必须是大于零的有限数值。")

    focal_point = _as_vector(focal_point)
    az = math.radians(azimuth)
    el = math.radians(elevation)
    horizontal = math.cos(el)
    offset = distance * np.array(
        [math.cos(az) * horizontal, math.sin(az) * horizontal, math.sin(el)]
    )
    view_dir = -offset / distance
    up = _rotate_about_axis(
        _image_up_reference(view_dir, azimuth, elevation),
        view_dir,
        math.radians(roll),
    )
    return (
        tuple(float(component) for component in focal_point + offset),
        tuple(float(component) for component in up),
    )
