# -*- coding: utf-8 -*-
"""磁力体素蜂群的数学部分：粒子从哪里出发、怎样被吸向目标体素。

只依赖 NumPy 与协议里的数据类，不导入 Qt / VTK。所有随机量在 :func:build_swarm
里一次算好，:func:swarm_frame 是 `(状态, 进度)` 的纯函数：同一进度重复调用得到
同一帧，宿主按自己的时钟驱动，插件不持有时间。

运动模型（`u` 是每个粒子自己的进度，0 = 刚出发，1 = 落位）：

* **磁力**：离目标的距离按 `(1 - u) ^ magnet` 衰减。`magnet > 1` 时先快后慢：
  粒子一出发就被吸走大半路程，越靠近目标越慢。
* **落位前的速度**：距离里保留 `LANDING_TAIL` 比例的线性项。纯磁力曲线在最后
  一段几乎不动，保留一点速度，汇聚在交接给真实体素之前一直看得见。
* **旋进**：偏移矢量绕各自的轴转过 `2π · swirl · (1 - u) ^ 1.3`，落位时归零，
  于是粒子是螺旋着收拢而不是直线撞上去。
* **出发延迟**：每个粒子有各自的延迟，蜂群先悬停再陆续被吸走，但都在进度 1 处
  落位。
* **抖动**：悬停与飞行途中带一点蜂群式抖动，随落位衰减到零。

进度到 1 时位置严格等于宿主给的目标体素、颜色等于目标体素的显示位置。宿主在
时间线末段的交接窗口里让真实体素连续淡入、叠加层按互补曲线同步淡出，进度到 1
时入场结束。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping

import numpy as np

from bandscope.extensions.api import (
    INTRO_SHAPE_CUBE,
    VolumeIntroPoints,
    VolumeIntroSource,
)

#: 参数 schema 版本；随页面状态保存，恢复时据此判断是否需要迁移。
SCHEMA_VERSION = 1

DEFAULT_DURATION = 2.2
MIN_DURATION = 0.8
MAX_DURATION = 6.0

DEFAULT_POINTS = 20000
MIN_POINTS = 2000
MAX_POINTS = 60000

DEFAULT_MAGNET = 2.4
MIN_MAGNET = 1.0
MAX_MAGNET = 4.0

DEFAULT_SWIRL = 0.6
MIN_SWIRL = 0.0
MAX_SWIRL = 1.5

DEFAULT_SPREAD = 1.7
MIN_SPREAD = 1.0
MAX_SPREAD = 3.0

DEFAULT_SIZE = 1.0
MIN_SIZE = 0.4
MAX_SIZE = 2.5

DEFAULT_SEED = 7

#: 出发延迟的上限（占整个进度的比例）；延迟只影响何时出发，不影响落位时刻。
MAX_DELAY = 0.45

#: 落位前保留的线性速度占比：纯磁力曲线在最后一段几乎不动，保留一点速度，
#: 汇聚在交接给真实体素之前一直看得见。
LANDING_TAIL = 0.25

#: 飞行中的粒子比落位后亮多少：远处的粒子在暗背景上也要看得见。
FLIGHT_GLOW = 0.35

#: 飞行中的粒子比落位后大多少倍（按平均剩余距离线性衰减）。
FLIGHT_GROWTH = 0.6

#: 蜂群抖动幅度（相对散开半径）与整个入场期间的抖动圈数。
BUZZ_AMPLITUDE = 0.035
BUZZ_CYCLES = 3.0

#: 整层不透明度在开头这段时间内从起始值升到 1（占整个进度的比例）。
FADE_IN_SPAN = 0.1
FADE_IN_START = 0.4


def _finite(value, fallback: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float(fallback)
    return number if np.isfinite(number) else float(fallback)


def _clamp(value, low: float, high: float, fallback: float) -> float:
    return float(min(high, max(low, _finite(value, fallback))))


@dataclass
class SwarmParams:
    """面板的完整参数快照。"""

    enabled: bool = True
    duration: float = DEFAULT_DURATION
    points: int = DEFAULT_POINTS
    magnet: float = DEFAULT_MAGNET
    swirl: float = DEFAULT_SWIRL
    spread: float = DEFAULT_SPREAD
    size: float = DEFAULT_SIZE
    seed: int = DEFAULT_SEED
    schema: int = SCHEMA_VERSION

    def clamped(self) -> "SwarmParams":
        """各项都落在允许区间内的副本；非法值回到默认值而不是抛异常。"""
        return SwarmParams(
            enabled=bool(self.enabled),
            duration=_clamp(self.duration, MIN_DURATION, MAX_DURATION, DEFAULT_DURATION),
            points=int(round(_clamp(self.points, MIN_POINTS, MAX_POINTS, DEFAULT_POINTS))),
            magnet=_clamp(self.magnet, MIN_MAGNET, MAX_MAGNET, DEFAULT_MAGNET),
            swirl=_clamp(self.swirl, MIN_SWIRL, MAX_SWIRL, DEFAULT_SWIRL),
            spread=_clamp(self.spread, MIN_SPREAD, MAX_SPREAD, DEFAULT_SPREAD),
            size=_clamp(self.size, MIN_SIZE, MAX_SIZE, DEFAULT_SIZE),
            seed=int(_finite(self.seed, DEFAULT_SEED)),
            schema=SCHEMA_VERSION,
        )

    def to_state(self) -> Dict[str, Any]:
        params = self.clamped()
        return {
            "schema": SCHEMA_VERSION,
            "enabled": params.enabled,
            "duration": params.duration,
            "points": params.points,
            "magnet": params.magnet,
            "swirl": params.swirl,
            "spread": params.spread,
            "size": params.size,
            "seed": params.seed,
        }

    @classmethod
    def from_state(cls, payload: Mapping[str, Any]) -> "SwarmParams":
        """从保存的状态恢复；容忍缺失、多余与类型不对的字段。"""
        payload = payload or {}
        return cls(
            enabled=bool(payload.get("enabled", True)),
            duration=payload.get("duration", DEFAULT_DURATION),
            points=payload.get("points", DEFAULT_POINTS),
            magnet=payload.get("magnet", DEFAULT_MAGNET),
            swirl=payload.get("swirl", DEFAULT_SWIRL),
            spread=payload.get("spread", DEFAULT_SPREAD),
            size=payload.get("size", DEFAULT_SIZE),
            seed=payload.get("seed", DEFAULT_SEED),
        ).clamped()


@dataclass(frozen=True)
class SwarmState:
    """一次入场播放的全部粒子常量；由 :func:build_swarm 生成。"""

    source_token: str
    targets: np.ndarray
    weights: np.ndarray
    offsets: np.ndarray
    axes: np.ndarray
    delays: np.ndarray
    buzz_dirs: np.ndarray
    buzz_phase: np.ndarray
    radius: float
    params: SwarmParams


def _random_unit_vectors(rng, count: int) -> np.ndarray:
    vectors = rng.normal(size=(int(count), 3))
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms < 1e-9] = 1.0
    return np.ascontiguousarray(vectors / norms, dtype=np.float32)


def _rotate_about_axes(vectors: np.ndarray, axes: np.ndarray, angles: np.ndarray) -> np.ndarray:
    """罗德里格斯旋转：每个矢量绕自己的单位轴转过对应角度。"""
    cos = np.cos(angles)[:, None]
    sin = np.sin(angles)[:, None]
    parallel = axes * np.sum(axes * vectors, axis=1, keepdims=True)
    return vectors * cos + np.cross(axes, vectors) * sin + parallel * (1.0 - cos)


def build_swarm(source: VolumeIntroSource, params: SwarmParams) -> SwarmState:
    """按宿主给的目标体素准备全部粒子常量。

    随机种子来自参数而不是时间：同一份数据、同一组参数，每次播放的蜂群完全
    一致，重播与首次播放看起来相同。
    """
    params = params.clamped()
    targets = np.ascontiguousarray(np.asarray(source.targets, dtype=np.float32))
    weights = np.ascontiguousarray(
        np.asarray(source.weights, dtype=np.float32).reshape(-1)
    )
    count = int(targets.shape[0])
    if count == 0 or targets.ndim != 2 or targets.shape[1] != 3:
        raise ValueError("宿主没有给出可用的目标体素。")
    if weights.size != count:
        raise ValueError("目标体素与显示位置数量不一致。")
    rng = np.random.default_rng(int(params.seed))
    radius = max(float(source.half_diagonal), 1e-6) * float(params.spread)
    offsets = _random_unit_vectors(rng, count) * (
        radius * (0.7 + 0.6 * rng.random(count))
    ).astype(np.float32)[:, None]
    return SwarmState(
        source_token=str(source.source_token),
        targets=targets,
        weights=weights,
        offsets=np.ascontiguousarray(offsets, dtype=np.float32),
        axes=_random_unit_vectors(rng, count),
        delays=np.ascontiguousarray(MAX_DELAY * rng.random(count), dtype=np.float32),
        buzz_dirs=_random_unit_vectors(rng, count),
        buzz_phase=np.ascontiguousarray(rng.random(count), dtype=np.float32),
        radius=float(radius),
        params=params,
    )


def swarm_frame(state: SwarmState, progress: float) -> VolumeIntroPoints:
    """进度 `progress`（0~1）对应的一帧点集。"""
    params = state.params
    p = float(np.clip(_finite(progress, 0.0), 0.0, 1.0))
    span = np.maximum(1.0 - state.delays, 1e-6)
    local = np.clip((p - state.delays) / span, 0.0, 1.0).astype(np.float32)
    remaining = (
        np.float32(1.0 - LANDING_TAIL) * np.power(1.0 - local, np.float32(params.magnet))
        + np.float32(LANDING_TAIL) * (1.0 - local)
    )
    angle = (
        np.float32(2.0 * np.pi * params.swirl) * np.power(1.0 - local, np.float32(1.3))
    )
    offset = _rotate_about_axes(state.offsets, state.axes, angle)
    buzz = (
        np.float32(BUZZ_AMPLITUDE * state.radius)
        * (1.0 - local)
        * np.sin(
            np.float32(2.0 * np.pi * BUZZ_CYCLES * p)
            + np.float32(2.0 * np.pi) * state.buzz_phase
        )
    )
    positions = (
        state.targets
        + offset * remaining[:, None]
        + state.buzz_dirs * buzz[:, None]
    )
    scalars = np.clip(state.weights + np.float32(FLIGHT_GLOW) * remaining, 0.0, 1.0)
    mean_remaining = float(np.mean(remaining)) if remaining.size else 0.0
    size = float(params.size) * (1.0 + FLIGHT_GROWTH * mean_remaining)
    opacity = FADE_IN_START + (1.0 - FADE_IN_START) * min(1.0, p / FADE_IN_SPAN)
    return VolumeIntroPoints(
        positions=np.ascontiguousarray(positions, dtype=np.float32),
        scalars=np.ascontiguousarray(scalars, dtype=np.float32),
        opacity=float(opacity),
        size=float(size),
        shape=INTRO_SHAPE_CUBE,
    )


__all__ = [
    "DEFAULT_DURATION",
    "DEFAULT_MAGNET",
    "DEFAULT_POINTS",
    "DEFAULT_SEED",
    "DEFAULT_SIZE",
    "DEFAULT_SPREAD",
    "DEFAULT_SWIRL",
    "MAX_DURATION",
    "MAX_MAGNET",
    "MAX_POINTS",
    "MAX_SIZE",
    "MAX_SPREAD",
    "MAX_SWIRL",
    "MIN_DURATION",
    "MIN_MAGNET",
    "MIN_POINTS",
    "MIN_SIZE",
    "MIN_SPREAD",
    "MIN_SWIRL",
    "SCHEMA_VERSION",
    "SwarmParams",
    "SwarmState",
    "build_swarm",
    "swarm_frame",
]
