# -*- coding: utf-8 -*-
"""主窗口骨架：承载十个稳定 UI 槽位与外壳结构性区域。

主窗口不依赖任何业务插件：只激活 `builtin.shell` 时也能构造并正常显示，
各槽位以空锚点占位，外部贡献随后挂载即出现在对应位置。左侧页面树与中央视图网格
属于 `ext.shell_regions` 结构性区域，由 `builtin.workspace` 经扩展点贡献，外壳只负责
承载、排序与重排。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QScrollArea,
    QSizePolicy,
    QStatusBar,
    QVBoxLayout,
    QWidget,
)

from bandscope.contracts.ui import REGION_IDS, SLOT_IDS
from bandscope.builtin.shell.recovery_banner import RecoveryBanner
from bandscope.builtin.shell.slots import (
    MENU_SLOT_IDS,
    MenuSlotHost,
    SlotHost,
    bind_window_host,
    window_host_bridge,
)

#: 顶部栏与右侧面板等在主窗口中的默认最小宽度。
LEFT_PANEL_MIN_WIDTH = 200
RIGHT_PANEL_WIDTH = 340


class ShellWindow(QMainWindow):
    """外壳主窗口。生命周期由 `ShellService` 持有，关闭/停用时统一销毁。"""

    def __init__(self, service: Any) -> None:
        super().__init__()
        # 原始外壳服务只存于模块级弱引用映射，窗口对象不持有可直接取回的属性。
        bind_window_host(self, service)
        self.setObjectName("BandScopeShellWindow")
        self.setWindowTitle("BandScope")
        self.resize(1280, 800)

        self._slot_hosts: Dict[str, SlotHost] = {}
        self._menu_hosts: Dict[str, MenuSlotHost] = {}
        self._region_containers: Dict[str, QWidget] = {}
        self._region_placeholders: Dict[str, QLabel] = {}

        self._build(service)

    # -- 构建 -------------------------------------------------------------

    def _build(self, service: Any) -> None:
        central = QWidget(self)
        central.setObjectName("BandScopeShellCentral")
        root = QVBoxLayout(central)
        root.setContentsMargins(8, 6, 8, 6)
        root.setSpacing(6)

        self.recovery_banner = RecoveryBanner(central)
        root.addWidget(self.recovery_banner)

        # 顶部工具栏：左槽位 / 右槽位。
        top_row = QWidget(central)
        top_row.setObjectName("ShellTopToolbar")
        top_layout = QHBoxLayout(top_row)
        top_layout.setContentsMargins(0, 0, 0, 0)
        top_layout.setSpacing(8)
        top_layout.addWidget(self._make_slot_host(service, "top_toolbar.left", top_row), 1)
        top_layout.addWidget(self._make_slot_host(service, "top_toolbar.right", top_row), 0)
        root.addWidget(top_row)

        # 主区域：左侧结构性区域 / 中央列（悬浮工具条 + 视图区域 + 底栏） / 右侧卡片栏。
        main_row = QWidget(central)
        main_row.setObjectName("ShellMainArea")
        main_layout = QHBoxLayout(main_row)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(6)

        left_container = QWidget(main_row)
        left_container.setObjectName("ShellLeftRegion")
        left_container.setMinimumWidth(LEFT_PANEL_MIN_WIDTH)
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(4)
        self._register_region("region.left.pages", left_container, left_layout)
        main_layout.addWidget(left_container, 0)

        center_column = QWidget(main_row)
        center_column.setObjectName("ShellCenterColumn")
        center_layout = QVBoxLayout(center_column)
        center_layout.setContentsMargins(0, 0, 0, 0)
        center_layout.setSpacing(4)
        center_layout.addWidget(self._make_slot_host(service, "canvas.floating_toolbar", center_column), 0)
        center_container = QWidget(center_column)
        center_container.setObjectName("ShellCenterRegion")
        center_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        center_region_layout = QVBoxLayout(center_container)
        center_region_layout.setContentsMargins(0, 0, 0, 0)
        center_region_layout.setSpacing(4)
        self._register_region("region.center.views", center_container, center_region_layout)
        center_layout.addWidget(center_container, 1)
        center_layout.addWidget(self._make_slot_host(service, "canvas.bottom_bar", center_column), 0)
        main_layout.addWidget(center_column, 1)

        right_scroll = QScrollArea(main_row)
        right_scroll.setObjectName("ShellRightSidebar")
        right_scroll.setWidgetResizable(True)
        right_scroll.setFrameShape(QScrollArea.NoFrame)
        right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        right_scroll.setMinimumWidth(280)
        right_scroll.setMaximumWidth(440)
        right_inner = QWidget(right_scroll)
        right_inner.setObjectName("ShellRightSidebarInner")
        right_layout = QVBoxLayout(right_inner)
        right_layout.setContentsMargins(2, 0, 2, 0)
        right_layout.setSpacing(6)
        right_layout.addWidget(self._make_slot_host(service, "sidebar.right.cards", right_inner), 0)
        right_layout.addStretch(1)
        right_scroll.setWidget(right_inner)
        main_layout.addWidget(right_scroll, 0)
        root.addWidget(main_row, 1)

        self.setCentralWidget(central)

        # 菜单槽位（不占主窗口布局，按上下文临时构建或以持久菜单供宿主使用）。
        for slot_id in MENU_SLOT_IDS:
            host = MenuSlotHost(service, slot_id, self)
            self._menu_hosts[slot_id] = host

        # 设置分类槽位：由设置窗口实际承载，这里保留槽位宿主对象以便统一刷新与核对。
        settings_host = SlotHost(service, "settings.categories", self)
        settings_host.setVisible(False)
        self._slot_hosts["settings.categories"] = settings_host

        # 状态栏左右槽位。
        status = QStatusBar(self)
        status.setObjectName("ShellStatusBar")
        self.setStatusBar(status)
        status.addWidget(self._make_slot_host(service, "statusbar.left", status), 1)
        status.addPermanentWidget(self._make_slot_host(service, "statusbar.right", status), 0)

        self.refresh_all()

    def _make_slot_host(self, service: Any, slot_id: str, parent: QWidget) -> SlotHost:
        host = SlotHost(service, slot_id, parent)
        self._slot_hosts[slot_id] = host
        return host

    def _register_region(self, region_id: str, container: QWidget, layout: QVBoxLayout) -> None:
        placeholder = QLabel("", container)
        placeholder.setObjectName(f"regionPlaceholder::{region_id}")
        placeholder.setAlignment(Qt.AlignCenter)
        placeholder.setWordWrap(True)
        layout.addWidget(placeholder)
        self._region_containers[region_id] = container
        self._region_placeholders[region_id] = placeholder

    # -- 查询 -------------------------------------------------------------

    @property
    def slot_hosts(self) -> Mapping[str, SlotHost]:
        return dict(self._slot_hosts)

    @property
    def menu_hosts(self) -> Mapping[str, MenuSlotHost]:
        return dict(self._menu_hosts)

    @property
    def region_containers(self) -> Mapping[str, QWidget]:
        return dict(self._region_containers)

    def slot_host(self, slot_id: str) -> Optional[SlotHost]:
        return self._slot_hosts.get(slot_id)

    def menu_host(self, slot_id: str) -> Optional[MenuSlotHost]:
        return self._menu_hosts.get(slot_id)

    def region_container(self, region_id: str) -> Optional[QWidget]:
        return self._region_containers.get(region_id)

    def region_placeholder(self, region_id: str) -> Optional[QLabel]:
        return self._region_placeholders.get(region_id)

    def anchor_cell(self, slot_id: str, anchor_id: str):
        host = self._slot_hosts.get(slot_id)
        return host.anchor_cell(anchor_id) if host is not None else None

    def all_slot_hosts(self) -> Dict[str, SlotHost]:
        """十个稳定槽位（含隐藏的设置分类槽位）的宿主。菜单槽位与状态栏已包含。"""
        hosts = dict(self._slot_hosts)
        for slot_id in SLOT_IDS:
            if slot_id in hosts:
                continue
            if slot_id in MENU_SLOT_IDS:
                # 菜单类槽位没有 QWidget 宿主，返回空占位不可行；由 menu_host 提供。
                continue
            hosts[slot_id] = None  # type: ignore[assignment]
        return hosts

    # -- 刷新 -------------------------------------------------------------

    def refresh_all(self) -> None:
        for host in list(self._slot_hosts.values()):
            try:
                host.refresh()
            except RuntimeError:
                continue
        for host in list(self._menu_hosts.values()):
            try:
                host.refresh()
            except RuntimeError:
                continue
        bridge = window_host_bridge(self)
        if bridge is not None:
            try:
                bridge.populate_regions(self)
            except Exception:
                pass


#: 窗口门面显式只读显示白名单：绝不转发 close / deleteLater / setParent / window /
#: findChild / findChildren / slot_host 等破坏性或宿主内部方法。
WINDOW_FACADE_METHODS: Tuple[str, ...] = (
    "show",
    "showMaximized",
    "showNormal",
    "hide",
    "raise_",
    "activateWindow",
    "isVisible",
    "isHidden",
    "isMaximized",
    "isMinimized",
    "windowTitle",
    "setWindowTitle",
    "resize",
    "move",
    "size",
    "width",
    "height",
    "minimumSize",
    "maximumSize",
    "minimumWidth",
    "maximumWidth",
    "update",
    "repaint",
)
_WINDOW_FACADE_ALLOWED = frozenset(WINDOW_FACADE_METHODS)


def make_window_facade(window: Any) -> Any:
    """返回主窗口的封口门面：仅暴露显式只读显示白名单，拒绝内部与破坏性方法。"""

    class ShellWindowFacade:
        __slots__ = ()

        def __getattribute__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return object.__getattribute__(self, name)

        def __getattr__(self, name: str) -> Any:
            if name.startswith("_") or name not in _WINDOW_FACADE_ALLOWED:
                raise AttributeError(
                    f"ShellWindowFacade 不提供属性 {name!r}（仅允许只读显示白名单）"
                )
            attr = getattr(window, name)
            if not callable(attr):
                return attr

            def forward(*args: Any, **kwargs: Any) -> Any:
                return attr(*args, **kwargs)

            forward.__name__ = name
            forward.__doc__ = getattr(attr, "__doc__", None)
            return forward

        def __dir__(self):
            return list(WINDOW_FACADE_METHODS)

        def __repr__(self) -> str:
            try:
                title = window.windowTitle()
            except Exception:
                title = ""
            return f"ShellWindowFacade({title!r})"

    ShellWindowFacade.__name__ = "ShellWindowFacade"
    ShellWindowFacade.__qualname__ = "ShellWindowFacade"
    return ShellWindowFacade()
