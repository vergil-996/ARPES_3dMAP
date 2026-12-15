"""``builtin.data`` 界面贡献桥：模块级控件工厂与控制器注册表。

按协议 2.0 要求，``ui.slot`` 贡献项的工厂必须是模块级函数且不携带服务绑定方法；
工厂经注册表按贡献方 ``PluginContext.instance_token`` 找到本插件实例持有的
:class:``DataUiController``，控件延迟导入。注册表在插件停用时由 ``unregister_controller`` 清理。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

from bandscope.contracts.ui import AnchorSpec, SlotContribution

SLOT_OPEN_DATA = "anchor:tb.open_data"
SLOT_SOURCE_SWITCHER = "anchor:tb.source_switcher"
SLOT_AXIS_ASSIGNMENT = "builtin.data:axis_assignment"
SLOT_DRAWING_RATIO = "builtin.data:drawing_ratio"

#: instance_token -> DataUiController（不含 Qt 对象，停用时立即移除）。
_CONTROLLERS: Dict[str, Any] = {}


def register_controller(token: str, controller: Any) -> None:
    key = str(token or "").strip()
    if key:
        _CONTROLLERS[key] = controller


def unregister_controller(token: str) -> None:
    key = str(token or "").strip()
    if key:
        _CONTROLLERS.pop(key, None)


def controller_for(ctx: Any) -> Optional[Any]:
    token = str(getattr(ctx, "instance_token", "") or "").strip()
    if token and token in _CONTROLLERS:
        return _CONTROLLERS[token]
    plugin_id = str(getattr(ctx, "plugin_id", "") or "").strip()
    if plugin_id:
        for controller in _CONTROLLERS.values():
            if str(getattr(controller, "plugin_id", "") or "") == plugin_id:
                return controller
    return None


# --------------------------------------------------------------------------- 模块级工厂

def create_open_data_button(parent, ctx):
    from bandscope.builtin.data.widgets import OpenDataButton

    return OpenDataButton(parent, controller_for(ctx))


def create_source_switcher(parent, ctx):
    from bandscope.builtin.data.widgets import SourceSwitcherWidget

    return SourceSwitcherWidget(parent, controller_for(ctx))


def create_axis_assignment_button(parent, ctx):
    from bandscope.builtin.data.widgets import AxisAssignmentButton

    return AxisAssignmentButton(parent, controller_for(ctx))


def create_drawing_ratio_button(parent, ctx):
    from bandscope.builtin.data.widgets import DrawingRatioButton

    return DrawingRatioButton(parent, controller_for(ctx))


def build_slot_contributions() -> Tuple[SlotContribution, ...]:
    """数据插件向顶栏左侧贡献的四个稳定项（工厂均为模块级函数）。"""

    return (
        SlotContribution(
            item_id=SLOT_OPEN_DATA,
            slot_id="top_toolbar.left",
            order=100.0,
            widget_factory=create_open_data_button,
        ),
        SlotContribution(
            item_id=SLOT_SOURCE_SWITCHER,
            slot_id="top_toolbar.left",
            order=110.0,
            widget_factory=create_source_switcher,
        ),
        SlotContribution(
            item_id=SLOT_AXIS_ASSIGNMENT,
            slot_id="top_toolbar.left",
            anchor=AnchorSpec(relative_to=SLOT_SOURCE_SWITCHER, position="after"),
            order=120.0,
            widget_factory=create_axis_assignment_button,
        ),
        SlotContribution(
            item_id=SLOT_DRAWING_RATIO,
            slot_id="top_toolbar.left",
            anchor=AnchorSpec(relative_to=SLOT_SOURCE_SWITCHER, position="after"),
            order=130.0,
            widget_factory=create_drawing_ratio_button,
        ),
    )
