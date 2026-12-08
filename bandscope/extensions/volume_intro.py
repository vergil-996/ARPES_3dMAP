# -*- coding: utf-8 -*-
"""体数据入场叠加层的纯数值部分：目标体素抽样、场景坐标换算与逐体素到达场。

只依赖 NumPy 与 SciPy，不导入 Qt / VTK：宿主会话、插件测试与没有图形环境的验收
都可以直接调用。

抽样按**显示亮度**加权：粒子优先落在色带亮端的体素上，汇聚后的点云才看得出
能带结构，纯背景不占用粒子。同一份数据、同一个种子得到同一组目标，所以「重播」
与第一次播放完全一致。

到达场把「粒子落位」翻译成「体素何时点亮」：每个可见体素的到达时间取最近粒子
的落位进度，再按距离略微延后。宿主按到达时间排序体素并维护一个指针，每帧只
改写本帧进入淡入带的那一段，不做全数组差分。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Tuple

import numpy as np
from scipy.spatial import cKDTree

#: 抽样前最多考虑的候选体素数；更大的数据体按固定步长均匀取候选，内存与耗时都有界。
MAX_INTRO_CANDIDATES = 4_000_000

#: 显示位置低于这个值的体素不参与抽样：纯背景不值得占用粒子。
DEFAULT_INTRO_FLOOR = 0.12

#: 抽样概率里显示位置的幂次：越大越偏向亮带，弱信号越不容易被抽到。
DEFAULT_INTRO_SHARPNESS = 1.6

#: 基线不透明度高于这个值的体素才参与逐体素揭示；其余的本来就看不出来。
DEFAULT_REVEAL_VISIBLE_THRESHOLD = 0.02

#: 到达时间随「离最近粒子的距离」最多延后多少（占时间线的比例）。
DEFAULT_REVEAL_DISTANCE_TERM = 0.05

#: 带掩码揭示时，低于可见阈值的体素在时间线末段这么大的窗口里均匀淡入。
#: 统一放在上限会让最后一帧一次写入几百万个体素（吸回时实测那一帧超过帧预算）。
DIM_ARRIVAL_SPAN = 0.3

#: 参与到达场查询的体素上限。超过时只给最亮的上限个体素定到达时间，其余（本来
#: 就很暗）统一在时间线末段淡入；不设上限时大数据的坐标与查询结果会按体素规模
#: 增长，一次性占用数百 MB。
MAX_REVEAL_VISIBLE = 4_000_000

#: 到达场分块查询的块大小（体素）：世界坐标与查询结果只按块分配，内存有界。
REVEAL_QUERY_CHUNK = 1_000_000


def display_positions(values, level_info) -> np.ndarray:
    """强度 → 显示位置（0 = 色带暗端，1 = 亮端），与体渲染的取色路径一致。

    体渲染把强度按 `[black_value, white_value]` 归一化后再套 Gamma；这里做同一
    件事，宿主把它交给插件当粒子颜色，粒子落在目标体素上时与体素同色。
    """
    source = np.asarray(values, dtype=np.float64)
    low = float(level_info["black_value"])
    high = float(level_info["white_value"])
    span = high - low
    if not np.isfinite(span) or span <= 0.0:
        span = 1.0
    normalized = np.clip((source - low) / span, 0.0, 1.0)
    power = float(level_info["gamma_power"])
    if not np.isfinite(power) or power <= 0.0:
        power = 1.0
    return np.power(normalized, power)


def _empty_targets() -> Tuple[np.ndarray, np.ndarray]:
    return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32)


def sample_intro_targets(
    data,
    level_info,
    *,
    count: int,
    seed: int = 0,
    floor: float = DEFAULT_INTRO_FLOOR,
    sharpness: float = DEFAULT_INTRO_SHARPNESS,
    restrict=None,
) -> Tuple[np.ndarray, np.ndarray]:
    """按显示亮度加权抽 `count` 个体素（无放回）。

    返回 `(flat_indices, weights)`：`flat_indices` 是按 C 顺序（`[x, y, E]`）
    展开的体素下标，`weights` 是对应的显示位置。没有任何有限体素时返回空数组。

    `restrict` 把候选限制在一部分体素里：布尔掩码（与 `data` 同形，或与平铺长度
    相同）或 C 序平铺下标数组。过渡用它只在「被去掉」或「新出现」的体素里抽样；
    为 None 时行为与不传完全一致。
    """
    values = np.asarray(data)
    if values.ndim != 3:
        raise ValueError("入场抽样需要三维体数据。")
    total = int(count)
    if total <= 0:
        return _empty_targets()
    flat = values.reshape(-1)
    if flat.size == 0:
        return _empty_targets()
    if restrict is None:
        step = max(1, int(np.ceil(flat.size / MAX_INTRO_CANDIDATES)))
        candidates = np.arange(0, flat.size, step, dtype=np.int64)
    else:
        mask = np.asarray(restrict)
        if mask.dtype == bool:
            if mask.size != flat.size:
                raise ValueError("抽样范围掩码与体数据大小不一致。")
            candidates = np.flatnonzero(mask.reshape(-1)).astype(np.int64)
        else:
            candidates = np.asarray(mask, dtype=np.int64).reshape(-1)
            candidates = candidates[(candidates >= 0) & (candidates < flat.size)]
        if candidates.size > MAX_INTRO_CANDIDATES:
            step = int(np.ceil(candidates.size / MAX_INTRO_CANDIDATES))
            candidates = candidates[::step]
        if candidates.size == 0:
            return _empty_targets()
    samples = np.asarray(flat[candidates], dtype=np.float64)
    finite = np.isfinite(samples)
    if not finite.any():
        return _empty_targets()
    candidates = candidates[finite]
    positions = display_positions(samples[finite], level_info)
    rng = np.random.default_rng(int(seed))
    keep = positions > float(floor)
    if keep.any():
        candidates = candidates[keep]
        positions = positions[keep]
        probability = np.power(positions, float(sharpness))
        total_weight = float(probability.sum())
    else:
        # 整块都是背景：退回均匀抽样，至少让入场效果有东西可画。
        probability = None
        total_weight = 0.0
    size = min(total, int(candidates.size))
    if size <= 0:
        return _empty_targets()
    if probability is not None and np.isfinite(total_weight) and total_weight > 0.0:
        # 加权无放回抽样：对数域的指数竞赛，取最大的 size 个，复杂度 O(n)。
        uniform = np.maximum(rng.random(candidates.size), np.finfo(np.float64).tiny)
        keys = np.log(uniform) / probability
        chosen = np.argpartition(keys, -size)[-size:]
    else:
        chosen = rng.choice(candidates.size, size=size, replace=False)
    chosen = np.sort(chosen)
    return (
        np.ascontiguousarray(candidates[chosen], dtype=np.int64),
        np.ascontiguousarray(positions[chosen], dtype=np.float32),
    )


def intro_world_positions(flat_indices, shape, *, origin, spacing) -> np.ndarray:
    """紧凑体素下标 → 场景世界坐标，与体渲染网格同一套换算。

    体渲染网格的世界坐标是 `origin + 索引 * spacing`（掩膜路径把 ROI 起点写进
    `origin`，非掩膜路径用非零 extent 表示同一个起点），粒子必须落在同一套坐标
    上才能与体素重合。
    """
    sizes = tuple(int(size) for size in shape)
    if len(sizes) != 3 or min(sizes) <= 0:
        raise ValueError("体数据形状必须是三个正整数。")
    indices = np.asarray(flat_indices, dtype=np.int64).reshape(-1)
    if indices.size == 0:
        return np.zeros((0, 3), dtype=np.float32)
    ny, nz = sizes[1], sizes[2]
    iz = indices % nz
    iy = (indices // nz) % ny
    ix = indices // (ny * nz)
    coords = np.stack((ix, iy, iz), axis=1).astype(np.float64)
    world = coords * np.asarray(spacing, dtype=np.float64) + np.asarray(origin, dtype=np.float64)
    return np.ascontiguousarray(world, dtype=np.float32)


def shifted_origin(origin, start, spacing) -> Tuple[float, float, float]:
    """把当前渲染网格的世界原点换算成参考网格的原点。

    参考网格的紧凑下标 0 比当前渲染网格的紧凑下标 0 在完整网格里靠后 ``start``（各轴
    偏移），世界坐标是 ``origin + (索引 - start) * spacing``；把 ``start`` 折进原点后
    就能直接用 :func:`intro_world_positions` 按参考网格自己的形状换算。退场时参考网格
    是被去掉体素所在的来源页，当前渲染网格是新页。
    """
    offset = (
        np.asarray(origin, dtype=np.float64)
        - np.asarray(start, dtype=np.float64) * np.asarray(spacing, dtype=np.float64)
    )
    return tuple(float(value) for value in offset)


def vtk_flat_indices(flat_indices, shape) -> np.ndarray:
    """C 序平铺下标（`[x, y, E]`）→ VTK 点序（x 最快）的平铺下标。

    抽样结果按 C 序给出，而体渲染的二分量缓冲按 Fortran 序展开；两者换算错了会
    让粒子点亮别的位置的体素，所以单独放一个函数并配上测试。
    """
    sizes = tuple(int(size) for size in shape)
    if len(sizes) != 3 or min(sizes) <= 0:
        raise ValueError("体数据形状必须是三个正整数。")
    indices = np.asarray(flat_indices, dtype=np.int64).reshape(-1)
    if indices.size == 0:
        return np.zeros(0, dtype=np.int64)
    nx, ny, nz = sizes
    iz = indices % nz
    iy = (indices // nz) % ny
    ix = indices // (ny * nz)
    return np.ascontiguousarray(ix + nx * (iy + ny * iz), dtype=np.int64)


def reindex_display_arrays(source, source_shape, source_bounds, target_shape, target_bounds):
    """把一侧网格上的显示数组重索引到另一侧网格；目标网格里没有覆盖到的体素为 0。

    显示数组是 VTK 点序的 `(N, 2)`：第一个分量是颜色坐标（0~1，已经带过 Gamma 与
    色带区间），第二个分量是最终不透明度。两侧网格用同一套完整网格下的 inclusive
    `data_bounds` 描述，形状是各自的紧凑形状。映射滑移用它把「上一页的显示数组」
    搬到当前渲染网格上。
    """
    values = np.ascontiguousarray(source, dtype=np.float32)
    sizes = tuple(int(size) for size in source_shape)
    target = tuple(int(size) for size in target_shape)
    if values.ndim != 2 or values.shape[1] != 2:
        raise ValueError("显示数组必须是 (N, 2)。")
    if len(sizes) != 3 or len(target) != 3 or min(sizes + target) <= 0:
        raise ValueError("显示数组两侧的形状必须是三个正整数。")
    if values.shape[0] != sizes[0] * sizes[1] * sizes[2]:
        raise ValueError("显示数组长度与来源形状不一致。")
    result = np.zeros((target[0] * target[1] * target[2], 2), dtype=np.float32)
    # VTK 点序是 x 最快：把 (N, 2) 看成 (z, y, x, 分量) 的 C 序视图，切片不需要建下标数组。
    source_view = values.reshape(sizes[2], sizes[1], sizes[0], 2)
    target_view = result.reshape(target[2], target[1], target[0], 2)
    source_slices, target_slices = [], []
    for axis in range(3):
        source_low = int(source_bounds[2 * axis])
        target_low = int(target_bounds[2 * axis])
        low = max(source_low, target_low)
        high = min(source_low + sizes[axis], target_low + target[axis])
        if high <= low:
            return result
        source_slices.append(slice(low - source_low, high - source_low))
        target_slices.append(slice(low - target_low, high - target_low))
    target_view[tuple(reversed(target_slices))] = source_view[tuple(reversed(source_slices))]
    return result


def restrict_mask_to_grid(mask, full_bounds, reduced_bounds, reduced_shape):
    """把完整网格上的布尔掩码（C 序）限制到紧凑网格上；放不进时返回 None。

    退场方向的「被去掉体素」掩码落在完整一侧的网格上，而揭示通道挂在当前（新页）
    的紧凑网格上，需要先把它搬过来才能在新页网格里把这些体素清零。
    """
    values = np.asarray(mask, dtype=bool)
    sizes = tuple(int(size) for size in reduced_shape)
    if values.ndim != 3 or len(sizes) != 3:
        return None
    start = [int(reduced_bounds[2 * axis]) - int(full_bounds[2 * axis]) for axis in range(3)]
    stop = [start[axis] + sizes[axis] for axis in range(3)]
    if any(start[axis] < 0 or stop[axis] > values.shape[axis] for axis in range(3)):
        return None
    return np.ascontiguousarray(
        values[start[0]:stop[0], start[1]:stop[1], start[2]:stop[2]]
    )


def glide_factor(progress, window=(0.0, 1.0)) -> float:
    """映射滑移因子：窗口内按 smoothstep 从 0 升到 1，窗口外钳到 0 / 1。"""
    low, high = float(window[0]), float(window[1])
    span = high - low
    if not np.isfinite(span) or span <= 0.0:
        return 1.0 if float(progress) >= high else 0.0
    return float(smoothstep01((float(progress) - low) / span))


def _threshold(value: float, arrival: np.ndarray) -> np.ndarray:
    """把查找阈值换成到达数组的 dtype。

    拿 Python float 去比 float32 数组时，NumPy 会先把整条数组转成 float64 再比：
    112 万体素一次约 2.5 ms，而指针每帧要查三次。换成同 dtype 的标量后是微秒级。
    """
    return np.asarray(value, dtype=arrival.dtype)


def smoothstep01(values) -> np.ndarray:
    """`smoothstep`：两端斜率为零，区间外钳到 0 / 1。

    float32 输入按 float32 算：帧循环里每帧都要对几十万个体素求值，省掉转 float64
    的拷贝与两倍大的临时数组（25 万体素约 5 ms → 1.2 ms）。
    """
    t = np.asarray(values)
    if t.dtype == np.float32:
        t = np.clip(t, np.float32(0.0), np.float32(1.0))
        return t * t * (np.float32(3.0) - np.float32(2.0) * t)
    t = np.clip(np.asarray(t, dtype=np.float64), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def reveal_factor(progress, arrival, width) -> np.ndarray:
    """体素在进度 `progress` 时的点亮程度：到达后用 `width` 的时间淡入到 1。"""
    span = max(float(width), 1e-6)
    times = np.asarray(arrival)
    if times.dtype == np.float32:
        return smoothstep01((np.float32(progress) - times) * np.float32(1.0 / span))
    return smoothstep01((float(progress) - np.asarray(arrival, dtype=np.float64)) / span)


@dataclass(frozen=True)
class ArrivalField:
    """可见体素按到达时间升序排列的下标与到达时间。

    `order` 指向基线不透明度数组的平铺下标（VTK 点序），`arrival` 与 `order`
    一一对应且已升序。宿主按到达时间维护一个指针，每帧只改写本帧进入淡入带的
    体素。
    """

    order: np.ndarray
    arrival: np.ndarray

    def __len__(self) -> int:
        return int(self.order.size)

    def revealed(self, progress: float, width: float) -> float:
        """进度 `progress` 时已完全点亮的体素比例。"""
        if self.order.size == 0:
            return 0.0
        edge = float(progress) - float(width)
        done = int(np.searchsorted(self.arrival, _threshold(edge, self.arrival), side="right"))
        return float(done) / float(self.order.size)


class RevealCursor:
    """按到达时间推进的滑动窗口：每帧只返回本帧需要改写的体素区间。

    体素的点亮程度只在 `(arrival, arrival + width)` 这段时间里变化。窗口
    `(上一帧的淡入带起点, 本帧进度]` 里的体素每帧都要重写：刚进入淡入带的按
    smoothstep 上升，刚离开的写成基线。指针只推进到「淡入已经结束」的体素数，
    所以每帧的写入量与帧间隔成正比，与体素总数无关。
    """

    def __init__(self, arrival):
        self._arrival = np.ascontiguousarray(np.asarray(arrival, dtype=np.float32).reshape(-1))
        self._position = 0
        self._edge = None

    @property
    def position(self) -> int:
        """淡入已经结束的体素数（到达时间不晚于上一帧淡入带起点）。"""
        return int(self._position)

    def advance(self, progress: float, width: float) -> Tuple[int, int]:
        """进度 `progress` 这一帧要改写的区间 `[start, stop)`（下标指向排序后的到达数组）。"""
        value = float(progress)
        edge = value - float(width)
        start = (
            0
            if self._edge is None
            else int(
                np.searchsorted(self._arrival, _threshold(self._edge, self._arrival), side="right")
            )
        )
        stop = int(np.searchsorted(self._arrival, _threshold(value, self._arrival), side="right"))
        if stop < start:
            stop = start
        self._edge = edge
        self._position = int(
            np.searchsorted(self._arrival, _threshold(edge, self._arrival), side="right")
        )
        return start, stop


def build_arrival_field(
    alpha_base,
    shape,
    *,
    origin,
    spacing,
    targets,
    landing,
    width: float,
    visible_threshold: float = DEFAULT_REVEAL_VISIBLE_THRESHOLD,
    distance_term: float = DEFAULT_REVEAL_DISTANCE_TERM,
    restrict=None,
) -> ArrivalField:
    """按粒子落位进度给每个可见体素定到达时间。

    `arrival(v) = landing[离 v 最近的粒子] + distance_term × d / d_max`，上限
    `1 - width`：体素在最近粒子落位之后才开始淡入，并在进度 1 之前完全点亮。
    落位进度在空间上连贯时，到达场也跟着平滑，相邻体素一起亮，不会出现暗斑。

    `alpha_base` 是 VTK 点序的基线不透明度；`targets` / `landing` 是宿主抽样的
    目标体素世界坐标与每粒子落位进度（0~1），两者一一对应。

    `restrict` 给出 VTK 点序的平铺下标（或同长度的布尔掩码）时，到达场只覆盖这些
    体素（吸回：只有新出现的体素参与点亮）：其中基线高于可见阈值的按「最近粒子落位
    进度 + 距离项」到达，其余在时间线末段窗口里均匀淡入（上限仍为 `1 - width`，全部
    在进度 1 之前完成，没有末帧跳变）。为 None 时行为与不传完全一致。
    """
    base = np.asarray(alpha_base, dtype=np.float32).reshape(-1)
    sizes = tuple(int(size) for size in shape)
    if len(sizes) != 3 or min(sizes) <= 0 or base.size != sizes[0] * sizes[1] * sizes[2]:
        raise ValueError("基线不透明度长度与体数据形状不一致。")
    points = np.asarray(targets, dtype=np.float64).reshape(-1, 3)
    times = np.asarray(landing, dtype=np.float64).reshape(-1)
    if points.shape[0] == 0 or points.shape[0] != times.size:
        raise ValueError("目标体素与落位进度数量不一致。")
    limit = max(0.0, 1.0 - float(width))
    dim = None
    if restrict is None:
        visible = np.flatnonzero(base > float(visible_threshold))
    else:
        restricted = np.asarray(restrict)
        if restricted.dtype == bool:
            # 布尔掩码按 VTK 点序给出（与基线不透明度同一套展开）。
            restricted = np.flatnonzero(restricted.reshape(-1))
        restricted = np.asarray(restricted, dtype=np.int64).reshape(-1)
        restricted = np.unique(restricted[(restricted >= 0) & (restricted < base.size)])
        if restricted.size == 0:
            return ArrivalField(np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32))
        above = base[restricted] > float(visible_threshold)
        visible = restricted[above]
        dim = restricted[~above]
    if visible.size == 0 and (dim is None or dim.size == 0):
        return ArrivalField(np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32))
    late = None
    if visible.size > MAX_REVEAL_VISIBLE:
        keep = np.argpartition(base[visible], -MAX_REVEAL_VISIBLE)[-MAX_REVEAL_VISIBLE:]
        overflow = np.ones(visible.size, dtype=bool)
        overflow[keep] = False
        late = visible[overflow]
        visible = visible[keep]
    if visible.size:
        scale = np.asarray(spacing, dtype=np.float64)
        offset = np.asarray(origin, dtype=np.float64)
        tree = cKDTree(points)
        distance = np.empty(visible.size, dtype=np.float32)
        nearest = np.empty(visible.size, dtype=np.int64)
        for start in range(0, visible.size, REVEAL_QUERY_CHUNK):
            stop = min(visible.size, start + REVEAL_QUERY_CHUNK)
            ix, iy, iz = np.unravel_index(visible[start:stop], sizes, order="F")
            coords = np.empty((stop - start, 3), dtype=np.float64)
            coords[:, 0] = ix * scale[0] + offset[0]
            coords[:, 1] = iy * scale[1] + offset[1]
            coords[:, 2] = iz * scale[2] + offset[2]
            found, index = tree.query(coords, k=1, workers=-1)
            distance[start:stop] = found
            nearest[start:stop] = index
        span = max(float(distance.max()), 1e-6)
        arrival = times[nearest] + float(distance_term) * distance.astype(np.float64) / span
        np.clip(arrival, 0.0, limit, out=arrival)
        arrival = arrival.astype(np.float32)
        order = np.argsort(arrival, kind="stable")
        visible = visible[order]
        arrival = arrival[order]
    else:
        visible = np.zeros(0, dtype=np.int64)
        arrival = np.zeros(0, dtype=np.float32)
    if dim is not None and dim.size:
        # 低于可见阈值的体素在末段窗口里均匀淡入：全部在进度 1 之前完成，没有末帧跳变，
        # 也不会像统一放在上限那样让最后一帧一次写入几百万个体素。
        rank = np.linspace(0.0, 1.0, dim.size, dtype=np.float64)
        dim_arrival = np.clip(
            limit - DIM_ARRIVAL_SPAN * (1.0 - rank), 0.0, limit
        ).astype(np.float32)
        visible = np.concatenate((visible, dim))
        arrival = np.concatenate((arrival, dim_arrival))
        order = np.argsort(arrival, kind="stable")
        visible = visible[order]
        arrival = arrival[order]
    if late is not None and late.size:
        # 超出上限的暗体素统一在末段淡入；limit 不小于任何已算出的到达时间，拼接后仍升序。
        visible = np.concatenate((visible, late))
        arrival = np.concatenate((arrival, np.full(late.size, limit, dtype=np.float32)))
    return ArrivalField(
        np.ascontiguousarray(visible, dtype=np.int64),
        np.ascontiguousarray(arrival, dtype=np.float32),
    )


__all__ = [
    "DEFAULT_INTRO_FLOOR",
    "DEFAULT_INTRO_SHARPNESS",
    "DEFAULT_REVEAL_DISTANCE_TERM",
    "DEFAULT_REVEAL_VISIBLE_THRESHOLD",
    "DIM_ARRIVAL_SPAN",
    "MAX_INTRO_CANDIDATES",
    "MAX_REVEAL_VISIBLE",
    "ArrivalField",
    "RevealCursor",
    "build_arrival_field",
    "display_positions",
    "glide_factor",
    "intro_world_positions",
    "reindex_display_arrays",
    "restrict_mask_to_grid",
    "reveal_factor",
    "sample_intro_targets",
    "shifted_origin",
    "smoothstep01",
    "vtk_flat_indices",
]
