# -*- coding: utf-8 -*-
"""体数据入场叠加层的纯数值部分：目标体素抽样与场景坐标换算。

只依赖 NumPy，不导入 Qt / VTK：宿主会话、插件测试与没有图形环境的验收都可以
直接调用。

抽样按**显示亮度**加权：粒子优先落在色带亮端的体素上，汇聚后的点云才看得出
能带结构，纯背景不占用粒子。同一份数据、同一个种子得到同一组目标，所以「重播」
与第一次播放完全一致。
"""
from __future__ import annotations

from typing import Tuple

import numpy as np

#: 抽样前最多考虑的候选体素数；更大的数据体按固定步长均匀取候选，内存与耗时都有界。
MAX_INTRO_CANDIDATES = 4_000_000

#: 显示位置低于这个值的体素不参与抽样：纯背景不值得占用粒子。
DEFAULT_INTRO_FLOOR = 0.12

#: 抽样概率里显示位置的幂次：越大越偏向亮带，弱信号越不容易被抽到。
DEFAULT_INTRO_SHARPNESS = 1.6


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
) -> Tuple[np.ndarray, np.ndarray]:
    """按显示亮度加权抽 `count` 个体素（无放回）。

    返回 `(flat_indices, weights)`：`flat_indices` 是按 C 顺序（`[x, y, E]`）
    展开的体素下标，`weights` 是对应的显示位置。没有任何有限体素时返回空数组。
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
    step = max(1, int(np.ceil(flat.size / MAX_INTRO_CANDIDATES)))
    candidates = np.arange(0, flat.size, step, dtype=np.int64)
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


__all__ = [
    "DEFAULT_INTRO_FLOOR",
    "DEFAULT_INTRO_SHARPNESS",
    "MAX_INTRO_CANDIDATES",
    "display_positions",
    "intro_world_positions",
    "sample_intro_targets",
]
