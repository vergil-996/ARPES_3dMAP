# -*- coding: utf-8 -*-
"""曲线页缩放 / 平移的纯逻辑（不导入 Qt / matplotlib，可单独单测）。

每个视图一份 :class:`CurveZoomState`：

- ``baseline``：页面创建时曲线的自动范围 ``(x0, x1, y0, y1)``（轴可能反向）。
- ``requested``：用户设定的横 / 纵轴放大倍率（各 ≥ 1.0）——输入框显示的就是它。
- ``scale``：滚轮在其上叠加的统一缩放（> 0）。
- 窗口以「相对 baseline 的比例区间」保存，因此同页数据刷新换基线后相对位置不变。

不变式：窗口 ⊆ baseline；有效倍率 ≥ 1；``requested`` 只会被 :meth:`CurveZoomState.set_ratio`
与换页改写——滚轮 / 平移 / 复位 / 触底一律不改写。
"""
from __future__ import annotations

import math
from typing import Any, Dict, Optional, Tuple

#: 有效倍率与 1.0 的判定容差：避免 ``r * (1 / r)`` 的浮点尾差把窗口缩得比基线略小。
_EPS = 1e-12
#: 有效倍率上限：防止窗口宽度被缩到浮点无法分辨。
MAX_EFFECTIVE = 1.0e6
#: 用户设定倍率上限。
MAX_REQUESTED = 1.0e6
#: 滚轮每格（120 角度单位）的缩放系数。
WHEEL_STEP = 1.25
#: 「纵轴 ÷ 横轴」比例的允许范围：与单轴设定倍率上限一致。
MIN_AXIS_RATIO = 1.0 / MAX_REQUESTED
MAX_AXIS_RATIO = MAX_REQUESTED

Window = Tuple[float, float, float, float]


def ratio_from_requested(requested: Any) -> float:
    """由设定倍率 ``(横, 纵)`` 换算「纵轴 ÷ 横轴」比例；无效输入返回 1.0。"""
    try:
        ratio_x, ratio_y = float(requested[0]), float(requested[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return 1.0
    if not (math.isfinite(ratio_x) and math.isfinite(ratio_y)):
        return 1.0
    if ratio_x <= 0.0 or ratio_y <= 0.0:
        return 1.0
    return ratio_y / ratio_x


def requested_from_ratio(ratio: Any) -> Optional[Tuple[float, float]]:
    """把「纵轴 ÷ 横轴」比例换算成设定倍率 ``(横, 纵)``：较小轴固定 1×。

    比例夹到 ``[MIN_AXIS_RATIO, MAX_AXIS_RATIO]``；非数字、非有限值或 ≤ 0 返回 None。
    """
    try:
        value = float(ratio)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value <= 0.0:
        return None
    value = _clamp(value, MIN_AXIS_RATIO, MAX_AXIS_RATIO)
    if value >= 1.0:
        return (1.0, value)
    return (1.0 / value, 1.0)


def wheel_factor(steps: Any, base: float = WHEEL_STEP) -> float:
    """把滚轮格数换算成缩放系数（向上滚为放大，> 1）；无效输入返回 1.0。"""
    try:
        value = float(steps)
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(value) or value == 0.0:
        return 1.0
    return float(base) ** value


def _clamp(value: float, low: float, high: float) -> float:
    return min(max(value, low), high)


class CurveZoomState:
    """一个曲线视图的缩放 / 平移状态。"""

    def __init__(self) -> None:
        self._baseline: Optional[Window] = None
        self._requested: Tuple[float, float] = (1.0, 1.0)
        self._scale: float = 1.0
        #: 当前窗口在 baseline 里的比例区间 (fx0, fx1, fy0, fy1)，0 ≤ fx0 < fx1 ≤ 1。
        self._fractions: Tuple[float, float, float, float] = (0.0, 1.0, 0.0, 1.0)

    # ---- 查询 ---------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._baseline is not None

    @property
    def baseline(self) -> Optional[Window]:
        return self._baseline

    @property
    def requested(self) -> Tuple[float, float]:
        return self._requested

    @property
    def scale(self) -> float:
        return self._scale

    @staticmethod
    def _effective(ratio: float, scale: float) -> float:
        value = float(ratio) * float(scale)
        if value <= 1.0 + _EPS:
            return 1.0
        return min(value, MAX_EFFECTIVE)

    def effective(self) -> Tuple[float, float]:
        """当前横 / 纵轴的有效放大倍率（各 ≥ 1.0）。"""
        return (
            self._effective(self._requested[0], self._scale),
            self._effective(self._requested[1], self._scale),
        )

    def window(self) -> Optional[Window]:
        """当前可见窗口的数据坐标 (x0, x1, y0, y1)；尚无基线时为 None。"""
        if self._baseline is None:
            return None
        bx0, bx1, by0, by1 = self._baseline
        fx0, fx1, fy0, fy1 = self._fractions
        return (
            self._interpolate(bx0, bx1, fx0),
            self._interpolate(bx0, bx1, fx1),
            self._interpolate(by0, by1, fy0),
            self._interpolate(by0, by1, fy1),
        )

    @staticmethod
    def _interpolate(low: float, high: float, fraction: float) -> float:
        """基线上的比例位置换算成数据坐标；比例 0 / 1 时精确等于基线端点。"""
        if fraction <= 0.0:
            return low
        if fraction >= 1.0:
            return high
        return low + fraction * (high - low)

    def at_baseline(self) -> bool:
        """窗口是否等于基线（放大前的视图）。"""
        return self._fractions == (0.0, 1.0, 0.0, 1.0)

    @property
    def aspect_ratio(self) -> float:
        """当前设定倍率之比（纵轴 ÷ 横轴）。"""
        return ratio_from_requested(self._requested)

    def snapshot(self) -> Dict[str, Any]:
        window = self.window()
        return {
            "available": self.available,
            "requested": [float(self._requested[0]), float(self._requested[1])],
            "aspect_ratio": self.aspect_ratio,
            "effective": list(self.effective()),
            "baseline": list(self._baseline) if self._baseline is not None else None,
            "window": list(window) if window is not None else None,
        }

    # ---- 基线 ---------------------------------------------------------
    def capture_baseline(self, x0: Any, x1: Any, y0: Any, y1: Any, *, new_page: bool = False) -> bool:
        """记录曲线的自动范围。

        ``new_page`` 为真（换页或首次渲染）时同时把设定倍率与滚轮缩放复位；
        否则视为同页数据刷新：保留倍率与窗口的相对位置。范围无效时保持原状并返回 False。
        """
        try:
            values = (float(x0), float(x1), float(y0), float(y1))
        except (TypeError, ValueError):
            return False
        if not all(math.isfinite(value) for value in values):
            return False
        if values[1] == values[0] or values[3] == values[2]:
            return False
        first = self._baseline is None
        self._baseline = values
        if new_page or first:
            self._requested = (1.0, 1.0)
            self._scale = 1.0
            self._fractions = (0.0, 1.0, 0.0, 1.0)
        return True

    def on_new_page(self) -> None:
        """换页：清空基线并复位设定倍率与滚轮缩放（宿主随后重新采集基线）。"""
        self._baseline = None
        self._requested = (1.0, 1.0)
        self._scale = 1.0
        self._fractions = (0.0, 1.0, 0.0, 1.0)

    # ---- 操作 ---------------------------------------------------------
    @staticmethod
    def _anchor_fraction(value: Any, low: float, high: float, start: float, size: float) -> float:
        """锚点在当前窗口里的相对位置（0..1）；未知或落在窗口外时取窗口中心 / 边界。"""
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 0.5
        span = high - low
        if not math.isfinite(number) or span == 0.0:
            return 0.5
        return _clamp((number - low) / span, 0.0, 1.0)

    @staticmethod
    def _rescale_axis(start: float, end: float, old_size: float, new_size: float, anchor: float) -> Tuple[float, float]:
        """按「锚点保持同一相对位置」重算单轴窗口；尺寸未变（已触底）时原样不动。"""
        if abs(new_size - old_size) <= _EPS:
            return start, end
        anchor_fraction = start + anchor * old_size
        new_start = _clamp(anchor_fraction - anchor * new_size, 0.0, 1.0 - new_size)
        return new_start, min(1.0, new_start + new_size)

    def wheel(self, factor: Any, anchor_x: Any = None, anchor_y: Any = None) -> bool:
        """以光标数据坐标为锚点统一缩放；返回窗口是否变化。

        滚轮只改 ``scale``：某轴先触及缩小上限（有效倍率回到 1）时该轴窗口保持不动、
        另一轴继续缩放；两轴都触底后不再变化，且不改写用户设定倍率。
        """
        if self._baseline is None:
            return False
        try:
            value = float(factor)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(value) or value <= 0.0 or abs(value - 1.0) <= _EPS:
            return False
        largest = max(self._requested)
        floor = 1.0 / largest
        cap = max(MAX_EFFECTIVE / largest, floor)
        new_scale = _clamp(self._scale * value, floor, cap)
        old = self._fractions
        old_ex, old_ey = self.effective()
        new_ex = self._effective(self._requested[0], new_scale)
        new_ey = self._effective(self._requested[1], new_scale)
        old_sx, old_sy = 1.0 / old_ex, 1.0 / old_ey
        new_sx, new_sy = 1.0 / new_ex, 1.0 / new_ey
        window = self.window()
        assert window is not None
        anchor_u = self._anchor_fraction(anchor_x, window[0], window[1], old[0], old_sx)
        anchor_v = self._anchor_fraction(anchor_y, window[2], window[3], old[2], old_sy)
        fx0, fx1 = self._rescale_axis(old[0], old[1], old_sx, new_sx, anchor_u)
        fy0, fy1 = self._rescale_axis(old[2], old[3], old_sy, new_sy, anchor_v)
        new = (fx0, fx1, fy0, fy1)
        self._scale = new_scale
        if new == old:
            return False
        self._fractions = new
        return True

    def pan(self, dx: Any, dy: Any) -> bool:
        """整体平移窗口（数据坐标增量），贴到基线边界即停；返回窗口是否变化。"""
        if self._baseline is None:
            return False
        bx0, bx1, by0, by1 = self._baseline
        try:
            shift_x = float(dx) / (bx1 - bx0)
            shift_y = float(dy) / (by1 - by0)
        except (TypeError, ValueError, ZeroDivisionError):
            return False
        if not (math.isfinite(shift_x) and math.isfinite(shift_y)):
            return False
        fx0, fx1, fy0, fy1 = self._fractions
        size_x, size_y = fx1 - fx0, fy1 - fy0
        new_fx0 = _clamp(fx0 + shift_x, 0.0, 1.0 - size_x)
        new_fy0 = _clamp(fy0 + shift_y, 0.0, 1.0 - size_y)
        new = (new_fx0, min(1.0, new_fx0 + size_x), new_fy0, min(1.0, new_fy0 + size_y))
        if new == self._fractions:
            return False
        self._fractions = new
        return True

    @staticmethod
    def _clamp_requested(value: Any) -> float:
        try:
            number = float(value)
        except (TypeError, ValueError):
            return 1.0
        if not math.isfinite(number) or number < 1.0:
            return 1.0
        return min(number, MAX_REQUESTED)

    def set_ratio(self, ratio_x: Any, ratio_y: Any) -> bool:
        """写入用户设定的横 / 纵轴倍率（各夹到 ≥ 1.0）；窗口中心保持不变。

        ``scale`` 不变：滚轮缩放叠加在设定倍率之上。返回设定倍率或窗口是否变化。
        """
        if self._baseline is None:
            return False
        new_requested = (self._clamp_requested(ratio_x), self._clamp_requested(ratio_y))
        requested_changed = new_requested != self._requested
        self._requested = new_requested
        ex, ey = self.effective()
        size_x, size_y = 1.0 / ex, 1.0 / ey
        fx0, fx1, fy0, fy1 = self._fractions
        center_x, center_y = (fx0 + fx1) / 2.0, (fy0 + fy1) / 2.0
        new_fx0 = _clamp(center_x - size_x / 2.0, 0.0, 1.0 - size_x)
        new_fy0 = _clamp(center_y - size_y / 2.0, 0.0, 1.0 - size_y)
        new = (new_fx0, min(1.0, new_fx0 + size_x), new_fy0, min(1.0, new_fy0 + size_y))
        changed = requested_changed or new != self._fractions
        self._fractions = new
        return changed

    def set_aspect_ratio(self, ratio: Any) -> bool:
        """写入「纵轴 ÷ 横轴」比例（较小轴固定 1×）；无效输入返回 False。"""
        pair = requested_from_ratio(ratio)
        if pair is None:
            return False
        return self.set_ratio(pair[0], pair[1])

    def reset_view(self) -> bool:
        """回到放大前的视图（基线窗口）；不清除用户设定倍率。返回窗口是否变化。"""
        if self._baseline is None:
            return False
        self._scale = 1.0 / max(self._requested)
        full = (0.0, 1.0, 0.0, 1.0)
        changed = self._fractions != full
        self._fractions = full
        return changed


__all__ = [
    "MAX_AXIS_RATIO",
    "MAX_EFFECTIVE",
    "MAX_REQUESTED",
    "MIN_AXIS_RATIO",
    "WHEEL_STEP",
    "CurveZoomState",
    "ratio_from_requested",
    "requested_from_ratio",
    "wheel_factor",
]
