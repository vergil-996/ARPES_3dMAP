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
    "canvas.selection_toolbar",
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
        "anchor:tool.preset_3d",
        "anchor:tool.reset",
        "anchor:tool.axes",
        "anchor:tool.flip",
        "anchor:tool.focus",
    ),
    "canvas.selection_toolbar": (
        "anchor:sel.edc",
        "anchor:sel.slice_dos",
        "anchor:sel.new_region",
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

#: 菜单锚点到子菜单标题的映射：宿主按锚点把动作收进同一个真实子菜单。
#: 没有可贡献动作时，宿主不创建该子菜单（1.x「无可用动作时整块隐藏」的等价语义）。
SUBMENU_TITLES: Mapping[str, str] = {
    "anchor:ctx.analysis_submenu": "处理分析",
}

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
    #: 当前打开的视图数量（「专注画布」等工具要求至少两个视图）。
    view_count: int = 0
    #: 当前页面的参数快照（只读），供按页面参数的可见性判定使用。
    page_params: Mapping[str, Any] = field(default_factory=dict)
    #: 当前画布上处于激活状态的工具 ID。
    active_tool_ids: Tuple[str, ...] = ()
    #: 当前数据源扫描轴的帧数（静态数据为 0 或 1）。
    scan_frames: int = 0
    #: 可返回的 3D 来源页（切片页「返回 3D」用），无有效来源时为 None。
    return_3d_page_id: Optional[str] = None


@dataclass(frozen=True)
class VisibilityPredicate:
    """声明式可见性条件；``predicate`` 为自定义纯函数时优先调用。"""

    view_kinds: Optional[Tuple[str, ...]] = None
    has_source: Optional[bool] = None
    page_kinds: Optional[Tuple[str, ...]] = None
    #: 要求当前至少打开这么多个视图。
    min_view_count: Optional[int] = None
    #: 要求这些工具中至少有一个处于激活状态。
    tool_ids: Optional[Tuple[str, ...]] = None
    #: 要求扫描轴至少有这么多帧（切片内强度积分要求 >= 2）。
    min_scan_frames: Optional[int] = None
    predicate: Optional[Callable[[WorkspaceContext], bool]] = None

    def matches(self, context: WorkspaceContext) -> bool:
        if self.view_kinds is not None and context.view_kind not in self.view_kinds:
            return False
        if self.has_source is not None and bool(context.has_source) is not self.has_source:
            return False
        if self.page_kinds is not None and context.page_kind not in self.page_kinds:
            return False
        if self.min_view_count is not None and int(context.view_count) < int(self.min_view_count):
            return False
        if self.tool_ids is not None:
            active = set(context.active_tool_ids or ())
            if not any(tool_id in active for tool_id in self.tool_ids):
                return False
        if self.min_scan_frames is not None and int(context.scan_frames) < int(self.min_scan_frames):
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
    #: 与 ``when`` 同构的启用条件：不可见时隐藏，可见但不满足时保留并禁用。
    enabled_when: Optional[VisibilityPredicate] = None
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

    def refresh_slots(self) -> None:
        """刷新全部宿主槽位与窗口内容（仅当前 core.workspace 提供者可经服务代理调用）。"""

    def build_context_menu(self, slot_id: str, parent: Any = None) -> Any:
        """按槽位贡献构建右键菜单并返回宿主菜单对象（仅当前 core.workspace 提供者可经服务代理调用）。"""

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


# --------------------------------------------------------------------------- 通用参数编辑器协议


@dataclass(frozen=True)
class ParameterEditorContext:
    """宿主传给插件自定义参数编辑器的受限上下文（不含其他插件的 PluginContext）。"""

    node_id: str
    method_id: str
    revision: int
    params: Mapping[str, Any]
    schema: Optional[Any] = None
    data_shape: Optional[Tuple[int, ...]] = None
    axes: Tuple[Any, ...] = ()
    on_draft_changed: Optional[Callable[[Mapping[str, Any]], None]] = None
    on_commit: Optional[Callable[[Mapping[str, Any]], None]] = None
    on_preview: Optional[Callable[[Mapping[str, Any]], None]] = None


class CustomParameterEditor(Protocol):
    """插件提供的完整自定义参数编辑器（与自动表单共用草稿、提交校验、预览及释放协议）。"""

    def widget(self) -> Any:
        ...

    def load_params(self, params: Mapping[str, Any], *, revision: int) -> None:
        ...

    def draft_params(self) -> Mapping[str, Any]:
        ...

    def dispose(self) -> None:
        """重载或销毁前断开信号、停止计时器与预览任务，绝不触发迟到提交。"""


CustomParameterEditorFactory = Callable[[Any, ParameterEditorContext], CustomParameterEditor]
