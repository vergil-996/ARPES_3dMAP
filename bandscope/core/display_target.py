# -*- coding: utf-8 -*-
"""显示目标的可选协议（契约外扩展，2.0-rc1 契约保持不变）。

页型提供者（``ext.page_types`` 贡献项）可选实现::

    def display_target(page) -> Optional[DisplayTarget]

用于声明页面当前可编辑的显示目标（例如路径切片页当前选中的分段）及其
显示样式。显示控制服务据此把色阶 / 色带卡片路由到目标；没有目标时保持
页面级显示样式不变。协议只描述样式快照与写回回调，不涉及任何界面控件。

``style`` 使用与显示样式一致的可选键：``levels``（black/gray/white 三元组，
混合多值分量可为 ``None``）、``colormap_range``、``intensity_map``、
``colormap``；``mixed`` 列出当前多值（各选中目标不一致）的字段名。
``write(updates)`` 接收只包含可写字段的局部更新映射，返回要经工作区写回的
页面参数映射。

共享纯库规则：零 Qt/VTK 导入、模块导入期零副作用、无业务页型分派。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Tuple

#: 显示目标可声明读写的样式键。
DISPLAY_TARGET_KEYS: Tuple[str, ...] = (
    "levels",
    "colormap",
    "colormap_range",
    "intensity_map",
)


def _no_write(_updates: Mapping[str, Any]) -> Mapping[str, Any]:
    return {}


@dataclass(frozen=True)
class DisplayTarget:
    """一个页面当前可编辑的显示目标及其样式读写协议。

    - ``style``：目标当前显示样式快照（可只含部分键；分量为 ``None`` 表示多值）；
    - ``write``：把局部样式更新翻译成页面参数映射的回调；
    - ``editable``：目标当前是否可编辑（例如路径页未选中任何分段时为假）；
    - ``writable``：该目标接受写入的样式键；
    - ``mixed``：当前多值字段名（field 名或 ``levels`` / ``colormap_range`` 等）；
    - ``target_id``：目标标识（诊断与测试用）。
    """

    style: Mapping[str, Any] = field(default_factory=dict)
    write: Callable[[Mapping[str, Any]], Mapping[str, Any]] = _no_write
    editable: bool = True
    writable: Tuple[str, ...] = DISPLAY_TARGET_KEYS
    mixed: Tuple[str, ...] = ()
    target_id: str = ""

    def supports(self, key: str) -> bool:
        """目标是否声明接受某个样式键的写入。"""

        return str(key) in self.writable


__all__ = ["DISPLAY_TARGET_KEYS", "DisplayTarget"]
