# -*- coding: utf-8 -*-
"""`IShellService`（`core.shell`）实现：外壳骨架、槽位宿主、命令/主题/提示与设置窗口。

状态归属：本服务的全部运行时状态由 `ShellService` 实例持有；主窗口、设置窗口、Toast
管理器与快捷键都由 `shutdown()`（插件 `deactivate()` 调用）统一关闭销毁。外部插件经
`contribute_slot` / `contribute_region` 注册的贡献由返回的 `Disposable` 移除，并在宿主
卸载时清空；经 `PluginContext.contribute("ui.slot", ...)` 注册的贡献由内核生命周期释放，
外壳刷新时自动摘除已消失贡献的控件。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QKeySequence
from PyQt5.QtWidgets import QApplication, QMenu, QShortcut, QToolButton, QWidget

import bandscope.ui.theme as theme
from bandscope.contracts.errors import ErrorCode, NotAuthorizedError, StalePluginInstanceError
from bandscope.contracts.plugin import Disposable
from bandscope.contracts.services import (
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_SHELL_THEME_CHANGED,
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

WORKSPACE_EVENT_TOPICS: Tuple[str, ...] = (
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_VIEW_OPENED,
    EVENT_WORKSPACE_VIEW_CLOSED,
)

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
        self._context_override: Optional[WorkspaceContext] = None
        self._provider_adapter: Any = None
        self._plugin_admin: Any = None
        self._provider_confirm_handler: Optional[Callable[[str, str, str], bool]] = None
        self._theme_switches: List[Any] = []
        self._subscriptions: List[Disposable] = []
        self._region_entries: Dict[str, Dict[int, Tuple[RegionContribution, QWidget]]] = {}
        self._theme_connected = False
        self._connect_theme()
        self._subscribe_workspace_events()
        self._subscribe_kernel_events()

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

    def _on_workspace_event(self, _payload: Any = None) -> None:
        if self._context_override is not None:
            return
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

    def _on_kernel_plugin_event(self, _payload: Any = None) -> None:
        self.refresh_slots()

    # -- 主题 -------------------------------------------------------------

    def current_theme(self) -> str:
        return self._theme

    def set_theme(self, name: str) -> None:
        if name not in VALID_THEMES:
            raise ValueError(f"未知主题：{name!r}（只支持 'light' / 'dark'）")
        current = self._safe_theme_name()
        if name != current:
            theme.set_theme(name)
        if self._theme != name:
            self._on_theme_module_changed(name)
        else:
            self._sync_theme_widgets()

    def _on_theme_module_changed(self, name: str) -> None:
        if name not in VALID_THEMES:
            return
        changed = name != self._theme
        self._theme = name
        self._sync_theme_widgets()
        if changed:
            self._persist_theme(name)
            self._publish(EVENT_SHELL_THEME_CHANGED, {"theme": name})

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

    def _sync_theme_widgets(self) -> None:
        alive = []
        for switch in self._theme_switches:
            try:
                switch.set_theme(self._theme, animate=False)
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
        if window is not None:
            try:
                banner = getattr(window, "recovery_banner", None)
                if banner is not None:
                    banner.apply_theme()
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

    def make_settings_button(self, parent: Optional[QWidget], _ctx: Any) -> QWidget:
        button = QToolButton(parent)
        button.setObjectName("ShellSettingsButton")
        button.setText("设置")
        button.setToolTip("打开设置")
        button.setAutoRaise(True)
        button.setCursor(Qt.PointingHandCursor)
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
    ) -> Disposable:
        cid = str(command_id or "").strip()
        if not cid:
            raise ValueError("command_id 不能为空")
        if cid in self._commands:
            raise ValueError(f"命令已注册：{cid}")
        if not callable(handler):
            raise TypeError("命令处理器必须可调用")
        entry = _Command(
            command_id=cid,
            title=str(title or cid),
            handler=handler,
            shortcut=str(shortcut or ""),
            when=when,
        )
        self._commands[cid] = entry
        self._install_shortcut(entry)

        def release() -> None:
            if self._commands.pop(cid, None) is not None:
                self._remove_shortcut(cid)

        return Disposable(release, label=f"shell.command:{cid}")

    def _install_shortcut(self, entry: _Command) -> None:
        if not entry.shortcut or self._window is None:
            return
        try:
            shortcut = QShortcut(QKeySequence(entry.shortcut), self._window)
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
            if state_text == "empty":
                return WorkspaceContext(view_kind="empty", has_source=False, view_id=view_id)
            page_id = getattr(view, "page_id", None)
            page = workspace.get_page(page_id) if page_id else None
            page_kind = str(getattr(page, "page_kind", "") or "") if page is not None else ""
            source_id = (
                getattr(page, "source_id", None) if page is not None else None
            ) or getattr(view, "source_id", None)
            return WorkspaceContext(
                view_kind=self._view_kind_for(page_kind),
                page_kind=page_kind,
                has_source=bool(source_id),
                source_id=source_id,
                page_id=getattr(page, "page_id", page_id) if page is not None else page_id,
                view_id=view_id,
            )
        except StalePluginInstanceError:
            return WorkspaceContext()
        except Exception:
            return WorkspaceContext()

    def _view_kind_for(self, page_kind: str) -> str:
        if not page_kind:
            return ""
        try:
            providers = self._ctx.contributions(EXT_PAGE_TYPES)
        except Exception:
            providers = ()
        for provider in providers or ():
            if str(getattr(provider, "page_kind", "") or "") != page_kind:
                continue
            surface = str(getattr(provider, "surface_kind", "") or "")
            if surface == "custom_widget":
                return "custom"
            return surface
        return ""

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

        # 1.x 由 startup 在建窗前套用应用级反馈样式；2.0 由外壳承担。
        apply_app_feedback_style()
        window = ShellWindow(self)
        self._window = window
        self._window_facade = None
        try:
            from bandscope.builtin.shell.toast import ToastManager

            self._toast_manager = ToastManager(window)
        except Exception:
            self._toast_manager = None
        self._rebuild_shortcuts()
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
