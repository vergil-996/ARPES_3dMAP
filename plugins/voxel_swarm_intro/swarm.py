# -*- coding: utf-8 -*-
"""磁力体素蜂群的数学部分：粒子从哪里出发、怎样被吸向目标体素、何时落位。

只依赖 NumPy 与协议里的数据类，不导入 Qt / VTK。所有随机量在 :func:build_swarm
里一次算好，:func:swarm_frame 是 `(状态, 进度)` 的纯函数：同一进度重复调用得到
同一帧，宿主按自己的时钟驱动，插件不持有时间。

运动模型（`u` 是每个粒子自己的进度，0 = 刚出发，1 = 落位）：

* **落位时刻**：每个粒子有自己的落位进度 `L_i`，落在 `[REVEAL_START, REVEAL_START +
  LANDING_SPAN]` 里，大致均匀并且空间上连贯（相邻体素一起落位）。宿主按 `L_i`
  在粒子落位的位置逐体素点亮真实体素，粒子落位后淡出。
* **磁力**：离目标的距离按 `(1 - u) ^ magnet` 衰减。`magnet > 1` 时先快后慢：
  粒子一出发就被吸走大半路程，越靠近目标越慢。
* **落位前的速度**：距离里保留 `LANDING_TAIL` 比例的线性项。纯磁力曲线在最后
  一段几乎不动，保留一点速度，汇聚在落位之前一直看得见。
* **旋进**：偏移矢量绕各自的轴转过 `2π · swirl · (1 - u) ^ 1.3`，落位时归零，
  于是粒子是螺旋着收拢而不是直线撞上去。
* **出发延迟**：每个粒子有各自的延迟，蜂群先悬停再陆续被吸走，但都在自己的
  `L_i` 落位。
* **抖动**：悬停与飞行途中带一点蜂群式抖动，随落位衰减到零。

进度到 1 时位置严格等于宿主给的目标体素、颜色等于目标体素的显示位置。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

#: 叠加层的绘制形状：立方体（体素感）与点精灵（点数很大时的降级）。
INTRO_SHAPE_CUBE = "cube"
INTRO_SHAPE_POINT = "point"
INTRO_SHAPES = (INTRO_SHAPE_CUBE, INTRO_SHAPE_POINT)


@dataclass(frozen=True)
class SwarmSource:
    """2.0 事件载荷解析出的只读来源描述（与 1.x SwarmSource 同字段）。"""

    plugin_id: str = "voxel_swarm_intro"
    source_token: str = ""
    page_id: str = ""
    page_title: str = ""
    full_shape: Tuple[int, int, int] = (0, 0, 0)
    data_bounds: Tuple[int, int, int, int, int, int] = (0, 0, 0, 0, 0, 0)
    shape: Tuple[int, int, int] = (0, 0, 0)
    spacing: Tuple[float, float, float] = (1.0, 1.0, 1.0)
    origin: Tuple[float, float, float] = (0.0, 0.0, 0.0)
    targets: np.ndarray = field(default_factory=lambda: np.zeros((0, 3), dtype=np.float32))
    weights: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.float32))
    max_points: int = 200000
    kind: str = "intro"
    flow_direction: Optional[Tuple[float, float, float]] = None
    flow_distance: float = 0.0
    flow_phase: Tuple[float, float] = (0.0, 1.0)

    def __post_init__(self) -> None:
        targets = np.ascontiguousarray(np.asarray(self.targets, dtype=np.float32))
        if targets.ndim == 1 and targets.size == 0:
            targets = np.zeros((0, 3), dtype=np.float32)
        weights = np.ascontiguousarray(np.asarray(self.weights, dtype=np.float32).reshape(-1))
        ro_targets = targets.view()
        ro_targets.flags.writeable = False
        ro_weights = weights.view()
        ro_weights.flags.writeable = False
        object.__setattr__(self, "targets", ro_targets)
        object.__setattr__(self, "weights", ro_weights)

    @property
    def point_count(self) -> int:
        return int(np.asarray(self.targets).shape[0])

    @property
    def extent(self) -> np.ndarray:
        counts = np.asarray(self.shape, dtype=np.float64)
        return np.maximum(counts - 1.0, 0.0) * np.asarray(self.spacing, dtype=np.float64)

    @property
    def center(self) -> np.ndarray:
        return np.asarray(self.origin, dtype=np.float64) + 0.5 * self.extent

    @property
    def half_diagonal(self) -> float:
        return float(0.5 * np.linalg.norm(self.extent))


@dataclass(frozen=True)
class SwarmPoints:
    """一帧纯数据点集；entry 会把它转换为契约的 ParticleCloud3D 叠加层。"""

    positions: np.ndarray
    landing: np.ndarray
    scalars: Optional[np.ndarray] = None
    opacity: float = 1.0
    size: float = 1.0
    shape: str = INTRO_SHAPE_CUBE
    alpha: Optional[np.ndarray] = None


#: 参数 schema 版本；随页面状态保存，恢复时据此判断是否需要迁移。
SCHEMA_VERSION = 2

DEFAULT_DURATION = 2.2
MIN_DURATION = 0.8
MAX_DURATION = 6.0

DEFAULT_POINTS = 60000
MIN_POINTS = 2000
MAX_POINTS = 200000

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

#: 退场时长的默认值与允许区间（秒）；宿主时长下限 0.2 秒。
#: 默认值配合显示映射滑移：切换页面时整幅画面的归一化范围一起过渡，太短会一闪而过。
DEFAULT_EXIT_DURATION = 0.9
MIN_EXIT_DURATION = 0.3
MAX_EXIT_DURATION = 1.5

#: 退场时每个粒子出发延迟的上限（占整个进度的比例）：先在原位停一会儿再被吹走。
MAX_EXIT_DELAY = 0.35

#: 退场粒子从这个进度开始淡出，到进度 1 时完全不可见。
EXIT_FADE_START = 0.6

#: 退场粒子用的随机种子偏移：与入场用同一组参数时，两次的随机布局不同。
EXIT_SEED_OFFSET = 101

#: 出发延迟的上限（占整个进度的比例）；延迟只影响何时出发，不影响落位时刻。
MAX_DELAY = 0.45

#: 落位前保留的线性速度占比：纯磁力曲线在最后一段几乎不动，保留一点速度，
#: 汇聚在落位之前一直看得见。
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

#: 落位进度的窗口：粒子在 `[REVEAL_START, REVEAL_START + LANDING_SPAN]` 里陆续落位。
#: 窗口结束得足够早，宿主才有时间在进度 1 之前把最后一批体素点亮。
REVEAL_START = 0.55
LANDING_SPAN = 0.34

#: 落位顺序的空间连贯度：低频随机场的粗网格每轴格数。格数越少，相邻体素越可能
#: 一起落位；太大则落位顺序接近随机，体素会一块亮一块暗。
LANDING_GRID = 8

# ---------------------------------------------------------------------------
# 双视图定向迁移：沿宿主给出的流向流出 / 涌入
# ---------------------------------------------------------------------------

#: 迁移流出：出发延迟上限（占本侧阶段的比例）；越靠近目标视图边界越先出发。
MIGRATE_OUT_MAX_DELAY = 0.30

#: 迁移流出：沿流向外拉的速度曲线指数（>1 表示由慢到快加速离开）。
MIGRATE_OUT_ACCEL = 1.7

#: 迁移流出：开始与结束淡出的局部进度；离开边界后快速淡出、不拖尾。
MIGRATE_OUT_FADE_START = 0.55
MIGRATE_OUT_FADE_END = 0.90

#: 迁移流入：出发延迟上限、落位窗口（占本侧阶段的比例）。
MIGRATE_IN_MAX_DELAY = 0.15
MIGRATE_IN_LANDING_START = 0.35
MIGRATE_IN_LANDING_END = 0.90

#: 迁移落位顺序里沿流向投影与低频空间噪声的权重（和为 1）：最先到达侧略早落位，
#: 相邻体素因为共用低频场而空间连贯。
MIGRATE_IN_FLOW_WEIGHT = 0.65

#: 迁移横向流束：横向偏移相对散开半径的比例。流出用 sin(π·u) 包络，
#: 起始严格在原位、中段略微展开、离开前收束回流向轴线。
MIGRATE_LATERAL = 0.20

#: 迁移用的旋进倍率：定向流只保留轻微的一点螺旋。
MIGRATE_SWIRL_SCALE = 0.35

#: 宿主没有给出 flow_distance 时的兜底距离（相对数据体半对角线）。
DEFAULT_FLOW_DISTANCE_FACTOR = 2.2

#: 迁移的随机种子偏移：与入场 / 退场用同一组参数时布局不同。
MIGRATE_SEED_OFFSET = 211

#: 宿主没有给出可用 flow_direction 时的默认流向。
DEFAULT_FLOW_DIRECTION = (1.0, 0.0, 0.0)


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
    #: 裁剪 / 裁空之后被去掉的体素是否以蜂群形式退场。
    exit_enabled: bool = True
    exit_duration: float = DEFAULT_EXIT_DURATION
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
            exit_enabled=bool(self.exit_enabled),
            exit_duration=_clamp(
                self.exit_duration, MIN_EXIT_DURATION, MAX_EXIT_DURATION, DEFAULT_EXIT_DURATION
            ),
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
            "exit_enabled": params.exit_enabled,
            "exit_duration": params.exit_duration,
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
            exit_enabled=bool(payload.get("exit_enabled", True)),
            exit_duration=payload.get("exit_duration", DEFAULT_EXIT_DURATION),
            seed=payload.get("seed", DEFAULT_SEED),
        ).clamped()


@dataclass(frozen=True)
class SwarmState:
    """一次入场播放的全部粒子常量；由 build_swarm 生成。"""

    source_token: str
    targets: np.ndarray
    weights: np.ndarray
    offsets: np.ndarray
    axes: np.ndarray
    delays: np.ndarray
    #: 每个粒子自己的落位进度（0~1），与 `targets` 一一对应。
    landing: np.ndarray
    #: 飞行时长 `landing - delays`，预先算好，帧循环里不再做除法。
    spans: np.ndarray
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
    """罗德里格斯旋转：每个矢量绕自己的单位轴转过对应角度。

    叉积按分量展开写：`np.cross` 对 `(N, 3)` 数组的通用实现比这三行慢得多，
    20 万粒子时它一度是每帧最贵的一步。
    """
    cos = np.cos(angles)
    sin = np.sin(angles)
    dot = axes[:, 0] * vectors[:, 0] + axes[:, 1] * vectors[:, 1] + axes[:, 2] * vectors[:, 2]
    out = np.empty_like(vectors)
    out[:, 0] = axes[:, 1] * vectors[:, 2] - axes[:, 2] * vectors[:, 1]
    out[:, 1] = axes[:, 2] * vectors[:, 0] - axes[:, 0] * vectors[:, 2]
    out[:, 2] = axes[:, 0] * vectors[:, 1] - axes[:, 1] * vectors[:, 0]
    out *= sin[:, None]
    out += vectors * cos[:, None]
    out += axes * ((np.float32(1.0) - cos) * dot)[:, None]
    return out


def _uniform_rank(values) -> np.ndarray:
    """把一组数值拉成 [0, 1] 的均匀名次；相邻且相近的值保持相近。"""
    array = np.asarray(values, dtype=np.float64).reshape(-1)
    count = int(array.size)
    rank = np.empty(count, dtype=np.float64)
    if count == 0:
        return rank
    if count == 1:
        rank[0] = 0.0
        return rank
    rank[np.argsort(array, kind="stable")] = np.linspace(0.0, 1.0, count)
    return rank


def _spatial_noise(rng, source: SwarmSource, targets: np.ndarray) -> np.ndarray:
    """低频随机场（粗网格随机数做三线性插值）：相邻体素的取值接近。"""
    count = int(targets.shape[0])
    origin = np.asarray(source.origin, dtype=np.float64)
    extent = np.maximum(np.asarray(source.extent, dtype=np.float64), 1e-6)
    unit = np.clip((np.asarray(targets, dtype=np.float64) - origin) / extent, 0.0, 1.0)
    cells = int(LANDING_GRID)
    grid = rng.random((cells, cells, cells))
    position = unit * (cells - 1)
    lower = np.minimum(np.floor(position).astype(np.int64), cells - 2)
    fraction = position - lower
    field = np.zeros(count, dtype=np.float64)
    for dx in (0, 1):
        weight_x = fraction[:, 0] if dx else 1.0 - fraction[:, 0]
        for dy in (0, 1):
            weight_y = fraction[:, 1] if dy else 1.0 - fraction[:, 1]
            for dz in (0, 1):
                weight_z = fraction[:, 2] if dz else 1.0 - fraction[:, 2]
                corner = grid[lower[:, 0] + dx, lower[:, 1] + dy, lower[:, 2] + dz]
                field += weight_x * weight_y * weight_z * corner
    return field


def _landing_progress(rng, source: SwarmSource, targets: np.ndarray) -> np.ndarray:
    """每个粒子的落位进度：在揭示窗口里大致均匀，并且空间上连贯。

    落位顺序取自一张低频随机场（粗网格随机数做三线性插值）：相邻体素的落位时间
    接近，真实体素是一片一片点亮的；再按名次把落位时间拉成均匀分布，避免集中到
    后段——那样揭示会跑在落位前面。
    """
    field = _spatial_noise(rng, source, targets)
    rank = _uniform_rank(field)
    return np.ascontiguousarray(REVEAL_START + LANDING_SPAN * rank, dtype=np.float32)


def build_swarm(source: SwarmSource, params: SwarmParams) -> SwarmState:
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
    delays = np.ascontiguousarray(MAX_DELAY * rng.random(count), dtype=np.float32)
    landing = _landing_progress(rng, source, targets)
    return SwarmState(
        source_token=str(source.source_token),
        targets=targets,
        weights=weights,
        offsets=np.ascontiguousarray(offsets, dtype=np.float32),
        axes=_random_unit_vectors(rng, count),
        delays=delays,
        landing=landing,
        spans=np.ascontiguousarray(np.maximum(landing - delays, 1e-6), dtype=np.float32),
        buzz_dirs=_random_unit_vectors(rng, count),
        buzz_phase=np.ascontiguousarray(rng.random(count), dtype=np.float32),
        radius=float(radius),
        params=params,
    )


def swarm_frame(state: SwarmState, progress: float) -> SwarmPoints:
    """进度 `progress`（0~1）对应的一帧点集。"""
    params = state.params
    p = np.float32(np.clip(_finite(progress, 0.0), 0.0, 1.0))
    local = np.clip((p - state.delays) / state.spans, np.float32(0.0), np.float32(1.0))
    inv = np.float32(1.0) - local
    remaining = (
        np.float32(1.0 - LANDING_TAIL) * np.power(inv, np.float32(params.magnet))
        + np.float32(LANDING_TAIL) * inv
    )
    angle = np.float32(2.0 * np.pi * params.swirl) * np.power(inv, np.float32(1.3))
    offset = _rotate_about_axes(state.offsets, state.axes, angle)
    buzz = (
        np.float32(BUZZ_AMPLITUDE * state.radius)
        * inv
        * np.sin(
            np.float32(2.0 * np.pi * BUZZ_CYCLES * float(p))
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
    opacity = FADE_IN_START + (1.0 - FADE_IN_START) * min(1.0, float(p) / FADE_IN_SPAN)
    return SwarmPoints(
        positions=np.ascontiguousarray(positions, dtype=np.float32),
        landing=state.landing,
        scalars=np.ascontiguousarray(scalars, dtype=np.float32),
        opacity=float(opacity),
        size=float(size),
        shape=INTRO_SHAPE_CUBE,
    )


def _smoothstep01(value: float) -> float:
    """标量 smoothstep：两端斜率为零，区间外钳到 0 / 1。"""
    t = min(1.0, max(0.0, float(value)))
    return t * t * (3.0 - 2.0 * t)


@dataclass(frozen=True)
class ExitState:
    """一次退场播放的全部粒子常量；由 build_exit 生成。"""

    source_token: str
    targets: np.ndarray
    weights: np.ndarray
    offsets: np.ndarray
    axes: np.ndarray
    delays: np.ndarray
    #: 飞行时长 `1 - delays`，预先算好，帧循环里不再做除法。
    spans: np.ndarray
    buzz_dirs: np.ndarray
    buzz_phase: np.ndarray
    radius: float
    params: SwarmParams


def build_exit(source: SwarmSource, params: SwarmParams) -> ExitState:
    """按宿主给的目标体素（被去掉的体素）准备退场粒子。

    随机种子来自参数：同一份数据、同一组参数，每次退场完全一致。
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
    rng = np.random.default_rng(int(params.seed) + EXIT_SEED_OFFSET)
    radius = max(float(source.half_diagonal), 1e-6) * float(params.spread)
    offsets = _random_unit_vectors(rng, count) * (
        radius * (0.7 + 0.6 * rng.random(count))
    ).astype(np.float32)[:, None]
    delays = np.ascontiguousarray(MAX_EXIT_DELAY * rng.random(count), dtype=np.float32)
    return ExitState(
        source_token=str(source.source_token),
        targets=targets,
        weights=weights,
        offsets=np.ascontiguousarray(offsets, dtype=np.float32),
        axes=_random_unit_vectors(rng, count),
        delays=delays,
        spans=np.ascontiguousarray(np.maximum(1.0 - delays, 1e-6), dtype=np.float32),
        buzz_dirs=_random_unit_vectors(rng, count),
        buzz_phase=np.ascontiguousarray(rng.random(count), dtype=np.float32),
        radius=float(radius),
        params=params,
    )


def exit_frame(state: ExitState, progress: float) -> SwarmPoints:
    """进度 `progress`（0~1）对应的一帧退场点集。

    进度 0 时粒子严格落在目标体素上（与被去掉的体素重合）；随后按各自的出发延迟
    被吹散：离目标的距离按 `1 - (1 - u) ^ magnet` 增长（先快后慢，像被吹走），偏移
    矢量绕各自的轴旋进，抖动随飞行增长；逐点不透明度在出发前为 1，末段淡出到 0。
    `landing` 填 0：退场没有落位语义，宿主不使用它（校验仍要求这个字段）。
    """
    params = state.params
    p = np.float32(np.clip(_finite(progress, 0.0), 0.0, 1.0))
    local = np.clip((p - state.delays) / state.spans, np.float32(0.0), np.float32(1.0))
    inv = np.float32(1.0) - local
    distance = np.float32(1.0) - np.power(inv, np.float32(params.magnet))
    angle = np.float32(2.0 * np.pi * params.swirl) * (
        np.float32(1.0) - np.power(inv, np.float32(1.3))
    )
    offset = _rotate_about_axes(state.offsets, state.axes, angle)
    buzz = (
        np.float32(BUZZ_AMPLITUDE * state.radius)
        * local
        * np.sin(
            np.float32(2.0 * np.pi * BUZZ_CYCLES * float(p))
            + np.float32(2.0 * np.pi) * state.buzz_phase
        )
    )
    positions = (
        state.targets
        + offset * distance[:, None]
        + state.buzz_dirs * buzz[:, None]
    )
    scalars = np.clip(state.weights + np.float32(FLIGHT_GLOW) * distance, 0.0, 1.0)
    mean_distance = float(np.mean(distance)) if distance.size else 0.0
    size = float(params.size) * (1.0 + FLIGHT_GROWTH * mean_distance)
    fade = _smoothstep01((float(p) - EXIT_FADE_START) / max(1.0 - EXIT_FADE_START, 1e-6))
    alpha = np.full(state.targets.shape[0], np.float32(1.0 - fade), dtype=np.float32)
    return SwarmPoints(
        positions=np.ascontiguousarray(positions, dtype=np.float32),
        landing=np.zeros(state.targets.shape[0], dtype=np.float32),
        scalars=np.ascontiguousarray(scalars, dtype=np.float32),
        opacity=1.0,
        size=float(size),
        shape=INTRO_SHAPE_CUBE,
        alpha=alpha,
    )


def _flow_axis(source: SwarmSource) -> np.ndarray:
    """宿主给出的单位流向；缺失或退化时回退到 +X。"""
    fallback = np.asarray(DEFAULT_FLOW_DIRECTION, dtype=np.float64)
    raw = getattr(source, "flow_direction", None)
    if raw is None:
        return fallback
    try:
        vector = np.asarray(raw, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError):
        return fallback
    if vector.size != 3 or not np.all(np.isfinite(vector)):
        return fallback
    norm = float(np.linalg.norm(vector))
    if not np.isfinite(norm) or norm < 1e-9:
        return fallback
    return vector / norm


def _flow_distance(source: SwarmSource) -> float:
    """宿主估算的逃逸距离；缺失或非正时按数据体半对角线兜底。"""
    try:
        half = float(source.half_diagonal)
    except Exception:
        half = 1.0
    if not np.isfinite(half) or half <= 0.0:
        half = 1.0
    try:
        value = float(getattr(source, "flow_distance", 0.0) or 0.0)
    except (TypeError, ValueError):
        value = 0.0
    if not np.isfinite(value) or value <= 0.0:
        value = DEFAULT_FLOW_DISTANCE_FACTOR * half
    return float(value)


def _flow_phase(source: SwarmSource) -> Tuple[float, float]:
    """本侧在全局迁移时间轴里的起止窗口；非法声明回退到整段时间轴。"""
    raw = getattr(source, "flow_phase", (0.0, 1.0))
    try:
        start = float(raw[0])
        end = float(raw[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return (0.0, 1.0)
    if not np.isfinite(start) or not np.isfinite(end):
        return (0.0, 1.0)
    start = min(1.0, max(0.0, start))
    end = min(1.0, max(0.0, end))
    if end <= start + 1e-6:
        return (0.0, 1.0)
    return (start, end)


def _phase_local(progress, phase: Tuple[float, float]) -> float:
    """全局进度 → 本侧阶段内的局部进度（0~1）。"""
    start, end = phase
    span = max(float(end) - float(start), 1e-6)
    return float(np.clip((_finite(progress, 0.0) - start) / span, 0.0, 1.0))


def _perpendicular_offsets(rng, count, direction, radius, scale) -> np.ndarray:
    """垂直于流向的随机横向偏移，用于流束的收束 / 散度。"""
    magnitude = radius * float(scale) * (0.4 + 0.6 * rng.random(int(count)))
    offsets = _random_unit_vectors(rng, count).astype(np.float64) * magnitude[:, None]
    offsets -= direction[None, :] * (offsets @ direction)[:, None]
    return np.ascontiguousarray(offsets, dtype=np.float32)


@dataclass(frozen=True)
class MigrateOutState:
    """一次迁移流出（V1 → 视图外）播放的全部粒子常量；由 build_migrate_out 生成。"""

    source_token: str
    targets: np.ndarray
    weights: np.ndarray
    direction: np.ndarray
    lateral: np.ndarray
    delays: np.ndarray
    spans: np.ndarray
    buzz_dirs: np.ndarray
    buzz_phase: np.ndarray
    distance: float
    radius: float
    phase: Tuple[float, float]
    params: SwarmParams


def build_migrate_out(source: SwarmSource, params: SwarmParams) -> MigrateOutState:
    """准备定向流出的粒子常量。

    出发顺序沿 ``source.flow_direction`` 排序：投影越大（越靠近目标视图边界）的体素
    越先出发，整股流像被从近侧开始抽走。运动从原位沿流向加速拉出到
    ``source.flow_distance``，横向偏移随进度收束、绕流向轻微螺旋，离开边界后淡出。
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
    direction = _flow_axis(source)
    distance = _flow_distance(source)
    phase = _flow_phase(source)
    try:
        half = float(source.half_diagonal)
    except Exception:
        half = 1.0
    radius = max(half, 1e-6) * float(params.spread)
    rng = np.random.default_rng(int(params.seed) + MIGRATE_SEED_OFFSET)
    projection = np.asarray(targets, dtype=np.float64) @ direction
    low = float(projection.min())
    high = float(projection.max())
    if high - low > 1e-9:
        rank = (projection - low) / (high - low)
    else:
        rank = np.zeros(count, dtype=np.float64)
    delays = MIGRATE_OUT_MAX_DELAY * (1.0 - rank)
    lateral = _perpendicular_offsets(rng, count, direction, radius, MIGRATE_LATERAL)
    stored_direction = np.ascontiguousarray(direction, dtype=np.float32)
    return MigrateOutState(
        source_token=str(source.source_token),
        targets=targets,
        weights=weights,
        direction=stored_direction,
        lateral=lateral,
        delays=np.ascontiguousarray(delays, dtype=np.float32),
        spans=np.ascontiguousarray(np.maximum(1.0 - delays, 1e-6), dtype=np.float32),
        buzz_dirs=_random_unit_vectors(rng, count),
        buzz_phase=np.ascontiguousarray(rng.random(count), dtype=np.float32),
        distance=float(distance),
        radius=float(radius),
        phase=phase,
        params=params,
    )


def migrate_out_frame(state: MigrateOutState, progress: float) -> SwarmPoints:
    """全局进度 ``progress``（0~1）对应的一帧流出点集。

    进度 0 时粒子严格落在被掏空的体素上；随着各自延迟结束，粒子沿
    ``flow_direction`` 加速拉出到 ``flow_distance``，横向流束收束并轻微螺旋。
    离开边界后逐点不透明度快速降到 0，不拖尾；``landing`` 填 0（宿主不使用）。
    """
    params = state.params
    local_progress = np.float32(_phase_local(progress, state.phase))
    local = np.clip(
        (local_progress - state.delays) / state.spans,
        np.float32(0.0),
        np.float32(1.0),
    )
    ratio = np.power(local, np.float32(MIGRATE_OUT_ACCEL))
    travel = np.float32(state.distance) * ratio
    angle = (
        np.float32(2.0 * np.pi * params.swirl * MIGRATE_SWIRL_SCALE) * local
    )
    axes = np.broadcast_to(state.direction, (state.targets.shape[0], 3))
    rotated = _rotate_about_axes(state.lateral, axes, angle)
    # 横向流束的包络：进度 0 严格在原位，中段略微展开，离开前收束回流向轴线。
    envelope = np.sin(np.float32(np.pi) * local)
    buzz = (
        np.float32(BUZZ_AMPLITUDE * state.radius)
        * local
        * np.sin(
            np.float32(2.0 * np.pi * BUZZ_CYCLES) * local_progress
            + np.float32(2.0 * np.pi) * state.buzz_phase
        )
    )
    positions = (
        state.targets
        + state.direction * travel[:, None]
        + rotated * envelope[:, None]
        + state.buzz_dirs * buzz[:, None]
    )
    scalars = np.clip(state.weights + np.float32(FLIGHT_GLOW) * ratio, 0.0, 1.0)
    mean_ratio = float(np.mean(ratio)) if ratio.size else 0.0
    size = float(params.size) * (1.0 + FLIGHT_GROWTH * mean_ratio)
    fade_span = max(MIGRATE_OUT_FADE_END - MIGRATE_OUT_FADE_START, 1e-6)
    fade_t = np.clip(
        (local - np.float32(MIGRATE_OUT_FADE_START)) / np.float32(fade_span),
        np.float32(0.0),
        np.float32(1.0),
    )
    fade = fade_t * fade_t * (np.float32(3.0) - np.float32(2.0) * fade_t)
    alpha = np.ascontiguousarray(np.float32(1.0) - fade, dtype=np.float32)
    return SwarmPoints(
        positions=np.ascontiguousarray(positions, dtype=np.float32),
        landing=np.zeros(state.targets.shape[0], dtype=np.float32),
        scalars=np.ascontiguousarray(scalars, dtype=np.float32),
        opacity=1.0,
        size=float(size),
        shape=INTRO_SHAPE_CUBE,
        alpha=alpha,
    )


@dataclass(frozen=True)
class MigrateInState:
    """一次迁移涌入（视图外 → V2）播放的全部粒子常量；由 build_migrate_in 生成。"""

    source_token: str
    targets: np.ndarray
    weights: np.ndarray
    direction: np.ndarray
    lateral: np.ndarray
    delays: np.ndarray
    spans: np.ndarray
    #: 每个粒子的落位进度（全局时间轴 0~1），与 targets 一一对应。
    landing: np.ndarray
    buzz_dirs: np.ndarray
    buzz_phase: np.ndarray
    distance: float
    radius: float
    phase: Tuple[float, float]
    params: SwarmParams


def build_migrate_in(source: SwarmSource, params: SwarmParams) -> MigrateInState:
    """准备定向涌入的粒子常量。

    起点在 ``targets - flow_direction * flow_distance`` 附近、带轻微横向流束散度；
    粒子沿流向涌入，落位进度同时参考沿流向的投影顺序与低频空间噪声：最先进入画面
    的一侧略早落位，相邻体素因为共用低频场而空间连贯。落位窗口落在本侧阶段的
    ``[35%, 90%]``，末段保留 ``LANDING_TAIL`` 的线性速度。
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
    direction = _flow_axis(source)
    distance = _flow_distance(source)
    phase = _flow_phase(source)
    try:
        half = float(source.half_diagonal)
    except Exception:
        half = 1.0
    radius = max(half, 1e-6) * float(params.spread)
    rng = np.random.default_rng(int(params.seed) + MIGRATE_SEED_OFFSET + 1)
    projection = np.asarray(targets, dtype=np.float64) @ direction
    flow_rank = _uniform_rank(projection)
    noise_rank = _uniform_rank(_spatial_noise(rng, source, targets))
    rank = _uniform_rank(
        MIGRATE_IN_FLOW_WEIGHT * flow_rank
        + (1.0 - MIGRATE_IN_FLOW_WEIGHT) * noise_rank
    )
    landing_local = MIGRATE_IN_LANDING_START + (
        MIGRATE_IN_LANDING_END - MIGRATE_IN_LANDING_START
    ) * rank
    phase_start, phase_end = phase
    landing = phase_start + (phase_end - phase_start) * landing_local
    delays = MIGRATE_IN_MAX_DELAY * (1.0 - flow_rank)
    delays = np.minimum(delays, landing_local - 1e-3)
    delays = np.maximum(delays, 0.0)
    spans = np.maximum(landing_local - delays, 1e-3)
    lateral = _perpendicular_offsets(
        rng, count, direction, radius, MIGRATE_LATERAL * 1.4
    )
    stored_direction = np.ascontiguousarray(direction, dtype=np.float32)
    return MigrateInState(
        source_token=str(source.source_token),
        targets=targets,
        weights=weights,
        direction=stored_direction,
        lateral=lateral,
        delays=np.ascontiguousarray(delays, dtype=np.float32),
        spans=np.ascontiguousarray(spans, dtype=np.float32),
        landing=np.ascontiguousarray(landing, dtype=np.float32),
        buzz_dirs=_random_unit_vectors(rng, count),
        buzz_phase=np.ascontiguousarray(rng.random(count), dtype=np.float32),
        distance=float(distance),
        radius=float(radius),
        phase=phase,
        params=params,
    )


def migrate_in_frame(state: MigrateInState, progress: float) -> SwarmPoints:
    """全局进度 ``progress``（0~1）对应的一帧涌入点集。

    粒子从目标体素反方向 ``flow_distance`` 处涌入，沿流向靠近；距离按磁力曲线
    ``(1 - u) ^ magnet`` 衰减，保留 ``LANDING_TAIL`` 的线性尾段与轻微旋进，
    落位时精确落在目标体素上，颜色等于目标体素的显示位置。``landing`` 全程不变。
    """
    params = state.params
    local_progress = np.float32(_phase_local(progress, state.phase))
    local = np.clip(
        (local_progress - state.delays) / state.spans,
        np.float32(0.0),
        np.float32(1.0),
    )
    if float(local_progress) >= 1.0:
        # 时间轴末尾严格落位：float32 的除法可能留下 1e-7 的残差。
        local = np.ones_like(local)
    inv = np.float32(1.0) - local
    remaining = (
        np.float32(1.0 - LANDING_TAIL) * np.power(inv, np.float32(params.magnet))
        + np.float32(LANDING_TAIL) * inv
    )
    angle = np.float32(2.0 * np.pi * params.swirl) * np.power(
        inv, np.float32(1.3)
    )
    axes = np.broadcast_to(state.direction, (state.targets.shape[0], 3))
    rotated = _rotate_about_axes(state.lateral, axes, angle)
    buzz = (
        np.float32(BUZZ_AMPLITUDE * state.radius)
        * inv
        * np.sin(
            np.float32(2.0 * np.pi * BUZZ_CYCLES) * local_progress
            + np.float32(2.0 * np.pi) * state.buzz_phase
        )
    )
    positions = (
        state.targets
        - state.direction * (np.float32(state.distance) * remaining)[:, None]
        + rotated * remaining[:, None]
        + state.buzz_dirs * buzz[:, None]
    )
    scalars = np.clip(state.weights + np.float32(FLIGHT_GLOW) * remaining, 0.0, 1.0)
    mean_remaining = float(np.mean(remaining)) if remaining.size else 0.0
    size = float(params.size) * (1.0 + FLIGHT_GROWTH * mean_remaining)
    return SwarmPoints(
        positions=np.ascontiguousarray(positions, dtype=np.float32),
        landing=state.landing,
        scalars=np.ascontiguousarray(scalars, dtype=np.float32),
        opacity=1.0,
        size=float(size),
        shape=INTRO_SHAPE_CUBE,
    )


__all__ = [
    "DEFAULT_DURATION",
    "DEFAULT_EXIT_DURATION",
    "DEFAULT_MAGNET",
    "DEFAULT_POINTS",
    "DEFAULT_SEED",
    "DEFAULT_SIZE",
    "DEFAULT_SPREAD",
    "DEFAULT_SWIRL",
    "EXIT_FADE_START",
    "EXIT_SEED_OFFSET",
    "ExitState",
    "MAX_EXIT_DELAY",
    "MigrateInState",
    "MigrateOutState",
    "MAX_EXIT_DURATION",
    "MIN_EXIT_DURATION",
    "build_exit",
    "build_migrate_in",
    "build_migrate_out",
    "exit_frame",
    "migrate_in_frame",
    "migrate_out_frame",
    "LANDING_GRID",
    "LANDING_SPAN",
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
    "REVEAL_START",
    "SCHEMA_VERSION",
    "SwarmParams",
    "SwarmState",
    "build_swarm",
    "swarm_frame",
]
