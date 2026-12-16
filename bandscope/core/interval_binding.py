# -*- coding: utf-8 -*-
"""显示底栏区间绑定的可选协议（契约外扩展，2.0-rc1 契约保持不变）。

页型提供者（``ext.page_types`` 贡献项）可选实现::

    def interval_binding(page, axes, *, kind) -> Optional[IntervalBinding]

``kind`` 取 ``"time"``（时间轴 / 扫描轴）或 ``"axis"``（当前页空间轴）；
返回 ``None`` 表示该页不使用对应底栏。绑定器只经页面提供者注册表向下调用，
不在通用层硬编码任何业务 ``page_kind`` 分派。

这是契约 2.0-rc1 之外的可选扩展协议：未实现该方法的页型保持既有行为，
对应底栏安全降级为禁用；不得修改 ``bandscope/contracts/**``。

共享纯库规则：零 Qt/VTK 导入、模块导入期零副作用、无业务页型分派。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping

from bandscope.core.axis_interval import AxisInterval, AxisSpace

INTERVAL_KIND_TIME = "time"
INTERVAL_KIND_AXIS = "axis"
INTERVAL_KINDS = (INTERVAL_KIND_TIME, INTERVAL_KIND_AXIS)


@dataclass(frozen=True)
class IntervalBinding:
    """一个页面在某条底栏上的区间绑定结果。

    - ``kind``：``time`` 或 ``axis``；
    - ``space``：该页当前可编辑轴的物理空间（含标签、单位与采样坐标）；
    - ``interval``：从页面参数恢复出的当前区间；
    - ``editable``：底栏是否可编辑；为假时控件按禁用态同步；
    - ``write``：把新区间翻译成该页要写回的 params 映射。
    """

    kind: str
    space: AxisSpace
    interval: AxisInterval
    editable: bool
    write: Callable[[AxisInterval], Mapping[str, Any]]


__all__ = [
    "INTERVAL_KIND_TIME",
    "INTERVAL_KIND_AXIS",
    "INTERVAL_KINDS",
    "IntervalBinding",
]
