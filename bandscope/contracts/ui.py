# -*- coding: utf-8 -*-
"""界面契约：UI 槽位、锚点、可见性条件、设置页与外壳服务。

这是 ``bandscope/contracts/`` 中唯一允许导入 PyQt5 的文件。导入本模块本身不创建
任何控件、菜单、线程或全局单例；控件工厂只在宿主调用时才实例化界面。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Sequence, Tuple

from PyQt5 import QtWidgets

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import Disposable, PluginContext

# --------------------------------------------------------------------------- 稳定槽位与锚点

#: 首版必须提供的稳定槽位。
SLOT_IDS: Tuple[str, ...] = (
    "top_toolbar.left",
    "top_toolbar.right",
    "sidebar.right.cards",
    "canvas.floating_toolbar",
    "canvas.bottom_bar",
    "canvas.context_menu",
    "page_tree.context_menu",
    "statusbar.left",
    "statusbar.right",
    "settings.categories",
)

#: 每个槽位必须暴露的标准锚点 ID。
ANCHOR_IDS: Mapping[str, Tuple[str, ...]] = {
    "top_toolbar.left": ("anchor:tb.open_data", "anchor:tb.source_switcher"),
    "top_toolbar.right": (
        "anchor:tb.theme",
        "anchor:tb.agent",
        "anchor:tb.blender",
        "anchor:tb.export",
        "anchor:tb.settings",
    ),
    "sidebar.right.cards": (
        "anchor:card.camera",
        "anchor:card.display_target",
        "anchor:card.levels",
        "anchor:card.opacity",
        "anchor:card.denoise",
    ),
    "canvas.floating_toolbar": (
        "anchor:tool.crop",
        "anchor:tool.selection",
        "anchor:tool.slice_xy",
        "anchor:tool.slice_xz",
        "anchor:tool.slice_yz",
        "anchor:tool.path_slice",
        "anchor:tool.rotation",
        "anchor:tool.edc",
        "anchor:tool.slice_dos",
        "anchor:tool.export",
    ),
    "canvas.bottom_bar": (
        "anchor:bottom.axis_interval",
        "anchor:bottom.timeline",
        "anchor:bottom.path_strip",
    ),
    "canvas.context_menu": (
        "anchor:ctx.analysis_submenu",
        "anchor:ctx.selection",
        "anchor:ctx.enhancement",
        "anchor:ctx.axis_title",
        "anchor:ctx.curve_ops",
        "anchor:ctx.recipe",
    ),
    "page_tree.context_menu": (
        "anchor:tree.open_view",
        "anchor:tree.duplicate",
        "anchor:tree.rename",
        "anchor:tree.group",
        "anchor:tree.delete",
    ),
    "statusbar.left": ("anchor:status.coords",),
    "statusbar.right": ("anchor:status.progress", "anchor:status.agent_pet"),
    "settings.categories": (
        "anchor:settings.general",
        "anchor:settings.plugins",
        "anchor:settings.providers",
        "anchor:settings.agent",
        "anchor:settings.updates",
    ),
}

#: 去噪卡片锚点：外部探针插件向它挂载按钮的位置。
DENOISE_CARD_ANCHOR = "anchor:card.denoise"

#: 相对锚点的位置。
ANCHOR_POSITIONS: Tuple[str, ...] = ("before", "after", "inside_header", "inside_footer")


@dataclass(frozen=True)
class AnchorSpec:
    """相对锚点。``relative_to`` 为 ``None`` 时表示槽位本身的末尾。"""

    relative_to: Optional[str] = None
    position: str = "after"

    def __post_init__(self) -> None:
        if self.position not in ANCHOR_POSITIONS:
            raise ValueError(f"未知的锚点位置：{self.position}")


@dataclass(frozen=True)
class WorkspaceContext:
    """可见性判定用的只读上下文。"""

    view_kind: str = ""
    page_kind: str = ""
    has_source: bool = False
    source_id: Optional[str] = None
    page_id: Optional[str] = None
    view_id: Optional[str] = None


@dataclass(frozen=True)
class VisibilityPredicate:
    """声明式可见性条件；``predicate`` 为自定义纯函数时优先调用。"""

    view_kinds: Optional[Tuple[str, ...]] = None
    has_source: Optional[bool] = None
    page_kinds: Optional[Tuple[str, ...]] = None
    predicate: Optional[Callable[[WorkspaceContext], bool]] = None

    def matches(self, context: WorkspaceContext) -> bool:
        if self.view_kinds is not None and context.view_kind not in self.view_kinds:
            return False
        if self.has_source is not None and bool(context.has_source) is not self.has_source:
            return False
        if self.page_kinds is not None and context.page_kind not in self.page_kinds:
            return False
        if self.predicate is not None and not self.predicate(context):
            return False
        return True


#: 卡片/工具栏/底栏/设置页的控件工厂。
WidgetFactory = Callable[[QtWidgets.QWidget, PluginContext], QtWidgets.QWidget]

#: 菜单项/工具按钮的动作工厂。
ActionFactory = Callable[[PluginContext], Any]


@dataclass(frozen=True)
class SlotContribution:
    """向 ``ui.slot`` 扩展点贡献的一项界面元素。

    同锚点相对位置按 ``order`` 升序，再按 ``item_id`` 字典序稳定排序。
    ``widget_factory`` 与 ``action_factory`` 必须二选一。
    """

    item_id: str
    slot_id: str
    anchor: Optional[AnchorSpec] = None
    order: float = 100.0
    when: Optional[VisibilityPredicate] = None
    widget_factory: Optional[WidgetFactory] = None
    action_factory: Optional[ActionFactory] = None

    def __post_init__(self) -> None:
        if (self.widget_factory is None) == (self.action_factory is None):
            raise ValueError("SlotContribution 必须且只能提供 widget_factory 或 action_factory 之一")
        if self.slot_id not in SLOT_IDS:
            raise ValueError(f"未知的槽位 ID：{self.slot_id}")


@dataclass(frozen=True)
class SettingsPageSpec:
    """向 ``ext.settings_pages`` 扩展点贡献的设置页。

    ``category`` 取 ``settings.categories`` 槽位下的锚点 ID
    （如 ``anchor:settings.plugins``、``anchor:settings.providers``）。
    """

    page_id: str
    title: str
    category: str
    factory: WidgetFactory
    order: float = 100.0


#: 外壳结构性区域。左侧页面树面板与中央视图网格由 ``builtin.workspace``
#: 经 ``ext.shell_regions`` 贡献，外壳只负责承载与重排。
REGION_IDS: Tuple[str, ...] = ("region.left.pages", "region.center.views")


@dataclass(frozen=True)
class RegionContribution:
    """向 ``ext.shell_regions`` 贡献的结构性区域控件。"""

    region_id: str
    factory: WidgetFactory
    order: float = 100.0

    def __post_init__(self) -> None:
        if self.region_id not in REGION_IDS:
            raise ValueError(f"未知的区域 ID：{self.region_id}")


#: 契约规范 §1 使用的别名，与 ``SlotContribution`` 是同一结构。
SlotSpec = SlotContribution


@dataclass(frozen=True)
class CommandReceipt:
    """命令执行回执。"""

    ok: bool
    code: str
    message: str
    result: Any = None


class IShellService(Protocol):
    """``core.shell``：主窗口骨架、槽位宿主、命令与快捷键、主题与提示。"""

    def contribute_slot(self, contribution: SlotContribution) -> Disposable:
        """注册界面贡献；外壳负责主题样式、滚动区重排与停用销毁。"""

    def contribute_region(self, contribution: RegionContribution) -> Disposable:
        """注册结构性区域控件（左侧页面树面板、中央视图网格）。"""

    def list_slots(self) -> Sequence[str]:
        ...

    def list_anchors(self, slot_id: Optional[str] = None) -> Sequence[str]:
        ...

    def register_command(
        self,
        command_id: str,
        title: str,
        handler: Callable[..., Any],
        *,
        shortcut: str = "",
        when: Optional[VisibilityPredicate] = None,
    ) -> Disposable:
        ...

    def execute_command(self, command_id: str, **kwargs: Any) -> CommandReceipt:
        ...

    def show_toast(
        self,
        level: str,
        message: str,
        *,
        action_label: str = "",
        action_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        ...

    def current_theme(self) -> str:
        ...

    def set_theme(self, name: str) -> None:
        """主题变更后发布 ``shell.theme_changed`` 事件。"""

    def open_settings(self, page_id: str = "") -> None:
        ...

    def health_check(self) -> bool:
        """启动健康自检；内核要求全部核心服务返回 True 才算进入健康态。"""
