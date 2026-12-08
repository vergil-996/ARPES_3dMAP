"""绘制比例：三根轴的世界长度、spacing 与二维宽高比。

只依赖 numpy，不导入 Qt / VTK。三维体渲染、二维切片、切片定位小图、出版图与
Blender 导出都从这里取同一份世界长度与 spacing，避免各算各的而互相错位。

「绘制比例」回答一个问题：数据体在画面上每根轴画多长。默认长度由坐标来源与
单位推导（见 resolve_default），用户拉伸存成相对默认的倍率（DrawingRatio），
因此重新分配轴或重新定标后默认长度重算、倍率仍然有效，「是否正好等于默认」
也永远可判定。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional

import numpy as np

#: 默认比例下最长轴的世界长度；沿用历史「每轴跨 200 单位」的量级，稳定相机、
#: 不透明度参考距离与 Blender 换算。
WORLD_SPAN = 200.0

#: 参与绘制的三根轴，按数据数组的维度顺序（X、Y、E）。
AXES = ("X", "Y", "E")

#: 切片法向（slice_info["axis"]）→ 该切片显示的两根轴（横轴, 纵轴）。
SLICE_AXIS_PAIRS = {0: ("Y", "E"), 1: ("X", "E"), 2: ("X", "Y")}

#: 手动拉伸倍率的允许范围；超出即视为非法值。
RATIO_MIN = 1e-3
RATIO_MAX = 1e3

#: 判定「正好等于默认」的容差（倍率以 1.0 为基准，等价于相对容差）。
DEFAULT_TOLERANCE = 1e-9

#: 界面把接近默认的拉伸吸附回 1.0 的容差（±1%）。
SNAP_TOLERANCE = 0.01

#: 三条默认规则分支的名字，供界面说明判定依据。
BRANCH_SAME_UNIT = "same_unit"
BRANCH_PAIR_AVERAGE = "pair_average"
BRANCH_EQUAL = "equal"


def validated_ratio(value) -> float:
    """把用户输入规整成合法倍率；非法值抛 ValueError。"""

    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("绘制比例必须是数字。") from None
    if not math.isfinite(number):
        raise ValueError("绘制比例必须是有限值。")
    if number <= 0.0:
        raise ValueError("绘制比例必须为正数。")
    if number < RATIO_MIN or number > RATIO_MAX:
        raise ValueError(
            f"绘制比例超出允许范围（{RATIO_MIN:g} ~ {RATIO_MAX:g}）。"
        )
    return number


def snapped_ratio(value, *, tolerance: float = SNAP_TOLERANCE) -> float:
    """接近默认（1.0）的倍率吸附到 1.0，方便用户回到正好默认。"""

    number = validated_ratio(value)
    return 1.0 if abs(number - 1.0) <= float(tolerance) else number


@dataclass(frozen=True)
class DrawingRatio:
    """相对默认长度的拉伸倍率；1.0 表示默认比例。"""

    x: float = 1.0
    y: float = 1.0
    e: float = 1.0

    def __post_init__(self):
        for name in ("x", "y", "e"):
            object.__setattr__(self, name, validated_ratio(getattr(self, name)))

    def as_tuple(self) -> tuple:
        return (self.x, self.y, self.e)

    def as_mapping(self) -> dict:
        return {"x": float(self.x), "y": float(self.y), "e": float(self.e)}

    def with_axis(self, axis: str, value) -> "DrawingRatio":
        """返回替换某一轴倍率的新比例；其余轴保持不变。"""

        key = str(axis).strip().upper()
        if key not in AXES:
            raise ValueError(f"未知轴：{axis}")
        return DrawingRatio(**{**self.as_mapping(), key.lower(): validated_ratio(value)})

    def is_default(self, *, tolerance: float = DEFAULT_TOLERANCE) -> bool:
        return is_default(self, tolerance=tolerance)

    @classmethod
    def from_mapping(cls, data) -> "DrawingRatio":
        """从复现文件等处的映射恢复；缺字段按 1.0，非法值抛 ValueError。"""

        mapping = dict(data or {})
        return cls(
            x=mapping.get("x", 1.0),
            y=mapping.get("y", 1.0),
            e=mapping.get("e", 1.0),
        )


def is_default(ratio, *, tolerance: float = DEFAULT_TOLERANCE) -> bool:
    """三轴倍率是否都在容差内等于 1.0（正好默认比例）。"""

    if ratio is None:
        return True
    values = ratio.as_tuple() if isinstance(ratio, DrawingRatio) else tuple(ratio)
    return all(abs(float(value) - 1.0) <= float(tolerance) for value in values)


def normalized_unit(unit) -> str:
    """单位比较用的规范化文本：去空白 + 大小写归一，不做同义归并。"""

    return str(unit or "").strip().casefold()


def axis_span(values) -> float:
    """轴的首末跨度；不可用（少于两点、首末非有限）时返回 0.0。

    非均匀轴取首末跨度作为等效均匀长度，与二维切片 extent 的口径一致。
    """

    try:
        array = np.asarray(values, dtype=np.float64).reshape(-1)
    except (TypeError, ValueError):
        return 0.0
    if array.size < 2:
        return 0.0
    first, last = float(array[0]), float(array[-1])
    if not (math.isfinite(first) and math.isfinite(last)):
        return 0.0
    return float(abs(last - first))


def axis_has_physical_basis(coord_source, coord_unit, values) -> bool:
    """该轴能否按物理坐标定比例。

    必须是文件提供的坐标（coord_sources 为 file）、有显式单位、且跨度为正。
    索引回退轴一律视为无单位——否则会退回「按点数定比例」。
    """

    if str(coord_source or "").strip().lower() != "file":
        return False
    if not normalized_unit(coord_unit):
        return False
    return axis_span(values) > 0.0


@dataclass(frozen=True)
class AxisBasis:
    """单根轴的判定依据，供界面说明「为什么是这个比例」。"""

    axis: str
    unit: str
    span: float
    physical: bool
    length: float


@dataclass(frozen=True)
class DefaultRatio:
    """默认比例的判定结果：命中的分支与三轴长度。"""

    branch: str
    axes: tuple
    lengths: tuple

    def axis(self, name: str) -> AxisBasis:
        key = str(name).strip().upper()
        return next(item for item in self.axes if item.axis == key)


def resolve_default(coords, coord_sources=None, coord_units=None) -> DefaultRatio:
    """按坐标来源与单位推导默认绘制长度。

    分支（按顺序判定，命中即停）：

    - same_unit：三轴都有物理依据且单位全相同 → 按各自跨度比例。
    - pair_average：存在恰好一对轴有物理依据且单位相同 → 该对按跨度比例，
      第三轴取该对两轴长度的平均。
    - equal：其余情况 → 三轴长度相等（立方体）。

    三轴两两配对至多出现一对（两对同单位即三轴单位全相同，已归 same_unit），
    因此「那一对」唯一。结果整体缩放使最长轴等于 WORLD_SPAN。
    """

    coords = coords or {}
    sources = coord_sources or {}
    units = coord_units or {}

    spans, physical, unit_of = {}, {}, {}
    for axis in AXES:
        values = coords.get(axis)
        spans[axis] = axis_span(values)
        physical[axis] = axis_has_physical_basis(
            sources.get(axis), units.get(axis), values
        )
        unit_of[axis] = normalized_unit(units.get(axis)) if physical[axis] else ""

    if all(physical[axis] for axis in AXES) and len({unit_of[a] for a in AXES}) == 1:
        branch = BRANCH_SAME_UNIT
        lengths = {axis: spans[axis] for axis in AXES}
    else:
        pair = None
        for first, second in (("X", "Y"), ("X", "E"), ("Y", "E")):
            if physical[first] and physical[second] and unit_of[first] == unit_of[second]:
                pair = (first, second)
                break
        if pair is not None:
            branch = BRANCH_PAIR_AVERAGE
            lengths = {axis: 1.0 for axis in AXES}
            lengths[pair[0]] = spans[pair[0]]
            lengths[pair[1]] = spans[pair[1]]
            third = next(axis for axis in AXES if axis not in pair)
            lengths[third] = 0.5 * (lengths[pair[0]] + lengths[pair[1]])
        else:
            branch = BRANCH_EQUAL
            lengths = {axis: 1.0 for axis in AXES}

    longest = max(lengths.values())
    scale = WORLD_SPAN / longest if longest > 0.0 else WORLD_SPAN
    normalized = tuple(float(lengths[axis]) * scale for axis in AXES)
    axes = tuple(
        AxisBasis(
            axis=axis,
            unit=str(units.get(axis) or "").strip(),
            span=float(spans[axis]),
            physical=bool(physical[axis]),
            length=normalized[index],
        )
        for index, axis in enumerate(AXES)
    )
    return DefaultRatio(branch=branch, axes=axes, lengths=normalized)


def default_lengths(coords, coord_sources=None, coord_units=None) -> tuple:
    """默认绘制长度 (Lx, Ly, Le)，最长轴等于 WORLD_SPAN。"""

    return resolve_default(coords, coord_sources, coord_units).lengths


def world_lengths(ratio, default) -> tuple:
    """默认长度乘以用户倍率后的世界长度。"""

    values = (ratio or DrawingRatio()).as_tuple()
    return tuple(float(base) * float(value) for base, value in zip(default, values))


def source_default(core) -> DefaultRatio:
    """从 AnalyzerCore 风格的对象取默认比例判定结果（坐标、来源与单位）。"""

    return resolve_default(
        getattr(core, "coords", None),
        getattr(core, "coord_sources", None),
        getattr(core, "coord_units", None),
    )


def source_lengths(core, ratio=None) -> tuple:
    """默认长度乘以用户倍率后的世界长度。"""

    return world_lengths(ratio or DrawingRatio(), source_default(core).lengths)


def source_spacing(core, full_shape, ratio=None) -> tuple:
    """完整数据域每个采样点的世界间距。"""

    return world_spacing(full_shape, source_lengths(core, ratio))


def world_spacing(full_shape, lengths) -> tuple:
    """世界长度换算成每个采样点的世界间距；单点轴取 1.0（与历史一致）。"""

    result = []
    for axis in range(3):
        size = int(full_shape[axis])
        result.append(float(lengths[axis]) / (size - 1) if size > 1 else 1.0)
    return tuple(result)


def world_lengths_from_spacing(full_shape, spacing) -> tuple:
    """由 spacing 反推世界长度；单点轴沿用 world_spacing 的 1.0 约定。"""

    return tuple(
        float(spacing[axis]) * (int(full_shape[axis]) - 1)
        if int(full_shape[axis]) > 1
        else float(spacing[axis])
        for axis in range(3)
    )


def legacy_full_spacing(full_shape) -> tuple:
    """没有坐标与单位信息时的历史默认：每根轴都跨 WORLD_SPAN。

    只用于旧复现文件、旧 Blender 工程条目等拿不到比例信息的兼容路径。
    """

    sizes = tuple(int(size) for size in np.asarray(full_shape).reshape(-1)[:3])
    return tuple(WORLD_SPAN / (size - 1) if size > 1 else 1.0 for size in sizes)


def logical_to_world(bounds, spacing, *, shape=None, clamp: bool = True) -> Optional[list]:
    """逻辑（采样点）边界 → 世界坐标边界。"""

    if bounds is None:
        return None
    result = []
    for axis in range(3):
        low, up = float(bounds[axis * 2]), float(bounds[axis * 2 + 1])
        if clamp and shape is not None:
            axis_max = max(int(shape[axis]) - 1, 0)
            low = min(max(low, 0.0), float(axis_max))
            up = min(max(up, 0.0), float(axis_max))
        scale = float(spacing[axis])
        result.extend([low * scale, up * scale])
    return result


def world_to_logical(bounds, spacing, *, shape=None, clamp: bool = True) -> Optional[list]:
    """世界坐标边界 → 逻辑（采样点）边界。"""

    if bounds is None:
        return None
    result = []
    for axis in range(3):
        low, up = float(bounds[axis * 2]), float(bounds[axis * 2 + 1])
        scale = float(spacing[axis])
        if scale == 0.0:
            result.extend([0.0, 0.0])
            continue
        low, up = low / scale, up / scale
        if clamp and shape is not None:
            axis_max = max(int(shape[axis]) - 1, 0)
            low = min(max(low, 0.0), float(axis_max))
            up = min(max(up, 0.0), float(axis_max))
        result.extend([float(low), float(up)])
    return result


def axis_scales(coords, lengths) -> tuple:
    """每根轴「每物理单位的世界长度」；跨度不可用时返回 0.0。"""

    coords = coords or {}
    result = []
    for index, axis in enumerate(AXES):
        span = axis_span(coords.get(axis))
        result.append(float(lengths[index]) / span if span > 0.0 else 0.0)
    return tuple(result)


def xy_scales_equal(coords, lengths, *, tolerance: float = 1e-9) -> bool:
    """X 与 Y 的每物理单位世界长度是否相等（2D 实时旋转的可用条件）。

    旋转在索引空间里做，显示按世界长度贴图；两轴缩放不等时屏幕上的旋转角会
    变形，因此只有相等时才允许旋转。
    """

    scale_x, scale_y, _ = axis_scales(coords, lengths)
    if scale_x <= 0.0 or scale_y <= 0.0:
        return False
    largest = max(scale_x, scale_y)
    return abs(scale_x - scale_y) <= float(tolerance) * largest


def rotation_allowed(coord_units, ratio=None, *, tolerance: float = 1e-9) -> bool:
    """2D 实时旋转是否可用。

    旋转在索引空间里做，显示按世界长度贴图：

    - X 与 Y 的单位不同（含一有一无）→ 禁用：两轴不同量纲，旋转后的图形没有物理意义。
    - 用户把 X / Y 拉成不同倍率 → 禁用：屏幕上的旋转角会变形。
    - 其余情况（单位相同或都没有单位）→ 可用，与既有行为一致。
    """

    units = coord_units or {}
    if normalized_unit(units.get("X")) != normalized_unit(units.get("Y")):
        return False
    values = (ratio or DrawingRatio()).as_tuple()
    return abs(float(values[0]) - float(values[1])) <= float(tolerance)


def aspect_2d(axis_pair, coords, lengths) -> float:
    """二维切片的数值宽高比：纵轴每数据单位显示长度 ÷ 横轴每数据单位显示长度。

    axis_pair 是（横轴, 纵轴），coords 必须是**完整数据域**的坐标——裁剪页面显示
    的是子区间，跨度要用完整域的，否则比例会随裁剪变化。跨度不可用（单点轴或
    退化坐标）时回退 1.0。
    """

    horizontal, vertical = axis_pair
    index = {axis: position for position, axis in enumerate(AXES)}
    span_x = axis_span((coords or {}).get(horizontal))
    span_y = axis_span((coords or {}).get(vertical))
    if span_x <= 0.0 or span_y <= 0.0:
        return 1.0
    per_x = float(lengths[index[horizontal]]) / span_x
    per_y = float(lengths[index[vertical]]) / span_y
    if per_x <= 0.0:
        return 1.0
    return float(per_y / per_x)


def slice_aspect(slice_axis, coords, lengths) -> float:
    """按切片法向取对应的两根轴并给出数值宽高比。"""

    try:
        key = int(slice_axis)
    except (TypeError, ValueError):
        key = 2
    return aspect_2d(SLICE_AXIS_PAIRS.get(key, SLICE_AXIS_PAIRS[2]), coords, lengths)
