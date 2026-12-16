# -*- coding: utf-8 -*-
"""切片定位器场景的可选协议（契约外扩展，2.0-rc1 契约保持不变）。

页型提供者（``ext.page_types`` 贡献项）可选实现::

    def slice_locator_scene(page, data) -> Optional[SliceLocatorScene]

返回值描述当前页面 2D 视图左上角数据体小图需要的全部场景信息：轴向、轴空间、
区间、来源体积与显示参数。返回 ``None`` 表示该页不显示定位器；未实现该方法
的页型保持既有行为（定位器隐藏）。画布只经页面提供者注册表向下调用，不在
通用层硬编码任何业务 ``page_kind`` 分派。

共享纯库规则：零 Qt/VTK 导入、模块导入期零副作用、无业务页型分派。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional, Tuple

__all__ = ["SliceLocatorScene"]


@dataclass(frozen=True)
class SliceLocatorScene:
    """一个页面在切片定位器上的完整场景描述。

    - ``page_id``：页面标识（收起状态按页隔离）；
    - ``axis``：当前切片/积分轴下标（0/1/2）；
    - ``space``：可编辑轴的物理空间（``AxisSpace``）；
    - ``interval``：当前切片/积分区间（``AxisInterval``）；
    - ``volume``：与 2D 结果同源的三维数据体；
    - ``display``：``(levels, cmap, opacity_mode)`` 显示参数三元组；
    - ``include_zero``：体渲染是否包含零值；
    - ``flip_desired``：宿主「图像翻转」开关当前状态；
    - ``exact``：为假时定位器可走预览节流路径；
    - ``data_key``：体数据身份键（相同可复用降采样缓存）。
    """

    page_id: str = ""
    axis: int = 2
    space: Any = None
    interval: Any = None
    volume: Any = None
    display: Optional[Tuple[Any, ...]] = None
    include_zero: bool = False
    flip_desired: bool = False
    exact: bool = True
    data_key: Any = None
