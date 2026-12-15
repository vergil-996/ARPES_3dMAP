# -*- coding: utf-8 -*-
"""「核心服务提供者」设置页与本地策略适配器。

冻结契约没有定义内核侧核心提供者管理服务的签名；为了在 Wave 1 独立交付并且便于
与 R1 内核对接，本模块把「读取提供者快照 / 显式切换 / 恢复默认」抽象为
`ProviderAdminAdapter`，默认实现 `LocalProviderPolicyAdapter` 直接读取随附清单
`bandscope/builtin/product_manifest.json` 并用 `PluginSettingsStore` 持久化
`core_providers`。内核就绪后可由 `ShellService.bind_provider_admin()` 注入实现
同一组方法的真实策略对象（内核注册只读 `kernel.provider_status` 与受权写服务
`kernel.provider_admin`，由外壳按调用方实例鉴权）。

任何切换都必须由用户在设置页里显式点击并在确认框确认后才会写入；本模块不提供
插件代码或 Agent 可调用的静默切换入口。
"""
from __future__ import annotations

import json
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.ui import CommandReceipt

#: 默认随附清单位置（由 R0 维护，只读）。
DEFAULT_MANIFEST_PATH = Path(__file__).resolve().parents[1] / "product_manifest.json"

#: 插件设置存储中的键：`{service_id: plugin_id}` 覆盖表（缺省即随附默认提供者）。
CORE_PROVIDERS_SETTING = "core_providers"

#: 清单缺失时的最小随附默认表（来自冻结契约 §3.1，仅作读取兜底）。
FALLBACK_CORE_SERVICES: Tuple[Tuple[str, bool, str], ...] = (
    ("core.shell", True, "builtin.shell"),
    ("core.workspace", True, "builtin.workspace"),
    ("core.data", True, "builtin.data"),
    ("core.compute", True, "builtin.data"),
    ("core.canvas", True, "builtin.canvas"),
    ("core.persistence", True, "builtin.persistence"),
    ("core.export", True, "builtin.export"),
    ("core.updates", False, "builtin.updates"),
    ("core.agent", False, "builtin.agent"),
)


@dataclass(frozen=True)
class InstalledProviderDeclaration:
    """已安装插件对核心服务的提供者声明（供策略层发现备选提供者）。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    service_ids: Tuple[str, ...] = ()
    origin: str = "local_unsigned"
    quarantined: bool = False
    quarantine_reason: str = ""


@dataclass(frozen=True)
class ProviderCandidate:
    """某个核心服务的一名候选提供者。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    origin: str = "bundled"
    is_default: bool = False
    installed: bool = True
    quarantined: bool = False
    quarantine_reason: str = ""


@dataclass(frozen=True)
class CoreServiceState:
    """一个核心服务的提供者快照。"""

    service_id: str
    required: bool
    default_provider: str
    active_provider: str
    candidates: Tuple[ProviderCandidate, ...] = ()
    quarantined: Tuple[ProviderCandidate, ...] = ()


class ProviderAdminAdapter:
    """设置页依赖的策略适配器接口（R1 内核可替换实现）。"""

    def snapshot(self) -> Sequence[CoreServiceState]:  # pragma: no cover - 接口声明
        raise NotImplementedError

    def switch_provider(self, service_id: str, plugin_id: str) -> CommandReceipt:  # pragma: no cover
        raise NotImplementedError

    def restore_default(self, service_id: str) -> CommandReceipt:  # pragma: no cover
        raise NotImplementedError


class LocalProviderPolicyAdapter(ProviderAdminAdapter):
    """读取随附清单并持久化 `core_providers` 覆盖表的本地适配器。

    `settings_store` 只需提供 `get(key, default)` / `set(key, value)`；未注入时退化
    为进程内存存储（用于没有宿主设置存储的轻量测试）。
    """

    def __init__(
        self,
        settings_store: Any = None,
        *,
        manifest_path: Optional[Path] = None,
        manifest_loader: Optional[Callable[[], Mapping[str, Any]]] = None,
        installed_providers: Optional[Any] = None,
        quarantine: Optional[Any] = None,
    ) -> None:
        self._store = settings_store
        self._memory: Dict[str, Any] = {}
        self._manifest_path = Path(manifest_path) if manifest_path else DEFAULT_MANIFEST_PATH
        self._manifest_loader = manifest_loader
        self._installed_providers_provider = installed_providers if callable(installed_providers) else None
        self._installed_providers_fixed = None if callable(installed_providers) else installed_providers
        self._quarantine_provider = quarantine if callable(quarantine) else None
        self._quarantine_fixed = None if callable(quarantine) else quarantine
        self._manifest_data = self._load_manifest_data()

    # -- 清单读取 ---------------------------------------------------------

    def _load_manifest_data(self) -> Mapping[str, Any]:
        if callable(self._manifest_loader):
            try:
                data = self._manifest_loader()
                if isinstance(data, Mapping):
                    return dict(data)
            except Exception:
                pass
        try:
            data = json.loads(self._manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                return data
        except (OSError, ValueError):
            pass
        return {}

    def _core_service_rows(self) -> List[Tuple[str, bool, str]]:
        rows: List[Tuple[str, bool, str]] = []
        raw = self._manifest_data.get("core_services") if self._manifest_data else None
        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, Mapping):
                    continue
                service_id = str(item.get("service_id") or "")
                if not service_id.startswith("core."):
                    continue
                rows.append(
                    (
                        service_id,
                        bool(item.get("required")),
                        str(item.get("default_provider") or ""),
                    )
                )
        return rows or list(FALLBACK_CORE_SERVICES)

    def _title_for(self, plugin_id: str) -> str:
        raw = self._manifest_data.get("bundled_plugins") if self._manifest_data else None
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, Mapping) and str(item.get("id") or "") == plugin_id:
                    return str(item.get("title") or plugin_id)
        return plugin_id

    # -- 存储读写 ---------------------------------------------------------

    def _store_get(self, key: str, default: Any = None) -> Any:
        if self._store is not None:
            try:
                return self._store.get(key, default)
            except Exception:
                pass
        return self._memory.get(key, default)

    def _store_set(self, key: str, value: Any) -> None:
        if self._store is not None:
            try:
                self._store.set(key, value)
                return
            except Exception:
                pass
        self._memory[key] = value

    def persisted_overrides(self) -> Dict[str, str]:
        raw = self._store_get(CORE_PROVIDERS_SETTING, {})
        if not isinstance(raw, Mapping):
            return {}
        return {
            str(service_id): str(plugin_id)
            for service_id, plugin_id in raw.items()
            if str(service_id).startswith("core.") and str(plugin_id)
        }

    # -- 安装与隔离信息 ---------------------------------------------------

    def installed_declarations(self) -> List[InstalledProviderDeclaration]:
        raw = (
            self._installed_providers_provider()
            if self._installed_providers_provider is not None
            else self._installed_providers_fixed
        )
        result: List[InstalledProviderDeclaration] = []
        for item in list(raw or ()):
            declaration = self._coerce_declaration(item)
            if declaration is not None and declaration.plugin_id:
                result.append(declaration)
        return result

    @staticmethod
    def _coerce_declaration(item: Any) -> Optional[InstalledProviderDeclaration]:
        if isinstance(item, InstalledProviderDeclaration):
            return item
        if isinstance(item, Mapping):
            plugin_id = str(item.get("plugin_id") or item.get("id") or "")
            services = item.get("service_ids") or item.get("services") or ()
            if isinstance(services, Mapping):
                services = tuple(services.keys())
            return InstalledProviderDeclaration(
                plugin_id=plugin_id,
                name=str(item.get("name") or plugin_id),
                version=str(item.get("version") or ""),
                service_ids=tuple(str(s) for s in services),
                origin=str(item.get("origin") or "local_unsigned"),
                quarantined=bool(item.get("quarantined")),
                quarantine_reason=str(item.get("quarantine_reason") or ""),
            )
        plugin_id = str(getattr(item, "plugin_id", "") or getattr(item, "id", "") or "")
        services = getattr(item, "service_ids", None)
        if services is None:
            services = getattr(item, "services", ()) or ()
        if isinstance(services, Mapping):
            services = tuple(services.keys())
        return InstalledProviderDeclaration(
            plugin_id=plugin_id,
            name=str(getattr(item, "name", "") or plugin_id),
            version=str(getattr(item, "version", "") or ""),
            service_ids=tuple(str(s) for s in services),
            origin=str(getattr(item, "origin", "local_unsigned") or "local_unsigned"),
            quarantined=bool(getattr(item, "quarantined", False)),
            quarantine_reason=str(getattr(item, "quarantine_reason", "") or ""),
        )

    def quarantine_reasons(self) -> Dict[str, str]:
        raw = (
            self._quarantine_provider()
            if self._quarantine_provider is not None
            else self._quarantine_fixed
        )
        reasons: Dict[str, str] = {}
        if isinstance(raw, Mapping):
            for plugin_id, info in raw.items():
                if isinstance(info, str):
                    reasons[str(plugin_id)] = info
                elif isinstance(info, Mapping):
                    reasons[str(plugin_id)] = str(info.get("reason") or info.get("message") or "")
                else:
                    reasons[str(plugin_id)] = str(info or "")
        elif raw:
            for item in raw:
                if isinstance(item, Mapping):
                    plugin_id = str(item.get("plugin_id") or item.get("id") or "")
                    reason = str(item.get("reason") or item.get("message") or "")
                else:
                    plugin_id = str(getattr(item, "plugin_id", "") or "")
                    reason = str(getattr(item, "reason", "") or "")
                if plugin_id:
                    reasons[plugin_id] = reason
        return reasons

    # -- ProviderAdminAdapter --------------------------------------------

    def snapshot(self) -> Sequence[CoreServiceState]:
        overrides = self.persisted_overrides()
        installed = self.installed_declarations()
        quarantine = self.quarantine_reasons()
        for declaration in installed:
            if declaration.quarantined and declaration.plugin_id not in quarantine:
                quarantine[declaration.plugin_id] = declaration.quarantine_reason or "启动或运行期崩溃"

        states: List[CoreServiceState] = []
        for service_id, required, default_provider in self._core_service_rows():
            active = overrides.get(service_id, default_provider) or default_provider
            candidates: Dict[str, ProviderCandidate] = {}

            def add_candidate(
                plugin_id: str,
                name: str = "",
                version: str = "",
                origin: str = "bundled",
                installed_flag: bool = True,
                is_default: Optional[bool] = None,
            ) -> None:
                reason = quarantine.get(plugin_id)
                candidates[plugin_id] = ProviderCandidate(
                    plugin_id=plugin_id,
                    name=name or self._title_for(plugin_id),
                    version=version,
                    origin=origin,
                    is_default=(plugin_id == default_provider) if is_default is None else is_default,
                    installed=installed_flag,
                    quarantined=reason is not None,
                    quarantine_reason=reason or "",
                )

            if default_provider:
                add_candidate(default_provider, origin="bundled", installed_flag=True)
            for declaration in installed:
                if service_id not in declaration.service_ids and declaration.plugin_id != active:
                    continue
                add_candidate(
                    declaration.plugin_id,
                    declaration.name,
                    declaration.version,
                    declaration.origin or "local_unsigned",
                    True,
                )
            if active and active not in candidates:
                # 持久化的覆盖指向已卸载/不可见的插件：如实展示为「未安装」，由用户恢复默认。
                add_candidate(active, name=f"{active}（未找到已安装声明）", origin="", installed_flag=False)

            candidates_tuple = tuple(
                sorted(
                    candidates.values(),
                    key=lambda c: (not c.is_default, c.plugin_id),
                )
            )
            states.append(
                CoreServiceState(
                    service_id=service_id,
                    required=required,
                    default_provider=default_provider,
                    active_provider=active,
                    candidates=candidates_tuple,
                    quarantined=tuple(c for c in candidates_tuple if c.quarantined),
                )
            )
        return tuple(states)

    def _state_for(self, service_id: str) -> Optional[CoreServiceState]:
        for state in self.snapshot():
            if state.service_id == service_id:
                return state
        return None

    def switch_provider(self, service_id: str, plugin_id: str) -> CommandReceipt:
        state = self._state_for(service_id)
        if state is None:
            return CommandReceipt(
                False,
                ErrorCode.INVALID_PARAMS.value,
                f"未知的核心服务：{service_id}",
            )
        target = str(plugin_id or "").strip()
        if not target:
            return CommandReceipt(
                False, ErrorCode.INVALID_PARAMS.value, "没有指定要切换到的提供者。"
            )
        candidate = next((c for c in state.candidates if c.plugin_id == target), None)
        if candidate is None or not candidate.installed:
            return CommandReceipt(
                False,
                ErrorCode.PROVIDER_CONFLICT.value,
                f"插件 {target} 不是 {service_id} 的已安装提供者。",
            )
        if candidate.quarantined:
            reason = candidate.quarantine_reason or "启动或运行期崩溃"
            return CommandReceipt(
                False,
                ErrorCode.PROVIDER_QUARANTINED.value,
                f"{target} 因「{reason}」被隔离，不能设为 {service_id} 的提供者；可恢复默认提供者。",
            )
        overrides = self.persisted_overrides()
        if target == state.default_provider:
            overrides.pop(service_id, None)
        else:
            overrides[service_id] = target
        self._store_set(CORE_PROVIDERS_SETTING, dict(overrides))
        message = f"已将 {service_id} 的提供者设为 {target}。"
        if target != state.default_provider:
            message += "重启应用后由内核激活所选提供者。"
        return CommandReceipt(
            True,
            ErrorCode.OK.value,
            message,
            result={"service_id": service_id, "plugin_id": target},
        )

    def restore_default(self, service_id: str) -> CommandReceipt:
        state = self._state_for(service_id)
        if state is None:
            return CommandReceipt(
                False,
                ErrorCode.INVALID_PARAMS.value,
                f"未知的核心服务：{service_id}",
            )
        overrides = self.persisted_overrides()
        changed = overrides.pop(service_id, None) is not None
        if changed:
            self._store_set(CORE_PROVIDERS_SETTING, dict(overrides))
        message = f"已将 {service_id} 恢复为随附默认提供者 {state.default_provider}。"
        if changed:
            message += "重启应用后生效。"
        return CommandReceipt(
            True,
            ErrorCode.OK.value,
            message,
            result={"service_id": service_id, "plugin_id": state.default_provider},
        )


class LifecycleProviderAdapter(ProviderAdminAdapter):
    """把内核 `lifecycle` 的核心提供者状态与策略适配成设置页接口（不导入内核模块）。

    R1 内核已经提供 `lifecycle.core_service_status()`、`lifecycle.policy` 的
    `ProviderConfigStore`/`CoreProviderPolicy`（`switch_provider(..., ui_confirmed=True,
    actor="settings_ui")` / `reset_to_default(..., ui_confirmed=True)`）。外壳只按属性调用，
    不导入 `bandscope.kernel`，保持插件边界。
    """

    def __init__(self, lifecycle: Any, *, admin: Any = None, actor: str = "settings_ui") -> None:
        self._lifecycle = lifecycle
        self._admin = admin
        self._actor = str(actor or "settings_ui")

    # -- 内核对象访问 -----------------------------------------------------

    def _policy(self) -> Any:
        if self._admin is not None:
            return self._admin
        policy = getattr(self._lifecycle, "policy", None)
        if callable(policy):
            policy = policy()
        if policy is None:
            ensure = getattr(self._lifecycle, "_ensure_policy", None)
            if callable(ensure):
                policy = ensure()
        return policy

    def _statuses(self) -> List[Dict[str, Any]]:
        status_getter = getattr(self._lifecycle, "core_service_status", None)
        if not callable(status_getter):
            status_getter = getattr(self._lifecycle, "snapshot", None)
        if not callable(status_getter):
            return []
        raw = status_getter()
        result: List[Dict[str, Any]] = []
        for item in raw or ():
            if isinstance(item, Mapping):
                result.append(dict(item))
        return result

    @staticmethod
    def _status_to_state(status: Mapping[str, Any]) -> CoreServiceState:
        service_id = str(status.get("service_id") or "")
        default_provider = str(status.get("default_provider") or "")
        active_provider = str(
            status.get("selected_provider")
            or status.get("active_provider")
            or default_provider
        )
        raw_candidates = [str(item) for item in (status.get("candidates") or ())]
        if default_provider and default_provider not in raw_candidates:
            raw_candidates.insert(0, default_provider)
        if active_provider and active_provider not in raw_candidates:
            raw_candidates.append(active_provider)
        quarantined_selected = bool(status.get("quarantined"))
        active_actual = str(status.get("active_provider") or "")
        quarantine_reasons: Dict[str, str] = {}
        raw_quarantined = status.get("quarantined_candidates") or ()
        if isinstance(raw_quarantined, Mapping):
            for key, value in raw_quarantined.items():
                quarantine_reasons[str(key)] = str(value or "")
        elif isinstance(raw_quarantined, (list, tuple)):
            for item in raw_quarantined:
                if isinstance(item, Mapping):
                    key = str(item.get("plugin_id") or "")
                    if key:
                        quarantine_reasons[key] = str(item.get("reason") or "")
        candidates: List[ProviderCandidate] = []
        for plugin_id in raw_candidates:
            is_default = plugin_id == default_provider
            quarantined_by_selected = bool(
                quarantined_selected
                and plugin_id in {active_provider, active_actual}
            )
            quarantined = bool(quarantined_by_selected or plugin_id in quarantine_reasons)
            if not quarantined:
                reason = ""
            elif plugin_id in quarantine_reasons:
                reason = quarantine_reasons[plugin_id] or "内核报告该提供者在启动或运行期失败"
            else:
                reason = "内核报告该提供者在启动或运行期失败"
            candidates.append(
                ProviderCandidate(
                    plugin_id=plugin_id,
                    name=plugin_id,
                    version="",
                    origin="bundled" if is_default else "discovered",
                    is_default=is_default,
                    installed=True,
                    quarantined=quarantined,
                    quarantine_reason=reason,
                )
            )
        return CoreServiceState(
            service_id=service_id,
            required=bool(status.get("required", True)),
            default_provider=default_provider,
            active_provider=active_provider,
            candidates=tuple(candidates),
            quarantined=tuple(c for c in candidates if c.quarantined),
        )

    # -- ProviderAdminAdapter --------------------------------------------

    def snapshot(self) -> Sequence[CoreServiceState]:
        return tuple(
            self._status_to_state(status)
            for status in self._statuses()
            if status.get("service_id")
        )

    @staticmethod
    def _receipt_to_command(receipt: Any, default_code: str = "provider_switch_failed") -> CommandReceipt:
        if isinstance(receipt, CommandReceipt):
            return receipt
        ok = bool(getattr(receipt, "ok", False))
        code = str(getattr(receipt, "code", "") or (ErrorCode.OK.value if ok else default_code))
        message = str(getattr(receipt, "message", "") or "")
        result = None
        to_dict = getattr(receipt, "to_dict", None)
        if callable(to_dict):
            try:
                result = to_dict()
            except Exception:
                result = None
        return CommandReceipt(ok, code, message, result)

    def switch_provider(self, service_id: str, plugin_id: str) -> CommandReceipt:
        policy = self._policy()
        if policy is None:
            return CommandReceipt(
                False,
                ErrorCode.PLUGIN_NOT_LOADED.value,
                "内核核心提供者策略尚未就绪。",
            )
        state = next((s for s in self.snapshot() if s.service_id == service_id), None)
        candidates = [c.plugin_id for c in state.candidates] if state is not None else None
        method = getattr(policy, "switch_provider", None)
        if not callable(method):
            return CommandReceipt(
                False, ErrorCode.PLUGIN_NOT_LOADED.value, "内核策略不支持切换提供者。"
            )
        try:
            receipt = method(
                service_id,
                plugin_id,
                ui_confirmed=True,
                actor=self._actor,
                candidates=candidates,
            )
        except TypeError:
            try:
                receipt = method(service_id, plugin_id, ui_confirmed=True, actor=self._actor)
            except Exception as exc:  # noqa: BLE001
                return CommandReceipt(False, "provider_switch_failed", str(exc))
        except Exception as exc:  # noqa: BLE001
            return CommandReceipt(False, "provider_switch_failed", str(exc))
        return self._receipt_to_command(receipt)

    def restore_default(self, service_id: str) -> CommandReceipt:
        policy = self._policy()
        if policy is None:
            return CommandReceipt(
                False,
                ErrorCode.PLUGIN_NOT_LOADED.value,
                "内核核心提供者策略尚未就绪。",
            )
        reset = getattr(policy, "reset_to_default", None)
        try:
            if callable(reset):
                receipt = reset(service_id, ui_confirmed=True)
            else:
                state = next((s for s in self.snapshot() if s.service_id == service_id), None)
                if state is None:
                    return CommandReceipt(
                        False, ErrorCode.INVALID_PARAMS.value, f"未知的核心服务：{service_id}"
                    )
                receipt = policy.switch_provider(
                    service_id,
                    state.default_provider,
                    ui_confirmed=True,
                    actor=self._actor,
                    candidates=[state.default_provider],
                )
        except Exception as exc:  # noqa: BLE001
            return CommandReceipt(False, "provider_restore_failed", str(exc))
        return self._receipt_to_command(receipt, "provider_restore_failed")


#: 页面到提供者管理适配器的弱引用映射（页面不持有可直接取回的适配器属性）。
_PAGE_ADAPTERS: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()


def _page_adapter(page: Any) -> Any:
    return _PAGE_ADAPTERS.get(page)


class CoreProvidersPage(QWidget):
    """「核心服务提供者」设置页。

    展示每个 `core.*` 当前激活提供者、随附默认提供者、备选已安装提供者、崩溃隔离
    状态，并提供显式切换确认框与一键恢复默认按钮。
    """

    def __init__(
        self,
        shell_service: Any,
        adapter: Optional[ProviderAdminAdapter] = None,
        parent: Optional[QWidget] = None,
        *,
        confirm_handler: Optional[Callable[[str, str, str], bool]] = None,
    ) -> None:
        super().__init__(parent)
        self._shell = shell_service
        resolved_adapter = (
            adapter if adapter is not None else shell_service.provider_admin()
        )
        _PAGE_ADAPTERS[self] = resolved_adapter
        self._confirm_handler = confirm_handler
        self.setObjectName("CoreProvidersPage")
        self._states: Dict[str, CoreServiceState] = {}
        self.rows: Dict[str, QFrame] = {}
        self.combos: Dict[str, QComboBox] = {}
        self.switch_buttons: Dict[str, QPushButton] = {}
        self.restore_buttons: Dict[str, QPushButton] = {}
        self.active_labels: Dict[str, QLabel] = {}
        self.status_labels: Dict[str, QLabel] = {}
        self.quarantine_labels: Dict[str, QLabel] = {}

        root = QVBoxLayout(self)
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(12)

        heading = QLabel("核心服务提供者", self)
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        root.addWidget(heading)
        hint = QLabel(
            "每个核心基础服务默认由随附提供者承担。只有在这里显式选择并确认后才会切换；"
            "插件与 Agent 都不能修改该选择。启动或运行期崩溃的提供者会被隔离并自动回退默认版。",
            self,
        )
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        root.addWidget(hint)

        self.error_label = QLabel("", self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {theme.DANGER}; font-size: 12px;")
        self.error_label.setVisible(False)
        root.addWidget(self.error_label)

        self.rows_container = QWidget(self)
        self.rows_layout = QVBoxLayout(self.rows_container)
        self.rows_layout.setContentsMargins(0, 0, 0, 0)
        self.rows_layout.setSpacing(8)
        self.rows_layout.addStretch(1)
        root.addWidget(self.rows_container)
        root.addStretch(1)

        self.refresh()

    # -- 宿主注入的确认入口 -----------------------------------------------
    # 确认处理器只在构造时由外壳注入，不提供公开 setter；缺少处理器时失败关闭。

    def _confirm(self, service_id: str, current: str, target: str) -> bool:
        handler = self._confirm_handler
        if not callable(handler):
            return False
        try:
            return bool(handler(service_id, current, target))
        except Exception:
            return False

    # -- 刷新与构建 -------------------------------------------------------

    def _clear_rows(self) -> None:
        while self.rows_layout.count():
            item = self.rows_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()
        self.rows.clear()
        self.combos.clear()
        self.switch_buttons.clear()
        self.restore_buttons.clear()
        self.active_labels.clear()
        self.status_labels.clear()
        self.quarantine_labels.clear()

    def refresh(self) -> None:
        adapter = _page_adapter(self)
        try:
            states = list(adapter.snapshot())
        except Exception as exc:  # noqa: BLE001
            states = []
            self.error_label.setText(f"无法读取核心服务提供者状态：{exc}")
            self.error_label.setVisible(True)
        else:
            self.error_label.setVisible(False)
        self._states = {state.service_id: state for state in states}
        self._clear_rows()
        for state in states:
            self.rows_layout.addWidget(self._build_row(state))
        self.rows_layout.addStretch(1)

    def _build_row(self, state: CoreServiceState) -> QFrame:
        frame = QFrame(self.rows_container)
        frame.setObjectName("providerRow")
        frame.setProperty("bandscopeServiceId", state.service_id)
        frame.setAttribute(Qt.WA_StyledBackground, True)
        frame.setStyleSheet(
            "QFrame#providerRow {"
            f" background-color: {theme.BG_2}; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_M}px; }}"
        )
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)
        title = QLabel(state.service_id, frame)
        title.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 13px; font-weight: 600;")
        top.addWidget(title)
        tag = QLabel("必需" if state.required else "可选", frame)
        tag.setStyleSheet(
            f"color: {theme.TEXT_3}; font-size: 11px; border: 1px solid {theme.BORDER_HEX};"
            f" border-radius: {theme.R_S}px; padding: 1px 6px;"
        )
        top.addWidget(tag)
        top.addStretch(1)
        layout.addLayout(top)

        active_label = QLabel("", frame)
        active_label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 12px;")
        layout.addWidget(active_label)

        controls = QHBoxLayout()
        controls.setSpacing(8)
        combo = QComboBox(frame)
        combo.setObjectName(f"providerCombo::{state.service_id}")
        for candidate in state.candidates:
            label = candidate.name or candidate.plugin_id
            if candidate.plugin_id != label:
                label = f"{label}（{candidate.plugin_id}）"
            if candidate.is_default:
                label += " · 随附默认"
            if candidate.quarantined:
                label += " · 已隔离"
            combo.addItem(label, candidate.plugin_id)
            index = combo.count() - 1
            if candidate.quarantined or not candidate.installed:
                model_item = combo.model().item(index)
                if model_item is not None:
                    model_item.setEnabled(False)
        current_index = combo.findData(state.active_provider)
        if current_index >= 0:
            combo.setCurrentIndex(current_index)
        controls.addWidget(combo, 1)

        switch_button = QPushButton("切换…", frame)
        switch_button.setObjectName(f"providerSwitch::{state.service_id}")
        switch_button.setCursor(Qt.PointingHandCursor)
        switch_button.setAutoDefault(False)
        switch_button.clicked.connect(
            lambda _checked=False, sid=state.service_id: self._on_switch(sid)
        )
        theme.style_push_button(switch_button, "primary")
        switch_button.setMinimumHeight(30)
        controls.addWidget(switch_button)

        restore_button = QPushButton("恢复默认", frame)
        restore_button.setObjectName(f"providerRestore::{state.service_id}")
        restore_button.setCursor(Qt.PointingHandCursor)
        restore_button.setAutoDefault(False)
        restore_button.clicked.connect(
            lambda _checked=False, sid=state.service_id: self._on_restore(sid)
        )
        theme.style_push_button(restore_button, "secondary")
        restore_button.setMinimumHeight(30)
        controls.addWidget(restore_button)
        layout.addLayout(controls)

        quarantine_label = QLabel("", frame)
        quarantine_label.setWordWrap(True)
        quarantine_label.setStyleSheet(f"color: {theme.DANGER}; font-size: 11px;")
        layout.addWidget(quarantine_label)

        status_label = QLabel("", frame)
        status_label.setWordWrap(True)
        status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(status_label)

        self.rows[state.service_id] = frame
        self.combos[state.service_id] = combo
        self.switch_buttons[state.service_id] = switch_button
        self.restore_buttons[state.service_id] = restore_button
        self.active_labels[state.service_id] = active_label
        self.quarantine_labels[state.service_id] = quarantine_label
        self.status_labels[state.service_id] = status_label

        combo.currentIndexChanged.connect(
            lambda _index=0, sid=state.service_id: self._update_row_controls(sid)
        )
        self._update_row_controls(state.service_id)
        return frame

    def _update_row_controls(self, service_id: str, *, status: Optional[str] = None) -> None:
        state = self._states.get(service_id)
        if state is None:
            return
        combo = self.combos.get(service_id)
        switch_button = self.switch_buttons.get(service_id)
        restore_button = self.restore_buttons.get(service_id)
        active_label = self.active_labels.get(service_id)
        quarantine_label = self.quarantine_labels.get(service_id)
        if active_label is not None:
            active_label.setText(
                f"当前激活提供者：{state.active_provider}　｜　随附默认：{state.default_provider}"
            )
        if combo is not None and switch_button is not None:
            target = combo.currentData()
            switch_button.setEnabled(bool(target) and target != state.active_provider)
        if restore_button is not None:
            restore_button.setEnabled(state.active_provider != state.default_provider)
        if quarantine_label is not None:
            if state.quarantined:
                parts = []
                for candidate in state.quarantined:
                    reason = candidate.quarantine_reason or "未知原因"
                    parts.append(f"{candidate.plugin_id}（{reason}）")
                quarantine_label.setText("已隔离：" + "；".join(parts))
                quarantine_label.setVisible(True)
            else:
                quarantine_label.setVisible(False)
        status_label = self.status_labels.get(service_id)
        if status_label is not None and status is not None:
            status_label.setText(status)

    # -- 动作 -------------------------------------------------------------

    def _notify(self, level: str, message: str) -> None:
        show = getattr(self._shell, "show_toast", None)
        if callable(show):
            try:
                show(level, message)
            except Exception:
                pass

    def _state(self, service_id: str) -> Optional[CoreServiceState]:
        adapter = _page_adapter(self)
        try:
            states = {state.service_id: state for state in adapter.snapshot()}
        except Exception:
            states = {}
        state = states.get(service_id)
        if state is not None:
            self._states[service_id] = state
        return state

    def _on_switch(self, service_id: str) -> None:
        combo = self.combos.get(service_id)
        state = self._state(service_id)
        if combo is None or state is None:
            return
        target = str(combo.currentData() or "")
        if not target or target == state.active_provider:
            return
        if not self._confirm(service_id, state.active_provider, target):
            self._update_row_controls(service_id, status="已取消切换。")
            return
        adapter = _page_adapter(self)
        try:
            receipt = adapter.switch_provider(service_id, target)
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "provider_switch_failed", str(exc))
        self._after_receipt(service_id, receipt)

    def _on_restore(self, service_id: str) -> None:
        state = self._state(service_id)
        if state is None:
            return
        if state.active_provider == state.default_provider:
            return
        if not self._confirm(service_id, state.active_provider, state.default_provider):
            self._update_row_controls(service_id, status="已取消恢复默认。")
            return
        adapter = _page_adapter(self)
        try:
            receipt = adapter.restore_default(service_id)
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "provider_restore_failed", str(exc))
        self._after_receipt(service_id, receipt)

    def _after_receipt(self, service_id: str, receipt: CommandReceipt) -> None:
        message = str(getattr(receipt, "message", "") or "")
        self.refresh()
        self._update_row_controls(service_id, status=message)
        self._notify("success" if receipt.ok else "warning", message or "操作未完成。")
        callback = getattr(self._shell, "notify_providers_changed", None)
        if receipt.ok and callable(callback):
            try:
                callback(service_id, getattr(receipt, "result", None))
            except Exception:
                pass

    def shutdown(self) -> None:
        """页面关闭/卸载钩子：无后台线程，无需额外释放。"""
        return None
