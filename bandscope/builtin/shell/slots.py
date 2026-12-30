# -*- coding: utf-8 -*-
"""稳定 UI 槽位与相对锚点宿主。

本模块实现冻结契约 `bandscope.contracts.ui` 的槽位语义：

- 每个槽位按其标准锚点顺序（`ANCHOR_IDS`）建立锚点单元（`AnchorCell`）；即使没有插件
  填充某个标准锚点，锚点单元也以占位形式留在槽位里，因此挂在该锚点下方的外部贡献
  在「空插件 / 仅基础插件」下也能稳定渲染在正确位置。
- 贡献项 `item_id` 等于锚点 ID 时填充该锚点主体；`anchor=AnchorSpec(relative_to=...)`
  的 `before` / `after` / `inside_header` / `inside_footer` 分别落到锚点前、锚点后、
  锚点单元的页眉区与页脚区；`anchor=None` 或 `relative_to=None` 追加到槽位末尾。
- 同一锚点相对位置按 `(order, item_id)` 升序稳定排序。
- `VisibilityPredicate` 每次刷新按当前 `WorkspaceContext` 判定，显隐后重新排布布局。
- 贡献项移除（插件停用、Disposable 释放）后刷新即销毁其控件，零残余。
"""
from __future__ import annotations

import weakref
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from PyQt5.QtCore import QSignalBlocker, QSize, Qt
from PyQt5.QtWidgets import (
    QAbstractButton,
    QAction,
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
    QWidgetAction,
)

import bandscope.ui.theme as theme
from bandscope.contracts.services import EXT_UI_SLOTS
from bandscope.contracts.ui import (
    ANCHOR_IDS,
    SLOT_IDS,
    AnchorSpec,
    SlotContribution,
    WorkspaceContext,
)

#: 槽位/菜单宿主到内部宿主桥的映射（键弱引用，宿主对象本身不持有原始服务或桥）。
_HOST_BRIDGES: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()


def _make_host_bridge(service: Any) -> Any:
    """为槽位宿主构造只提供安全读取入口的桥；桥只存于弱引用映射，不作为属性暴露。"""

    class _HostBridge:
        __slots__ = ()

        def workspace_context(self) -> WorkspaceContext:
            getter = getattr(service, "workspace_context", None)
            if callable(getter):
                try:
                    context = getter()
                    if isinstance(context, WorkspaceContext):
                        return context
                except Exception:
                    pass
            return WorkspaceContext()

        def slot_contributions(self, slot_id: str) -> List[SlotContribution]:
            getter = getattr(service, "slot_contributions", None)
            if not callable(getter):
                return []
            try:
                return list(getter(slot_id) or ())
            except Exception:
                return []

        def resolve_context(self, item: SlotContribution) -> Any:
            from bandscope.kernel.caller import caller_scope

            resolver = getattr(service, "_resolve_contribution_context", None)
            if not callable(resolver):
                return None
            with caller_scope("builtin.shell"):
                try:
                    return resolver(EXT_UI_SLOTS, item)
                except Exception:
                    return None

        def logger(self) -> Any:
            return getattr(service, "logger", None)

        def populate_regions(self, window: Any) -> None:
            populate = getattr(service, "populate_regions", None)
            if callable(populate):
                populate(window)

        def status_snapshot(self) -> Dict[str, Any]:
            getter = getattr(service, "status_snapshot", None)
            if not callable(getter):
                return {}
            try:
                return dict(getter() or {})
            except Exception:
                return {}

        def settings_get(self, key: str, default: Any = None) -> Any:
            getter = getattr(service, "_settings_get", None)
            if not callable(getter):
                return default
            try:
                return getter(key, default)
            except Exception:
                return default

        def settings_set(self, key: str, value: Any) -> bool:
            getter = getattr(service, "_settings_set", None)
            if not callable(getter):
                return False
            try:
                return bool(getter(key, value))
            except Exception:
                return False

        def notify_window_closing(self, window: Any) -> None:
            handler = getattr(service, "_on_main_window_closing", None)
            if callable(handler):
                handler(window)

    return _HostBridge()


def bind_slot_host(host: Any, service: Any) -> Any:
    """把宿主与内部桥关联（不把 service 或桥存到宿主属性上）。"""
    bridge = _make_host_bridge(service)
    _HOST_BRIDGES[host] = bridge
    return bridge


def bind_window_host(window: Any, service: Any) -> Any:
    """把主窗口与内部桥关联（窗口对象不持有原始外壳服务或桥属性）。"""
    bridge = _make_host_bridge(service)
    _HOST_BRIDGES[window] = bridge
    return bridge


def window_host_bridge(window: Any) -> Any:
    return _HOST_BRIDGES.get(window)


def _host_bridge(host: Any) -> Any:
    return _HOST_BRIDGES.get(host)


#: 槽位布局方向与用途。菜单槽位不在主窗口布局里，而是由 MenuSlotHost 承载。
SLOT_KINDS: Mapping[str, str] = {
    "top_toolbar.left": "horizontal",
    "top_toolbar.right": "horizontal",
    "sidebar.right.cards": "vertical",
    "canvas.floating_toolbar": "vertical",
    "canvas.selection_toolbar": "vertical",
    "canvas.bottom_bar": "vertical",
    "canvas.context_menu": "menu",
    "page_tree.context_menu": "menu",
    "statusbar.left": "horizontal",
    "statusbar.right": "horizontal",
    "settings.categories": "vertical",
}

#: 视图内悬浮工具栏的 1.x 视觉分组排布顺序（不改变冻结契约 ANCHOR_IDS）。
#: 对齐 v1.28.0 canvas_overlay.py 构造顺序：预设(3D/XY/XZ/YZ) → 重置 → 视图控件组
#: （显示坐标/图像翻转/Z 轴旋转）→ 路径 → 框选 → 裁剪 → 导出 → 专注画布。
_FLOATING_TOOLBAR_VISUAL_ORDER: Tuple[str, ...] = (
    "anchor:tool.preset_3d",
    "anchor:tool.slice_xy",
    "anchor:tool.slice_xz",
    "anchor:tool.slice_yz",
    "anchor:tool.reset",
    "anchor:tool.axes",
    "anchor:tool.flip",
    "anchor:tool.rotation",
    "anchor:tool.path_slice",
    "anchor:tool.selection",
    "anchor:tool.crop",
    "anchor:tool.edc",
    "anchor:tool.slice_dos",
    "anchor:tool.export",
    "anchor:tool.focus",
)

#: 悬浮工具栏视觉分组：相邻非空分组之间插入 18×1 分隔线（1.x 分组）。
_FLOATING_TOOLBAR_GROUPS: Mapping[str, str] = {
    "anchor:tool.preset_3d": "top",
    "anchor:tool.slice_xy": "top",
    "anchor:tool.slice_xz": "top",
    "anchor:tool.slice_yz": "top",
    "anchor:tool.reset": "top",
    "anchor:tool.axes": "view",
    "anchor:tool.flip": "view",
    "anchor:tool.rotation": "view",
    "anchor:tool.path_slice": "actions",
    "anchor:tool.selection": "actions",
    "anchor:tool.crop": "actions",
    "anchor:tool.edc": "actions",
    "anchor:tool.slice_dos": "actions",
    "anchor:tool.export": "actions",
    "anchor:tool.focus": "focus",
}

_FLOATING_TOOLBAR_PRESET_LABELS: Tuple[str, ...] = ("3D", "XY", "XZ", "YZ")
_FLOATING_TOOLBAR_TOOL_SIZE: Tuple[int, int] = (28, 26)
_FLOATING_TOOLBAR_PRESET_SIZE: Tuple[int, int] = (34, 26)

MENU_SLOT_IDS: Tuple[str, ...] = tuple(
    slot_id for slot_id, kind in SLOT_KINDS.items() if kind == "menu"
)


def _sort_key(item: SlotContribution) -> Tuple[float, str]:
    return (float(item.order), str(item.item_id))


@dataclass
class SlotPlan:
    """一次槽位排布方案：锚点顺序与各相对位置分桶。"""

    anchor_order: Tuple[str, ...] = ()
    anchor_items: Dict[str, List[SlotContribution]] = field(default_factory=dict)
    before: Dict[str, List[SlotContribution]] = field(default_factory=dict)
    after: Dict[str, List[SlotContribution]] = field(default_factory=dict)
    headers: Dict[str, List[SlotContribution]] = field(default_factory=dict)
    footers: Dict[str, List[SlotContribution]] = field(default_factory=dict)
    end_items: List[SlotContribution] = field(default_factory=list)


def plan_slot(slot_id: str, contributions: Sequence[SlotContribution]) -> SlotPlan:
    """把 `slot_id` 的贡献项排成确定性的锚点顺序与相对位置分桶。"""
    standard = list(ANCHOR_IDS.get(slot_id, ()))
    anchors: List[str] = list(standard)
    seen = set(anchors)
    items = [item for item in contributions if item.slot_id == slot_id]
    sorted_items = sorted(items, key=_sort_key)

    # 1) 显式填充的自定义锚点（item_id 以 anchor: 开头且 anchor 为 None）
    for item in sorted_items:
        if item.anchor is None and item.item_id.startswith("anchor:") and item.item_id not in seen:
            anchors.append(item.item_id)
            seen.add(item.item_id)
    # 2) 被 relative_to 引用但尚未出现的锚点（按字典序稳定追加）
    referenced = {
        item.anchor.relative_to
        for item in sorted_items
        if item.anchor is not None and item.anchor.relative_to
    }
    for anchor_id in sorted(referenced):
        if anchor_id not in seen:
            anchors.append(anchor_id)
            seen.add(anchor_id)

    plan = SlotPlan(
        anchor_order=tuple(anchors),
        anchor_items={anchor_id: [] for anchor_id in anchors},
        before={anchor_id: [] for anchor_id in anchors},
        after={anchor_id: [] for anchor_id in anchors},
        headers={anchor_id: [] for anchor_id in anchors},
        footers={anchor_id: [] for anchor_id in anchors},
    )
    buckets = {
        "before": plan.before,
        "after": plan.after,
        "inside_header": plan.headers,
        "inside_footer": plan.footers,
    }
    for item in sorted_items:
        if item.anchor is None:
            if item.item_id.startswith("anchor:") and item.item_id in plan.anchor_items:
                plan.anchor_items[item.item_id].append(item)
            else:
                plan.end_items.append(item)
            continue
        relative_to = item.anchor.relative_to
        if relative_to is None:
            plan.end_items.append(item)
            continue
        bucket = buckets.get(item.anchor.position)
        if bucket is None:
            plan.end_items.append(item)
            continue
        bucket[relative_to].append(item)
    return plan


def iter_planned(plan: SlotPlan) -> Iterable[Tuple[Optional[str], str, SlotContribution]]:
    """按槽位渲染顺序产出 `(anchor_id, position, contribution)`。"""
    for anchor_id in plan.anchor_order:
        for item in plan.before.get(anchor_id, ()):
            yield anchor_id, "before", item
        for item in plan.headers.get(anchor_id, ()):
            yield anchor_id, "inside_header", item
        for item in plan.anchor_items.get(anchor_id, ()):
            yield anchor_id, "anchor", item
        for item in plan.footers.get(anchor_id, ()):
            yield anchor_id, "inside_footer", item
        for item in plan.after.get(anchor_id, ()):
            yield anchor_id, "after", item
    for item in plan.end_items:
        yield None, "end", item


# --------------------------------------------------------------------------- 控件构造


def _same_window_buttons(widget: QWidget) -> List[QAbstractButton]:
    """贡献控件自身窗口内的按钮（排除弹出面板等独立顶层窗口里的按钮）。"""
    buttons: List[QAbstractButton] = []
    if isinstance(widget, QAbstractButton):
        buttons.append(widget)
    try:
        host_window = widget.window()
        for child in widget.findChildren(QAbstractButton):
            try:
                if child.window() is not host_window:
                    continue
            except Exception:
                continue
            if child not in buttons:
                buttons.append(child)
    except RuntimeError:
        pass
    return buttons


def _configure_floating_toolbar_button(button: QAbstractButton) -> None:
    """把悬浮工具栏按钮归一到 1.x 几何：普通工具与切片 28×26、3D 预设 34×26 nav_tab。"""
    if button is None:
        return
    label = str(button.text() or "").strip()
    try:
        button.setCursor(Qt.PointingHandCursor)
        button.setFocusPolicy(Qt.StrongFocus)
    except Exception:
        pass
    if label in _FLOATING_TOOLBAR_PRESET_LABELS:
        button.setProperty("bandscopeToolbarRole", "preset")
        button.setProperty("compactIconButton", True)
        size = _FLOATING_TOOLBAR_PRESET_SIZE if label == "3D" else _FLOATING_TOOLBAR_TOOL_SIZE
        button.setFixedSize(*size)
        try:
            if not str(button.styleSheet() or "").strip():
                button.setStyleSheet(theme.nav_tab_qss())
            if hasattr(button, "setIconSize"):
                button.setIconSize(QSize(16, 16))
        except Exception:
            pass
        if label == "3D" and isinstance(button, QToolButton):
            try:
                if not button.isCheckable():
                    button.setCheckable(True)
                if not button.isChecked():
                    button.setChecked(True)
            except Exception:
                pass
        return
    button.setProperty("bandscopeToolbarRole", "tool")
    button.setProperty("compactIconButton", True)
    button.setFixedSize(*_FLOATING_TOOLBAR_TOOL_SIZE)
    if hasattr(button, "setIconSize"):
        try:
            button.setIconSize(QSize(16, 16))
        except Exception:
            pass
    if isinstance(button, QToolButton):
        try:
            button.setAutoRaise(True)
            icon = button.icon()
            if button.text() and icon is not None and not icon.isNull():
                button.setToolButtonStyle(Qt.ToolButtonIconOnly)
                if not button.accessibleName():
                    button.setAccessibleName(label)
                if not button.toolTip():
                    button.setToolTip(label)
            elif not button.text() and icon is not None and not icon.isNull():
                button.setToolButtonStyle(Qt.ToolButtonIconOnly)
        except Exception:
            pass


def _normalize_floating_toolbar_widget(widget: QWidget, contribution: SlotContribution) -> QWidget:
    """对悬浮工具栏贡献控件应用 1.x 按钮几何与容器尺寸。"""
    if contribution.slot_id != "canvas.floating_toolbar" or not isinstance(widget, QWidget):
        return widget
    try:
        buttons = _same_window_buttons(widget)
        for button in buttons:
            _configure_floating_toolbar_button(button)
        if not isinstance(widget, QAbstractButton) and len(buttons) == 1:
            # 单按钮包装容器（如旋转工具）与按钮同尺寸，避免外层 34×30 撑开。
            target = buttons[0]
            widget.setFixedSize(target.width(), target.height())
        elif isinstance(widget, QAbstractButton):
            _configure_floating_toolbar_button(widget)
    except RuntimeError:
        pass
    return widget


def _widget_from_action(result: Any, contribution: SlotContribution) -> Optional[QWidget]:
    """把 `action_factory` 的返回物转成可放进槽位的控件。"""
    if isinstance(result, QWidget):
        return result
    if isinstance(result, QAction):
        button = QToolButton()
        button.setAutoRaise(True)
        button.setDefaultAction(result)
        button.setCursor(Qt.PointingHandCursor)
        if result.icon().isNull():
            button.setToolButtonStyle(Qt.ToolButtonTextOnly)
        else:
            button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
        if contribution.slot_id == "canvas.floating_toolbar":
            _configure_floating_toolbar_button(button)
        return button
    if isinstance(result, QMenu):
        button = QToolButton()
        button.setText(contribution.item_id.rsplit(":", 1)[-1] or contribution.item_id)
        button.setMenu(result)
        button.setPopupMode(QToolButton.InstantPopup)
        return button
    if callable(result):
        button = QToolButton()
        button.setText(contribution.item_id.rsplit(":", 1)[-1] or contribution.item_id)
        button.setToolTip(contribution.item_id)
        button.setAutoRaise(True)
        button.clicked.connect(lambda _checked=False, fn=result: fn())
        return button
    return None


def create_contribution_widget(
    contribution: SlotContribution,
    ctx: Any,
    parent: Optional[QWidget] = None,
    *,
    logger: Any = None,
) -> Optional[QWidget]:
    """按贡献项声明的工厂创建控件；失败时记录日志并返回 None（不中断外壳渲染）。"""
    if ctx is None:
        if logger is not None:
            logger.warning(
                "槽位贡献 %s 的贡献方上下文不可用，已跳过工厂调用。", contribution.item_id
            )
        return None
    from bandscope.kernel.caller import caller_scope

    try:
        with caller_scope(getattr(ctx, "plugin_id", None), context=ctx):
            if contribution.widget_factory is not None:
                widget = contribution.widget_factory(parent, ctx)
                if widget is None:
                    return None
                if not isinstance(widget, QWidget):
                    raise TypeError(
                        f"widget_factory 必须返回 QWidget，实际为 {type(widget).__name__}"
                    )
                if parent is not None and widget.parentWidget() is None:
                    widget.setParent(parent)
                if not widget.property("i18nScope"):
                    widget.setProperty("i18nScope", getattr(ctx, "plugin_id", ""))
                return _normalize_floating_toolbar_widget(widget, contribution)
            result = contribution.action_factory(ctx)
            widget = _widget_from_action(result, contribution)
            if widget is not None:
                widget = _normalize_floating_toolbar_widget(widget, contribution)
            return widget
    except Exception as exc:  # noqa: BLE001 - 单个插件控件失败不能拖垮整个外壳
        if logger is not None:
            logger.warning("槽位贡献 %s 创建失败：%s", contribution.item_id, exc)
        return None


def _action_for_menu(
    menu: QMenu, contribution: SlotContribution, ctx: Any, *, logger: Any = None
) -> Tuple[Optional[QAction], Optional[QMenu]]:
    """把贡献项转成菜单里的动作；返回 `(action, submenu)` 二者之一。"""
    if ctx is None:
        if logger is not None:
            logger.warning(
                "菜单贡献 %s 的贡献方上下文不可用，已跳过工厂调用。", contribution.item_id
            )
        return None, None
    from bandscope.kernel.caller import caller_scope

    try:
        with caller_scope(getattr(ctx, "plugin_id", None), context=ctx):
            if contribution.widget_factory is not None:
                widget = contribution.widget_factory(menu, ctx)
                if widget is None:
                    return None, None
                action = QWidgetAction(menu)
                action.setDefaultWidget(widget)
                return action, None
            result = contribution.action_factory(ctx)
            if isinstance(result, QMenu):
                return None, result
            if isinstance(result, QAction):
                if result.parent() is None:
                    result.setParent(menu)
                return result, None
            if isinstance(result, QWidget):
                action = QWidgetAction(menu)
                action.setDefaultWidget(result)
                return action, None
            if callable(result):
                label = contribution.item_id.rsplit(":", 1)[-1] or contribution.item_id
                action = QAction(label, menu)
                action.triggered.connect(lambda _checked=False, fn=result: fn())
                return action, None
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.warning("菜单贡献 %s 创建失败：%s", contribution.item_id, exc)
    return None, None


def _safe_predicate_matches(
    predicate: Any,
    context: WorkspaceContext,
    item_id: str,
    kind: str,
    *,
    default: bool,
    logger: Any = None,
) -> bool:
    """安全求值 VisibilityPredicate；单个插件谓词抛错不得中断整条槽位或菜单刷新。"""
    if predicate is None:
        return True
    try:
        return bool(predicate.matches(context))
    except Exception as exc:  # noqa: BLE001
        if logger is not None:
            logger.warning("槽位贡献 %s 的 %s 谓词求值失败，已按默认(%s)处理：%s", item_id, kind, default, exc)
        return default


def populate_menu(
    menu: QMenu,
    slot_id: str,
    contributions: Sequence[SlotContribution],
    context: WorkspaceContext,
    context_for: Callable[[SlotContribution], Any],
    *,
    logger: Any = None,
) -> List[QAction]:
    """按槽位排布与可见性把贡献项填进 `menu`；返回新增的动作列表。

    `context_for(item)` 必须返回贡献方自己的 `PluginContext`；返回空值时记录警告并跳过
    该工厂调用（失败关闭），绝不回退到宿主上下文。
    """
    plan = plan_slot(slot_id, contributions)
    actions: List[QAction] = []
    for _anchor_id, _position, item in iter_planned(plan):
        if item.when is not None and not _safe_predicate_matches(
            item.when, context, item.item_id, "when", default=False, logger=logger
        ):
            continue
        try:
            ctx = context_for(item) if callable(context_for) else None
        except Exception as exc:  # noqa: BLE001
            if logger is not None:
                logger.warning("解析菜单贡献 %s 的上下文失败：%s", item.item_id, exc)
            ctx = None
        if ctx is None:
            if logger is not None:
                logger.warning(
                    "菜单贡献 %s 的贡献方上下文不可用，已跳过工厂调用。", item.item_id
                )
            continue
        action, submenu = _action_for_menu(menu, item, ctx, logger=logger)
        predicate_enabled = (
            True
            if item.enabled_when is None
            else _safe_predicate_matches(
                item.enabled_when, context, item.item_id, "enabled_when", default=False, logger=logger
            )
        )
        if submenu is not None:
            if submenu.parentWidget() is None:
                submenu.setParent(menu)
            menu.addMenu(submenu)
            if not predicate_enabled:
                submenu.setEnabled(False)
            actions.append(submenu.menuAction())
        elif action is not None:
            menu.addAction(action)
            if not predicate_enabled:
                action.setEnabled(False)
            actions.append(action)
    return actions


# --------------------------------------------------------------------------- 锚点单元


class AnchorCell(QFrame):
    """一个锚点的承载单元：页眉区 / 主体区 / 页脚区。"""

    def __init__(self, slot_id: str, anchor_id: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.slot_id = slot_id
        self.anchor_id = anchor_id
        self.setObjectName(f"anchorCell::{slot_id}::{anchor_id}")
        self.setProperty("bandscopeAnchorId", anchor_id)
        self.setProperty("bandscopeSlotId", slot_id)
        self.setFrameShape(QFrame.NoFrame)

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        self.header = QWidget(self)
        self.header.setObjectName(f"anchorHeader::{slot_id}::{anchor_id}")
        self.header_layout = QHBoxLayout(self.header)
        self.header_layout.setContentsMargins(0, 0, 0, 0)
        self.header_layout.setSpacing(4)

        self.body = QWidget(self)
        self.body.setObjectName(f"anchorBody::{slot_id}::{anchor_id}")
        self.body_layout = QVBoxLayout(self.body)
        self.body_layout.setContentsMargins(0, 0, 0, 0)
        self.body_layout.setSpacing(4)

        self.footer = QWidget(self)
        self.footer.setObjectName(f"anchorFooter::{slot_id}::{anchor_id}")
        self.footer_layout = QVBoxLayout(self.footer)
        self.footer_layout.setContentsMargins(0, 0, 0, 0)
        self.footer_layout.setSpacing(4)

        root.addWidget(self.header)
        root.addWidget(self.body)
        root.addWidget(self.footer)
        self.header.setVisible(False)
        self.body.setVisible(False)
        self.footer.setVisible(False)
        self.setVisible(False)

    def zone_widget(self, zone: str) -> QWidget:
        return {"header": self.header, "body": self.body, "footer": self.footer}[zone]

    def zone_layout(self, zone: str) -> QBoxLayout:
        return {
            "header": self.header_layout,
            "body": self.body_layout,
            "footer": self.footer_layout,
        }[zone]


# --------------------------------------------------------------------------- 槽位宿主


@dataclass
class _Entry:
    key: int
    contribution: SlotContribution
    anchor_id: Optional[str]
    position: str
    widget: Optional[QWidget]
    cell: Optional[AnchorCell] = None
    visible: bool = True
    enabled: bool = True
    predicate_enabled: bool = True

    @property
    def zone(self) -> Optional[str]:
        if self.position == "anchor":
            return "body"
        if self.position == "inside_header":
            return "header"
        if self.position == "inside_footer":
            return "footer"
        return None


class SlotHost(QWidget):
    """一个稳定槽位的真实控件宿主，负责排序、显隐、重排与销毁。"""

    def __init__(self, service: Any, slot_id: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        bind_slot_host(self, service)
        self.slot_id = slot_id
        self.setObjectName(f"slotHost::{slot_id}")
        self.setProperty("bandscopeSlotId", slot_id)
        kind = SLOT_KINDS.get(slot_id, "vertical")
        self._layout: QBoxLayout = (
            QVBoxLayout(self) if kind == "vertical" else QHBoxLayout(self)
        )
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(3 if slot_id == "canvas.floating_toolbar" else 6)
        self._leading_stretch = slot_id in ("top_toolbar.right", "statusbar.right")
        self._trailing_stretch = (
            not self._leading_stretch
            and slot_id not in ("canvas.bottom_bar", "canvas.floating_toolbar")
        )
        if slot_id in ("top_toolbar.left", "statusbar.left", "canvas.bottom_bar"):
            self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        self._cells: Dict[str, AnchorCell] = {}
        self._entries: Dict[int, _Entry] = {}
        self._toolbar_separators: List[QFrame] = []
        self._bottom_slider_row: Optional[QWidget] = None
        self._bottom_slider_layout: Optional[QHBoxLayout] = None
        if slot_id == "canvas.bottom_bar":
            # 1.x 底栏纵向叠放：路径分段栏（anchor:bottom.path_strip）独占上方全宽，
            # 区间/时间滑条横向排在其下方（path_slice_integration.py:65）。
            row = QWidget(self)
            row.setObjectName("slotHost::canvas.bottom_bar::sliders")
            row.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
            row_layout = QHBoxLayout(row)
            row_layout.setContentsMargins(0, 0, 0, 0)
            row_layout.setSpacing(6)
            self._bottom_slider_row = row
            self._bottom_slider_layout = row_layout
        if slot_id == "canvas.floating_toolbar":
            for _ in range(4):
                separator = QFrame(self)
                separator.setObjectName("floating_toolbar_separator")
                separator.setProperty("bandscopeToolbarSeparator", True)
                separator.setFixedSize(18, 1)
                separator.setStyleSheet(
                    f"background-color: {theme.BORDER_HEX}; border: none;"
                )
                separator.hide()
                self._toolbar_separators.append(separator)
        for anchor_id in ANCHOR_IDS.get(slot_id, ()):
            self._cell_for(anchor_id)

    # -- 查询 -------------------------------------------------------------

    def anchor_ids(self) -> Tuple[str, ...]:
        return tuple(self._cells.keys())

    def anchor_cell(self, anchor_id: str) -> Optional[AnchorCell]:
        return self._cells.get(anchor_id)

    def widgets_for_item(self, item_id: str) -> List[QWidget]:
        return [
            entry.widget
            for entry in self._entries.values()
            if entry.widget is not None and entry.contribution.item_id == item_id
        ]

    def entry_visible(self, item_id: str) -> bool:
        """按 VisibilityPredicate 判定结果回答该贡献项是否可见（不依赖窗口是否显示）。"""
        return any(
            entry.visible
            for entry in self._entries.values()
            if entry.contribution.item_id == item_id
        )

    def entry_enabled(self, item_id: str) -> bool:
        """按 enabled_when 与控件自身启用状态回答该贡献项当前是否可用。"""
        for entry in self._entries.values():
            if entry.contribution.item_id != item_id:
                continue
            if entry.widget is not None:
                return bool(entry.widget.isEnabled())
            return bool(entry.enabled)
        return False

    def ordered_items(self) -> List[Tuple[str, Optional[str], str]]:
        """当前实际排布顺序：`[(item_id, anchor_id, position), ...]`。"""
        return [
            (entry.contribution.item_id, entry.anchor_id, entry.position)
            for entry in sorted(self._entries.values(), key=lambda e: e.order_index)
        ]

    def _entry_widgets(self) -> List[Tuple[_Entry, QWidget]]:
        result: List[Tuple[_Entry, QWidget]] = []
        for entry in sorted(
            self._entries.values(), key=lambda e: getattr(e, "order_index", 0)
        ):
            if entry.widget is not None:
                result.append((entry, entry.widget))
        return result

    @staticmethod
    def _control_key(control: QWidget, index: int) -> str:
        try:
            name = str(control.objectName() or control.accessibleName() or "").strip()
        except Exception:
            name = ""
        return f"{name or type(control).__name__}:{index}"

    def capture_control_states(self) -> Dict[str, Any]:
        """按贡献项捕获各控件（含可勾选子控件）的勾选与可用状态，供每视图状态记忆。"""
        states: Dict[str, Any] = {}
        for entry, widget in self._entry_widgets():
            item_id = str(entry.contribution.item_id)
            key = item_id
            suffix = 1
            while key in states:
                suffix += 1
                key = f"{item_id}#{suffix}"
            controls: Dict[str, Any] = {}
            for index, control in enumerate(_same_window_buttons(widget)):
                if not callable(getattr(control, "isChecked", None)):
                    continue
                if not callable(getattr(control, "setChecked", None)):
                    continue
                record: Dict[str, Any] = {
                    "checked": bool(control.isChecked()),
                    "enabled": bool(control.isEnabled()),
                }
                is_checkable = getattr(control, "isCheckable", None)
                if callable(is_checkable):
                    record["checkable"] = bool(is_checkable())
                controls[self._control_key(control, index)] = record
            states[key] = {
                "enabled": bool(widget.isEnabled()),
                "controls": controls,
            }
        return states

    def restore_control_states(self, states: Any) -> None:
        """把 capture_control_states 的快照按贡献项写回；全程屏蔽信号。"""
        if not isinstance(states, Mapping):
            return
        blockers: List[Any] = []
        try:
            for entry, widget in self._entry_widgets():
                record = states.get(entry.contribution.item_id)
                if not isinstance(record, Mapping):
                    continue
                has_enabled_predicate = entry.contribution.enabled_when is not None
                if not has_enabled_predicate and "enabled" in record:
                    try:
                        widget.setEnabled(bool(record["enabled"]))
                    except RuntimeError:
                        continue
                saved_controls = record.get("controls")
                if not isinstance(saved_controls, Mapping):
                    continue
                for index, control in enumerate(_same_window_buttons(widget)):
                    ctrl_state = saved_controls.get(self._control_key(control, index))
                    if not isinstance(ctrl_state, Mapping):
                        continue
                    try:
                        blockers.append(QSignalBlocker(control))
                    except Exception:
                        pass
                    if ctrl_state.get("checkable"):
                        is_checkable = getattr(control, "isCheckable", None)
                        if callable(is_checkable) and not is_checkable():
                            try:
                                control.setCheckable(True)
                            except Exception:
                                pass
                    if "checked" in ctrl_state and not control.property("workspaceChecked"):
                        try:
                            control.setChecked(bool(ctrl_state["checked"]))
                        except Exception:
                            pass
                    if "enabled" in ctrl_state and not has_enabled_predicate:
                        try:
                            control.setEnabled(bool(ctrl_state["enabled"]))
                        except Exception:
                            pass
        finally:
            del blockers

    # -- 构建 -------------------------------------------------------------

    def _cell_for(self, anchor_id: str) -> AnchorCell:
        cell = self._cells.get(anchor_id)
        if cell is None:
            cell = AnchorCell(self.slot_id, anchor_id, self)
            self._cells[anchor_id] = cell
        return cell

    def _context(self) -> WorkspaceContext:
        bridge = _host_bridge(self)
        if bridge is None:
            return WorkspaceContext()
        try:
            return bridge.workspace_context()
        except Exception:
            return WorkspaceContext()

    def _logger(self) -> Any:
        bridge = _host_bridge(self)
        if bridge is None:
            return None
        try:
            return bridge.logger()
        except Exception:
            return None

    def _create_entry_widget(
        self, item: SlotContribution, anchor_id: Optional[str], position: str, cell: Optional[AnchorCell]
    ) -> Optional[QWidget]:
        parent: QWidget = self
        if cell is not None:
            if position == "anchor":
                parent = cell.body
            elif position == "inside_header":
                parent = cell.header
            elif position == "inside_footer":
                parent = cell.footer
        bridge = _host_bridge(self)
        ctx = None
        if bridge is not None:
            try:
                ctx = bridge.resolve_context(item)
            except Exception:
                ctx = None
        widget = create_contribution_widget(
            item, ctx, parent, logger=self._logger()
        )
        if widget is not None:
            widget.setProperty("bandscopeItemId", item.item_id)
            widget.setProperty("bandscopeSlotId", self.slot_id)
            if anchor_id:
                widget.setProperty("bandscopeAnchorId", anchor_id)
        return widget

    def _dispose_entry(self, entry: _Entry) -> None:
        widget = entry.widget
        entry.widget = None
        if widget is None:
            return
        try:
            cell = entry.cell
            zone = entry.zone
            if cell is not None and zone is not None:
                cell.zone_layout(zone).removeWidget(widget)
            else:
                if self._bottom_slider_layout is not None:
                    self._bottom_slider_layout.removeWidget(widget)
                self._layout.removeWidget(widget)
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()
        except RuntimeError:
            pass

    @staticmethod
    def _clear_layout(layout: QBoxLayout) -> None:
        while layout.count():
            layout.takeAt(0)

    def refresh(self) -> None:
        """重新读取贡献项、判定可见性并排布；移除已消失的贡献控件。"""
        bridge = _host_bridge(self)
        contributions = (
            list(bridge.slot_contributions(self.slot_id)) if bridge is not None else []
        )
        plan = plan_slot(self.slot_id, contributions)
        context = self._context()
        for anchor_id in plan.anchor_order:
            self._cell_for(anchor_id)

        ordered = list(iter_planned(plan))
        current_keys: Dict[int, SlotContribution] = {}
        new_entries: Dict[int, _Entry] = {}
        order_index = 0
        for anchor_id, position, item in ordered:
            key = id(item)
            if key in current_keys:
                # 同一个贡献对象重复出现在槽位里：只渲染一次。
                continue
            current_keys[key] = item
            cell = self._cell_for(anchor_id) if anchor_id is not None else None
            existing = self._entries.get(key)
            if existing is not None and existing.contribution is item and (
                existing.anchor_id == anchor_id and existing.position == position
            ):
                entry = existing
            else:
                if existing is not None:
                    self._dispose_entry(existing)
                widget = self._create_entry_widget(item, anchor_id, position, cell)
                entry = _Entry(
                    key=key,
                    contribution=item,
                    anchor_id=anchor_id,
                    position=position,
                    widget=widget,
                    cell=cell,
                )
            entry.visible = _safe_predicate_matches(
                item.when, context, item.item_id, "when", default=False, logger=self._logger()
            )
            predicate_enabled = _safe_predicate_matches(
                item.enabled_when, context, item.item_id, "enabled_when", default=False, logger=self._logger()
            )
            was_predicate_enabled = bool(entry.predicate_enabled)
            entry.predicate_enabled = predicate_enabled
            entry.enabled = predicate_enabled
            if entry.widget is not None:
                entry.widget.setVisible(entry.visible)
                if not predicate_enabled:
                    entry.widget.setEnabled(False)
                elif not was_predicate_enabled:
                    entry.widget.setEnabled(True)
            entry.order_index = order_index  # type: ignore[attr-defined]
            order_index += 1
            new_entries[key] = entry

        # 销毁已不存在的贡献控件。
        for key, entry in list(self._entries.items()):
            if key not in new_entries:
                self._dispose_entry(entry)
        self._entries = new_entries

        if self.slot_id == "canvas.floating_toolbar":
            signature = (tuple(plan.anchor_order), tuple(
                (key, entry.anchor_id, entry.position, entry.visible)
                for key, entry in new_entries.items()
            ))
            if signature == getattr(self, "_toolbar_layout_signature", None):
                return
            self._toolbar_layout_signature = signature

        # 1) 重排锚点单元内的页眉 / 主体 / 页脚区。
        zone_entries: Dict[Tuple[str, str], List[_Entry]] = {}
        for entry in self._entries.values():
            if entry.cell is None or entry.zone is None:
                continue
            zone_entries.setdefault((entry.cell.anchor_id, entry.zone), []).append(entry)
        for cell in self._cells.values():
            for zone in ("header", "body", "footer"):
                layout = cell.zone_layout(zone)
                self._clear_layout(layout)
                entries = sorted(
                    zone_entries.get((cell.anchor_id, zone), []),
                    key=lambda e: _sort_key(e.contribution),
                )
                for entry in entries:
                    if entry.widget is not None:
                        layout.addWidget(entry.widget)
                zone_visible = any(entry.visible and entry.widget is not None for entry in entries)
                cell.zone_widget(zone).setVisible(zone_visible)
            cell_visible = any(
                cell.zone_widget(zone).isHidden() is False
                for zone in ("header", "body", "footer")
            )
            cell.setVisible(cell_visible)

        # 2) 重排槽位布局：锚点前 / 锚点单元 / 锚点后，再到槽位末尾贡献。
        self._clear_layout(self._layout)
        before_after: Dict[Tuple[int, Optional[str], str], List[_Entry]] = {}
        for entry in self._entries.values():
            if entry.position in ("before", "after", "end"):
                key = (0 if entry.position == "before" else 1, entry.anchor_id, entry.position)
                before_after.setdefault(key, []).append(entry)
        if self._leading_stretch:
            self._layout.addStretch(1)
        layout_anchors = list(plan.anchor_order)
        if self.slot_id == "canvas.floating_toolbar":
            rank = {aid: idx for idx, aid in enumerate(_FLOATING_TOOLBAR_VISUAL_ORDER)}
            layout_anchors.sort(
                key=lambda aid: (rank.get(aid, len(_FLOATING_TOOLBAR_VISUAL_ORDER)), plan.anchor_order.index(aid))
            )
            self._layout_floating_toolbar(layout_anchors, before_after)
        elif self.slot_id == "canvas.bottom_bar" and self._bottom_slider_row is not None and self._bottom_slider_layout is not None:
            self._layout_bottom_bar(layout_anchors, before_after)
        else:
            for anchor_id in layout_anchors:
                for position in ("before", "after"):
                    entries = sorted(
                        before_after.get((0 if position == "before" else 1, anchor_id, position), []),
                        key=lambda e: _sort_key(e.contribution),
                    )
                    for entry in entries:
                        if entry.widget is not None:
                            self._layout.addWidget(entry.widget)
                    if position == "before":
                        cell = self._cells.get(anchor_id)
                        if cell is not None:
                            self._layout.addWidget(cell)
            for entry in sorted(
                before_after.get((1, None, "end"), []),
                key=lambda e: _sort_key(e.contribution),
            ):
                if entry.widget is not None:
                    self._layout.addWidget(entry.widget)
        if self._trailing_stretch:
            self._layout.addStretch(1)

    def _layout_floating_toolbar(
        self,
        layout_anchors: Sequence[str],
        before_after: Dict[Tuple[int, Optional[str], str], List[_Entry]],
    ) -> None:
        """按 1.x 视觉分组排布悬浮工具栏，并在相邻非空分组之间插入分隔线。"""
        separators = list(self._toolbar_separators)
        for separator in separators:
            try:
                separator.hide()
            except RuntimeError:
                pass
        next_separator = 0
        last_group: Optional[str] = None

        def place_separator() -> None:
            nonlocal next_separator
            if next_separator < len(separators):
                separator = separators[next_separator]
            else:
                separator = QFrame(self)
                separator.setObjectName("floating_toolbar_separator")
                separator.setProperty("bandscopeToolbarSeparator", True)
                separator.setFixedSize(18, 1)
                separator.setStyleSheet(
                    f"background-color: {theme.BORDER_HEX}; border: none;"
                )
                self._toolbar_separators.append(separator)
                separators.append(separator)
            next_separator += 1
            separator.setVisible(True)
            self._layout.addWidget(separator, 0, Qt.AlignHCenter)

        for anchor_id in layout_anchors:
            before_entries = sorted(
                before_after.get((0, anchor_id, "before"), []),
                key=lambda e: _sort_key(e.contribution),
            )
            after_entries = sorted(
                before_after.get((1, anchor_id, "after"), []),
                key=lambda e: _sort_key(e.contribution),
            )
            cell = self._cells.get(anchor_id)
            visible_before = [
                entry for entry in before_entries
                if entry.widget is not None and entry.visible
            ]
            visible_after = [
                entry for entry in after_entries
                if entry.widget is not None and entry.visible
            ]
            cell_visible = bool(cell is not None and not cell.isHidden())
            if visible_before or cell_visible or visible_after:
                group = _FLOATING_TOOLBAR_GROUPS.get(anchor_id)
                if group is not None:
                    if last_group is not None and group != last_group:
                        place_separator()
                    last_group = group
            for entry in before_entries:
                if entry.widget is not None:
                    self._layout.addWidget(entry.widget, 0, Qt.AlignHCenter)
            if cell is not None:
                self._layout.addWidget(cell, 0, Qt.AlignHCenter)
            for entry in after_entries:
                if entry.widget is not None:
                    self._layout.addWidget(entry.widget, 0, Qt.AlignHCenter)
        for entry in sorted(
            before_after.get((1, None, "end"), []),
            key=lambda e: _sort_key(e.contribution),
        ):
            if entry.widget is not None:
                self._layout.addWidget(entry.widget, 0, Qt.AlignHCenter)

    def _layout_bottom_bar(
        self,
        layout_anchors: Sequence[str],
        before_after: Dict[Tuple[int, Optional[str], str], List[_Entry]],
    ) -> None:
        """1.x 底栏布局：路径分段栏位于底部滑条上方（全宽），区间/时间滑条在下方横向排布。"""
        row = self._bottom_slider_row
        row_layout = self._bottom_slider_layout
        if row is None or row_layout is None:
            return
        self._clear_layout(row_layout)
        top_anchors = ("anchor:bottom.path_strip",)

        def _add_anchor_to(target_layout: QBoxLayout, anchor_id: str) -> bool:
            has_visible = False
            for position in ("before", "after"):
                entries = sorted(
                    before_after.get((0 if position == "before" else 1, anchor_id, position), []),
                    key=lambda e: _sort_key(e.contribution),
                )
                for entry in entries:
                    if entry.widget is not None:
                        target_layout.addWidget(entry.widget)
                        if entry.visible:
                            has_visible = True
                if position == "before":
                    cell = self._cells.get(anchor_id)
                    if cell is not None:
                        target_layout.addWidget(cell)
                        if not cell.isHidden():
                            has_visible = True
            return has_visible

        # 1) 上行：路径分段选择栏（全宽置于底部滑条上方）
        for anchor_id in layout_anchors:
            if anchor_id in top_anchors:
                _add_anchor_to(self._layout, anchor_id)

        # 2) 下行：轴区间与时间滑条横向并排
        row_visible = False
        for anchor_id in layout_anchors:
            if anchor_id in top_anchors:
                continue
            if _add_anchor_to(row_layout, anchor_id):
                row_visible = True
        for entry in sorted(
            before_after.get((1, None, "end"), []),
            key=lambda e: _sort_key(e.contribution),
        ):
            if entry.widget is not None:
                row_layout.addWidget(entry.widget)
                if entry.visible:
                    row_visible = True
        row.setVisible(row_visible)
        self._layout.addWidget(row)


class MenuSlotHost:
    """菜单槽位宿主：持有一份可刷新的 QMenu，并可按当前上下文临时构建菜单。"""

    def __init__(self, service: Any, slot_id: str, parent: Optional[QWidget] = None) -> None:
        bind_slot_host(self, service)
        self.slot_id = slot_id
        self.menu = QMenu(parent)
        self.menu.setObjectName(f"menuSlot::{slot_id}")
        self.menu.setProperty("bandscopeSlotId", slot_id)
        self.actions: List[QAction] = []

    def _fill(self, menu: QMenu) -> None:
        bridge = _host_bridge(self)
        if bridge is None:
            return
        populate_menu(
            menu,
            self.slot_id,
            list(bridge.slot_contributions(self.slot_id)),
            bridge.workspace_context(),
            bridge.resolve_context,
            logger=bridge.logger(),
        )

    def refresh(self) -> None:
        self.menu.clear()
        self.actions = []
        bridge = _host_bridge(self)
        if bridge is None:
            return
        populate_menu(
            self.menu,
            self.slot_id,
            list(bridge.slot_contributions(self.slot_id)),
            bridge.workspace_context(),
            bridge.resolve_context,
            logger=bridge.logger(),
        )

    def build_menu(self, parent: Optional[QWidget] = None) -> QMenu:
        menu = QMenu(parent)
        menu.setObjectName(f"contextMenu::{self.slot_id}")
        menu.setProperty("bandscopeSlotId", self.slot_id)
        self._fill(menu)
        return menu
