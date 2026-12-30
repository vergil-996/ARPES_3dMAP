# -*- coding: utf-8 -*-
"""主窗口骨架：承载十个稳定 UI 槽位与外壳结构性区域，还原 1.x 视觉架构。

主窗口不依赖任何业务插件：只激活 `builtin.shell` 时也能构造并正常显示，
各槽位以空锚点占位，外部贡献随后挂载即出现在对应位置。左侧页面树与中央视图网格
属于 `ext.shell_regions` 结构性区域，由 `builtin.workspace` 经扩展点贡献，外壳只负责
承载、排序与重排；`canvas.floating_toolbar` 托管在顶层透明圆角浮窗
`FloatingToolbarOverlay` 内，锚定在当前聚焦视图内侧右上角。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Mapping, Optional, Tuple

from PyQt5.QtCore import Qt, QTimer
from PyQt5.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.app_metadata import APP_NAME, APP_VERSION
from bandscope.ui.floating_layer import defer

_LOGGER = logging.getLogger("bandscope.shell.window")
from bandscope.contracts.ui import REGION_IDS, SLOT_IDS
from bandscope.builtin.shell.floating_toolbar import (
    FloatingSelectionPanel,
    FloatingToolbarOverlay,
)
from bandscope.builtin.shell.recovery_banner import RecoveryBanner
from bandscope.builtin.shell.slots import (
    MENU_SLOT_IDS,
    MenuSlotHost,
    SlotHost,
    bind_window_host,
    window_host_bridge,
)

#: 三栏默认/最小宽度（对齐 1.x 视觉规范）。
LEFT_PANEL_MIN_WIDTH = 180
LEFT_PANEL_INITIAL_WIDTH = 226
CENTER_MIN_WIDTH = 320
RIGHT_PANEL_MIN_WIDTH = 328
RIGHT_PANEL_INITIAL_WIDTH = 328
#: 右栏上限对齐 1.x（恢复/拖动时夹在 328..420）。
RIGHT_PANEL_MAX_WIDTH = 420

#: 三栏宽度与页面顺序持久化设置键（对齐 1.x 键名）。
MAIN_SPLITTER_SETTINGS_KEY = "main_splitter_sizes"
SPLITTER_SAVE_DEBOUNCE_MS = 400

#: 悬浮工具栏可见的视图类型：1D 结果页也显示工具条，由各工具自身 when 决定单个按钮。
TOOLBAR_VISIBLE_VIEW_KINDS = ("2d", "3d", "custom", "1d")


class ShellWindow(QMainWindow):
    """外壳主窗口。生命周期由 `ShellService` 持有，关闭/停用时统一销毁。"""

    def __init__(self, service: Any) -> None:
        super().__init__()
        # 原始外壳服务只存于模块级弱引用映射，窗口对象不持有可直接取回的属性。
        bind_window_host(self, service)
        self.setObjectName("BandScopeShellWindow")
        self.setWindowTitle(APP_NAME)
        self.resize(1550, 950)

        self._slot_hosts: Dict[str, SlotHost] = {}
        self._menu_hosts: Dict[str, MenuSlotHost] = {}
        self._region_containers: Dict[str, QWidget] = {}
        self._region_placeholders: Dict[str, QLabel] = {}
        self.floating_toolbar_overlay: Optional[FloatingToolbarOverlay] = None
        self.floating_selection_panel: Optional[FloatingSelectionPanel] = None
        self._splitter_save_timer = QTimer(self)
        self._splitter_save_timer.setSingleShot(True)
        self._splitter_save_timer.setInterval(SPLITTER_SAVE_DEBOUNCE_MS)
        self._splitter_save_timer.timeout.connect(self._save_splitter_sizes)

        self._build(service)
        self.apply_theme()

    # -- 构建 -------------------------------------------------------------

    def _build(self, service: Any) -> None:
        central = QWidget(self)
        central.setObjectName("BandScopeShellCentral")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # 1) 品牌顶栏（60px，对齐 1.x）
        self.top_toolbar_frame = QFrame(central)
        self.top_toolbar_frame.setObjectName("top_toolbar")
        self.top_toolbar_frame.setFixedHeight(60)
        top_layout = QHBoxLayout(self.top_toolbar_frame)
        top_layout.setContentsMargins(18, 8, 18, 8)
        top_layout.setSpacing(10)

        self._brand_badge = QLabel("B", self.top_toolbar_frame)
        self._brand_badge.setObjectName("shell_brand_badge")
        self._brand_badge.setAlignment(Qt.AlignCenter)
        self._brand_badge.setFixedSize(32, 32)
        top_layout.addWidget(self._brand_badge)

        brand_col = QVBoxLayout()
        brand_col.setContentsMargins(0, 0, 0, 0)
        brand_col.setSpacing(0)
        self._brand_title = QLabel(APP_NAME, self.top_toolbar_frame)
        self._brand_title.setObjectName("shell_brand_title")
        self._brand_caption = QLabel("分析工作区", self.top_toolbar_frame)
        self._brand_caption.setObjectName("shell_brand_caption")
        brand_col.addWidget(self._brand_title)
        brand_col.addWidget(self._brand_caption)
        top_layout.addLayout(brand_col)
        top_layout.addSpacing(6)

        self._brand_sep = QFrame(self.top_toolbar_frame)
        self._brand_sep.setFixedSize(1, 22)
        top_layout.addWidget(self._brand_sep)

        top_layout.addWidget(self._make_slot_host(service, "top_toolbar.left", self.top_toolbar_frame), 1)
        top_layout.addWidget(self._make_slot_host(service, "top_toolbar.right", self.top_toolbar_frame), 0)
        root.addWidget(self.top_toolbar_frame)

        # 恢复提示条（仅在内核回退核心提供者时显现）
        self.recovery_banner = RecoveryBanner(central)
        root.addWidget(self.recovery_banner)

        # 2) 主区域：可拖拽水平三栏 QSplitter（左页面树 | 中视图网格+底栏 | 右参数面板）
        self.main_splitter = QSplitter(Qt.Horizontal, central)
        self.main_splitter.setObjectName("ShellMainSplitter")
        self.main_splitter.setHandleWidth(4)
        self.main_splitter.setChildrenCollapsible(False)

        self.left_container = QFrame(self.main_splitter)
        self.left_container.setObjectName("ShellLeftRegion")
        self.left_container.setMinimumWidth(LEFT_PANEL_MIN_WIDTH)
        left_layout = QVBoxLayout(self.left_container)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(0)
        self._register_region("region.left.pages", self.left_container, left_layout)
        self.main_splitter.addWidget(self.left_container)

        center_column = QWidget(self.main_splitter)
        center_column.setObjectName("ShellCenterColumn")
        center_column.setMinimumWidth(CENTER_MIN_WIDTH)
        center_layout = QVBoxLayout(center_column)
        center_layout.setContentsMargins(10, 8, 10, 8)
        center_layout.setSpacing(8)

        center_container = QWidget(center_column)
        center_container.setObjectName("ShellCenterRegion")
        center_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        center_region_layout = QVBoxLayout(center_container)
        center_region_layout.setContentsMargins(0, 0, 0, 0)
        center_region_layout.setSpacing(0)
        self._register_region("region.center.views", center_container, center_region_layout)
        center_layout.addWidget(center_container, 1)

        bottom_host = self._make_slot_host(service, "canvas.bottom_bar", center_column)
        center_layout.addWidget(bottom_host, 0)
        self.main_splitter.addWidget(center_column)

        # 右侧参数面板（对齐 1.x QFrame#control_panel：BG_2 + 左边线 + 宽裕滚动区）
        self.right_panel = QFrame(self.main_splitter)
        self.right_panel.setObjectName("control_panel")
        self.right_panel.setMinimumWidth(RIGHT_PANEL_MIN_WIDTH)
        self.right_panel.setMaximumWidth(RIGHT_PANEL_MAX_WIDTH)
        right_panel_layout = QVBoxLayout(self.right_panel)
        right_panel_layout.setContentsMargins(0, 0, 0, 0)
        right_panel_layout.setSpacing(0)

        self.right_scroll = QScrollArea(self.right_panel)
        self.right_scroll.setObjectName("ShellRightSidebar")
        self.right_scroll.setWidgetResizable(True)
        self.right_scroll.setFrameShape(QScrollArea.NoFrame)
        self.right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.right_inner = QWidget(self.right_scroll)
        self.right_inner.setObjectName("ShellRightSidebarInner")
        right_layout = QVBoxLayout(self.right_inner)
        right_layout.setContentsMargins(24, 10, 24, 12)
        right_layout.setSpacing(4)
        right_layout.addWidget(self._make_slot_host(service, "sidebar.right.cards", self.right_inner), 0)
        right_layout.addStretch(1)
        self.right_scroll.setWidget(self.right_inner)
        right_panel_layout.addWidget(self.right_scroll, 1)
        self.main_splitter.addWidget(self.right_panel)

        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)
        self.main_splitter.setStretchFactor(2, 0)
        self.main_splitter.setSizes(
            [LEFT_PANEL_INITIAL_WIDTH, 990, RIGHT_PANEL_INITIAL_WIDTH]
        )
        self._restore_splitter_sizes()
        self.main_splitter.splitterMoved.connect(self._on_splitter_moved)
        root.addWidget(self.main_splitter, 1)

        # 3) 底部状态栏（28px，对齐 1.x QFrame#status_bar）
        self.status_bar_frame = QFrame(central)
        self.status_bar_frame.setObjectName("status_bar")
        self.status_bar_frame.setFixedHeight(28)
        status_layout = QHBoxLayout(self.status_bar_frame)
        status_layout.setContentsMargins(14, 0, 14, 0)
        status_layout.setSpacing(16)

        self.status_state_label = QLabel("● 就绪", self.status_bar_frame)
        self.status_state_label.setObjectName("shell_status_state")
        self.status_lock_label = QLabel("● 区间未锁定", self.status_bar_frame)
        self.status_lock_label.setObjectName("shell_status_lock")
        self.status_page_label = QLabel("未加载数据", self.status_bar_frame)
        self.status_page_label.setObjectName("shell_status_page")
        self.status_page_label.setProperty("i18nSkip", True)
        self.status_cursor_label = QLabel("", self.status_bar_frame)
        self.status_cursor_label.setObjectName("shell_status_cursor")
        self.status_info_label = QLabel("", self.status_bar_frame)
        self.status_info_label.setObjectName("shell_status_info")
        self.status_info_label.setProperty("i18nSkip", True)
        self.status_version_label = QLabel(f"v{APP_VERSION}", self.status_bar_frame)
        self.status_version_label.setObjectName("shell_status_version")
        # 兼容 1.x 状态栏属性名（测试/诊断脚本常按这些名字查询）。
        self.status_state = self.status_state_label
        self.status_lock = self.status_lock_label
        self.status_page = self.status_page_label
        self.status_cursor = self.status_cursor_label
        self.status_info = self.status_info_label

        status_layout.addWidget(self.status_state_label, 0)
        status_layout.addWidget(self.status_lock_label, 0)
        status_layout.addWidget(self.status_page_label, 0)
        status_layout.addWidget(self.status_cursor_label, 0)
        status_layout.addWidget(self._make_slot_host(service, "statusbar.left", self.status_bar_frame), 1)
        status_layout.addWidget(self._make_slot_host(service, "statusbar.right", self.status_bar_frame), 0)
        status_layout.addWidget(self.status_info_label, 0)
        status_layout.addWidget(self.status_version_label, 0)
        root.addWidget(self.status_bar_frame)

        self.setCentralWidget(central)

        # 4) 视图内透明圆角悬浮工具栏（承载 canvas.floating_toolbar 槽位）
        floating_slot_host = self._make_slot_host(service, "canvas.floating_toolbar", self)
        self.floating_toolbar_overlay = FloatingToolbarOverlay(self, floating_slot_host)

        # 4b) 框选次栏浮窗（承载 canvas.selection_toolbar 槽位，锚定在框选工具按钮旁）
        selection_slot_host = self._make_slot_host(service, "canvas.selection_toolbar", self)
        self.floating_selection_panel = FloatingSelectionPanel(self, selection_slot_host)
        self.selection_panel = self.floating_selection_panel

        # 菜单槽位（不占主窗口布局，按上下文临时构建或以持久菜单供宿主使用）。
        for slot_id in MENU_SLOT_IDS:
            host = MenuSlotHost(service, slot_id, self)
            self._menu_hosts[slot_id] = host

        # 设置分类槽位：由设置窗口实际承载，这里保留槽位宿主对象以便统一刷新与核对。
        settings_host = SlotHost(service, "settings.categories", self)
        settings_host.setVisible(False)
        self._slot_hosts["settings.categories"] = settings_host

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

    # -- 主题与布局刷新 ---------------------------------------------------

    def apply_theme(self) -> None:
        """按当前 theme 令牌刷新主窗口外壳、顶栏、分栏、右侧栏与状态栏样式。"""
        bg0 = theme._qss_color("BG_0")
        bg1 = theme._qss_color("BG_1")
        bg2 = theme._qss_color("BG_2")
        bord = theme._qss_color("BORDER_HEX")
        t1 = theme._qss_color("TEXT_1")
        t2 = theme._qss_color("TEXT_2")
        t3 = theme._qss_color("TEXT_3")
        accent = theme._qss_color("ACCENT")
        accent_on = theme._qss_color("ACCENT_ON")
        theme.set_stylesheet_if_changed(
            self,
            f"QMainWindow#BandScopeShellWindow, QWidget#BandScopeShellCentral {{ background-color: {bg0}; }}"
            f"QLabel {{ color: {t1}; background: transparent; }}",
        )
        theme.set_stylesheet_if_changed(
            self.top_toolbar_frame,
            f"QFrame#top_toolbar {{ background-color: {bg2};"
            f" border: none; border-bottom: 1px solid {bord}; }}",
        )
        theme.set_stylesheet_if_changed(
            self._brand_badge,
            f"background: {accent}; color: {accent_on};"
            " border-radius: 8px; font-size: 18px; font-weight: 700;",
        )
        theme.set_stylesheet_if_changed(
            self._brand_title,
            f"color: {t1}; background: transparent; font-size: 16px; font-weight: 600;",
        )
        theme.set_stylesheet_if_changed(
            self._brand_caption,
            f"color: {t3}; background: transparent; font-size: 8px;",
        )
        theme.set_stylesheet_if_changed(
            self._brand_sep, f"background: {bord}; border: none;"
        )
        theme.set_stylesheet_if_changed(
            self.main_splitter,
            f"QSplitter#ShellMainSplitter::handle {{ background: {bg0}; }}"
            f"QSplitter#ShellMainSplitter::handle:hover {{ background: {bord}; }}",
        )
        theme.set_stylesheet_if_changed(
            self.left_container,
            f"QFrame#ShellLeftRegion {{ background-color: {bg1};"
            f" border: none; border-right: 1px solid {bord}; }}",
        )
        theme.set_stylesheet_if_changed(
            self.right_panel,
            f"QFrame#control_panel {{ background-color: {bg2};"
            f" border: none; border-left: 1px solid {bord}; }}",
        )
        theme.set_stylesheet_if_changed(
            self.right_scroll,
            "QScrollArea#ShellRightSidebar { background: transparent; border: none; }"
            + theme.scrollbar_qss(),
        )
        theme.set_stylesheet_if_changed(
            self.right_inner,
            "QWidget#ShellRightSidebarInner { background: transparent; }",
        )
        theme.set_stylesheet_if_changed(
            self.status_bar_frame,
            f"QFrame#status_bar {{ background-color: {bg2};"
            f" border: none; border-top: 1px solid {bord}; }}",
        )
        theme.set_stylesheet_if_changed(
            self.status_state_label,
            f"color: {theme.SUCCESS}; font-size: 10px; background: transparent;",
        )
        theme.set_stylesheet_if_changed(
            self.status_lock_label,
            f"color: {t3}; font-size: 10px; background: transparent;",
        )
        theme.set_stylesheet_if_changed(
            self.status_page_label,
            f"color: {t2}; font-size: 10px; background: transparent;",
        )
        theme.set_stylesheet_if_changed(
            self.status_cursor_label,
            f"color: {t2}; font-size: 10px; font-family: {theme.FONT_MONO};"
            " background: transparent;",
        )
        theme.set_stylesheet_if_changed(
            self.status_info_label,
            f"color: {t2}; font-size: 10px; font-family: {theme.FONT_MONO};"
            " background: transparent;",
        )
        theme.set_stylesheet_if_changed(
            self.status_version_label,
            f"color: {t2}; font-size: 10px; font-family: {theme.FONT_MONO};"
            " background: transparent; border: none;",
        )
        if self.floating_toolbar_overlay is not None:
            self.floating_toolbar_overlay.apply_theme()
        if self.floating_selection_panel is not None:
            self.floating_selection_panel.apply_theme()
        try:
            self.recovery_banner.apply_theme()
        except Exception:
            pass
        try:
            self.refresh_status()
        except Exception:
            pass

    def relayout_scroll_content(self) -> None:
        """右侧折叠卡片展开/收起后刷新滚动区高度（供 CardGroup 沿父链回调）。"""
        try:
            self.right_inner.adjustSize()
            self.right_scroll.updateGeometry()
        except RuntimeError:
            pass

    def _focused_view_target(self) -> Optional[QWidget]:
        container = self._region_containers.get("region.center.views")
        if container is None:
            return None
        layout = container.layout()
        if layout is not None:
            for idx in range(layout.count()):
                item = layout.itemAt(idx)
                widget = item.widget() if item is not None else None
                if widget is None:
                    continue
                getter = getattr(widget, "focused_view_widget", None)
                if callable(getter):
                    try:
                        focused = getter()
                        if isinstance(focused, QWidget) and focused.isVisible():
                            return focused
                    except Exception:
                        pass
        return container

    # -- 分栏宽度持久化（G1-012） -----------------------------------------
    def _on_splitter_moved(self, *_args: Any) -> None:
        try:
            self._splitter_save_timer.start()
        except RuntimeError:
            pass
        self.sync_floating_toolbar()

    def _restore_splitter_sizes(self) -> None:
        bridge = window_host_bridge(self)
        if bridge is None:
            return
        raw = None
        try:
            raw = bridge.settings_get(MAIN_SPLITTER_SETTINGS_KEY, None)
        except Exception:
            raw = None
        if not raw or not isinstance(raw, (list, tuple)) or len(raw) != 3:
            return
        try:
            values = [int(value) for value in raw]
        except (TypeError, ValueError):
            return
        left = max(LEFT_PANEL_MIN_WIDTH, values[0])
        center = max(CENTER_MIN_WIDTH, values[1])
        right = max(RIGHT_PANEL_MIN_WIDTH, min(RIGHT_PANEL_MAX_WIDTH, values[2]))
        try:
            self.main_splitter.setSizes([left, center, right])
        except RuntimeError:
            pass

    def _save_splitter_sizes(self) -> None:
        bridge = window_host_bridge(self)
        if bridge is None:
            return
        try:
            sizes = [int(value) for value in self.main_splitter.sizes()]
        except RuntimeError:
            return
        if len(sizes) != 3:
            return
        try:
            bridge.settings_set(MAIN_SPLITTER_SETTINGS_KEY, sizes)
        except Exception:
            pass

    # -- 悬浮工具栏与框选次栏 ---------------------------------------------
    def _selection_tool_anchor_widget(self) -> Optional[QWidget]:
        host = self._slot_hosts.get("canvas.floating_toolbar")
        if host is None:
            return None
        cell = host.anchor_cell("anchor:tool.selection")
        if cell is not None and not cell.isHidden():
            for button in cell.findChildren(QAbstractButton):
                try:
                    if button.isVisible():
                        return button
                except RuntimeError:
                    continue
        # 兼容以相对锚点（anchor:tool.selection after/before）承载的贡献控件。
        try:
            candidates = host.findChildren(QWidget)
        except RuntimeError:
            candidates = []
        for widget in candidates:
            try:
                if str(widget.property("bandscopeAnchorId") or "") != "anchor:tool.selection":
                    continue
                if widget.property("bandscopeItemId") is None:
                    continue
            except RuntimeError:
                continue
            if isinstance(widget, QAbstractButton):
                try:
                    if widget.isVisible():
                        return widget
                except RuntimeError:
                    continue
            for button in widget.findChildren(QAbstractButton):
                try:
                    if button.isVisible():
                        return button
                except RuntimeError:
                    continue
        if cell is not None and not cell.isHidden():
            return cell
        return None

    def _sync_selection_panel(self, ctx: Any, target: Optional[QWidget], has_active_view: bool) -> None:
        panel = self.floating_selection_panel
        if panel is None:
            return
        active_tools = set()
        if ctx is not None:
            try:
                active_tools = set(getattr(ctx, "active_tool_ids", ()) or ())
            except Exception:
                active_tools = set()
        tool_active = "builtin.crop_selection:selection" in active_tools
        anchor = self._selection_tool_anchor_widget() if has_active_view else None
        panel.update_state(
            visible=bool(has_active_view and tool_active),
            target=target,
            anchor=anchor,
        )

    def _enable_canvas_mouse_tracking(self, target: Optional[QWidget]) -> None:
        """2D 画布未开鼠标跟踪时补开，保证光标坐标事件进入应用级过滤器。"""
        if target is None:
            return
        try:
            widgets = [target, *target.findChildren(QWidget)]
        except RuntimeError:
            return
        for widget in widgets:
            try:
                if (
                    "FigureCanvas" in widget.__class__.__name__
                    or hasattr(widget, "mpl_connect")
                ):
                    setter = getattr(widget, "setMouseTracking", None)
                    if callable(setter):
                        setter(True)
            except RuntimeError:
                continue

    def sync_floating_toolbar(self) -> None:
        """同步悬浮工具条与框选次栏；异常只记日志，不让它逃进事件循环。"""
        try:
            self._sync_floating_toolbar()
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮工具条同步失败")

    def _deferred_sync_floating_toolbar(self) -> None:
        """排队回调：槽里未捕获的异常会被 PyQt 升级为 qFatal，必须兜住。"""
        try:
            self._sync_floating_toolbar()
        except RuntimeError:
            pass
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮工具条延迟同步失败")

    def _sync_floating_toolbar(self) -> None:
        overlay = self.floating_toolbar_overlay
        bridge = window_host_bridge(self)
        ctx = bridge.workspace_context() if bridge is not None else None
        view_kind = str(getattr(ctx, "view_kind", "") or "") if ctx is not None else ""
        has_active_view = bool(ctx is not None and view_kind in TOOLBAR_VISIBLE_VIEW_KINDS)
        target = self._focused_view_target() if has_active_view else None
        if has_active_view and view_kind == "2d":
            self._enable_canvas_mouse_tracking(target)
        view_id = str(getattr(ctx, "view_id", "") or "") if ctx is not None else ""
        if overlay is not None:
            overlay.set_target_widget(target, visible=has_active_view, view_id=view_id)
        self._sync_selection_panel(ctx, target, has_active_view)

    # -- 状态栏（G1-011） -------------------------------------------------
    def refresh_status(self) -> None:
        self._sync_status_summary()

    def retranslate_ui(self):
        self.refresh_status()
        self.update()

    def _sync_status_summary(self) -> None:
        bridge = window_host_bridge(self)
        snapshot: Dict[str, Any] = {}
        if bridge is not None:
            getter = getattr(bridge, "status_snapshot", None)
            if callable(getter):
                try:
                    snapshot = dict(getter() or {})
                except Exception:
                    snapshot = {}
        self._apply_status_snapshot(snapshot)

    def _apply_status_snapshot(self, snapshot: Mapping[str, Any]) -> None:
        from bandscope.ui.i18n import display_text
        page_title = str(snapshot.get("page_title") or "未加载数据")
        self.status_page_label.setText(page_title)

        locked = bool(snapshot.get("locked", False))
        if locked:
            self.status_lock_label.setText(display_text("● 区间已锁定"))
            theme.set_stylesheet_if_changed(
                self.status_lock_label,
                f"color: {theme.SUCCESS}; font-size: 10px; background: transparent;",
            )
        else:
            self.status_lock_label.setText(display_text("● 区间未锁定"))
            theme.set_stylesheet_if_changed(
                self.status_lock_label,
                f"color: {theme._qss_color('TEXT_3')}; font-size: 10px; background: transparent;",
            )

        phase = str(snapshot.get("state_phase") or "complete").strip().lower()
        state_map = {
            "preview": ("● 预览", theme.WARNING),
            "computing": ("● 计算中", theme.WARNING),
            "complete": ("● 就绪", theme.SUCCESS),
            "ready": ("● 就绪", theme.SUCCESS),
            "failed": ("● 计算失败", theme.DANGER),
        }
        text, color = state_map.get(phase, (f"● {phase}", theme._qss_color("TEXT_3")))
        self.status_state_label.setText(display_text(text))
        theme.set_stylesheet_if_changed(
            self.status_state_label,
            f"color: {color}; font-size: 10px; background: transparent;",
        )

        info = str(snapshot.get("info") or "")
        self.status_info_label.setText(info)

        view_kind = str(snapshot.get("view_kind") or "")
        if view_kind != "2d":
            self.status_cursor_label.setText("")

    def set_status_cursor_text(self, text: str) -> None:
        self.status_cursor_label.setText(str(text or ""))

    def clear_status_cursor(self) -> None:
        self.status_cursor_label.setText("")

    def focus_control_panel(self) -> bool:
        try:
            self.right_panel.raise_()
            self.right_scroll.setFocus(Qt.ShortcutFocusReason)
            return True
        except RuntimeError:
            return False

    def dispose_overlays(self) -> None:
        overlay = self.floating_toolbar_overlay
        if overlay is not None:
            overlay.dispose()
        panel = self.floating_selection_panel
        if panel is not None:
            panel.dispose()
        controller = getattr(self, "shortcut_controller", None)
        dispose = getattr(controller, "dispose", None)
        if callable(dispose):
            try:
                dispose()
            except Exception:
                pass

    def closeEvent(self, event) -> None:  # noqa: N802
        self.dispose_overlays()
        bridge = window_host_bridge(self)
        if bridge is not None:
            try:
                bridge.notify_window_closing(self)
            except Exception:
                _LOGGER.exception("主窗口关闭通知失败")
        super().closeEvent(event)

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
        """全部稳定槽位（含隐藏的设置分类槽位与框选次栏）的宿主。菜单槽位与状态栏已包含。"""
        hosts = dict(self._slot_hosts)
        for slot_id in SLOT_IDS:
            if slot_id in hosts:
                continue
            if slot_id in MENU_SLOT_IDS:
                continue
            hosts[slot_id] = None  # type: ignore[assignment]
        return hosts

    # -- 刷新 -------------------------------------------------------------

    def refresh_all(self) -> None:
        # 切页/切视图刷新槽位前先保存当前视图的悬浮工具栏状态（位置比例与控件勾选）。
        overlay = self.floating_toolbar_overlay
        if overlay is not None:
            try:
                overlay.capture_current_view_state()
            except Exception:
                pass
        for host in list(self._slot_hosts.values()):
            try:
                host.refresh()
            except RuntimeError:
                continue
            except Exception:  # noqa: BLE001
                _LOGGER.exception("槽位刷新失败：%s", getattr(host, "slot_id", "?"))
                continue
        for host in list(self._menu_hosts.values()):
            try:
                host.refresh()
            except RuntimeError:
                continue
            except Exception:  # noqa: BLE001
                _LOGGER.exception("菜单槽位刷新失败：%s", getattr(host, "slot_id", "?"))
                continue
        bridge = window_host_bridge(self)
        if bridge is not None:
            try:
                bridge.populate_regions(self)
            except Exception:
                pass
        self._sync_status_summary()
        self.sync_floating_toolbar()
        defer(self, 0, self._deferred_sync_floating_toolbar)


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
