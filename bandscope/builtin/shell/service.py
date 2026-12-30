# -*- coding: utf-8 -*-
"""`IShellService`（`core.shell`）实现：外壳骨架、槽位宿主、命令/主题/提示与设置窗口。

状态归属：本服务的全部运行时状态由 `ShellService` 实例持有；主窗口、设置窗口、Toast
管理器与快捷键都由 `shutdown()`（插件 `deactivate()` 调用）统一关闭销毁。外部插件经
`contribute_slot` / `contribute_region` 注册的贡献由返回的 `Disposable` 移除，并在宿主
卸载时清空；经 `PluginContext.contribute("ui.slot", ...)` 注册的贡献由内核生命周期释放，
外壳刷新时自动摘除已消失贡献的控件。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import (
    QAbstractButton,
    QApplication,
    QMenu,
    QShortcut,
    QToolButton,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core import i18n
from bandscope.ui import i18n as language_ui
from bandscope.builtin.shell.topics import (
    EVENT_DATA_COMPUTE_BACKEND_CHANGED,
    EVENT_SHELL_WINDOW_CLOSING,
    EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
    EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
)
from bandscope.contracts.errors import ErrorCode, NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import Disposable
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_CANVAS_TOOL_CHANGED,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_SHELL_THEME_CHANGED,
    EVENT_SHELL_LANGUAGE_CHANGED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EXT_PAGE_TYPES,
    EXT_SETTINGS_PAGES,
    EXT_SHELL_REGIONS,
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import (
    ANCHOR_IDS,
    REGION_IDS,
    SLOT_IDS,
    CommandReceipt,
    RegionContribution,
    SettingsPageSpec,
    SlotContribution,
    VisibilityPredicate,
    WorkspaceContext,
)
from bandscope.kernel.caller import (
    caller_scope,
    current_caller_context,
    current_caller_plugin_id,
)


def _is_plugin_context(candidate: Any) -> bool:
    """判断候选对象是否是可用的贡献方 PluginContext（不触发任何副作用）。"""
    if candidate is None:
        return False
    try:
        plugin_id = getattr(candidate, "plugin_id", None)
        return (
            isinstance(plugin_id, str)
            and bool(plugin_id)
            and callable(getattr(candidate, "get_service", None))
            and callable(getattr(candidate, "settings_store", None))
        )
    except Exception:
        return False


def _page_declares_3d_view(page: Any) -> bool:
    """页面参数是否显式声明三维显示来源（与画布页型解析的回退逻辑一致）。

    仅作为可选提供者成员 ``surface_kind_for(page)`` 的兼容回退：页面参数记录
    ``source_view == "3d"`` 或冻结快照 ``view == "3d"`` 时，静态 ``"2d"``
    页型也按 3D 视图分类。
    """
    provenance = getattr(page, "provenance", None)
    params = provenance.get("params") if isinstance(provenance, Mapping) else None
    if not isinstance(params, Mapping):
        return False
    source_view = params.get("source_view")
    if isinstance(source_view, str) and source_view.strip().lower() == "3d":
        return True
    frozen = params.get("derivative_snapshot")
    if isinstance(frozen, Mapping):
        frozen_view = frozen.get("view")
        if isinstance(frozen_view, str) and frozen_view.strip().lower() == "3d":
            return True
    return False


#: 触发外壳槽位刷新的工作区事件主题（含仅缩放目标/几何变化，上下文可能未变）。
WORKSPACE_EVENT_TOPICS: Tuple[str, ...] = (
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EVENT_CANVAS_TOOL_CHANGED,
    EVENT_WORKSPACE_VIEW_ZOOM_CHANGED,
    EVENT_WORKSPACE_VIEW_GEOMETRY_CHANGED,
)

#: 影响状态栏「数据源 · 形状 · 后端计算」显示的状态类事件主题。
STATUS_EVENT_TOPICS: Tuple[str, ...] = (
    EVENT_DATA_COMPUTE_BACKEND_CHANGED,
)

#: 页面顺序持久化设置键（对齐 1.x QSettings 键名）。
PAGE_ORDER_SETTINGS_KEY = "result_workspace/tab_order"

#: 内核只读核心提供者状态服务 ID。
KERNEL_PROVIDER_STATUS_SERVICE = "kernel.provider_status"
#: 内核受权核心提供者写操作服务 ID（仅 builtin.shell 可调用）。
KERNEL_PROVIDER_ADMIN_SERVICE = "kernel.provider_admin"

KERNEL_EVENT_TOPICS: Tuple[str, ...] = (
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
)

VALID_THEMES = ("light", "dark")


@dataclass
class _Command:
    command_id: str
    title: str
    handler: Callable[..., Any]
    shortcut: str = ""
    when: Optional[VisibilityPredicate] = None
    owner_plugin_id: str = ""
    description: str = ""
    params_schema: Mapping[str, Any] = field(default_factory=dict)


class ShellService:
    """`IShellService` 的随附默认实现。"""

    def __init__(self, ctx: Any) -> None:
        self._ctx = ctx
        self.logger = getattr(ctx, "logger", None)
        self._healthy = True
        self._window: Optional[Any] = None
        self._window_facade: Optional[Any] = None
        self._settings_dialog: Optional[Any] = None
        self._toast_manager: Optional[Any] = None
        self._direct_slots: Dict[int, SlotContribution] = {}
        self._direct_regions: Dict[int, RegionContribution] = {}
        self._direct_contexts: Dict[int, Any] = {}
        self._next_token = 1
        self._commands: Dict[str, _Command] = {}
        self._shortcuts: Dict[str, Any] = {}
        self._theme = self._safe_theme_name()
        language_ui.install()
        self._context_override: Optional[WorkspaceContext] = None
        self._provider_adapter: Any = None
        self._plugin_admin: Any = None
        self._provider_confirm_handler: Optional[Callable[[str, str, str], bool]] = None
        self._theme_switches: List[Any] = []
        self._subscriptions: List[Disposable] = []
        self._region_entries: Dict[str, Dict[int, Tuple[RegionContribution, QWidget]]] = {}
        self._theme_connected = False
        self._render_status_phase = "complete"
        self._render_status_backend = ""
        self._status_subscriptions: Dict[str, Any] = {}
        self._status_view_id = ""
        self._page_order_restore_signatures: set = set()
        self._restoring_page_order = False
        self._closing_main_window = False
        self._connect_theme()
        self._subscribe_workspace_events()
        self._subscribe_status_events()
        self._subscribe_kernel_events()
        self._register_builtin_commands()
        self._install_numeric_wheel_filter()

    # -- 基础访问 ---------------------------------------------------------

    def _safe_theme_name(self) -> str:
        try:
            name = theme.current_theme()
            if name in VALID_THEMES:
                return name
        except Exception:
            pass
        return "light"

    def _get_service(self, service_id: str) -> Any:
        getter = getattr(self._ctx, "get_service", None)
        if not callable(getter):
            return None
        try:
            return getter(service_id, required=False)
        except Exception:
            return None

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        publish = getattr(self._ctx, "publish", None)
        if not callable(publish):
            return
        try:
            publish(topic, dict(payload))
        except Exception:
            pass

    def _connect_theme(self) -> None:
        try:
            theme.changed.connect(self._on_theme_module_changed)
            self._theme_connected = True
        except Exception:
            self._theme_connected = False

    def _subscribe_workspace_events(self) -> None:
        subscribe = getattr(self._ctx, "subscribe", None)
        if not callable(subscribe):
            return
        for topic in WORKSPACE_EVENT_TOPICS:
            try:
                disposable = subscribe(topic, self._on_workspace_event)
                if isinstance(disposable, Disposable):
                    self._subscriptions.append(disposable)
            except Exception:
                continue

    def _subscribe_status_events(self) -> None:
        subscribe = getattr(self._ctx, "subscribe", None)
        if not callable(subscribe):
            return
        for topic in STATUS_EVENT_TOPICS:
            try:
                disposable = subscribe(topic, self._on_status_event)
                if isinstance(disposable, Disposable):
                    self._subscriptions.append(disposable)
            except Exception:
                continue

    def _on_status_event(self, _payload: Any = None) -> None:
        self._refresh_status_window()

    def _install_numeric_wheel_filter(self) -> Any:
        app = QApplication.instance()
        if app is None:
            return None
        try:
            from bandscope.ui.numeric_wheel import install_numeric_wheel_filter

            return install_numeric_wheel_filter(app)
        except Exception:
            return None

    def _on_workspace_event(self, _payload: Any = None) -> None:
        if self._context_override is not None:
            return
        self._sync_page_order()
        self.refresh_slots()

    def _subscribe_kernel_events(self) -> None:
        subscribe = getattr(self._ctx, "subscribe", None)
        if not callable(subscribe):
            return
        for topic in KERNEL_EVENT_TOPICS:
            try:
                disposable = subscribe(topic, self._on_kernel_plugin_event)
                if isinstance(disposable, Disposable):
                    self._subscriptions.append(disposable)
            except Exception:
                continue

    def _on_kernel_plugin_event(self, payload: Any = None) -> None:
        if isinstance(payload, Mapping) and payload.get("reason"):
            pid = str(payload.get("plugin_id") or "").strip()
            if pid:
                self._unregister_owner_commands(pid)
        self.refresh_slots()

    def _unregister_owner_commands(self, owner_plugin_id: str) -> int:
        owner = str(owner_plugin_id or "").strip()
        if not owner:
            return 0
        removed = 0
        for cid in [k for k, cmd in list(self._commands.items()) if cmd.owner_plugin_id == owner]:
            self._commands.pop(cid, None)
            self._remove_shortcut(cid)
            removed += 1
        return removed

    # -- 主题 -------------------------------------------------------------

    def current_theme(self) -> str:
        return self._theme

    def set_theme(self, name: str) -> None:
        if name not in VALID_THEMES:
            raise ValueError(f"未知主题：{name!r}（只支持 'light' / 'dark'）")
        current = self._safe_theme_name()
        if name == current:
            # 模块主题已一致：仅当外壳尚未同步时补一次刷新；已同步时不再重复整窗遍历。
            if self._theme != name:
                self._on_theme_module_changed(name, widgets_refreshed=False)
            return
        # theme.set_theme 会完成唯一一次整窗 apply_widget_theme 遍历，并同步触发
        # _on_theme_module_changed（默认 widgets_refreshed=True）；不得在此再刷一遍。
        theme.set_theme(name)
        if self._theme != name:
            # changed 回调被断开等异常路径：控件已由 theme.set_theme 刷新，只补状态同步。
            self._on_theme_module_changed(name, widgets_refreshed=True)

    def _on_theme_module_changed(self, name: str, widgets_refreshed: bool = True) -> None:
        if name not in VALID_THEMES:
            return
        changed = name != self._theme
        self._theme = name
        self._sync_theme_widgets(widgets_refreshed=widgets_refreshed)
        if changed:
            self._persist_theme(name)
            # 此时窗口控件树已刷新（theme.set_theme 遍历或 _sync_theme_widgets 补刷），
            # 工作区等订阅方据此跳过一次重复的 apply_theme。
            self._publish(EVENT_SHELL_THEME_CHANGED, {"theme": name, "widgets_refreshed": True})

    def _persist_theme(self, name: str) -> None:
        store = None
        try:
            store = self._ctx.settings_store()
        except Exception:
            store = None
        if store is None:
            return
        try:
            store.set("theme", name)
        except Exception:
            pass

    def _sync_theme_widgets(self, *, widgets_refreshed: bool = False) -> None:
        if not widgets_refreshed:
            # 正常路径下 theme.apply_application_style() 已携带静态反馈后缀；
            # 仅在未经过 theme.set_theme 的补刷路径重新登记并应用样式。
            try:
                from bandscope.builtin.shell.feedback_style import apply_app_feedback_style

                apply_app_feedback_style()
            except Exception:
                pass
            try:
                theme.apply_siui_palette()
            except Exception:
                pass
        try:
            from siui.core import SiGlobal

            tooltip_window = SiGlobal.siui.windows.get("TOOL_TIP")
            if tooltip_window is not None:
                tooltip_window.bg_label.setColor(theme.BG_2)
                theme.set_stylesheet_if_changed(
                    tooltip_window.text_label,
                    f"color: {theme._qss_color('TEXT_1')}; padding: 8px;",
                )
        except Exception:
            pass
        alive = []
        for switch in self._theme_switches:
            try:
                # 点击已启动滑动，同值回写保留当前进度。
                switch.set_theme(self._theme)
                alive.append(switch)
            except (RuntimeError, TypeError):
                continue
        self._theme_switches = alive
        if self._settings_dialog is not None:
            try:
                from PyQt5 import sip

                if sip.isdeleted(self._settings_dialog):
                    self._settings_dialog = None
            except Exception:
                pass
        window = self._window
        if window is not None and not widgets_refreshed:
            # 只有未经 theme.set_theme 整窗遍历的补刷路径才在这里刷新窗口；
            # 正常切换已由 theme.set_theme 调用 window.apply_theme 与全部子控件。
            try:
                theme.apply_widget_theme(window)
            except RuntimeError:
                pass
        if self._toast_manager is not None:
            try:
                self._toast_manager.apply_theme()
            except Exception:
                pass

    # -- 内部控件工厂（供 shell 自身经 ui.slot 贡献使用） -------------------

    def make_theme_switch(self, parent: Optional[QWidget], _ctx: Any) -> QWidget:
        from bandscope.ui.day_night_switch import DayNightSwitch

        switch = DayNightSwitch(parent)
        switch.set_theme(self._theme, animate=False)
        switch.theme_requested.connect(self.set_theme)
        self._theme_switches.append(switch)
        return switch

    def make_language_button(self, parent):
        from bandscope.builtin.shell.language import LanguageButton
        return LanguageButton(parent, self.set_language)

    def make_language_page(self, parent):
        from bandscope.builtin.shell.language import LanguagePage
        return LanguagePage(parent, self.set_language, self.set_publication_language)

    def _save_language(self, key, value):
        store = getattr(QApplication.instance(), "_bs_language_store", None)
        if store is None:
            store = self._ctx.settings_store()
        store.set(key, value)

    def set_language(self, preference):
        if preference == i18n.language_preference():
            return
        previous = i18n.current_language()
        i18n.set_language(preference)
        self._save_language("language", preference)
        language_ui.refresh_windows()
        if i18n.current_language() != previous:
            self._publish(EVENT_SHELL_LANGUAGE_CHANGED, {
                "language": i18n.current_language(), "previous": previous,
                "preference": preference,
            })

    def set_publication_language(self, code):
        if code == i18n.publication_language():
            return
        i18n.set_publication_language(code)
        self._save_language("publication", code)

    def make_settings_button(self, parent: Optional[QWidget], _ctx: Any) -> QWidget:
        from PyQt5.QtCore import QSize

        button = QToolButton(parent)
        button.setObjectName("ShellSettingsButton")
        button.setProperty("compactIconButton", True)
        button.setProperty("raisedButton", True)
        button.setProperty("buttonKind", "quiet")
        button.setFixedSize(28, 26)
        button.setAccessibleName("设置")
        button.setToolTip("设置")
        button.setAutoRaise(True)
        button.setFocusPolicy(Qt.StrongFocus)
        button.setCursor(Qt.PointingHandCursor)
        theme.set_button_icon(button, "ic_fluent_settings_regular", 18)
        button.setIconSize(QSize(18, 18))
        try:
            button.setStyleSheet(theme.tool_button_qss("quiet", raised=True))
        except Exception:
            pass
        button.clicked.connect(lambda _checked=False: self._open_settings_dialog())
        return button

    # -- IShellService：贡献注册 ------------------------------------------

    def contribute_slot(self, contribution: SlotContribution) -> Disposable:
        if not isinstance(contribution, SlotContribution):
            raise TypeError("contribute_slot 需要 SlotContribution")
        token = self._next_token
        self._next_token += 1
        self._direct_slots[token] = contribution
        self._direct_contexts[id(contribution)] = current_caller_context()
        self._refresh_if_window()

        def release() -> None:
            if self._direct_slots.pop(token, None) is not None:
                self._direct_contexts.pop(id(contribution), None)
                self._refresh_if_window()

        return Disposable(release, label=f"shell.slot:{contribution.item_id}")

    def contribute_region(self, contribution: RegionContribution) -> Disposable:
        if not isinstance(contribution, RegionContribution):
            raise TypeError("contribute_region 需要 RegionContribution")
        token = self._next_token
        self._next_token += 1
        self._direct_regions[token] = contribution
        self._direct_contexts[id(contribution)] = current_caller_context()
        self._refresh_if_window()

        def release() -> None:
            if self._direct_regions.pop(token, None) is not None:
                self._direct_contexts.pop(id(contribution), None)
                self._refresh_if_window()

        return Disposable(release, label=f"shell.region:{contribution.region_id}")

    def slot_contributions(self, slot_id: str) -> List[SlotContribution]:
        items: List[SlotContribution] = []
        try:
            registered = self._ctx.contributions(EXT_UI_SLOTS)
        except Exception:
            registered = ()
        for item in registered or ():
            if isinstance(item, SlotContribution) and item.slot_id == slot_id:
                items.append(item)
        for item in list(self._direct_slots.values()):
            if item.slot_id == slot_id:
                items.append(item)
        return items

    def region_contributions(self, region_id: str) -> List[RegionContribution]:
        items: List[RegionContribution] = []
        try:
            registered = self._ctx.contributions(EXT_SHELL_REGIONS)
        except Exception:
            registered = ()
        for item in registered or ():
            if isinstance(item, RegionContribution) and item.region_id == region_id:
                items.append(item)
        for item in list(self._direct_regions.values()):
            if item.region_id == region_id:
                items.append(item)
        return items

    def settings_page_specs(self) -> Tuple[SettingsPageSpec, ...]:
        try:
            raw = self._ctx.contributions(EXT_SETTINGS_PAGES)
        except Exception:
            raw = ()
        specs: List[SettingsPageSpec] = []
        for item in raw or ():
            if isinstance(item, SettingsPageSpec):
                specs.append(item)
        return tuple(specs)

    def _log_warning(self, message: str) -> None:
        logger = self.logger
        if logger is not None:
            try:
                logger.warning(message)
            except Exception:
                pass

    def _resolve_contribution_context(self, extension_point: str, item: Any) -> Any:
        """解析贡献方自己的 PluginContext；拿不到时失败关闭（返回 None，不传宿主 ctx）。"""
        if current_caller_plugin_id() != "builtin.shell":
            self._log_warning(
                f"非外壳内部路径查询贡献方上下文被拒绝（{extension_point}）。"
            )
            return None
        key = id(item)
        if key in self._direct_contexts:
            candidate = self._direct_contexts.get(key)
            if _is_plugin_context(candidate):
                return candidate
            self._log_warning(
                f"直接注册的界面贡献 {extension_point} 缺少贡献方上下文，已跳过工厂调用。"
            )
            return None
        owners = self._get_service("kernel.extension_owners")
        if owners is None:
            self._log_warning(
                f"kernel.extension_owners 不可用，无法解析 {extension_point} 贡献方上下文，已跳过工厂调用。"
            )
            return None
        try:
            candidate = owners.contribution_context(str(extension_point), item)
        except Exception as exc:  # noqa: BLE001
            self._log_warning(
                f"解析 {extension_point} 贡献方上下文失败：{exc}；已跳过工厂调用。"
            )
            return None
        if _is_plugin_context(candidate):
            return candidate
        self._log_warning(
            f"未找到 {extension_point} 的贡献方上下文，已跳过对应工厂调用。"
        )
        return None

    # -- IShellService：槽位清单 ------------------------------------------

    def list_slots(self) -> Sequence[str]:
        return tuple(SLOT_IDS)

    def list_anchors(self, slot_id: Optional[str] = None) -> Sequence[str]:
        if slot_id is None:
            anchors: List[str] = []
            for sid in SLOT_IDS:
                anchors.extend(ANCHOR_IDS.get(sid, ()))
            return tuple(anchors)
        return tuple(ANCHOR_IDS.get(str(slot_id), ()))

    # -- IShellService：命令与快捷键 --------------------------------------

    def register_command(
        self,
        command_id: str,
        title: str,
        handler: Callable[..., Any],
        *,
        shortcut: str = "",
        when: Optional[VisibilityPredicate] = None,
        description: str = "",
        params_schema: Optional[Mapping[str, Any]] = None,
    ) -> Disposable:
        cid = str(command_id or "").strip()
        if not cid:
            raise ValueError("command_id 不能为空")
        if cid in self._commands:
            raise ValueError(f"命令已注册：{cid}")
        if not callable(handler):
            raise TypeError("命令处理器必须可调用")
        owner = str(current_caller_plugin_id() or "")
        entry = _Command(
            command_id=cid,
            title=str(title or cid),
            handler=handler,
            shortcut=str(shortcut or ""),
            when=when,
            owner_plugin_id=owner,
            description=str(description or ""),
            params_schema=dict(params_schema or {}),
        )
        self._commands[cid] = entry
        self._install_shortcut(entry)

        def release() -> None:
            if self._commands.get(cid) is entry:
                self._commands.pop(cid, None)
                self._remove_shortcut(cid)

        return Disposable(release, label=f"shell.command:{cid}")

    def is_command_available(self, command_id: str) -> Tuple[bool, str]:
        entry = self._commands.get(str(command_id or ""))
        if entry is None:
            return False, f"未注册的命令：{command_id}"
        if entry.when is not None and not entry.when.matches(self.workspace_context()):
            return False, f"当前界面状态下命令不可用：{entry.title}"
        return True, ""

    def describe_command(self, command_id: str) -> Optional[Dict[str, Any]]:
        entry = self._commands.get(str(command_id or ""))
        if entry is None:
            return None
        available, reason = self.is_command_available(entry.command_id)
        return {
            "command_id": entry.command_id,
            "title": entry.title,
            "description": entry.description,
            "shortcut": entry.shortcut,
            "owner_plugin_id": entry.owner_plugin_id,
            "params_schema": dict(entry.params_schema),
            "available": available,
            "unavailable_reason": reason,
        }

    def list_commands(self, *, available_only: bool = False) -> Tuple[Dict[str, Any], ...]:
        """公开业务命令目录（含所属插件、快捷键、可用状态与不可用原因）。"""
        items: List[Dict[str, Any]] = []
        for cid in sorted(self._commands):
            desc = self.describe_command(cid)
            if desc is None:
                continue
            if available_only and not desc["available"]:
                continue
            items.append(desc)
        return tuple(items)

    def _install_shortcut(self, entry: _Command) -> None:
        if not entry.shortcut or self._window is None:
            return
        try:
            sequence = QKeySequence(entry.shortcut)
            normalized = sequence.toString()
            for command_id, existing in self._shortcuts.items():
                if command_id == entry.command_id:
                    continue
                try:
                    if existing.key().toString() == normalized:
                        self._log_warning(
                            f"快捷键 {normalized} 已被命令 {command_id} 占用，跳过 {entry.command_id} 的重复绑定。"
                        )
                        return
                except Exception:
                    continue
            shortcut = QShortcut(sequence, self._window)
            shortcut.setContext(Qt.WindowShortcut)
            shortcut.activated.connect(
                lambda cid=entry.command_id: self._activate_shortcut(cid)
            )
            self._shortcuts[entry.command_id] = shortcut
        except Exception as exc:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("注册快捷键失败（%s）：%s", entry.shortcut, exc)

    def _remove_shortcut(self, command_id: str) -> None:
        shortcut = self._shortcuts.pop(command_id, None)
        if shortcut is None:
            return
        try:
            shortcut.setEnabled(False)
            shortcut.setParent(None)
            shortcut.deleteLater()
        except RuntimeError:
            pass

    def _rebuild_shortcuts(self) -> None:
        for command_id in list(self._shortcuts):
            self._remove_shortcut(command_id)
        for entry in list(self._commands.values()):
            self._install_shortcut(entry)

    def _activate_shortcut(self, command_id: str) -> None:
        entry = self._commands.get(command_id)
        if entry is None:
            return
        if entry.when is not None and not entry.when.matches(self.workspace_context()):
            return
        self.execute_command(command_id)

    def execute_command(self, command_id: str, **kwargs: Any) -> CommandReceipt:
        entry = self._commands.get(str(command_id or ""))
        if entry is None:
            return CommandReceipt(
                False,
                "unknown_command",
                f"未注册的命令：{command_id}",
            )
        access = self._get_service("kernel.action_access")
        if access is not None and not access.allows_command(entry.owner_plugin_id, command_id):
            return CommandReceipt(False, ErrorCode.NOT_AUTHORIZED.value, "此入口无权执行该命令。")
        if entry.when is not None and not entry.when.matches(self.workspace_context()):
            return CommandReceipt(
                False,
                "command_unavailable",
                f"当前界面状态下命令不可用：{entry.title}",
            )
        try:
            if kwargs:
                result = entry.handler(**kwargs)
            else:
                result = entry.handler()
        except StalePluginInstanceError as exc:
            return CommandReceipt(False, ErrorCode.STALE_INSTANCE.value, str(exc))
        except Exception as exc:  # noqa: BLE001 - 插件命令异常不能拖垮外壳
            return CommandReceipt(False, "command_failed", f"命令执行失败：{exc}")
        return CommandReceipt(True, ErrorCode.OK.value, "", result)

    # -- IShellService：提示 ----------------------------------------------

    def show_toast(
        self,
        level: str,
        message: str,
        *,
        action_label: str = "",
        action_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        if QApplication.instance() is None:
            return None
        window = self._ensure_window_raw()
        if window is None:
            return None
        if self._toast_manager is None:
            from bandscope.builtin.shell.toast import ToastManager

            self._toast_manager = ToastManager(window)
        try:
            self._toast_manager.show(
                str(message),
                level=str(level or "info"),
                action_label=action_label,
                action_callback=action_callback,
            )
        except Exception as exc:  # noqa: BLE001
            if self.logger is not None:
                self.logger.warning("显示提示失败：%s", exc)
        return None

    def show_recovery_notice(
        self,
        title: str,
        message: str,
        *,
        actions: Optional[Sequence[Tuple[str, Callable[[], None]]]] = None,
    ) -> bool:
        """显示主窗口顶部的非模态恢复提示条（内核回退默认提供者时调用）。"""
        self._ensure_internal_window_authorized("show_recovery_notice")
        window = self._ensure_window_raw()
        if window is None:
            return False
        try:
            window.recovery_banner.show_notice(title, message, actions=actions)
            return True
        except Exception:
            return False

    # -- IShellService：设置窗口 ------------------------------------------

    def _settings_dialog_host(self) -> Any:
        """设置窗口只读宿主门面：不暴露原始外壳服务或其 PluginContext。"""
        service = self

        class _SettingsDialogHost:
            __slots__ = ()

            def settings_page_specs(self) -> Tuple[SettingsPageSpec, ...]:
                return service.settings_page_specs()

            def resolve_settings_context(self, spec: Any) -> Any:
                return service._resolve_contribution_context(EXT_SETTINGS_PAGES, spec)

            def make_category_host(self, parent: Any = None) -> Any:
                from bandscope.builtin.shell.slots import SlotHost

                host = SlotHost(
                    service,
                    "settings.categories",
                    parent if isinstance(parent, QWidget) else None,
                )
                return host

            @property
            def logger(self) -> Any:
                return service.logger

            def __repr__(self) -> str:
                return "SealedSettingsDialogHost"

        return _SettingsDialogHost()

    def open_settings(self, page_id: str = "") -> None:
        """按冻结契约打开设置窗口并返回 None；设置窗口对象不交给调用方。"""
        self._open_settings_dialog(page_id)
        return None

    def _open_settings_dialog(self, page_id: str = "") -> Any:
        """外壳内部设置窗口访问器（下划线入口不对服务代理/插件可见）。"""
        if QApplication.instance() is None:
            return None
        from bandscope.builtin.shell.settings_dialog import SettingsDialog

        dialog = self._settings_dialog
        if dialog is not None:
            try:
                from PyQt5 import sip

                if sip.isdeleted(dialog):
                    dialog = None
            except Exception:
                dialog = None
        if dialog is None:
            dialog = SettingsDialog(self._settings_dialog_host(), self._ensure_window_raw())
            self._settings_dialog = dialog
        else:
            dialog.refresh_pages()
        if page_id:
            dialog.select_page(page_id)
        dialog.show()
        dialog.raise_()
        dialog.activateWindow()
        return dialog

    def _plugin_manager_page_host(self) -> Any:
        service = self

        class _PluginManagerHost:
            __slots__ = ()

            def settings_page_specs(self) -> Tuple[SettingsPageSpec, ...]:
                return service.settings_page_specs()

            def show_toast(self, *args: Any, **kwargs: Any) -> Any:
                return service.show_toast(*args, **kwargs)

            def open_settings(self, page_id: str = "") -> None:
                service._open_settings_dialog(page_id)
                return None

            def __repr__(self) -> str:
                return "SealedPluginManagerHost"

        return _PluginManagerHost()

    def _provider_settings_page_host(self) -> Any:
        service = self

        class _ProviderSettingsHost:
            __slots__ = ("_provider_confirm_handler",)

            def __init__(self) -> None:
                self._provider_confirm_handler = None

            def show_toast(self, *args: Any, **kwargs: Any) -> Any:
                return service.show_toast(*args, **kwargs)

            def notify_providers_changed(self, service_id: str, result: Any = None) -> None:
                service.notify_providers_changed(service_id, result)

            def __repr__(self) -> str:
                return "SealedProviderSettingsHost"

        return _ProviderSettingsHost()

    def create_plugin_manager_page(self, parent: Optional[QWidget] = None, _ctx: Any = None) -> QWidget:
        from bandscope.builtin.shell.plugin_manager import PluginManagerPage

        with caller_scope("builtin.shell", context=self._ctx):
            backend = self.plugin_admin()
            return PluginManagerPage(
                self._plugin_manager_page_host(),
                parent if isinstance(parent, QWidget) else None,
                backend=backend,
            )

    def create_provider_settings_page(self, parent: Optional[QWidget] = None, _ctx: Any = None) -> QWidget:
        from bandscope.builtin.shell.provider_settings import CoreProvidersPage

        with caller_scope("builtin.shell", context=self._ctx):
            adapter = self.provider_admin()
            return CoreProvidersPage(
                self._provider_settings_page_host(),
                adapter,
                parent if isinstance(parent, QWidget) else None,
                confirm_handler=self._confirm_provider_switch,
            )

    def _confirm_provider_switch(self, service_id: str, current: str, target: str) -> bool:
        """核心提供者切换的唯一确认入口：由外壳在构造设置页时注入。"""
        handler = self._provider_confirm_handler
        if callable(handler):
            try:
                return bool(handler(service_id, current, target))
            except Exception:
                return False
        from PyQt5.QtWidgets import QMessageBox

        parent = self._window if self._window is not None else None
        box = QMessageBox(parent)
        box.setWindowTitle("切换核心服务提供者")
        box.setIcon(QMessageBox.Warning)
        box.setText(f"将 {service_id} 的提供者从 {current} 切换到 {target}？")
        box.setInformativeText(
            "核心服务提供者是全应用共享的基础能力。切换后重启应用生效；若所选提供者"
            "启动失败或运行期崩溃，内核会自动隔离它并回退到随附默认提供者。"
        )
        yes = box.addButton("确认切换", QMessageBox.AcceptRole)
        no = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        box.exec_()
        return box.clickedButton() is yes

    # -- 核心提供者与插件管理适配 -----------------------------------------

    def _ensure_host_authorized(self, action: str) -> None:
        caller = current_caller_plugin_id()
        if caller != "builtin.shell":
            from bandscope.contracts.errors import NotAuthorizedError

            raise NotAuthorizedError(
                f"调用方 {caller or '未知调用方'} 无权调用外壳宿主管理接口：{action}"
            )

    def bind_provider_admin(self, adapter: Any) -> None:
        """注入核心提供者策略适配器（R1 内核策略或测试替身）。"""
        self._ensure_host_authorized("bind_provider_admin")
        self._provider_adapter = adapter

    def provider_admin(self) -> Any:
        self._ensure_host_authorized("provider_admin")
        if self._provider_adapter is None:
            status_service = self._get_service(KERNEL_PROVIDER_STATUS_SERVICE)
            admin_service = self._get_service(KERNEL_PROVIDER_ADMIN_SERVICE)
            if self._provider_adapter is None and status_service is not None:
                from bandscope.builtin.shell.provider_settings import LifecycleProviderAdapter

                self._provider_adapter = LifecycleProviderAdapter(
                    status_service, admin=admin_service
                )
            if self._provider_adapter is None:
                store = None
                try:
                    store = self._ctx.settings_store()
                except Exception:
                    store = None
                from bandscope.builtin.shell.provider_settings import LocalProviderPolicyAdapter

                self._provider_adapter = LocalProviderPolicyAdapter(store)
        return self._provider_adapter

    def notify_providers_changed(self, service_id: str, result: Any = None) -> None:
        """设置页确认切换后发布通知，供内核持久化/重启生效管线订阅。"""
        self._publish(
            "shell.core_provider_changed",
            {"service_id": service_id, "result": result},
        )

    def bind_plugin_admin(self, backend: Any) -> None:
        """注入插件管理后端（内核管理服务适配器或测试替身）。"""
        self._ensure_host_authorized("bind_plugin_admin")
        self._plugin_admin = backend

    def plugin_admin(self) -> Any:
        self._ensure_host_authorized("plugin_admin")
        if self._plugin_admin is None:
            from bandscope.builtin.shell.plugin_manager import DefaultPluginAdminBackend

            self._plugin_admin = DefaultPluginAdminBackend(self)
        return self._plugin_admin

    # -- 设置存储安全访问 ------------------------------------------------

    def _settings_get(self, key: str, default: Any = None) -> Any:
        store = None
        try:
            store = self._ctx.settings_store()
        except Exception:
            store = None
        if store is None:
            return default
        try:
            try:
                value = store.get(key, default)
            except TypeError:
                value = store.get(key)
        except Exception:
            return default
        return default if value is None else value

    def _settings_set(self, key: str, value: Any) -> bool:
        store = None
        try:
            store = self._ctx.settings_store()
        except Exception:
            store = None
        if store is None:
            return False
        try:
            store.set(key, value)
            return True
        except Exception:
            return False

    # -- 工作区上下文与可见性 ---------------------------------------------

    def workspace_context(self) -> WorkspaceContext:
        if self._context_override is not None:
            return self._context_override
        workspace = self._get_service(CORE_WORKSPACE)
        if workspace is None:
            return WorkspaceContext()
        try:
            view = workspace.active_view()
            if view is None:
                return WorkspaceContext()
            view_id = getattr(view, "view_id", None)
            view_state = getattr(view, "view_state", None)
            state_text = getattr(view_state, "value", view_state)
            view_count = self._view_count(workspace, view)
            if state_text == "empty":
                return WorkspaceContext(
                    view_kind="empty",
                    has_source=False,
                    view_id=view_id,
                    view_count=view_count,
                )
            page_id = getattr(view, "page_id", None)
            page = workspace.get_page(page_id) if page_id else None
            page_kind = str(getattr(page, "page_kind", "") or "") if page is not None else ""
            source_id = (
                getattr(page, "source_id", None) if page is not None else None
            ) or getattr(view, "source_id", None)
            params: Dict[str, Any] = {}
            if page is not None:
                provenance = getattr(page, "provenance", None)
                if isinstance(provenance, Mapping):
                    raw_params = provenance.get("params")
                    if isinstance(raw_params, Mapping):
                        params = dict(raw_params)
            active_tool_ids = self._active_tool_ids(view_id)
            scan_frames = self._scan_frames(source_id)
            return_3d_page_id = self._return_3d_page_id(workspace, page, params)
            return WorkspaceContext(
                view_kind=self._view_kind_for(page),
                page_kind=page_kind,
                has_source=bool(source_id),
                source_id=source_id,
                page_id=getattr(page, "page_id", page_id) if page is not None else page_id,
                view_id=view_id,
                view_count=view_count,
                page_params=params,
                active_tool_ids=active_tool_ids,
                scan_frames=scan_frames,
                return_3d_page_id=return_3d_page_id,
            )
        except StalePluginInstanceError:
            return WorkspaceContext()
        except Exception:
            return WorkspaceContext()

    def _view_count(self, workspace: Any, active_view: Any = None) -> int:
        lister = getattr(workspace, "list_views", None)
        if callable(lister):
            try:
                return len(list(lister() or ()))
            except Exception:
                pass
        return 1 if active_view is not None else 0

    def _active_tool_ids(self, view_id: Any) -> Tuple[str, ...]:
        if not view_id:
            return ()
        canvas = self._get_service(CORE_CANVAS)
        if canvas is None:
            return ()
        getter = getattr(canvas, "active_tool", None)
        if not callable(getter):
            return ()
        try:
            tool = getter(str(view_id))
        except Exception:
            return ()
        if tool is None:
            return ()
        tool_id = str(
            getattr(tool, "tool_id", "")
            or getattr(tool, "id", "")
            or ""
        )
        return (tool_id,) if tool_id else ()

    def _scan_frames(self, source_id: Any) -> int:
        if not source_id:
            return 0
        workspace = self._get_service(CORE_WORKSPACE)
        records: Sequence[Any] = ()
        lister = getattr(workspace, "list_sources", None) if workspace is not None else None
        if callable(lister):
            try:
                records = tuple(lister() or ())
            except Exception:
                records = ()
        for record in records:
            if str(getattr(record, "source_id", "") or "") != str(source_id):
                continue
            try:
                shape = tuple(int(size) for size in (getattr(record, "shape", ()) or ()))
            except Exception:
                shape = ()
            try:
                dims = tuple(getattr(record, "dims", ()) or ())
            except Exception:
                dims = ()
            if not shape:
                return 0
            scan_index = None
            for index, dim in enumerate(dims):
                label = str(dim or "").strip().lower()
                if label in ("t", "time", "scan", "frame", "frames", "delay") or (
                    "scan" in label or "frame" in label or "time" in label
                ):
                    if index < len(shape):
                        scan_index = index
                        break
            if scan_index is None and len(shape) >= 4:
                scan_index = 3
            if scan_index is None:
                return 1
            return int(shape[scan_index])
        return 0

    def _return_3d_page_id(
        self, workspace: Any, page: Any, params: Mapping[str, Any]
    ) -> Optional[str]:
        page_id = str(getattr(page, "page_id", "") or "") if page is not None else ""
        if not page_id:
            return None
        resolver = getattr(workspace, "resolve_return_3d_page", None)
        if callable(resolver):
            try:
                resolved = resolver(page_id)
            except Exception:
                resolved = None
            if resolved:
                resolved_id = str(resolved)
                if resolved_id and resolved_id != page_id:
                    try:
                        target = workspace.get_page(resolved_id)
                    except Exception:
                        target = None
                    if target is not None and self._view_kind_for(target) == "3d":
                        return resolved_id
        source_page_id = ""
        for key in ("source_page_id", "source_3d_page_id", "return_3d_page_id"):
            value = params.get(key) if isinstance(params, Mapping) else None
            if value:
                source_page_id = str(value)
                break
        if not source_page_id or source_page_id == page_id:
            return None
        try:
            source_page = workspace.get_page(source_page_id)
        except Exception:
            source_page = None
        if source_page is None:
            return None
        source_kind = self._view_kind_for(source_page)
        return source_page_id if source_kind == "3d" else None

    def _resolve_surface_kind(self, provider: Any, page: Any) -> str:
        """按页面解析渲染面类型，与画布 ``_resolve_surface_kind`` 保持同一逻辑。

        可选提供者成员 ``surface_kind_for(page)`` 优先；未实现、返回空值或抛错时
        回退到静态 ``surface_kind``。静态类型为 ``"2d"`` 且页面参数显式声明三维
        显示来源时提升为 ``"3d"``。
        """
        resolver = getattr(provider, "surface_kind_for", None)
        if callable(resolver) and page is not None:
            try:
                resolved = resolver(page)
            except Exception:
                logger = getattr(self, "logger", None)
                if logger is not None:
                    logger.exception(
                        "页型提供者 surface_kind_for 调用失败（page_kind=%s），回退 surface_kind",
                        getattr(page, "page_kind", ""),
                    )
                resolved = None
            if isinstance(resolved, str) and resolved.strip():
                return resolved.strip()
        surface_kind = str(getattr(provider, "surface_kind", "") or "").strip()
        if page is not None and surface_kind == "2d" and _page_declares_3d_view(page):
            return "3d"
        return surface_kind

    def _view_kind_for(self, page: Any) -> str:
        """把页面记录（或兼容的 page_kind 字符串）解析为 WorkspaceContext.view_kind。"""
        if page is None:
            return ""
        if isinstance(page, str):
            page_kind = page
            page_record = None
        else:
            page_record = page
            page_kind = str(getattr(page, "page_kind", "") or "")
        if not page_kind:
            return ""
        try:
            providers = self._ctx.contributions(EXT_PAGE_TYPES)
        except Exception:
            providers = ()
        for provider in providers or ():
            if str(getattr(provider, "page_kind", "") or "") != page_kind:
                continue
            surface = self._resolve_surface_kind(provider, page_record)
            if surface == "custom_widget":
                return "custom"
            return surface
        return ""

    # -- 状态栏快照与渲染阶段（G1-011） -----------------------------------

    def set_render_status(self, phase: str, backend: str = "") -> None:
        normalized = str(phase or "").strip().lower()
        if normalized == "ready":
            normalized = "complete"
        self._render_status_phase = normalized or "complete"
        if backend:
            self._render_status_backend = str(backend)
        self._refresh_status_window()

    def _on_coordinator_status_changed(self, phase: str, backend: str = "") -> None:
        self.set_render_status(str(phase or ""), str(backend or ""))

    def _on_coordinator_failed(self, _request: Any = None, _message: str = "") -> None:
        self.set_render_status("failed")

    def _release_stale_status_subscriptions(self, keep_view_id: str = "") -> None:
        for subscribed_id in list(self._status_subscriptions):
            if keep_view_id and subscribed_id == keep_view_id:
                continue
            disposable = self._status_subscriptions.pop(subscribed_id, None)
            if disposable is None:
                continue
            release = getattr(disposable, "release", None)
            if callable(release):
                try:
                    release()
                except Exception:
                    pass

    def _ensure_status_monitor(self, ctx: WorkspaceContext) -> None:
        canvas = self._get_service(CORE_CANVAS)
        view_id = str(getattr(ctx, "view_id", "") or "")
        prev_view_id = self._status_view_id
        if prev_view_id and prev_view_id != view_id:
            self._release_stale_status_subscriptions(keep_view_id=view_id)
            self._status_view_id = view_id
            if self._render_status_phase != "complete":
                self._render_status_phase = "complete"
        if canvas is None or not view_id:
            return
        subscriber = getattr(canvas, "subscribe_refresh_status", None)
        if not callable(subscriber):
            return
        if view_id in self._status_subscriptions:
            self._status_view_id = view_id
            return
        try:
            disposable = subscriber(
                view_id,
                lambda phase, backend="", vid=view_id: (
                    self._on_coordinator_status_changed(phase, backend)
                    if self._status_view_id in ("", vid)
                    else None
                ),
                lambda request=None, message="", vid=view_id: (
                    self._on_coordinator_failed(request, message)
                    if self._status_view_id in ("", vid)
                    else None
                ),
            )
        except Exception:
            return
        if disposable is None:
            return
        self._status_view_id = view_id
        self._status_subscriptions[view_id] = disposable

    def _refresh_status_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            from PyQt5 import sip

            if sip.isdeleted(window):
                self._window = None
                self._window_facade = None
                return
        except Exception:
            pass
        try:
            window.refresh_status()
        except Exception:
            pass

    def _active_source_record(self, ctx: WorkspaceContext) -> Any:
        workspace = self._get_service(CORE_WORKSPACE)
        lister = getattr(workspace, "list_sources", None) if workspace is not None else None
        if not callable(lister):
            return None
        try:
            records = tuple(lister() or ())
        except Exception:
            return None
        source_id = str(ctx.source_id or "")
        for record in records:
            if source_id and str(getattr(record, "source_id", "") or "") == source_id:
                return record
        for record in records:
            if bool(getattr(record, "is_active", False)):
                return record
        return None

    def _current_compute_backend(self) -> str:
        compute = self._get_service(CORE_COMPUTE)
        if compute is not None:
            getter = getattr(compute, "active_backend", None)
            if callable(getter):
                try:
                    value = getter()
                    if value:
                        return str(value)
                except Exception:
                    pass
        return str(self._render_status_backend or "")

    @staticmethod
    def _interval_locked(ctx: WorkspaceContext) -> bool:
        params = ctx.page_params if isinstance(ctx.page_params, Mapping) else {}
        for key in ("axis_interval", "time_interval"):
            record = params.get(key)
            if isinstance(record, Mapping) and bool(record.get("locked")):
                return True
        return bool(params.get("locked"))

    def status_snapshot(self) -> Dict[str, Any]:
        ctx = self.workspace_context()
        self._ensure_status_monitor(ctx)
        page_title = language_ui.display_text("未加载数据")
        workspace = self._get_service(CORE_WORKSPACE)
        page = None
        page_id = str(ctx.page_id or "")
        if workspace is not None and page_id:
            getter = getattr(workspace, "get_page", None)
            if callable(getter):
                try:
                    page = getter(page_id)
                except Exception:
                    page = None
            if page is not None:
                title = str(getattr(page, "title", "") or "").strip()
                if title:
                    page_title = title
        parts: List[str] = []
        source = self._active_source_record(ctx)
        alias = str(getattr(source, "display_name", "") or "").strip() if source is not None else ""
        if alias:
            parts.append(i18n.tr("数据源: {name}", name=alias))
        try:
            shape = tuple(int(size) for size in (getattr(source, "shape", ()) or ())) if source is not None else ()
        except Exception:
            shape = ()
        if shape:
            parts.append("×".join(str(size) for size in shape))
        backend = self._current_compute_backend()
        if backend and (parts or ctx.has_source):
            parts.append(i18n.tr("{backend}计算", backend=backend))
        return {
            "view_kind": ctx.view_kind,
            "page_title": page_title,
            "info": " · ".join(parts),
            "locked": self._interval_locked(ctx),
            "state_phase": self._render_status_phase,
            "state_backend": self._render_status_backend,
            "source_id": ctx.source_id,
        }

    # -- 页面顺序持久化（G1-012） -----------------------------------------

    def _sync_page_order(self) -> None:
        if self._restoring_page_order:
            return
        workspace = self._get_service(CORE_WORKSPACE)
        if workspace is None:
            return
        list_pages = getattr(workspace, "list_pages", None)
        if not callable(list_pages):
            return
        try:
            pages = list(list_pages() or ())
        except Exception:
            return
        ids = [
            str(getattr(page, "page_id", "") or "")
            for page in pages
            if str(getattr(page, "page_id", "") or "")
        ]
        if not ids:
            return
        stored = self._settings_get(PAGE_ORDER_SETTINGS_KEY, None)
        stored_ids: List[str] = []
        if isinstance(stored, (list, tuple)):
            stored_ids = [str(pid) for pid in stored if isinstance(pid, str) and pid]
        signature = tuple(sorted(ids))
        if stored_ids and signature not in self._page_order_restore_signatures:
            self._page_order_restore_signatures.add(signature)
            present = set(ids)
            target = [pid for pid in stored_ids if pid in present] + [
                pid for pid in ids if pid not in set(stored_ids)
            ]
            if target != ids:
                self._apply_page_order(workspace, target)
                try:
                    pages = list(list_pages() or ())
                except Exception:
                    pages = []
                ids = [
                    str(getattr(page, "page_id", "") or "")
                    for page in pages
                    if str(getattr(page, "page_id", "") or "")
                ]
        if ids and ids != stored_ids:
            self._settings_set(PAGE_ORDER_SETTINGS_KEY, list(ids))

    def _apply_page_order(self, workspace: Any, target: Sequence[str]) -> None:
        reorder = getattr(workspace, "reorder_page", None)
        list_pages = getattr(workspace, "list_pages", None)
        if not callable(reorder) or not callable(list_pages):
            return
        self._restoring_page_order = True
        try:
            limit = max(1, len(target) * len(target))
            for _ in range(limit):
                try:
                    current = [
                        str(getattr(page, "page_id", "") or "")
                        for page in (list_pages() or ())
                    ]
                except Exception:
                    break
                changed = False
                for index, page_id in enumerate(target):
                    if page_id not in current:
                        continue
                    current_index = current.index(page_id)
                    if current_index == index:
                        continue
                    if index < len(current) and current[index] != page_id:
                        reference = current[index]
                        try:
                            receipt = reorder(page_id, reference, before=True)
                        except Exception:
                            return
                        if receipt is not None and not bool(getattr(receipt, "ok", True)):
                            return
                        changed = True
                        break
                if not changed:
                    break
        finally:
            self._restoring_page_order = False

    # -- 全局快捷键命令（G1-009） -----------------------------------------

    def _register_builtin_commands(self) -> None:
        definitions = (
            ("builtin.shell:open_data", "打开数据", self._command_open_data, "Ctrl+O"),
            (
                "builtin.shell:open_publication",
                "打开出版图导出",
                self._command_open_publication,
                "Ctrl+S",
            ),
            (
                "builtin.shell:show_control_panel",
                "显示控制面板",
                self._command_show_control_panel,
                "Ctrl+1",
            ),
            (
                "builtin.shell:close_current_view",
                "关闭当前视图",
                self._command_close_current_view,
                "Ctrl+W",
            ),
            (
                "builtin.shell:activate_page",
                "按编号激活页面",
                self._command_activate_page,
                "",
            ),
            ("builtin.shell:step_frame", "逐帧移动", self._command_step_frame, ""),
            ("builtin.shell:open_plugin_panel", "打开插件面板", self._command_open_plugin_panel, ""),
            ("builtin.shell:project_versions", "查询作品安装版本", self._command_project_versions, ""),
            ("builtin.shell:project_installed_info", "查询作品安装详情", self._command_project_installed_info, ""),
            ("builtin.shell:review_project_install", "确认安装制作工程", self._command_review_project_install, ""),
            ("builtin.shell:review_project_uninstall", "确认卸载制作工程插件", self._command_review_project_uninstall, ""),
            ("builtin.shell:curve_copy", "复制当前曲线", self._command_curve_copy, ""),
            ("builtin.shell:curve_paste", "粘贴曲线", self._command_curve_paste, ""),
        )
        for command_id, title, handler, shortcut in definitions:
            if command_id in self._commands:
                continue
            try:
                self.register_command(command_id, title, handler, shortcut=shortcut)
            except Exception:
                continue

    def _iter_window_widgets(self, root: Any) -> List[QWidget]:
        if root is None:
            return []
        widgets: List[QWidget] = []
        if isinstance(root, QWidget):
            widgets.append(root)
        finder = getattr(root, "findChildren", None)
        if callable(finder):
            try:
                widgets.extend(finder(QWidget))
            except Exception:
                pass
        return widgets

    def _find_toolbar_button(
        self,
        slot_id: str,
        object_names: Sequence[str] = (),
        texts: Sequence[str] = (),
    ) -> Optional[QAbstractButton]:
        window = self._window
        if window is None:
            return None
        try:
            host = window.slot_host(slot_id)
        except Exception:
            host = None
        if host is None:
            return None
        names = {str(name) for name in object_names}
        wanted_texts = {str(text) for text in texts}
        fallback: Optional[QAbstractButton] = None
        for widget in self._iter_window_widgets(host):
            if not isinstance(widget, QAbstractButton):
                continue
            try:
                name = str(widget.objectName() or "")
                accessible = str(widget.accessibleName() or "")
                text = str(widget.text() or "") if hasattr(widget, "text") else ""
                tooltip = str(widget.toolTip() or "")
            except RuntimeError:
                continue
            matched = (
                (names and name in names)
                or (wanted_texts and (text in wanted_texts or accessible in wanted_texts))
                or (wanted_texts and any(token in tooltip for token in wanted_texts))
            )
            if not matched:
                continue
            try:
                if widget.isVisible() and widget.isEnabled():
                    return widget
            except RuntimeError:
                continue
            if fallback is None:
                fallback = widget
        return fallback

    def _command_open_data(self, **_kwargs: Any) -> bool:
        window = self._window
        if window is None:
            window = self._ensure_window_raw()
        button = self._find_toolbar_button(
            "top_toolbar.left",
            object_names=("data_open_button",),
            texts=("打开数据",),
        )
        if button is None:
            return False
        try:
            button.click()
            return True
        except RuntimeError:
            return False

    def _command_open_publication(self, **_kwargs: Any) -> Any:
        candidates = (
            "builtin.export:open_publication_dialog",
            "builtin.export:publication_dialog",
            "builtin.export:open_publication",
        )
        for command_id in candidates:
            if command_id in self._commands:
                return self.execute_command(command_id)
        for command_id in list(self._commands):
            if command_id in ("builtin.shell:open_publication",):
                continue
            if command_id.startswith("builtin.export") and "publication" in command_id:
                return self.execute_command(command_id)
        button = self._find_toolbar_button(
            "top_toolbar.right",
            object_names=("export_toolbar_button",),
            texts=("导出",),
        )
        if button is None:
            return False
        try:
            button.click()
            return True
        except RuntimeError:
            return False

    def _command_open_plugin_panel(self, plugin_id: str) -> bool:
        """按贡献所有者定位面板，不猜测或执行插件的业务命令。"""
        window = self._window
        if not plugin_id or window is None:
            return False
        slot_id = "sidebar.right.cards"
        host = window.slot_host(slot_id)
        if host is None:
            return False
        with caller_scope("builtin.shell", context=self._ctx):
            items = self.slot_contributions(slot_id)
            owned = [item.item_id for item in items
                     if getattr(self._resolve_contribution_context(EXT_UI_SLOTS, item),
                                "plugin_id", None) == plugin_id]
        for item_id in owned:
            if not host.entry_visible(item_id):
                continue
            for panel in host.widgets_for_item(item_id):
                if not panel.isHidden():
                    window.focus_control_panel()
                    window.right_scroll.ensureWidgetVisible(panel)
                    window.raise_()
                    window.activateWindow()
                    return True
        return False

    def _command_project_versions(self, project_ids: Sequence[str]) -> dict:
        if current_caller_plugin_id() != "builtin.agent":
            raise NotAuthorizedError("仅供 Agent 显示作品的安装状态。")
        wanted = set(project_ids)
        with caller_scope("builtin.shell", context=self._ctx):
            return {item.plugin_id: item.version for item in self.plugin_admin().list_installed()
                    if item.plugin_id in wanted}

    def _command_project_installed_info(self, project_id: str) -> dict:
        """只读查询单个 Agent 制作工程对应的已安装插件详情。"""
        from bandscope.contracts.plugin import PLUGIN_ID_PATTERN, PluginOrigin

        pid = str(project_id or "").strip()
        if current_caller_plugin_id() != "builtin.agent":
            raise NotAuthorizedError("仅供 Agent 查询作品的安装详情。")
        if not PLUGIN_ID_PATTERN.fullmatch(pid):
            return {"installed": False, "plugin_id": pid}
        with caller_scope("builtin.shell", context=self._ctx):
            item = next((entry for entry in self.plugin_admin().list_installed() if entry.plugin_id == pid), None)
        if item is None:
            return {"installed": False, "plugin_id": pid}
        origin = str(getattr(item, "origin", "") or "").strip()
        source_label = str(getattr(item, "source_label", "") or "").strip()
        removable = bool(getattr(item, "removable", True))
        return {
            "installed": True,
            "plugin_id": item.plugin_id,
            "name": str(getattr(item, "name", "") or item.plugin_id),
            "version": str(getattr(item, "version", "") or ""),
            "origin": origin,
            "source_label": source_label,
            "removable": removable,
            "allow_project_uninstall": removable and origin == PluginOrigin.LOCAL_UNSIGNED.value,
        }

    def _command_review_project_uninstall(self, project_id: str) -> dict:
        """只接受 Agent 自己的工程 ID，且仅允许卸载本地未验证且可移除的同名插件。"""
        from pathlib import Path

        from PyQt5.QtWidgets import QMessageBox
        from bandscope.contracts.plugin import PLUGIN_ID_PATTERN, PluginOrigin

        pid = str(project_id or "").strip()
        caller = current_caller_context()
        if (current_caller_plugin_id() != "builtin.agent" or caller is None
                or not PLUGIN_ID_PATTERN.fullmatch(pid)):
            raise NotAuthorizedError("只有 Agent 制作工程能请求确认卸载。")
        root = (Path(caller.data_dir) / "projects").resolve()
        folder = (root / pid).resolve()
        if folder.parent != root or folder.name != pid or not folder.is_dir():
            return {"ok": False, "error_code": "not_found", "message": "找不到指定的制作工程。"}
        with caller_scope("builtin.shell", context=self._ctx):
            backend = self.plugin_admin()
            item = next((entry for entry in backend.list_installed() if entry.plugin_id == pid), None)
        if item is None:
            return {"ok": False, "error_code": "not_installed", "message": f"插件「{pid}」当前未安装。"}
        origin = str(getattr(item, "origin", "") or "").strip()
        source_label = str(getattr(item, "source_label", "") or "").strip() or origin or "未知来源"
        removable = bool(getattr(item, "removable", True))
        if not removable or origin != PluginOrigin.LOCAL_UNSIGNED.value:
            return {
                "ok": False,
                "error_code": "origin_protected",
                "message": f"已安装的「{pid}」来源为「{source_label}」或受保护，不能随制作工程一并卸载。",
            }
        name = str(getattr(item, "name", "") or pid)
        version = str(getattr(item, "version", "") or "").strip()
        ver_text = f" v{version}" if version else ""
        reply = QMessageBox.question(
            self._window,
            "卸载已安装插件",
            f"确定卸载已安装的本地插件「{name}」（{pid}）{ver_text}？\n"
            "卸载会立即停用该插件，并清理其运行数据与设置，此操作无法撤销。",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return {"ok": False, "error_code": "declined", "message": "已取消卸载。"}
        with caller_scope("builtin.shell", context=self._ctx):
            receipt = backend.uninstall(pid)
        return {"ok": bool(receipt.ok), "error_code": "" if receipt.ok else str(receipt.code or "uninstall_failed"),
                "message": str(receipt.message or "")}

    def _command_review_project_install(self, project_id: str) -> dict:
        """只接受 Agent 自己的工程 ID。包和确认文案由外壳生成，模型无法传入确认结果。"""
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from PyQt5.QtWidgets import QMessageBox
        from bandscope.contracts.plugin import PLUGIN_ID_PATTERN
        from bandscope.kernel.packaging import build_package

        caller = current_caller_context()
        if (current_caller_plugin_id() != "builtin.agent" or caller is None
                or not PLUGIN_ID_PATTERN.fullmatch(project_id)):
            raise NotAuthorizedError("只有 Agent 制作工程能请求确认安装。")
        root = (Path(caller.data_dir) / "projects").resolve()
        folder = (root / project_id).resolve()
        if folder.parent != root or folder.name != project_id or not folder.is_dir():
            return {"ok": False, "message": "找不到指定的制作工程。"}
        with TemporaryDirectory(prefix="bandscope-install-") as tmp:
            built = build_package(folder, Path(tmp) / "project.bsplugin")
            if built.plugin_id != project_id:
                return {"ok": False, "message": "工程与清单中的插件 ID 不一致。"}
            with caller_scope("builtin.shell", context=self._ctx):
                backend = self.plugin_admin()
                previous = next((item for item in backend.list_installed() if item.plugin_id == project_id), None)
            title = "更新安装" if previous else "安装插件"
            replace = f"将替换已安装的 v{previous.version}。\n" if previous else ""
            reply = QMessageBox.question(
                self._window, title,
                f"确定安装「{project_id}」v{built.version}？\n{replace}"
                "这是本地制作的未验证插件，启用后会在主程序进程内运行其代码。\n"
                "提示：安装前建议确认已完成离屏自测/冒烟测试；若插件导致启动崩溃，下次启动会自动停用它。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return {"ok": False, "error_code": "declined"}
            with caller_scope("builtin.shell", context=self._ctx):
                if previous:
                    receipt = backend.install_package(str(built.path), replace=True)
                else:
                    receipt = backend.install_package(str(built.path))
            return {"ok": receipt.ok, "message": receipt.message, "version": built.version}

    def _command_show_control_panel(self, **_kwargs: Any) -> bool:
        window = self._window
        if window is None:
            window = self._ensure_window_raw()
        focus = getattr(window, "focus_control_panel", None)
        if not callable(focus):
            return False
        return bool(focus())

    def _command_close_current_view(self, **_kwargs: Any) -> Any:
        workspace = self._get_service(CORE_WORKSPACE)
        if workspace is None:
            return False
        active_view = getattr(workspace, "active_view", None)
        if not callable(active_view):
            return False
        try:
            view = active_view()
        except Exception:
            return False
        view_id = str(getattr(view, "view_id", "") or "") if view is not None else ""
        if not view_id:
            return False
        close_view = getattr(workspace, "close_view", None)
        if not callable(close_view):
            return False
        with caller_scope("builtin.shell", context=self._ctx):
            try:
                return close_view(view_id)
            except Exception:
                return False

    def _command_activate_page(self, page_id: Any = None, **_kwargs: Any) -> Any:
        workspace = self._get_service(CORE_WORKSPACE)
        target = str(page_id or "")
        if workspace is None or not target:
            return False
        activate = getattr(workspace, "activate_page", None)
        if not callable(activate):
            return False
        with caller_scope("builtin.shell", context=self._ctx):
            try:
                return activate(target)
            except Exception:
                return False

    def _command_step_frame(self, delta: Any = 1, **_kwargs: Any) -> bool:
        try:
            step = int(delta)
        except (TypeError, ValueError):
            step = 1
        return self.step_frame_slider(step)

    def _command_curve_copy(self, **_kwargs: Any) -> Any:
        command_id = "builtin.spectral_analysis:copy_curve"
        if command_id not in self._commands:
            return False
        receipt = self.execute_command(command_id)
        return bool(getattr(receipt, "ok", False)) and receipt.result

    def _command_curve_paste(self, **_kwargs: Any) -> Any:
        command_id = "builtin.spectral_analysis:paste_curve"
        if command_id not in self._commands:
            return False
        receipt = self.execute_command(command_id)
        return bool(getattr(receipt, "ok", False)) and receipt.result

    def visible_page_ids(self) -> List[str]:
        """页面树当前可见行顺序（数字切页与键盘导航共用）。"""
        window = self._window
        left = getattr(window, "left_container", None) if window is not None else None
        if left is not None:
            for widget in self._iter_window_widgets(left):
                getter = getattr(widget, "visible_page_ids", None)
                if not callable(getter):
                    continue
                try:
                    result = getter()
                except Exception:
                    continue
                if result is not None:
                    return [str(page_id) for page_id in result if page_id]
        workspace = self._get_service(CORE_WORKSPACE)
        lister = getattr(workspace, "list_pages", None) if workspace is not None else None
        if callable(lister):
            try:
                return [
                    str(getattr(page, "page_id", "") or "")
                    for page in (lister() or ())
                    if str(getattr(page, "page_id", "") or "")
                ]
            except Exception:
                return []
        return []

    def timeline_slider(self) -> Any:
        """定位画布底条帧滑块适配器（1.x ``timeline_bar.slider_time`` 等价物）。"""
        window = self._window
        if window is None:
            return None
        try:
            host = window.slot_host("canvas.bottom_bar")
        except Exception:
            host = None
        if host is None:
            return None
        for widget in self._iter_window_widgets(host):
            try:
                candidate = getattr(widget, "slider_time", None)
            except Exception:
                candidate = None
            if candidate is None:
                continue
            if all(
                callable(getattr(candidate, name, None))
                for name in ("minimum", "maximum", "value", "setValue")
            ):
                return candidate
        return None

    def step_frame_slider(self, delta: int) -> bool:
        slider = self.timeline_slider()
        if slider is None:
            return False
        try:
            is_enabled = getattr(slider, "isEnabled", None)
            if callable(is_enabled) and not bool(is_enabled()):
                return False
            minimum = int(slider.minimum())
            maximum = int(slider.maximum())
            value = int(slider.value())
        except Exception:
            return False
        if maximum <= minimum:
            return False
        target = max(minimum, min(maximum, value + int(delta)))
        if target != value:
            try:
                slider.setValue(target)
            except Exception:
                return False
        return True

    def map_cursor_to_data(
        self, view_id: Any, vx: float, vy: float
    ) -> Optional[Tuple[float, float]]:
        canvas = self._get_service(CORE_CANVAS)
        if canvas is None or not view_id:
            return None
        mapper = getattr(canvas, "map_2d_viewport_to_data", None)
        if not callable(mapper):
            return None
        try:
            result = mapper(str(view_id), float(vx), float(vy))
        except Exception:
            return None
        if result is None:
            return None
        try:
            return (float(result[0]), float(result[1]))
        except Exception:
            return None

    def set_workspace_context(self, context: Optional[WorkspaceContext]) -> None:
        """显式固定/清除当前 WorkspaceContext（测试与宿主上下文注入用）。"""
        if context is not None and not isinstance(context, WorkspaceContext):
            raise TypeError("set_workspace_context 需要 WorkspaceContext 或 None")
        self._context_override = context
        self.refresh_slots()

    # -- 主窗口与区域承载 -------------------------------------------------

    def _ensure_window_raw(self) -> Any:
        if not self._healthy:
            return None
        if QApplication.instance() is None:
            return None
        if self._window is not None:
            try:
                from PyQt5 import sip

                if not sip.isdeleted(self._window):
                    return self._window
            except Exception:
                pass
            self._window = None
            self._window_facade = None
        from bandscope.builtin.shell.feedback_style import apply_app_feedback_style
        from bandscope.builtin.shell.window import ShellWindow

        # 恢复 1.x 启动视觉初始化顺序：主题 → 字体 → SiUI 调色板 → 反馈样式 → ToolTipWindow。
        # 先登记静态反馈后缀并应用一次完整全局 QSS，避免后续 theme.apply_siui_palette 重复重排。
        apply_app_feedback_style()
        try:
            stored_theme = None
            try:
                stored_theme = self._ctx.settings_store().get("theme")
            except Exception:
                stored_theme = None
            desired_theme = stored_theme if stored_theme in VALID_THEMES else self._theme
            theme.initialize_theme(desired_theme)
            self._theme = desired_theme
            theme.apply_app_font()
            theme.apply_siui_palette()
        except Exception:
            pass
        try:
            from siui.components.tooltip import ToolTipWindow
            from siui.core import SiGlobal

            if "TOOL_TIP" not in SiGlobal.siui.windows:
                tip = ToolTipWindow()
                tip.bg_label.setColor(theme.BG_2)
                tip.text_label.setStyleSheet(f"color: {theme.TEXT_1}; padding: 8px;")
                SiGlobal.siui.windows["TOOL_TIP"] = tip
        except Exception:
            pass
        apply_app_feedback_style()
        try:
            app = QApplication.instance()
            if app is not None:
                theme.install_title_bar_theme_filter(app)
        except Exception:
            pass
        window = ShellWindow(self)
        self._window = window
        self._window_facade = None
        try:
            from bandscope.builtin.shell.toast import ToastManager

            self._toast_manager = ToastManager(window)
        except Exception:
            self._toast_manager = None
        self._install_numeric_wheel_filter()
        try:
            from bandscope.builtin.shell.shortcuts import ShellShortcutController

            window.shortcut_controller = ShellShortcutController(window, self)
        except Exception:
            pass
        self._rebuild_shortcuts()
        self._sync_page_order()
        self._refresh_status_window()
        return window

    def _window_facade_or_none(self) -> Any:
        raw = self._ensure_window_raw()
        if raw is None:
            self._window_facade = None
            return None
        if self._window_facade is None:
            from bandscope.builtin.shell.window import make_window_facade

            self._window_facade = make_window_facade(raw)
        return self._window_facade

    def _ensure_internal_window_authorized(self, action: str) -> None:
        caller = current_caller_plugin_id()
        if caller is None or caller in ("kernel", "builtin.shell"):
            return
        raise NotAuthorizedError(
            f"插件 {caller} 无权调用外壳内部窗口入口：{action}；仅 builtin.shell 与内核内部路径可调用。"
        )

    def ensure_window(self) -> Any:
        self._ensure_internal_window_authorized("ensure_window")
        return self._window_facade_or_none()

    def window(self) -> Any:
        self._ensure_internal_window_authorized("window")
        return self._window_facade_or_none()

    def populate_regions(self, window: Any) -> None:
        for region_id in REGION_IDS:
            container = window.region_container(region_id)
            placeholder = window.region_placeholder(region_id)
            if container is None:
                continue
            layout = container.layout()
            contributions = sorted(
                self.region_contributions(region_id),
                key=lambda item: float(item.order),
            )
            existing = self._region_entries.setdefault(region_id, {})
            current_ids = {id(item) for item in contributions}
            for key in list(existing):
                if key in current_ids:
                    continue
                _item, widget = existing.pop(key)
                try:
                    layout.removeWidget(widget)
                    widget.hide()
                    widget.setParent(None)
                    widget.deleteLater()
                except RuntimeError:
                    pass
            ordered: List[QWidget] = []
            for item in contributions:
                key = id(item)
                pair = existing.get(key)
                if pair is None or pair[0] is not item:
                    if pair is not None:
                        try:
                            layout.removeWidget(pair[1])
                            pair[1].setParent(None)
                            pair[1].deleteLater()
                        except RuntimeError:
                            pass
                    widget = None
                    with caller_scope("builtin.shell", context=self._ctx):
                        ctx = self._resolve_contribution_context(
                            EXT_SHELL_REGIONS, item
                        )
                    if ctx is None:
                        if self.logger is not None:
                            self.logger.warning(
                                "结构性区域 %s 的贡献方上下文不可用，已跳过工厂调用。",
                                region_id,
                            )
                        existing.pop(key, None)
                        continue
                    try:
                        with caller_scope(getattr(ctx, "plugin_id", None), context=ctx):
                            created = item.factory(container, ctx)
                        if isinstance(created, QWidget):
                            widget = created
                    except Exception as exc:  # noqa: BLE001
                        if self.logger is not None:
                            self.logger.warning("结构性区域 %s 控件创建失败：%s", region_id, exc)
                    if widget is None:
                        existing.pop(key, None)
                        continue
                    existing[key] = (item, widget)
                    pair = existing[key]
                ordered.append(pair[1])
            while layout.count():
                layout.takeAt(0)
            if ordered:
                if placeholder is not None:
                    placeholder.setVisible(False)
                for widget in ordered:
                    layout.addWidget(widget)
                    widget.setVisible(True)
            elif placeholder is not None:
                placeholder.setText(f"区域 {region_id} 尚未由插件提供。")
                placeholder.setVisible(True)
                layout.addWidget(placeholder)

    def _refresh_if_window(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            from PyQt5 import sip

            if sip.isdeleted(window):
                self._window = None
                self._window_facade = None
                return
        except Exception:
            pass
        try:
            window.refresh_all()
        except RuntimeError:
            self._window = None
            self._window_facade = None

    def refresh_slots(self) -> None:
        self._refresh_if_window()

    # -- 菜单槽位与宿主查询 -----------------------------------------------

    def build_context_menu(self, slot_id: str, parent: Optional[QWidget] = None) -> QMenu:
        from bandscope.builtin.shell.slots import MENU_SLOT_IDS, populate_menu

        if slot_id not in MENU_SLOT_IDS:
            raise ValueError(f"不是菜单槽位：{slot_id}")
        menu = QMenu(parent)
        menu.setObjectName(f"contextMenu::{slot_id}")
        menu.setProperty("bandscopeSlotId", slot_id)

        def context_for(item: Any) -> Any:
            with caller_scope("builtin.shell", context=self._ctx):
                return self._resolve_contribution_context(EXT_UI_SLOTS, item)

        populate_menu(
            menu,
            slot_id,
            self.slot_contributions(slot_id),
            self.workspace_context(),
            context_for,
            logger=self.logger,
        )
        return menu

    def slot_host(self, slot_id: str) -> Any:
        window = self._window
        if window is None:
            return None
        try:
            return window.slot_host(slot_id)
        except RuntimeError:
            return None

    def menu_host(self, slot_id: str) -> Any:
        window = self._window
        if window is None:
            return None
        try:
            return window.menu_host(slot_id)
        except RuntimeError:
            return None

    def anchor_widget(self, slot_id: str, anchor_id: str) -> Any:
        window = self._window
        if window is None:
            return None
        try:
            return window.anchor_cell(slot_id, anchor_id)
        except RuntimeError:
            return None

    # -- 健康自检与关闭 ---------------------------------------------------

    def health_check(self) -> bool:
        if not self._healthy:
            return False
        try:
            if tuple(self.list_slots()) != tuple(SLOT_IDS):
                return False
            expected_anchors = sum(len(anchors) for anchors in ANCHOR_IDS.values())
            if len(self.list_anchors()) != expected_anchors:
                return False
            window = self._window
            if window is not None:
                from PyQt5 import sip
                from bandscope.builtin.shell.slots import MENU_SLOT_IDS

                if sip.isdeleted(window):
                    self._window = None
                    return True
                for slot_id in SLOT_IDS:
                    if slot_id in MENU_SLOT_IDS:
                        if window.menu_host(slot_id) is None:
                            return False
                    elif window.slot_host(slot_id) is None:
                        return False
            return True
        except Exception:
            return False

    def _on_main_window_closing(self, window: Any) -> None:
        """主窗口关闭时清理外壳附属窗并广播 `shell.window_closing`。"""
        if not self._healthy or self._closing_main_window or self._window is not window:
            return
        self._closing_main_window = True
        try:
            dialog = self._settings_dialog
            if dialog is not None:
                try:
                    from PyQt5 import sip

                    if not sip.isdeleted(dialog):
                        dialog.close()
                except Exception:
                    pass
            if self._toast_manager is not None:
                try:
                    self._toast_manager.clear()
                except Exception:
                    pass
            self._publish(EVENT_SHELL_WINDOW_CLOSING, {"reason": "main_window_closed"})
        finally:
            self._closing_main_window = False

    def shutdown(self) -> None:
        """释放外壳全部资源；幂等，可重复调用。"""
        if not self._healthy:
            return
        self._healthy = False
        if self._theme_connected:
            try:
                theme.changed.disconnect(self._on_theme_module_changed)
            except Exception:
                pass
            self._theme_connected = False
        for disposable in list(self._subscriptions):
            try:
                disposable.release()
            except Exception:
                pass
        self._subscriptions.clear()
        for disposable in list(self._status_subscriptions.values()):
            release = getattr(disposable, "release", None)
            if callable(release):
                try:
                    release()
                except Exception:
                    pass
        self._status_subscriptions.clear()
        self._remove_all_shortcuts()
        self._commands.clear()
        if self._settings_dialog is not None:
            try:
                self._settings_dialog.dispose()
            except Exception:
                pass
            self._settings_dialog = None
        if self._toast_manager is not None:
            try:
                self._toast_manager.clear()
            except Exception:
                pass
            self._toast_manager = None
        window = self._window
        self._window = None
        self._window_facade = None
        if window is not None:
            try:
                dispose_overlays = getattr(window, "dispose_overlays", None)
                if callable(dispose_overlays):
                    dispose_overlays()
                window.close()
                window.setParent(None)
                window.deleteLater()
            except RuntimeError:
                pass
        self._theme_switches.clear()
        self._direct_slots.clear()
        self._direct_regions.clear()
        self._direct_contexts.clear()
        self._region_entries.clear()

    def _remove_all_shortcuts(self) -> None:
        for command_id in list(self._shortcuts):
            self._remove_shortcut(command_id)
