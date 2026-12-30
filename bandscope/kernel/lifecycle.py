# -*- coding: utf-8 -*-
"""微内核生命周期：DAG 激活、原子回滚、LIFO 释放、封口代理与热重载。

核心状态归属：

- 服务/扩展点/事件订阅由 ``PluginInstance`` 经 ``PluginContext`` 自动追踪，
  停用或激活失败时逆序释放并清理所属实例的注册表残留。
- 启动哨兵、隔离表与恢复通知由 ``RecoveryManager`` 持有。
- 核心提供者选择由 ``CoreProviderPolicy`` 持有。
- ``KernelRuntime`` 协调以上组件，负责启动回退与运行期致命错误事务性回退。
"""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import sys
import threading
import types
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.core import i18n
from bandscope.contracts.errors import (
    BandScopeError,
    CoreServiceFatalError,
    ErrorCode,
    NotAuthorizedError,
    StalePluginInstanceError,
)
from bandscope.contracts.plugin import (
    BandScopePlugin,
    DependencyTargetKind,
    Disposable,
    PluginContext,
    PluginManifestV2,
    PluginOrigin,
    PluginSettingsStore,
    ServiceRole,
)
from bandscope.contracts.services import (
    ALL_CORE_SERVICES,
    CORE_AGENT,
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_UPDATES,
    CORE_WORKSPACE,
    KERNEL_I18N_SERVICE,
    EVENT_KERNEL_EXTENSIONS_CHANGED,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_KERNEL_PLUGIN_RESUMED,
    EVENT_KERNEL_PLUGIN_SUSPENDED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_UI_SLOTS,
    IAgentService,
    ICanvasService,
    IComputeService,
    IDataService,
    IExportService,
    IPersistenceService,
    IUpdateService,
    IWorkspaceService,
    OFFICIAL_EXTENSION_POINT_OWNERS,
)
from bandscope.kernel import compat as compat_module
from bandscope.kernel import action_access
from bandscope.kernel import discovery as discovery_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import plugin_manager as plugin_manager_module
from bandscope.kernel import plugin_store as plugin_store_module
from bandscope.kernel import policy as policy_module
from bandscope.kernel import provider_policy as provider_policy_module
from bandscope.kernel import recovery as recovery_module
from bandscope.kernel import registry as registry_module
from bandscope.kernel.caller import caller_scope, current_caller_plugin_id
from bandscope.kernel.storage_paths import ADMIN_SERVICE, PATH_KEYS, PATH_SERVICE, StoragePaths
from bandscope.kernel.storage_admin import StorageAdmin

_LOGGER = logging.getLogger("bandscope.kernel.lifecycle")


class LifecycleError(BandScopeError):
    """生命周期错误（带稳定错误码）。"""

    def __init__(self, code: ErrorCode, message: str = "", *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(code, message, details=details)


# --------------------------------------------------------------------------- 设置存储


class KernelSettingsStore(PluginSettingsStore):
    """按 plugin_id 隔离的持久化键值存储（纯 JSON，原子写）。"""

    def __init__(
        self,
        plugin_id: str,
        path: Optional[Path] = None,
        *,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.plugin_id = str(plugin_id)
        self.path = Path(path) if path is not None else None
        self._logger = logger or _LOGGER
        self._lock = threading.RLock()
        self._loaded = False
        self._values: Dict[str, Any] = {}
        self._root_check = None

    def _load(self) -> None:
        if self._root_check:
            self._root_check()
        if self._loaded:
            return
        self._loaded = True
        if self.path is None or not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            self._values = {}
            return
        if isinstance(payload, Mapping):
            self._values = dict(payload)

    def _persist(self) -> None:
        if self.path is None:
            return
        if self._root_check:
            self._root_check()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex}.tmp")
            temporary.write_text(
                json.dumps(self._values, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(temporary, self.path)
        except OSError as exc:
            self._logger.warning("无法保存插件 %s 的设置：%s", self.plugin_id, exc)
            try:
                temporary.unlink(missing_ok=True)
            except (OSError, UnboundLocalError):
                pass

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            self._load()
            return self._values.get(str(key), default)

    def set(self, key: str, value: Any) -> None:
        with self._lock:
            self._load()
            json.dumps(value)  # 必须是纯 JSON 兼容值；不可序列化时让调用方显式失败
            self._values[str(key)] = value
            self._persist()

    def delete(self, key: str) -> None:
        with self._lock:
            self._load()
            if str(key) in self._values:
                del self._values[str(key)]
                self._persist()

    def all(self) -> Mapping[str, Any]:
        with self._lock:
            self._load()
            return dict(self._values)

    def clear(self) -> None:
        with self._lock:
            self._load()
            self._values.clear()
            self._persist()


# --------------------------------------------------------------------------- 插件实例与上下文


def _KernelPluginContext(instance: "PluginInstance") -> PluginContext:
    """真实 PluginContext 工厂：状态全部保存在闭包中，实例无任何属性。

    上下文实例不暴露任何下划线属性（包括 `__dict__`），避免插件经 `ctx._instance`
    取到内核运行时后绕过服务代理鉴权。
    """

    def ensure_active(action: str) -> None:
        if not instance.active:
            raise StalePluginInstanceError(
                f"插件实例 {instance.plugin_id} 已停用，{action} 被拒绝"
            )

    class _BoundPluginContext:
        __slots__ = ()

        def __getattribute__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return object.__getattribute__(self, name)

        @property
        def plugin_id(self) -> str:
            return instance.plugin_id

        @property
        def version(self) -> str:
            return instance.version

        @property
        def origin(self) -> PluginOrigin:
            return instance.origin

        @property
        def is_trial(self) -> bool:
            return instance.is_trial

        @property
        def instance_token(self) -> str:
            return instance.instance_token

        @property
        def data_dir(self) -> Path:
            return instance.data_dir

        @property
        def logger(self) -> logging.Logger:
            return instance.logger

        def get_service(self, service_id: str, *, required: bool = True) -> Any:
            ensure_active("get_service")
            registry = instance.kernel.services
            if not registry.has(service_id):
                if required:
                    raise KeyError(f"未注册的服务：{service_id}")
                return None
            return registry_module.ServiceProxy(registry, service_id, instance)

        def register_service(self, service_id: str, impl: Any, *, version: str) -> Disposable:
            ensure_active("register_service")
            registry = instance.kernel.services
            role = "core_provider" if str(service_id).startswith("core.") else "extension"
            disposable = registry.register(
                service_id,
                impl,
                version=str(version or ""),
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
                role=role,
            )
            instance._services.append(service_id)
            return instance._track(disposable)

        def contribute(self, extension_point: str, item: Any) -> Disposable:
            ensure_active("contribute")
            if instance.kernel.extensions_catalog.has_point(extension_point):
                raise registry_module.RegistryError(
                    ErrorCode.CONTRIBUTION_CONFLICT,
                    f"扩展点 {extension_point} 为受控扩展点，请通过 ctx.extensions.register() 注册，禁止经旧 contribute 注入原始对象。",
                )
            registry = instance.kernel.extensions
            if extension_point == EXT_AGENT_TOOLS:
                item = instance.kernel.action_access._guard_handler(item, instance)
            disposable = registry.add(
                extension_point,
                item,
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
            )
            return instance._track(disposable)

        def contributions(self, extension_point: str) -> Sequence[Any]:
            ensure_active("contributions")
            if instance.kernel.extensions_catalog.has_point(extension_point):
                return ()
            items = instance.kernel.extensions.contributions(extension_point)
            if extension_point in (EXT_AGENT_TOOLS, EXT_CANVAS_TOOLS):
                access = instance.kernel.action_access
                channel = access.channel()
                if channel != "manual" and instance.plugin_id != instance.kernel.services.owner_of(CORE_AGENT):
                    return tuple(item for item in items if access.allows(item, channel))
            return tuple(items)

        def subscribe(self, event_topic: str, handler: Callable[..., None]) -> Disposable:
            ensure_active("subscribe")
            bus = instance.kernel.events
            disposable = bus.subscribe(
                event_topic,
                handler,
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
            )
            return instance._track(disposable)

        def publish(self, event_topic: str, payload: Mapping[str, Any]) -> None:
            ensure_active("publish")
            topic = str(event_topic or "")
            if not topic:
                raise NotAuthorizedError("事件主题不能为空。")
            if topic.startswith("kernel."):
                raise NotAuthorizedError(
                    f"内核保留事件主题 {topic} 只能由内核发布，插件不得伪造生命周期事件。"
                )
            prefix = topic.split(".", 1)[0]
            service_id = EVENT_NAMESPACE_SERVICE_IDS.get(prefix)
            if service_id is not None:
                owner = instance.kernel.services.owner_of(service_id) or ""
                if not owner or instance.plugin_id != owner:
                    raise NotAuthorizedError(
                        f"插件 {instance.plugin_id} 无权发布事件主题 {topic}；"
                        f"该命名空间仅当前提供 {service_id} 的插件可发布。"
                    )
            elif not topic.startswith(instance.plugin_id + "."):
                raise NotAuthorizedError(
                    f"插件 {instance.plugin_id} 无权发布事件主题 {topic}；"
                    f"只能发布自身命名空间 {instance.plugin_id}.*。"
                )
            instance.kernel.events.publish(topic, payload)

        def track(self, disposable: Disposable) -> Disposable:
            ensure_active("track")
            if not isinstance(disposable, Disposable):
                raise TypeError("track() 只能接收 Disposable")
            return instance._track(disposable)

        def settings_store(self) -> PluginSettingsStore:
            ensure_active("settings_store")
            store = instance.kernel._settings_for(instance.plugin_id)
            return registry_module.make_settings_store_proxy(store, instance)

        @property
        def extensions(self) -> Any:
            ensure_active("extensions")
            return registry_module.make_extension_hub_proxy(instance.kernel.extensions_catalog, instance)

    _BoundPluginContext.__name__ = "_KernelPluginContext"
    _BoundPluginContext.__qualname__ = "_KernelPluginContext"
    return _BoundPluginContext()


class PluginInstance:
    """一次插件激活的句柄（与测试替身同名语义：context / deactivate / active）。"""

    def __init__(
        self,
        kernel: "KernelRuntime",
        plugin: Any,
        *,
        plugin_id: str,
        version: str,
        origin: PluginOrigin,
        is_trial: bool,
        data_dir: Path,
        manifest: Optional[PluginManifestV2] = None,
        directory: Optional[Path] = None,
        module_prefixes: Sequence[str] = (),
    ) -> None:
        self.kernel = kernel
        self.plugin = plugin
        self.plugin_id = str(plugin_id)
        self.version = str(version)
        self.origin = origin
        self.is_trial = bool(is_trial)
        self.instance_token = uuid.uuid4().hex
        self.data_dir = Path(data_dir)
        self.logger = logging.getLogger(f"bandscope.plugin.{self.plugin_id}")
        self.manifest = manifest
        self.directory = Path(directory) if directory is not None else None
        self._module_prefixes = list(module_prefixes)
        self._active = True
        self._state = "activating"
        self._deactivate_reason = "deactivated"
        self._deactivate_calls = 0
        self._deactivate_errors: List[BaseException] = []
        self._disposables: List[Disposable] = []
        self._services: List[str] = []
        self._context = _KernelPluginContext(self)

    @property
    def context(self) -> PluginContext:
        return self._context  # type: ignore[return-value]

    @property
    def active(self) -> bool:
        return self._active

    @property
    def state(self) -> str:
        return self._state

    @property
    def deactivate_calls(self) -> int:
        return self._deactivate_calls

    @property
    def deactivate_reason(self) -> str:
        return self._deactivate_reason

    @property
    def deactivate_errors(self) -> Tuple[BaseException, ...]:
        return tuple(self._deactivate_errors)

    # -- 资源追踪 -------------------------------------------------------

    def _track(self, disposable: Disposable) -> Disposable:
        self._disposables.append(disposable)
        return disposable

    def _release_all(self) -> None:
        while self._disposables:
            disposable = self._disposables.pop()
            try:
                disposable.release()
            except Exception:  # noqa: BLE001 - 释放阶段继续释放其余句柄
                self.logger.exception("释放插件 %s 的句柄 %s 时出错", self.plugin_id, disposable.label)

    def _seal(self) -> None:
        self._active = False
        self._state = "inactive"

    def mark_active(self) -> None:
        self._state = "active"

    def _purge_modules(self) -> None:
        for prefix in self._module_prefixes:
            for name in [key for key in tuple(sys.modules) if key == prefix or key.startswith(prefix + ".")]:
                sys.modules.pop(name, None)

    def abort_activation(self) -> None:
        """激活抛异常后的零半残留清理（不调用 plugin.deactivate）。"""
        self._state = "failed"
        self._seal()
        self._release_all()
        self.kernel._cleanup_owner(self)
        self._purge_modules()

    def deactivate(self, *, reason: str = "deactivated") -> None:
        if self._deactivate_calls:
            return
        self._deactivate_calls += 1
        self._deactivate_reason = str(reason or "deactivated")
        self._state = "deactivating"
        try:
            hook = getattr(self.plugin, "deactivate", None)
            if callable(hook):
                with caller_scope(self.plugin_id, context=self.context):
                    hook()
        except Exception as exc:  # noqa: BLE001 - 清理钩子失败仍必须封口与释放
            self._deactivate_errors.append(exc)
            self.logger.exception("插件 %s 的 deactivate() 抛错", self.plugin_id)
        finally:
            self._seal()
            self._release_all()
            self.kernel._cleanup_owner(self)
            self._purge_modules()
            self.kernel._on_instance_deactivated(self)


# --------------------------------------------------------------------------- DAG 规划


@dataclass(frozen=True)
class PlanResult:
    ok: bool
    code: str
    message: str
    order: Tuple[str, ...] = ()
    included: Tuple[str, ...] = ()
    missing: Tuple[Tuple[str, str], ...] = ()
    cycles: Tuple[Tuple[str, ...], ...] = ()
    conflicts: Tuple[Tuple[str, str], ...] = ()
    blame: Tuple[str, ...] = ()


@dataclass(frozen=True)
class BatchActivationResult:
    ok: bool
    code: str
    message: str
    activated: Tuple[str, ...] = ()
    failed_plugin_id: str = ""
    rolled_back: Tuple[str, ...] = ()
    errors: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ReloadReceipt:
    ok: bool
    code: str
    message: str
    plugin_id: str
    state_restored: bool = False
    state_migration_warning: str = ""
    old_instance_token: str = ""
    new_instance_token: str = ""
    rolled_back: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "plugin_id": self.plugin_id,
            "state_restored": self.state_restored,
            "state_migration_warning": self.state_migration_warning,
            "old_instance_token": self.old_instance_token,
            "new_instance_token": self.new_instance_token,
            "rolled_back": self.rolled_back,
        }


@dataclass(frozen=True)
class FallbackReceipt:
    ok: bool
    code: str
    message: str
    service_id: str = ""
    failed_plugin_id: str = ""
    fallback_plugin_id: str = ""
    state_exported: bool = False
    state_restored: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "service_id": self.service_id,
            "failed_plugin_id": self.failed_plugin_id,
            "fallback_plugin_id": self.fallback_plugin_id,
            "state_exported": self.state_exported,
            "state_restored": self.state_restored,
        }


@dataclass(frozen=True)
class BootReceipt:
    ok: bool
    healthy: bool
    safe_mode: bool
    code: str
    message: str
    activated: Tuple[str, ...] = ()
    quarantined: Tuple[Tuple[str, str], ...] = ()
    notices: Tuple[recovery_module.RecoveryNotice, ...] = ()
    missing_core: Tuple[str, ...] = ()
    pending_core: Tuple[str, ...] = ()
    unhealthy_core: Tuple[str, ...] = ()
    issues: Tuple[discovery_module.DiscoveryIssue, ...] = ()
    plan_code: str = ""
    errors: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "healthy": self.healthy,
            "safe_mode": self.safe_mode,
            "code": self.code,
            "message": self.message,
            "activated": list(self.activated),
            "quarantined": [list(item) for item in self.quarantined],
            "notices": [item.to_dict() for item in self.notices],
            "missing_core": list(self.missing_core),
            "pending_core": list(self.pending_core),
            "unhealthy_core": list(self.unhealthy_core),
            "issues": [item.to_dict() for item in self.issues],
            "plan_code": self.plan_code,
            "errors": list(self.errors),
        }


def _as_manifest_map(manifests: Any) -> Dict[str, PluginManifestV2]:
    if isinstance(manifests, Mapping):
        return {str(key): value for key, value in manifests.items()}
    result: Dict[str, PluginManifestV2] = {}
    for item in manifests:
        manifest = getattr(item, "manifest", item)
        result[manifest.id] = manifest
    return result


def select_active_manifests(
    manifests: Any,
    *,
    chosen_core_providers: Optional[Mapping[str, str]] = None,
) -> Dict[str, PluginManifestV2]:
    """从已发现清单中挑选本次应激活的集合。

    当给出 ``chosen_core_providers`` 时，若某插件只声明核心提供者角色且其全部
    核心服务都已被显式分配给其他插件，则该插件不参与本次激活（它是备选提供者，
    不能与当前提供者同时注册同一服务）。
    """
    mapping = _as_manifest_map(manifests)
    if not chosen_core_providers:
        return dict(mapping)
    chosen = {str(k): str(v) for k, v in chosen_core_providers.items()}
    selected: Dict[str, PluginManifestV2] = {}
    for plugin_id, manifest in mapping.items():
        core_services = [
            decl.service_id
            for decl in manifest.provides_services
            if decl.role is ServiceRole.CORE_PROVIDER and str(decl.service_id).startswith("core.")
        ]
        if core_services and all(
            sid in chosen and chosen[sid] != plugin_id for sid in core_services
        ):
            continue
        selected[plugin_id] = manifest
    return selected


def resolve_activation_order(
    manifests: Any,
    *,
    chosen_core_providers: Optional[Mapping[str, str]] = None,
    available_services_extra: Iterable[str] = (),
) -> PlanResult:
    """DAG 依赖解析：返回确定性激活顺序，诊断缺依赖、循环依赖与服务冲突。"""
    mapping = _as_manifest_map(manifests)
    chosen = {str(k): str(v) for k, v in (chosen_core_providers or {}).items()}
    included_manifests = select_active_manifests(mapping, chosen_core_providers=chosen if chosen else None)
    included = tuple(sorted(included_manifests))

    provided: Dict[str, List[str]] = {}
    provided_versions: Dict[Tuple[str, str], str] = {}
    defined_points: Dict[str, Tuple[str, str]] = {}
    for point_id, owner_id in OFFICIAL_EXTENSION_POINT_OWNERS.items():
        if owner_id in included_manifests:
            defined_points[point_id] = (owner_id, "1.0")
    for plugin_id in included:
        manifest = included_manifests[plugin_id]
        for decl in manifest.provides_services:
            service_id = decl.service_id
            if service_id.startswith("core.") and service_id in chosen and chosen[service_id] != plugin_id:
                continue
            provided.setdefault(service_id, []).append(plugin_id)
            provided_versions[(service_id, plugin_id)] = decl.version
        for pdef in manifest.extensions.defines:
            defined_points[pdef.id] = (plugin_id, pdef.version)
    conflicts: List[Tuple[str, str]] = []
    for service_id, owners in provided.items():
        if len(owners) > 1:
            ordered_owners = sorted(
                owners,
                key=lambda pid: (0 if pid.startswith("builtin.") else 1, pid),
            )
            for owner in ordered_owners[1:]:
                conflicts.append((owner, service_id))
    available = set(available_services_extra) | set(provided)

    missing: List[Tuple[str, str]] = []
    version_mismatches: List[Tuple[str, str]] = []
    dependencies: Dict[str, List[str]] = {plugin_id: [] for plugin_id in included}
    for plugin_id in included:
        manifest = included_manifests[plugin_id]
        for decl in manifest.consumes_services:
            if decl.optional:
                continue
            if decl.service_id not in available:
                missing.append((plugin_id, decl.service_id))
                continue
            for provider_id in provided.get(decl.service_id, ()):
                if provider_id == plugin_id:
                    dependencies[plugin_id].append(provider_id)
                elif provider_id in included_manifests:
                    dependencies[plugin_id].append(provider_id)
        for dep in manifest.extensions.dependencies:
            if not dep.required:
                continue
            if dep.kind is DependencyTargetKind.PLUGIN:
                target_manifest = included_manifests.get(dep.target)
                if target_manifest is None:
                    missing.append((plugin_id, f"plugin:{dep.target}"))
                    continue
                if dep.version and not compat_module.version_declaration_accepts(dep.version, target_manifest.version):
                    version_mismatches.append((plugin_id, f"plugin:{dep.target}({dep.version})"))
                    continue
                dependencies[plugin_id].append(dep.target)
            elif dep.kind is DependencyTargetKind.SERVICE:
                if dep.target not in available:
                    missing.append((plugin_id, f"service:{dep.target}"))
                    continue
                owners = provided.get(dep.target, ())
                if dep.version and owners:
                    compat_owners = [
                        owner_id
                        for owner_id in owners
                        if compat_module.version_declaration_accepts(
                            dep.version, provided_versions.get((dep.target, owner_id), "")
                        )
                    ]
                    if not compat_owners:
                        version_mismatches.append((plugin_id, f"service:{dep.target}({dep.version})"))
                        continue
                    owners = compat_owners
                for provider_id in owners:
                    if provider_id in included_manifests:
                        dependencies[plugin_id].append(provider_id)
            elif dep.kind is DependencyTargetKind.EXTENSION_POINT:
                point_entry = defined_points.get(dep.target)
                if point_entry is None:
                    missing.append((plugin_id, f"extension_point:{dep.target}"))
                    continue
                owner_id, point_ver = point_entry
                if dep.version:
                    ok_ver, _ = compat_module.evaluate_extension_version_compat(dep.version, point_ver)
                    if not ok_ver:
                        version_mismatches.append((plugin_id, f"extension_point:{dep.target}({dep.version})"))
                        continue
                if owner_id in included_manifests:
                    dependencies[plugin_id].append(owner_id)

    blame = sorted(
        {item[0] for item in missing}
        | {item[0] for item in version_mismatches}
        | {owner for owner, _ in conflicts}
    )

    cycles: List[Tuple[str, ...]] = []
    color: Dict[str, int] = {plugin_id: 0 for plugin_id in included}
    stack: List[str] = []

    def visit(node: str) -> None:
        color[node] = 1
        stack.append(node)
        for dep in sorted(set(dependencies.get(node, ()))):
            state = color.get(dep, 0)
            if state == 0:
                visit(dep)
            elif state == 1:
                start = stack.index(dep)
                cycle = tuple(stack[start:] + [dep])
                if cycle not in cycles:
                    cycles.append(cycle)
        stack.pop()
        color[node] = 2

    for plugin_id in included:
        if color[plugin_id] == 0:
            visit(plugin_id)
    for cycle in cycles:
        external_in_cycle = sorted({node for node in cycle if not node.startswith("builtin.")})
        if external_in_cycle:
            blame.extend(external_in_cycle)
        else:
            blame.extend(sorted(set(cycle)))

    if conflicts:
        owner, service_id = conflicts[0]
        message = f"多个插件同时声明提供同一服务 {service_id}（冲突插件含 {owner}）。"
        return PlanResult(
            ok=False,
            code=ErrorCode.PROVIDER_CONFLICT.value,
            message=message,
            included=included,
            missing=tuple(missing),
            cycles=tuple(cycles),
            conflicts=tuple(conflicts),
            blame=tuple(sorted(set(blame))),
        )
    if missing:
        plugin_id, service_id = missing[0]
        detail = "；".join(f"{pid} 缺少 {sid}" for pid, sid in missing[:5])
        return PlanResult(
            ok=False,
            code=ErrorCode.MISSING_DEPENDENCY.value,
            message=f"缺少依赖：{detail}。",
            included=included,
            missing=tuple(missing),
            cycles=tuple(cycles),
            blame=tuple(sorted(set(blame))),
        )
    if version_mismatches:
        detail = "；".join(f"{pid} 要求 {spec}" for pid, spec in version_mismatches[:5])
        return PlanResult(
            ok=False,
            code=ErrorCode.VERSION_INCOMPATIBLE.value,
            message=f"依赖版本不兼容：{detail}。",
            included=included,
            missing=tuple(version_mismatches),
            cycles=tuple(cycles),
            blame=tuple(sorted(set(blame))),
        )
    if cycles:
        rendered = " → ".join(cycles[0])
        return PlanResult(
            ok=False,
            code=ErrorCode.CYCLIC_DEPENDENCY.value,
            message=f"检测到循环依赖：{rendered}。",
            included=included,
            missing=tuple(missing),
            cycles=tuple(cycles),
            blame=tuple(sorted(set(blame))),
        )

    # Kahn 拓扑排序，就绪节点按 ID 字典序取最小，保证确定性。
    indegree: Dict[str, int] = {plugin_id: 0 for plugin_id in included}
    dependents: Dict[str, List[str]] = {plugin_id: [] for plugin_id in included}
    for plugin_id in included:
        deps = sorted(set(dependencies.get(plugin_id, ())))
        indegree[plugin_id] = len(deps)
        for dep in deps:
            dependents.setdefault(dep, []).append(plugin_id)
    ready = sorted([plugin_id for plugin_id, degree in indegree.items() if degree == 0])
    order: List[str] = []
    while ready:
        current = ready.pop(0)
        order.append(current)
        for dependent in sorted(dependents.get(current, ())):
            indegree[dependent] -= 1
            if indegree[dependent] == 0:
                ready.append(dependent)
                ready.sort()
    if len(order) != len(included):
        remaining = tuple(sorted(set(included) - set(order)))
        return PlanResult(
            ok=False,
            code=ErrorCode.CYCLIC_DEPENDENCY.value,
            message=f"检测到循环依赖：{'、'.join(remaining)}。",
            included=included,
            cycles=tuple(cycles),
            blame=remaining,
        )
    return PlanResult(
        ok=True,
        code=ErrorCode.OK.value,
        message="",
        order=tuple(order),
        included=included,
    )


# --------------------------------------------------------------------------- 插件模块加载


def load_plugin_object(
    manifest: PluginManifestV2,
    package_dir: str | Path,
) -> Tuple[Any, Tuple[str, ...]]:
    """按清单以独立包名加载并实例化插件（只在激活阶段调用，不写字节码）。"""
    directory = Path(package_dir)
    entry_module, symbol = manifest_module.split_entry_point(manifest)
    entry_path = directory / f"{entry_module.replace('.', os.sep)}.py"
    if not entry_path.is_file():
        raise LifecycleError(
            ErrorCode.ACTIVATION_FAILED,
            f"入口模块不存在：{entry_path}",
            details={"plugin_id": manifest.id, "entry_point": manifest.entry_point},
        )
    safe_id = "".join(ch if ch.isalnum() else "_" for ch in manifest.id)
    package_name = f"_bandscope_pkg_{safe_id}_{uuid.uuid4().hex[:12]}"
    package = types.ModuleType(package_name)
    package.__path__ = [str(directory)]
    package.__package__ = package_name
    sys.modules[package_name] = package
    full_name = f"{package_name}.{entry_module}"
    spec = importlib.util.spec_from_file_location(full_name, entry_path)
    if spec is None or spec.loader is None:
        sys.modules.pop(package_name, None)
        raise LifecycleError(ErrorCode.ACTIVATION_FAILED, f"无法创建入口加载器：{entry_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        for name in [key for key in tuple(sys.modules) if key == package_name or key.startswith(package_name + ".")]:
            sys.modules.pop(name, None)
        raise LifecycleError(
            ErrorCode.ACTIVATION_FAILED,
            f"加载插件 {manifest.id} 入口时抛错：{exc}",
            details={"plugin_id": manifest.id, "error": type(exc).__name__},
        ) from exc
    finally:
        sys.dont_write_bytecode = previous
    factory = getattr(module, symbol, None)
    if factory is None:
        for name in [key for key in tuple(sys.modules) if key == package_name or key.startswith(package_name + ".")]:
            sys.modules.pop(name, None)
        raise LifecycleError(
            ErrorCode.ACTIVATION_FAILED,
            f"入口模块 {entry_module} 中找不到符号 {symbol}。",
            details={"plugin_id": manifest.id, "entry_point": manifest.entry_point},
        )
    try:
        instance = factory() if callable(factory) else factory
    except KeyboardInterrupt:
        raise
    except BaseException as exc:
        for name in [key for key in tuple(sys.modules) if key == package_name or key.startswith(package_name + ".")]:
            sys.modules.pop(name, None)
        raise LifecycleError(
            ErrorCode.ACTIVATION_FAILED,
            f"实例化插件 {manifest.id} 时抛错：{exc}",
            details={"plugin_id": manifest.id},
        ) from exc
    if not callable(getattr(instance, "activate", None)):
        for name in [key for key in tuple(sys.modules) if key == package_name or key.startswith(package_name + ".")]:
            sys.modules.pop(name, None)
        raise LifecycleError(
            ErrorCode.ACTIVATION_FAILED,
            f"插件 {manifest.id} 的入口对象缺少 activate(PluginContext) 方法。",
            details={"plugin_id": manifest.id},
        )
    return instance, (package_name,)


def _validate_state_snapshot(value: Any) -> Tuple[Optional[Dict[str, Any]], str]:
    """校验 export_state 返回值：纯 JSON、带整数 schema_version。"""
    if value is None:
        return None, ""
    if not isinstance(value, Mapping):
        return None, "export_state() 必须返回 dict 或 None，已按默认态重载。"
    schema_version = value.get("schema_version")
    if not isinstance(schema_version, int) or isinstance(schema_version, bool):
        return None, "状态快照缺少整数 schema_version，已按默认态重载。"
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        normalized = json.loads(text)
    except (TypeError, ValueError):
        return None, "状态快照不是纯 JSON 兼容字典，已按默认态重载。"
    if not isinstance(normalized, dict):
        return None, "状态快照必须是 JSON 对象，已按默认态重载。"
    return normalized, ""


# --------------------------------------------------------------------------- 内核运行时


class _SealedTrialHost:
    """宿主注入给插件的试用门面：只暴露五个试用操作，**不暴露** ``TrialManager`` 本体。

    ``TrialManager`` 公开保存 ``self.kernel``，直接注入等于把活的 ``KernelRuntime`` 交给插件，
    插件可绕过契约白名单与 ``not_authorized`` 边界（Merge Gate 4 首轮审查 B2）。
    门面只转发 ``status`` / ``load`` / ``reload`` / ``restore_previous`` / ``end``；
    进程内 Python 防不住蓄意内省（§8 第 29 条），但公开面必须封口。
    """

    __slots__ = ("_load", "_reload", "_restore_previous", "_end", "_status")

    def __init__(self, manager: Any) -> None:
        self._load = manager.load
        self._reload = manager.reload
        self._restore_previous = manager.restore_previous
        self._end = manager.end
        self._status = manager.status

    def load(self, project_dir: Any, *, confirmed_content_sha256: str, plugin_id: str) -> Any:
        return self._load(
            project_dir,
            confirmed_content_sha256=confirmed_content_sha256,
            plugin_id=plugin_id,
        )

    def reload(self, plugin_id: str, *, confirmed_content_sha256: str) -> Any:
        return self._reload(plugin_id, confirmed_content_sha256=confirmed_content_sha256)

    def restore_previous(self, plugin_id: str) -> Any:
        return self._restore_previous(plugin_id)

    def end(self, plugin_id: str) -> Any:
        return self._end(plugin_id)

    def status(self, plugin_id: Optional[str] = None) -> Any:
        return self._status() if plugin_id is None else self._status(plugin_id)


@dataclass(frozen=True)
class _PluginSource:
    manifest: PluginManifestV2
    directory: Path
    origin: PluginOrigin
    is_trial: bool = False


class KernelProviderStatusService:
    """内核对注册表暴露的只读核心提供者快照服务（``kernel.provider_status``）。

    只返回状态、候选与隔离原因的快照数据，不暴露策略对象、持久化存储或任何写方法。
    """

    def __init__(self, runtime: "KernelRuntime") -> None:
        self._runtime = runtime

    def core_service_status(self) -> List[Dict[str, Any]]:
        return self._runtime.core_service_status()

    def snapshot(self) -> List[Dict[str, Any]]:
        return self._runtime.core_service_status()


class KernelProviderAdminService:
    """核心提供者写操作服务（``kernel.provider_admin``）。

    只由服务代理按调用方实例授权（默认仅 ``builtin.shell``）；策略对象本身绝不进入
    注册表，方法内部也强制使用设置页确认语义，不接受调用方自报的 actor。
    """

    def __init__(self, runtime: "KernelRuntime") -> None:
        self._runtime = runtime

    def _ensure_authorized(self) -> None:
        caller = current_caller_plugin_id()
        if caller is None or caller not in self._runtime.provider_admin_allowed_plugins:
            raise NotAuthorizedError(
                f"调用方 {caller or '未知调用方'} 无权调用核心提供者管理服务。"
            )

    def switch_provider(
        self,
        service_id: str,
        plugin_id: str,
        *,
        ui_confirmed: bool = False,
        actor: str = policy_module.SETTINGS_UI_ACTOR,
        candidates: Optional[Iterable[str]] = None,
    ) -> provider_policy_module.ProviderSwitchReceipt:
        self._ensure_authorized()
        sid = str(service_id or "").strip()
        policy = self._runtime._ensure_policy()
        catalog_candidates = list(
            provider_policy_module.list_core_provider_candidates(
                self._runtime._catalog_manifests().values(), sid
            )
        )
        if catalog_candidates:
            effective_candidates = catalog_candidates
        elif candidates is not None:
            effective_candidates = [str(item) for item in candidates]
        else:
            effective_candidates = None
        return policy.switch_provider(
            sid,
            plugin_id,
            ui_confirmed=bool(ui_confirmed),
            actor=policy_module.SETTINGS_UI_ACTOR,
            candidates=effective_candidates,
        )

    def reset_to_default(
        self,
        service_id: str,
        *,
        ui_confirmed: bool = False,
        actor: str = policy_module.SETTINGS_UI_ACTOR,
    ) -> provider_policy_module.ProviderSwitchReceipt:
        self._ensure_authorized()
        policy = self._runtime._ensure_policy()
        return policy.reset_to_default(
            str(service_id or "").strip(),
            ui_confirmed=bool(ui_confirmed),
            actor=policy_module.SETTINGS_UI_ACTOR,
        )

    def clear_quarantine(
        self,
        service_id: Optional[str] = None,
        plugin_id: Optional[str] = None,
    ) -> provider_policy_module.ProviderSwitchReceipt:
        self._ensure_authorized()
        sid = str(service_id or "").strip()
        pid = str(plugin_id or "").strip()
        removed = self._runtime.recovery.clear_quarantine(
            service_id=sid or None, plugin_id=pid or None
        )
        return provider_policy_module.ProviderSwitchReceipt(
            True,
            ErrorCode.OK.value,
            f"已清除 {removed} 条核心提供者隔离记录。",
            sid,
            pid,
            details={"removed": int(removed)},
        )


class KernelServiceDenial(dict):
    """服务代理按调用方实例拒绝时返回的结构化回执（同时支持属性与键访问）。"""

    def __init__(self, code: Any, message: str, **details: Any) -> None:
        super().__init__(
            ok=False,
            code=str(getattr(code, "value", code)),
            message=str(message),
            details=dict(details),
        )

    @property
    def ok(self) -> bool:
        return False

    @property
    def code(self) -> str:
        return str(self["code"])

    @property
    def message(self) -> str:
        return str(self["message"])

    @property
    def details(self) -> Dict[str, Any]:
        return dict(self["details"])

    def to_dict(self) -> Dict[str, Any]:
        return dict(self)

    def __bool__(self) -> bool:
        return False


#: 事件命名空间 → 核心服务归属（按注册表当前提供者动态判定，不写死 builtin.*）。
EVENT_NAMESPACE_SERVICE_IDS: Dict[str, str] = {
    "workspace": CORE_WORKSPACE,
    "data": CORE_DATA,
    "shell": CORE_SHELL,
    "canvas": CORE_CANVAS,
}

#: ``kernel.extension_owners`` 显式放行的方法（默认拒绝，其余方法一律拒绝）。
#: 调用方必须是当前 core.workspace / core.canvas / core.shell 提供者之一。
EXTENSION_OWNERS_ALLOWED_METHODS: Tuple[str, ...] = (
    "contribution_owner",
    "contribution_context",
)

#: 可查询贡献方上下文的宿主服务集合（按当前提供者动态判定）。
EXTENSION_CONTEXT_SERVICES: Tuple[str, ...] = (
    CORE_WORKSPACE,
    CORE_CANVAS,
    CORE_SHELL,
)

#: 外壳服务中仅允许宿主外壳经服务代理调用的管理方法。
SHELL_HOST_ADMIN_METHODS: Tuple[str, ...] = (
    "provider_admin",
    "plugin_admin",
    "bind_provider_admin",
    "bind_plugin_admin",
    "create_plugin_manager_page",
    "create_provider_settings_page",
)

#: 外壳服务中只允许 builtin.shell 与内核内部路径（直接调用，无调用方上下文）的窗口入口。
SHELL_WINDOW_INTERNAL_METHODS: Tuple[str, ...] = (
    "window",
    "ensure_window",
    "show_recovery_notice",
)

#: 冻结契约 IShellService 的方法白名单（见 bandscope/contracts/ui.py）。
SHELL_CONTRACT_METHODS: Tuple[str, ...] = (
    "contribute_slot",
    "contribute_region",
    "list_slots",
    "list_anchors",
    "refresh_slots",
    "build_context_menu",
    "register_command",
    "execute_command",
    "list_commands",
    "describe_command",
    "is_command_available",
    "show_toast",
    "current_theme",
    "set_theme",
    "open_settings",
    "health_check",
)

#: 核心服务中仅允许指定核心提供者经服务代理调用的特权方法。
#: (目标服务 ID, 方法名) -> 允许的调用方核心服务 ID（按其当前提供者动态判定）。
#: 目标服务的冻结契约仍声明这些方法，但授权器按调用方实例限制，避免任意插件调用。
PRIVILEGED_CORE_METHOD_CALLERS: Dict[Tuple[str, str], str] = {
    (CORE_CANVAS, "subscribe_refresh_status"): CORE_SHELL,
    (CORE_DATA, "list_sources"): CORE_WORKSPACE,
    (CORE_DATA, "unload_source"): CORE_WORKSPACE,
    (CORE_WORKSPACE, "reorder_page"): CORE_SHELL,
}

#: 外壳服务中仅允许指定核心提供者经服务代理调用的特权方法。
PRIVILEGED_SHELL_METHOD_CALLERS: Dict[str, str] = {
    "refresh_slots": CORE_WORKSPACE,
    "build_context_menu": CORE_WORKSPACE,
}

#: 画布体事件抽样点数方法：非提供者仅允许为调用方自身 plugin_id 登记或清除。
CANVAS_PLUGIN_SCOPED_METHODS: Tuple[str, ...] = (
    "set_volume_event_point_limit",
    "clear_volume_event_point_limit",
)

def _protocol_contract_methods(protocol_cls: Any) -> Tuple[str, ...]:
    """从冻结契约 Protocol 提取公开方法名：服务代理对非提供者只放行这些方法。"""
    return tuple(
        sorted(
            name
            for name, value in vars(protocol_cls).items()
            if not name.startswith("_") and callable(value)
        )
    )


#: 各核心服务的冻结契约方法白名单（默认拒绝：未列出的方法对非当前提供者不可调用）。
CORE_SERVICE_CONTRACT_METHODS: Dict[str, Tuple[str, ...]] = {
    CORE_SHELL: SHELL_CONTRACT_METHODS,
    CORE_WORKSPACE: _protocol_contract_methods(IWorkspaceService),
    CORE_DATA: _protocol_contract_methods(IDataService),
    CORE_COMPUTE: _protocol_contract_methods(IComputeService),
    CORE_CANVAS: _protocol_contract_methods(ICanvasService),
    CORE_UPDATES: _protocol_contract_methods(IUpdateService),
    "core.persistence": _protocol_contract_methods(IPersistenceService),
    "core.export": _protocol_contract_methods(IExportService),
    "core.agent": _protocol_contract_methods(IAgentService),
}

#: 安装授权策略的核心服务集合（含尚未实现的冻结契约核心服务，统一默认拒绝）。
CORE_SERVICE_PROTECTED: Tuple[str, ...] = tuple(ALL_CORE_SERVICES)


class KernelExtensionOwnersService:
    """只读扩展点归属查询服务（``kernel.extension_owners``）。

    扩展点注册表按贡献记录保存 owner；工作区建页时据此填写
    ``PageRecord.owner_plugin_id``，纯契约一致插件无需声明非契约属性。
    """

    def __init__(self, runtime: "KernelRuntime") -> None:
        self._runtime = runtime

    def _require_reader(self, method: str) -> None:
        caller = current_caller_plugin_id()
        allowed_methods = EXTENSION_OWNERS_ALLOWED_METHODS
        allowed_plugins = self._runtime._extension_owner_reader_plugins()
        if (
            str(method) not in allowed_methods
            or caller is None
            or caller not in allowed_plugins
        ):
            raise NotAuthorizedError(
                f"插件 {caller or '未知调用方'} 无权调用扩展点归属服务的 {method}()。"
            )

    def contribution_owner(self, extension_point: str, item: Any) -> str:
        self._require_reader("contribution_owner")
        try:
            records = self._runtime.extensions.records(str(extension_point))
        except Exception:
            return ""
        for record in records:
            if record.item is item:
                return str(record.owner_plugin_id or "")
        return ""

    def contribution_context(self, extension_point: str, item: Any) -> PluginContext:
        """返回贡献方自己的 PluginContext；按调用方实例鉴权由内核代理授权器负责。"""
        self._require_reader("contribution_context")
        try:
            records = self._runtime.extensions.records(str(extension_point))
        except Exception:
            records = ()
        for record in records:
            if record.item is not item:
                continue
            token = str(record.owner_token or "")
            with self._runtime._lock:
                for instance in self._runtime._instances:
                    if instance.instance_token == token and instance.active:
                        return instance.context
            owner_plugin_id = str(record.owner_plugin_id or "").strip()
            if owner_plugin_id:
                active = self._runtime.active_instance(owner_plugin_id)
                if active is not None and active.active:
                    return active.context
        return None  # type: ignore[return-value]


#: 内核向设置页暴露的只读核心提供者状态服务 ID。
KERNEL_PROVIDER_STATUS_SERVICE = "kernel.provider_status"
#: 内核向受权外壳暴露的核心提供者写操作服务 ID。
KERNEL_PROVIDER_ADMIN_SERVICE = "kernel.provider_admin"
#: 内核只读扩展点归属查询服务 ID。
KERNEL_EXTENSION_OWNERS_SERVICE = "kernel.extension_owners"
#: 内核只读扩展点/贡献共享目录查询服务 ID（所有插件与 Agent 可只读查询）。
KERNEL_EXTENSION_CATALOG_SERVICE = "kernel.extension_catalog"


class KernelExtensionCatalogService:
    """``kernel.extension_catalog`` 只读查询服务：对外展示定义、贡献、服务与依赖状态。"""

    def __init__(self, runtime: "KernelRuntime") -> None:
        self._runtime = runtime

    def list_points(self, *, available_only: bool = False) -> Tuple[Dict[str, Any], ...]:
        return tuple(
            item.to_dict() for item in self._runtime.extensions_catalog.list_points(available_only=available_only)
        )

    def list_contributions(
        self, point_id: Optional[str] = None, *, available_only: bool = False
    ) -> Tuple[Dict[str, Any], ...]:
        return tuple(
            item.to_dict()
            for item in self._runtime.extensions_catalog.list_contributions(
                point_id, available_only=available_only
            )
        )

    def list_services(self) -> Tuple[Dict[str, Any], ...]:
        result: List[Dict[str, Any]] = []
        for entry in self._runtime.services.entries():
            if entry.service_id.startswith("kernel."):
                continue
            methods = sorted(
                name
                for name in dir(entry.impl)
                if not name.startswith("_") and callable(getattr(entry.impl, name, None))
            )
            result.append(
                {
                    "service_id": entry.service_id,
                    "version": entry.version,
                    "owner_plugin_id": entry.owner_plugin_id,
                    "role": entry.role,
                    "methods": methods,
                }
            )
        return tuple(result)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "points": list(self.list_points(available_only=False)),
            "contributions": list(self.list_contributions(None, available_only=False)),
            "services": list(self.list_services()),
        }

class KernelRuntime:
    """微内核运行时：注册表、生命周期、核心提供者回退与热重载。"""

    def __init__(
        self,
        *,
        data_root: Optional[str | Path] = None,
        state_dir: Optional[str | Path] = None,
        app_version: str = compat_module.KERNEL_APP_VERSION,
        product_manifest_path: Optional[str | Path] = None,
        builtin_root: Optional[str | Path] = None,
        external_plugin_roots: Sequence[str | Path] = (),
        load_external_plugins: bool = True,
        policy_level: str = "ask",
        provider_admin_allowed_plugins: Sequence[str] = ("builtin.shell",),
        plugin_admin_allowed_plugins: Sequence[str] = ("builtin.shell",),
        storage_paths: Optional[StoragePaths] = None,
    ) -> None:
        if data_root is not None:
            self.data_root = Path(data_root)
        elif state_dir is not None:
            self.data_root = Path(state_dir).parent
        else:
            self.data_root = recovery_module.default_kernel_state_dir().parent
        self.state_dir = Path(state_dir) if state_dir is not None else self.data_root / "kernel"
        self.storage_paths = storage_paths or StoragePaths(self.data_root)
        self.storage_admin = StorageAdmin(self.storage_paths)
        self.app_version = str(app_version or compat_module.KERNEL_APP_VERSION)
        self.product_manifest_path = Path(product_manifest_path) if product_manifest_path is not None else None
        self.builtin_root = Path(builtin_root) if builtin_root is not None else None
        self.external_plugin_roots = tuple(Path(item) for item in external_plugin_roots)
        self.load_external_plugins = bool(load_external_plugins)
        self.policy_level = policy_level
        allowed_admins = tuple(
            str(item).strip() for item in provider_admin_allowed_plugins if str(item).strip()
        )
        self.provider_admin_allowed_plugins = allowed_admins or ("builtin.shell",)
        allowed_plugin_admins = tuple(
            str(item).strip() for item in plugin_admin_allowed_plugins if str(item).strip()
        )
        self.plugin_admin_allowed_plugins = allowed_plugin_admins or ("builtin.shell",)
        self.plugin_store = plugin_store_module.PluginStore(Path(self.data_root) / "plugins")
        self._plugin_manager_instance: Optional[plugin_manager_module.PluginManager] = None

        self.services = registry_module.ServiceRegistry()
        self.extensions = registry_module.ExtensionPointRegistry()
        self.events = registry_module.EventBus()
        self.action_access = action_access.ActionAccess(self)
        self.extensions_catalog = registry_module.ManagedExtensionCatalog(
            on_change=self._publish_extensions_changed, access=self.action_access
        )
        self.services.set_fatal_handler(self._handle_core_fatal_error)
        self.recovery = recovery_module.RecoveryManager(self.state_dir)

        self._settings: Dict[str, KernelSettingsStore] = {}
        self._instances: List[PluginInstance] = []
        self._active_by_id: Dict[str, PluginInstance] = {}
        self._sources: Dict[str, _PluginSource] = {}
        self._catalog: Dict[str, discovery_module.DiscoveredPlugin] = {}
        self._discovered: Optional[discovery_module.DiscoveryResult] = None
        self._policy: Optional[provider_policy_module.CoreProviderPolicy] = None
        self._boot_receipt: Optional[BootReceipt] = None
        self._lock = threading.RLock()
        self._booted = False
        self._health_failure_counts: Dict[str, int] = {}
        #: 连续健康自检失败达到阈值时触发事务性回退。
        self.health_failure_threshold = 3

    # ------------------------------------------------------------------ 策略与目录
    @property
    def policy(self) -> Optional[provider_policy_module.CoreProviderPolicy]:
        return self._policy

    def configure_policy(self, defaults: Mapping[str, str]) -> provider_policy_module.CoreProviderPolicy:
        store = provider_policy_module.ProviderConfigStore(self.state_dir / provider_policy_module.CONFIG_FILENAME)
        policy = provider_policy_module.CoreProviderPolicy(
            defaults,
            config_store=store,
            quarantine_check=self.recovery.is_quarantined,
        )
        self._policy = policy
        return policy

    def _ensure_policy(self) -> provider_policy_module.CoreProviderPolicy:
        if self._policy is None:
            self.configure_policy({})
        assert self._policy is not None
        return self._policy

    def plugin_manager(self) -> plugin_manager_module.PluginManager:
        """按需创建内核插件管理器（与 plugin_store 共用 data_root/plugins）。"""
        with self._lock:
            if self._plugin_manager_instance is None:
                self._plugin_manager_instance = plugin_manager_module.PluginManager(self)
            return self._plugin_manager_instance

    def _extension_owner_reader_plugins(self) -> Tuple[str, ...]:
        """当前可查询贡献方上下文的宿主插件：按注册表当前提供者动态判定。"""
        readers: List[str] = []
        for service_id in EXTENSION_CONTEXT_SERVICES:
            owner = self.services.owner_of(service_id) or ""
            if owner and owner not in readers:
                readers.append(owner)
        return tuple(readers)

    def _register_kernel_services(self) -> None:
        if not self.services.has(KERNEL_I18N_SERVICE):
            self.services.register(KERNEL_I18N_SERVICE, i18n.LanguageService(), version="1.0",
                                   owner_plugin_id="kernel", role="extension")
        for service_id, impl, authorizer in (
            (PATH_SERVICE, self.storage_paths, self._authorize_paths),
            (ADMIN_SERVICE, self.storage_admin, self._authorize_storage),
        ):
            if not self.services.has(service_id):
                self.services.register(service_id, impl, version="1.0", owner_plugin_id="kernel", role="extension")
                self.services.set_call_authorizer(service_id, authorizer)
        if not self.services.has(action_access.SERVICE_ID):
            self.services.register(action_access.SERVICE_ID, self.action_access, version="1.0",
                                   owner_plugin_id="kernel", role="extension")
            self.services.set_call_authorizer(action_access.SERVICE_ID, self.action_access.authorize)
        if not self.services.has(KERNEL_PROVIDER_STATUS_SERVICE):
            self.services.register(
                KERNEL_PROVIDER_STATUS_SERVICE,
                KernelProviderStatusService(self),
                version="2.0",
                owner_plugin_id="kernel",
                owner_token="",
                role="extension",
            )
        if not self.services.has(KERNEL_PROVIDER_ADMIN_SERVICE):
            self.services.register(
                KERNEL_PROVIDER_ADMIN_SERVICE,
                KernelProviderAdminService(self),
                version="2.0",
                owner_plugin_id="kernel",
                owner_token="",
                role="extension",
            )
            self.services.set_call_authorizer(
                KERNEL_PROVIDER_ADMIN_SERVICE, self._authorize_provider_admin
            )
        if not self.services.has(KERNEL_EXTENSION_CATALOG_SERVICE):
            self.services.register(
                KERNEL_EXTENSION_CATALOG_SERVICE,
                KernelExtensionCatalogService(self),
                version="2.0",
                owner_plugin_id="kernel",
                owner_token="",
                role="extension",
            )
        if not self.services.has(plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE):
            self.services.register(
                plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE,
                plugin_manager_module.KernelPluginAdminService(self),
                version="2.0",
                owner_plugin_id="kernel",
                owner_token="",
                role="extension",
            )
            self.services.set_call_authorizer(
                plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE, self._authorize_plugin_admin
            )
        if not self.services.has(KERNEL_EXTENSION_OWNERS_SERVICE):
            self.services.register(
                KERNEL_EXTENSION_OWNERS_SERVICE,
                KernelExtensionOwnersService(self),
                version="2.0",
                owner_plugin_id="kernel",
                owner_token="",
                role="extension",
            )
            self.services.set_call_authorizer(
                KERNEL_EXTENSION_OWNERS_SERVICE, self._authorize_extension_owners
            )
        self._install_core_service_authorizers()

    def _authorize_paths(self, caller, name, args, kwargs):
        pid = getattr(caller, "plugin_id", "")
        keys = PATH_KEYS.get(pid, ())
        # Attribute lookups are authorized once without arguments, then with the actual call.
        key = args[0] if args else kwargs.get("key")
        if (keys and caller.origin is PluginOrigin.BUNDLED and not caller.is_trial
                and caller.active and caller in self._instances
                and (caller.state == "activating" or self.active_instance(pid) is caller)):
            if name == "path" and (key is None or key in keys):
                return True
            if name == "check_data":
                return True
            if name in ("allocate_temp", "release_temp") and "tmp" in keys:
                return True
            if name == "previous_caches" and pid == "builtin.updates":
                return True
        raise NotAuthorizedError("无权使用该存储位置。")

    def _authorize_storage(self, caller, name, args, kwargs):
        if (getattr(caller, "plugin_id", "") == "builtin.shell"
                and caller.origin is PluginOrigin.BUNDLED and not caller.is_trial
                and self.active_instance("builtin.shell") is caller and caller.active
                and self.action_access.channel() == "manual"
                and name in ("locations", "scan", "clean", "prepare", "schedule",
                             "history", "compare", "recover", "remove_verified")):
            return True
        raise NotAuthorizedError("存储管理仅允许由当前内置外壳的设置页手动操作。")

    def _install_core_service_authorizers(self) -> None:
        for service_id in CORE_SERVICE_PROTECTED:
            if service_id == CORE_SHELL:
                self.services.set_call_authorizer(service_id, self._authorize_shell)
                continue
            self.services.set_call_authorizer(
                service_id,
                lambda caller, name, args, kwargs, sid=service_id: self._authorize_core_service(
                    sid, caller, name, args, kwargs
                ),
            )

    def _authorize_core_service(
        self,
        service_id: str,
        caller: Any,
        name: str,
        args: Tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Tuple[bool, Any]:
        plugin_id = str(getattr(caller, "plugin_id", "") or "")
        method = str(name)
        if service_id == CORE_COMPUTE and method == "submit_task" and kwargs:
            if not plugin_id or kwargs.get("owner_plugin_id") != plugin_id:
                return False, KernelServiceDenial(
                    ErrorCode.NOT_AUTHORIZED, "计算任务必须登记在实际调用插件名下。",
                    service_id=service_id, method=method,
                )
        if service_id == CORE_CANVAS and method in ("attach_view", "detach_view"):
            workspace_owner = self.services.owner_of(CORE_WORKSPACE) or ""
            if plugin_id and plugin_id == workspace_owner:
                return True, None
            return False, KernelServiceDenial(
                ErrorCode.NOT_AUTHORIZED,
                f"插件 {plugin_id or '未知插件'} 无权经服务代理调用 {service_id}.{method}；"
                f"仅当前 {CORE_WORKSPACE} 提供者可挂载或卸载视图。",
                service_id=service_id,
                method=method,
            )
        required_caller_service = PRIVILEGED_CORE_METHOD_CALLERS.get((service_id, method))
        if required_caller_service is not None:
            required_owner = self.services.owner_of(required_caller_service) or ""
            if plugin_id and plugin_id == required_owner:
                return True, None
            return False, KernelServiceDenial(
                ErrorCode.NOT_AUTHORIZED,
                f"插件 {plugin_id or '未知插件'} 无权经服务代理调用 {service_id}.{method}；"
                f"仅当前 {required_caller_service} 提供者可调用。",
                service_id=service_id,
                method=method,
            )
        owner = self.services.owner_of(service_id) or ""
        if plugin_id and plugin_id == owner:
            return True, None
        if service_id == CORE_CANVAS and method in CANVAS_PLUGIN_SCOPED_METHODS:
            target_plugin_id = ""
            if args and isinstance(args[0], str):
                target_plugin_id = str(args[0])
            elif isinstance(kwargs.get("plugin_id"), str):
                target_plugin_id = str(kwargs.get("plugin_id"))
            if plugin_id and target_plugin_id == plugin_id:
                return True, None
            return False, KernelServiceDenial(
                ErrorCode.NOT_AUTHORIZED,
                f"插件 {plugin_id or '未知插件'} 无权经服务代理调用 {service_id}.{method}；"
                "仅可为调用方自身登记或清除体数据事件抽样点数。",
                service_id=service_id,
                method=method,
            )
        contract_methods = CORE_SERVICE_CONTRACT_METHODS.get(service_id, ())
        if method in contract_methods:
            return True, None
        return False, KernelServiceDenial(
            ErrorCode.NOT_AUTHORIZED,
            f"插件 {plugin_id or '未知插件'} 无权经服务代理调用 {service_id}.{method}；"
            f"非当前提供者仅可调用冻结契约声明的方法（默认拒绝）。",
            service_id=service_id,
            method=method,
        )

    def _authorize_provider_admin(
        self, caller: Any, name: str, args: Tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Tuple[bool, Any]:
        plugin_id = str(getattr(caller, "plugin_id", "") or "")
        if plugin_id in self.provider_admin_allowed_plugins:
            return True, None
        service_id = ""
        target_plugin = ""
        if args:
            if isinstance(args[0], str):
                service_id = args[0]
            if len(args) > 1 and isinstance(args[1], str):
                target_plugin = args[1]
        else:
            raw_sid = kwargs.get("service_id")
            raw_pid = kwargs.get("plugin_id")
            service_id = raw_sid if isinstance(raw_sid, str) else ""
            target_plugin = raw_pid if isinstance(raw_pid, str) else ""
        receipt = provider_policy_module.ProviderSwitchReceipt(
            False,
            ErrorCode.NOT_AUTHORIZED.value,
            f"插件 {plugin_id or '未知插件'} 无权调用核心提供者管理服务（{KERNEL_PROVIDER_ADMIN_SERVICE}）；只有外壳设置页可执行显式切换。",
            service_id,
            target_plugin,
        )
        return False, receipt

    def _authorize_plugin_admin(
        self, caller: Any, name: str, args: Tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Tuple[bool, Any]:
        plugin_id = str(getattr(caller, "plugin_id", "") or "")
        if plugin_id in self.plugin_admin_allowed_plugins:
            return True, None
        return False, plugin_manager_module.failure_receipt(
            ErrorCode.NOT_AUTHORIZED,
            f"插件 {plugin_id or '未知插件'} 无权调用插件管理服务（{plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE}）；"
            "仅外壳设置页与内核内部路径可执行插件管理操作。",
            details={
                "service_id": plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE,
                "method": str(name),
            },
        )

    def _authorize_extension_owners(
        self, caller: Any, name: str, args: Tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Tuple[bool, Any]:
        method = str(name)
        plugin_id = str(getattr(caller, "plugin_id", "") or "")
        if method not in EXTENSION_OWNERS_ALLOWED_METHODS:
            return False, KernelServiceDenial(
                ErrorCode.NOT_AUTHORIZED,
                f"插件 {plugin_id or '未知插件'} 无权调用扩展点归属服务方法 {method}（默认拒绝）。",
                method=method,
            )
        if plugin_id and plugin_id in self._extension_owner_reader_plugins():
            return True, None
        extension_point = ""
        if args and isinstance(args[0], str):
            extension_point = args[0]
        elif isinstance(kwargs.get("extension_point"), str):
            extension_point = str(kwargs.get("extension_point"))
        denial = KernelServiceDenial(
            ErrorCode.NOT_AUTHORIZED,
            f"插件 {plugin_id or '未知插件'} 无权调用贡献方查询（{KERNEL_EXTENSION_OWNERS_SERVICE}.{method}）；"
            f"仅当前 core.workspace / core.canvas / core.shell 提供者可调用。",
            extension_point=extension_point,
            method=method,
        )
        return False, denial

    def _authorize_shell(
        self, caller: Any, name: str, args: Tuple[Any, ...], kwargs: Mapping[str, Any]
    ) -> Tuple[bool, Any]:
        method = str(name)
        plugin_id = str(getattr(caller, "plugin_id", "") or "")
        if method in SHELL_WINDOW_INTERNAL_METHODS:
            if plugin_id == "builtin.shell":
                return True, None
            raise NotAuthorizedError(
                f"插件 {plugin_id or '未知调用方'} 无权调用外壳内部窗口入口：{method}；仅 builtin.shell 与内核内部路径可调用。"
            )
        if method in SHELL_HOST_ADMIN_METHODS:
            if plugin_id in self.provider_admin_allowed_plugins:
                return True, None
            raise NotAuthorizedError(
                f"插件 {plugin_id or '未知调用方'} 无权调用外壳宿主管理接口：{method}"
            )
        owner = self.services.owner_of(CORE_SHELL) or ""
        if plugin_id and plugin_id == owner:
            return True, None
        required_caller_service = PRIVILEGED_SHELL_METHOD_CALLERS.get(method)
        if required_caller_service is not None:
            required_owner = self.services.owner_of(required_caller_service) or ""
            if plugin_id and plugin_id == required_owner:
                return True, None
            return False, KernelServiceDenial(
                ErrorCode.NOT_AUTHORIZED,
                f"插件 {plugin_id or '未知插件'} 无权经服务代理调用外壳方法：{method}；"
                f"仅当前 {required_caller_service} 提供者可调用。",
                service_id=CORE_SHELL,
                method=method,
            )
        if method in SHELL_CONTRACT_METHODS:
            return True, None
        return False, KernelServiceDenial(
            ErrorCode.NOT_AUTHORIZED,
            f"插件 {plugin_id or '未知插件'} 无权经服务代理调用外壳非契约接口：{method}（默认拒绝）。",
            service_id=CORE_SHELL,
            method=method,
        )

    def _publish_plugin_activated(self, instance: PluginInstance) -> None:
        token = instance.instance_token
        provides = sorted(
            {entry.service_id for entry in self.services.entries() if entry.owner_token == token}
        )
        try:
            self.events.publish(
                EVENT_KERNEL_PLUGIN_ACTIVATED,
                {
                    "plugin_id": instance.plugin_id,
                    "instance_token": token,
                    "provides_services": provides,
                },
            )
        except Exception:  # noqa: BLE001 - 订阅者异常不得破坏激活收尾
            _LOGGER.exception("发布插件激活事件失败（plugin_id=%s）", instance.plugin_id)

    def _notify_shell_recovery_notice(self, title: str, message: str) -> None:
        impl = self.services.lookup(CORE_SHELL)
        if impl is None:
            return
        notifier = getattr(impl, "show_recovery_notice", None)
        if not callable(notifier):
            return
        try:
            with caller_scope("kernel"):
                notifier(title, message)
        except Exception:  # noqa: BLE001 - 恢复分发改由内核主路径负责
            _LOGGER.exception("向外壳展示恢复通知条失败")

    def register_catalog_entry(self, discovered: discovery_module.DiscoveredPlugin) -> None:
        """登记一个静态已发现的插件（供测试/试用注入，不导入源码）。"""
        self._catalog[discovered.plugin_id] = discovered

    def unregister_catalog_entry(self, plugin_id: str) -> None:
        """移除已停用/卸载插件的静态目录项与来源引用。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._catalog.pop(pid, None)
            self._sources.pop(pid, None)

    def forget_plugin_remnants(self, plugin_id: str) -> None:
        """卸载后清理内核缓存的设置存储、来源引用与目录项。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._settings.pop(pid, None)
            self._sources.pop(pid, None)
            self._catalog.pop(pid, None)

    def _catalog_manifests(self) -> Dict[str, PluginManifestV2]:
        return {plugin_id: item.manifest for plugin_id, item in self._catalog.items()}

    # ------------------------------------------------------------------ 设置
    def _settings_for(self, plugin_id: str) -> KernelSettingsStore:
        store = self._settings.get(plugin_id)
        if store is None:
            path = self.data_root / "settings" / f"{plugin_id}.json"
            store = KernelSettingsStore(plugin_id, path=path)
            if self.storage_paths.account:
                store._root_check = self.storage_paths.account.check_active
            self._settings[plugin_id] = store
        return store

    # ------------------------------------------------------------------ 实例管理
    def activate_plugin_object(
        self,
        plugin: Any,
        *,
        plugin_id: Optional[str] = None,
        version: Optional[str] = None,
        origin: Optional[PluginOrigin] = None,
        is_trial: bool = False,
        data_dir: Optional[str | Path] = None,
        manifest: Optional[PluginManifestV2] = None,
        directory: Optional[str | Path] = None,
        module_prefixes: Sequence[str] = (),
    ) -> PluginInstance:
        """激活一个已实例化的插件对象（契约一致性检查与测试共用）。"""
        pid = str(plugin_id or getattr(plugin, "plugin_id", "") or "kernel.plugin")
        ver = str(version or getattr(plugin, "version", "") or "0.0.0")
        resolved_origin = origin if origin is not None else (
            PluginOrigin.BUNDLED if pid.startswith("builtin.") else PluginOrigin.LOCAL_UNSIGNED
        )
        if not isinstance(resolved_origin, PluginOrigin):
            resolved_origin = PluginOrigin(str(resolved_origin))
        target_dir = Path(data_dir) if data_dir is not None else self.data_root / "plugin-data" / pid
        instance = PluginInstance(
            self,
            plugin,
            plugin_id=pid,
            version=ver,
            origin=resolved_origin,
            is_trial=is_trial,
            data_dir=target_dir,
            manifest=manifest,
            directory=Path(directory) if directory is not None else None,
            module_prefixes=module_prefixes,
        )
        with self._lock:
            self._instances.append(instance)
        try:
            with self.extensions_catalog.batch_notifications():
                try:
                    self._compute_owner_hook("unseal_owner", pid)
                    if instance.directory is not None:
                        i18n.register_catalog(pid, instance.directory, instance.instance_token)
                    with caller_scope(pid, context=instance.context):
                        plugin.activate(instance.context)
                except BaseException:
                    instance.abort_activation()
                    raise
        except KeyboardInterrupt:
            with self._lock:
                if instance in self._instances:
                    self._instances.remove(instance)
            raise
        except BaseException:
            with self._lock:
                if instance in self._instances:
                    self._instances.remove(instance)
            raise
        self._install_core_service_authorizers()
        instance.mark_active()
        with self._lock:
            self._active_by_id[pid] = instance
        self.action_access.remember(instance)
        self._inject_host_hooks(instance)
        self._publish_plugin_activated(instance)
        return instance

    def _trial_manager(self) -> Any:
        """按需创建内核侧试用管理器（宿主对象，不经服务代理暴露给插件）。"""
        manager = getattr(self, "_trial_manager_instance", None)
        if manager is None:
            from bandscope.kernel import trial as trial_module

            manager = trial_module.TrialManager(self)
            self._trial_manager_instance = manager
        return manager

    def _sealed_trial_host(self) -> Any:
        """按需创建封口试用门面（每个运行时一个；不把 ``TrialManager`` 本体交给插件）。"""
        host = getattr(self, "_sealed_trial_host_instance", None)
        if host is None:
            host = _SealedTrialHost(self._trial_manager())
            self._sealed_trial_host_instance = host
        return host

    def _inject_host_hooks(self, instance: PluginInstance) -> None:
        """把内核侧宿主对象注入声明了可选钩子的插件（宿主→插件方向，不扩大插件可调用面）。

        插件经冻结服务代理拿不到活的 ``KernelRuntime``；需要受授权保护的热加载能力时，
        由内核在激活后注入**封口试用门面**（只暴露五个试用操作，不含 ``.kernel``；
        插件侧仍必须走统一三档授权裁决）。
        """
        plugin = getattr(instance, "plugin", None)
        binder = getattr(plugin, "bind_trial_manager", None)
        if not callable(binder):
            return
        try:
            binder(self._sealed_trial_host())
        except Exception:  # noqa: BLE001 - 宿主钩子失败不得影响激活
            _LOGGER.exception("注入试用门面失败（plugin_id=%s）", instance.plugin_id)

    def activate_manifest(
        self,
        manifest: PluginManifestV2,
        directory: str | Path,
        *,
        origin: Optional[PluginOrigin] = None,
        is_trial: bool = False,
        data_dir: Optional[str | Path] = None,
    ) -> PluginInstance:
        """静态清单 + 目录：按需导入入口模块并激活；失败自动零半残留。"""
        if not isinstance(manifest, PluginManifestV2):
            raise LifecycleError(ErrorCode.MANIFEST_INVALID, "activate_manifest 需要 PluginManifestV2。")
        with self._lock:
            existing = self._active_by_id.get(manifest.id)
            if existing is not None and existing.active:
                raise LifecycleError(
                    ErrorCode.ACTIVATION_FAILED,
                    f"插件 {manifest.id} 已有活动实例。",
                    details={"plugin_id": manifest.id},
                )
        plugin_dir = Path(directory)
        resolved_origin = origin if origin is not None else (manifest.origin or PluginOrigin.LOCAL_UNSIGNED)
        try:
            plugin_obj, prefixes = load_plugin_object(manifest, plugin_dir)
        except LifecycleError:
            raise
        except Exception as exc:
            raise LifecycleError(
                ErrorCode.ACTIVATION_FAILED,
                f"加载插件 {manifest.id} 失败：{exc}",
                details={"plugin_id": manifest.id},
            ) from exc
        instance = self.activate_plugin_object(
            plugin_obj,
            plugin_id=manifest.id,
            version=manifest.version,
            origin=resolved_origin,
            is_trial=is_trial,
            data_dir=data_dir,
            manifest=manifest,
            directory=plugin_dir,
            module_prefixes=prefixes,
        )
        self._sources[manifest.id] = _PluginSource(
            manifest=manifest,
            directory=plugin_dir,
            origin=resolved_origin,
            is_trial=is_trial,
        )
        return instance

    def _publish_extensions_changed(self, payload: Mapping[str, Any]) -> None:
        try:
            self.events.publish(EVENT_KERNEL_EXTENSIONS_CHANGED, dict(payload or {}))
        except Exception:  # noqa: BLE001
            _LOGGER.exception("发布扩展目录变更事件失败")

    def drain_plugin(
        self,
        plugin_id: str,
        *,
        task_mode: str = "wait",
        timeout: float = 5.0,
    ) -> Tuple[bool, str]:
        """先暂停接收新调用，再等待涉及该插件的在途调用与后台任务真正退出。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return True, ""
        cancel = str(task_mode or "wait").strip().lower() == "cancel"
        self.extensions_catalog.pause_plugin(pid)
        compute = self.services.lookup(CORE_COMPUTE)
        try:
            self._compute_owner_hook("pause_owner", pid)
            # 扩展可能正在计算线程中等待取消。先通知计算服务，再等扩展退出。
            wait = getattr(compute, "wait_for_owner_exit", None)
            if callable(wait) and not wait(pid, timeout=timeout, cancel=cancel):
                return False, f"插件 {pid} 的后台计算任务尚未退出，禁止强卸载；可等待或撤回本次操作。"
            if not self.extensions_catalog.wait_for_owner_exit(pid, timeout=timeout):
                return False, f"插件 {pid} 仍有受控扩展调用尚未退出，已停止切换版本。"
        except Exception as exc:
            return False, f"无法确认插件 {pid} 的任务已退出，已停止切换版本：{exc}"
        return True, ""

    def _compute_owner_hook(self, name: str, plugin_id: str) -> None:
        callback = getattr(self.services.lookup(CORE_COMPUTE), name, None)
        if callable(callback):
            callback(plugin_id)

    def resume_drained_plugin(self, plugin_id: str) -> None:
        """恢复此前为排空而暂停的插件调用与计算任务接收。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        self.extensions_catalog.resume_plugin(pid)
        compute = self.services.lookup(CORE_COMPUTE)
        if compute is not None:
            for method_name in ("resume_owner", "unseal_owner"):
                method = getattr(compute, method_name, None)
                if callable(method):
                    try:
                        method(pid)
                    except Exception:  # noqa: BLE001
                        pass

    def _cleanup_owner(self, instance: PluginInstance) -> None:
        token = instance.instance_token
        i18n.unregister_catalog(instance.plugin_id, token)
        self.action_access._invalidate()
        try:
            self._compute_owner_hook("seal_owner", instance.plugin_id)
        except Exception:
            _LOGGER.exception("停止插件 %s 后台任务失败", instance.plugin_id)
        self.services.unregister_owner(token)
        self.extensions.clear_owner(token)
        self.extensions_catalog.clear_owner(token)
        self.events.clear_owner(token)

    def _on_instance_deactivated(self, instance: PluginInstance) -> None:
        with self._lock:
            if instance in self._instances:
                self._instances.remove(instance)
            current = self._active_by_id.get(instance.plugin_id)
            if current is instance:
                del self._active_by_id[instance.plugin_id]
        try:
            self.events.publish(
                EVENT_KERNEL_PLUGIN_DEACTIVATED,
                {
                    "plugin_id": instance.plugin_id,
                    "instance_token": instance.instance_token,
                    "reason": instance.deactivate_reason,
                },
            )
        except Exception:  # noqa: BLE001 - 订阅者异常不得破坏停用收尾
            _LOGGER.exception("发布插件停用事件失败（plugin_id=%s）", instance.plugin_id)

    def active_instance(self, plugin_id: str) -> Optional[PluginInstance]:
        instance = self._active_by_id.get(plugin_id)
        return instance if instance is not None and instance.active else None

    def instances(self) -> Tuple[PluginInstance, ...]:
        with self._lock:
            return tuple(self._instances)

    def active_instances(self) -> Tuple[PluginInstance, ...]:
        with self._lock:
            return tuple(item for item in self._instances if item.active)

    def deactivate_plugin(self, plugin_id: str) -> bool:
        instance = self.active_instance(plugin_id)
        if instance is None:
            return False
        instance.deactivate(reason="unloaded")
        self._sources.pop(plugin_id, None)
        return True

    def shutdown(self) -> None:
        """按 LIFO 逆序停用全部活动实例，保证零残留并清理清理路径哨兵。"""
        with self._lock:
            targets = list(self._instances)
        for instance in reversed(targets):
            if instance.active:
                instance.deactivate()
        with self._lock:
            self._instances.clear()
            self._active_by_id.clear()
        self.extensions_catalog.clear()
        self.recovery.clear_boot_sentinel()
        self.services.set_call_authorizer(KERNEL_PROVIDER_ADMIN_SERVICE, None)
        self.storage_paths.close()
        self.services.set_call_authorizer(PATH_SERVICE, None)
        self.services.set_call_authorizer(ADMIN_SERVICE, None)
        self.services.set_call_authorizer(action_access.SERVICE_ID, None)
        self.services.set_call_authorizer(plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE, None)
        for service_id in CORE_SERVICE_PROTECTED:
            self.services.set_call_authorizer(service_id, None)
        for service_id in (
            KERNEL_I18N_SERVICE,
            action_access.SERVICE_ID,
            PATH_SERVICE,
            ADMIN_SERVICE,
            KERNEL_PROVIDER_STATUS_SERVICE,
            KERNEL_PROVIDER_ADMIN_SERVICE,
            KERNEL_EXTENSION_OWNERS_SERVICE,
            KERNEL_EXTENSION_CATALOG_SERVICE,
            plugin_manager_module.KERNEL_PLUGIN_ADMIN_SERVICE,
        ):
            self.services.unregister(service_id, force=True)

    # ------------------------------------------------------------------ 批量激活
    def activate_batch(
        self,
        items: Sequence[Any],
        *,
        rollback_on_failure: bool = True,
    ) -> BatchActivationResult:
        """按给定顺序激活一批插件；失败时可原子回滚本批已激活实例。"""
        activated: List[PluginInstance] = []
        failed_plugin_id = ""
        errors: List[str] = []
        for item in items:
            if isinstance(item, discovery_module.DiscoveredPlugin):
                manifest = item.manifest
                directory = item.directory
                origin = item.origin
            elif isinstance(item, tuple) and len(item) == 2:
                manifest, directory = item
                origin = manifest.origin
            else:
                manifest = getattr(item, "manifest", None)
                directory = getattr(item, "directory", None)
                origin = getattr(item, "origin", None)
            if not isinstance(manifest, PluginManifestV2) or directory is None:
                raise TypeError("activate_batch 只接受 DiscoveredPlugin 或 (manifest, directory)")
            try:
                instance = self.activate_manifest(manifest, directory, origin=origin)
            except Exception as exc:
                failed_plugin_id = manifest.id
                errors.append(f"{manifest.id}: {exc}")
                if rollback_on_failure:
                    rolled: List[str] = []
                    for done in reversed(activated):
                        done.deactivate()
                        rolled.append(done.plugin_id)
                    return BatchActivationResult(
                        ok=False,
                        code=ErrorCode.ACTIVATION_FAILED.value,
                        message=f"插件 {manifest.id} 激活失败，已回滚本批全部已激活插件。",
                        activated=(),
                        failed_plugin_id=failed_plugin_id,
                        rolled_back=tuple(rolled),
                        errors=tuple(errors),
                    )
                continue
            activated.append(instance)
        ok = not errors
        return BatchActivationResult(
            ok=ok,
            code=ErrorCode.OK.value if ok else ErrorCode.ACTIVATION_FAILED.value,
            message="" if ok else "部分插件激活失败。",
            activated=tuple(item.plugin_id for item in activated),
            failed_plugin_id=failed_plugin_id,
            errors=tuple(errors),
        )

    def activate_discovered_batch(
        self,
        plugins: Sequence[discovery_module.DiscoveredPlugin],
        *,
        chosen_core_providers: Optional[Mapping[str, str]] = None,
        rollback_on_failure: bool = True,
    ) -> BatchActivationResult:
        """先做 DAG 规划再批量激活；DAG 失败直接返回诊断且零副作用。"""
        manifests = {item.plugin_id: item.manifest for item in plugins}
        plan = resolve_activation_order(manifests, chosen_core_providers=chosen_core_providers)
        if not plan.ok:
            return BatchActivationResult(
                ok=False,
                code=plan.code,
                message=plan.message,
            )
        ordered = [next(item for item in plugins if item.plugin_id == plugin_id) for plugin_id in plan.order]
        return self.activate_batch(ordered, rollback_on_failure=rollback_on_failure)

    # ------------------------------------------------------------------ 热重载
    def _capture_plugin_state(self, instance: PluginInstance) -> Tuple[Optional[Dict[str, Any]], str]:
        hook = getattr(instance.plugin, "export_state", None)
        if not callable(hook):
            return None, ""
        try:
            with caller_scope(instance.plugin_id, context=instance.context):
                value = hook()
        except Exception as exc:  # noqa: BLE001
            instance.logger.exception("插件 %s 的 export_state() 抛错", instance.plugin_id)
            return None, f"export_state() 抛错：{exc}；已按默认态重载。"
        return _validate_state_snapshot(value)

    def _apply_restored_state(self, instance: PluginInstance, state: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
        if state is None:
            return False, ""
        hook = getattr(instance.plugin, "restore_state", None)
        if not callable(hook):
            return False, ""
        try:
            with caller_scope(instance.plugin_id, context=instance.context):
                hook(state)
        except Exception as exc:  # noqa: BLE001 - 恢复失败降级为干净默认态
            instance.logger.warning(
                "插件 %s restore_state() 失败，保持干净默认态：%s", instance.plugin_id, exc
            )
            return False, f"restore_state() 失败：{exc}；新实例保持干净默认态。"
        return True, ""

    def _rebuild_previous_plugin(self, old: PluginInstance) -> Optional[Tuple[Any, Tuple[str, ...], Optional[PluginManifestV2], Optional[Path], PluginOrigin]]:
        source = self._sources.get(old.plugin_id)
        if source is not None:
            try:
                plugin_obj, prefixes = load_plugin_object(source.manifest, source.directory)
                return plugin_obj, prefixes, source.manifest, source.directory, source.origin
            except Exception:
                old.logger.exception("回退时无法重新加载旧版本插件 %s", old.plugin_id)
                return None
        if old.manifest is not None and old.directory is not None:
            try:
                plugin_obj, prefixes = load_plugin_object(old.manifest, old.directory)
                return plugin_obj, prefixes, old.manifest, old.directory, old.origin
            except Exception:
                old.logger.exception("回退时无法重新加载旧版本插件 %s", old.plugin_id)
                return None
        try:
            plugin_obj = type(old.plugin)()
            if not callable(getattr(plugin_obj, "activate", None)):
                return None
            return plugin_obj, (), old.manifest, old.directory, old.origin
        except Exception:
            return None

    def reload_plugin(
        self,
        plugin_id: str,
        *,
        plugin: Any = None,
        directory: Optional[str | Path] = None,
        manifest: Optional[PluginManifestV2] = None,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
        is_trial: Optional[bool] = None,
    ) -> ReloadReceipt:
        """热重载：排空运行中调用 → 导出旧状态 → 激活新实例 → restore_state；失败回退上一版。"""
        old = self.active_instance(plugin_id)
        if old is None:
            return ReloadReceipt(
                ok=False,
                code=ErrorCode.PLUGIN_NOT_LOADED.value,
                message=f"插件 {plugin_id} 当前没有活动实例，无法重载。",
                plugin_id=plugin_id,
            )
        drained, drain_reason = self.drain_plugin(plugin_id, task_mode=task_mode, timeout=drain_timeout)
        if not drained:
            self.resume_drained_plugin(plugin_id)
            return ReloadReceipt(
                ok=False,
                code=ErrorCode.TASK_BUSY.value,
                message=drain_reason,
                plugin_id=plugin_id,
                old_instance_token=old.instance_token,
                new_instance_token=old.instance_token,
                rolled_back=True,
            )
        try:
            return self._reload_plugin_after_drain(
                old,
                plugin_id=plugin_id,
                plugin=plugin,
                directory=directory,
                manifest=manifest,
                is_trial=is_trial,
            )
        finally:
            self.resume_drained_plugin(plugin_id)

    def _reload_plugin_after_drain(
        self,
        old: PluginInstance,
        *,
        plugin_id: str,
        plugin: Any = None,
        directory: Optional[str | Path] = None,
        manifest: Optional[PluginManifestV2] = None,
        is_trial: Optional[bool] = None,
    ) -> ReloadReceipt:
        state, export_warning = self._capture_plugin_state(old)
        old_token = old.instance_token
        previous_source = self._sources.get(plugin_id)

        # 准备新插件对象（不修改旧实例，直到加载成功）。
        new_plugin_obj: Optional[Any] = None
        new_prefixes: Tuple[str, ...] = ()
        new_manifest: Optional[PluginManifestV2] = old.manifest
        new_directory: Optional[Path] = old.directory
        new_origin: PluginOrigin = old.origin
        if plugin is not None:
            new_plugin_obj = plugin
            new_prefixes = ()
        elif manifest is not None or directory is not None or previous_source is not None:
            target_manifest = manifest or (previous_source.manifest if previous_source else old.manifest)
            target_dir = Path(directory) if directory is not None else (
                previous_source.directory if previous_source else old.directory
            )
            if target_manifest is None or target_dir is None:
                return ReloadReceipt(
                    ok=False,
                    code=ErrorCode.RELOAD_ROLLED_BACK.value,
                    message="缺少新版本清单或目录，旧实例保持运行。",
                    plugin_id=plugin_id,
                    old_instance_token=old_token,
                    new_instance_token=old_token,
                    rolled_back=True,
                )
            try:
                new_plugin_obj, new_prefixes = load_plugin_object(target_manifest, target_dir)
            except Exception as exc:
                return ReloadReceipt(
                    ok=False,
                    code=ErrorCode.RELOAD_ROLLED_BACK.value,
                    message=f"加载新版本失败，旧实例保持运行：{exc}",
                    plugin_id=plugin_id,
                    state_migration_warning=export_warning,
                    old_instance_token=old_token,
                    new_instance_token=old_token,
                    rolled_back=True,
                )
            new_manifest = target_manifest
            new_directory = target_dir
            new_origin = target_manifest.origin or old.origin
        else:
            return ReloadReceipt(
                ok=False,
                code=ErrorCode.RELOAD_ROLLED_BACK.value,
                message="没有可加载的新版本来源，旧实例保持运行。",
                plugin_id=plugin_id,
                old_instance_token=old_token,
                new_instance_token=old_token,
                rolled_back=True,
            )

        trial = old.is_trial if is_trial is None else is_trial
        if trial:
            new_origin = PluginOrigin.TRIAL
        # 停用旧实例，封口旧回调并释放旧注册。
        old.deactivate(reason="replaced")
        try:
            new_instance = self.activate_plugin_object(
                new_plugin_obj,
                plugin_id=plugin_id,
                version=new_manifest.version if new_manifest is not None else old.version,
                origin=new_origin,
                is_trial=trial,
                data_dir=old.data_dir,
                manifest=new_manifest,
                directory=new_directory,
                module_prefixes=new_prefixes,
            )
        except Exception as exc:
            # 新版本激活失败：回退重建上一版。
            rollback_ok = False
            rollback_token = ""
            rebuilt = self._rebuild_previous_plugin(old)
            if rebuilt is not None:
                plugin_obj, prefixes, roll_manifest, roll_dir, roll_origin = rebuilt
                try:
                    restored_instance = self.activate_plugin_object(
                        plugin_obj,
                        plugin_id=plugin_id,
                        version=old.version,
                        origin=roll_origin,
                        is_trial=old.is_trial,
                        data_dir=old.data_dir,
                        manifest=roll_manifest,
                        directory=roll_dir,
                        module_prefixes=prefixes,
                    )
                    rollback_ok = True
                    rollback_token = restored_instance.instance_token
                    if roll_manifest is not None and roll_dir is not None:
                        self._sources[plugin_id] = _PluginSource(
                            manifest=roll_manifest, directory=roll_dir, origin=roll_origin, is_trial=old.is_trial
                        )
                    rollback_state_restored, _rollback_warning = self._apply_restored_state(
                        restored_instance, state
                    )
                    try:
                        self.events.publish(
                            EVENT_KERNEL_PLUGIN_RELOADED,
                            {
                                "plugin_id": plugin_id,
                                "instance_token": restored_instance.instance_token,
                                "previous_instance_token": old_token,
                                "state_restored": bool(rollback_state_restored),
                                "rolled_back": True,
                            },
                        )
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("发布插件回滚重载事件失败（plugin_id=%s）", plugin_id)
                except Exception:
                    _LOGGER.exception("回退插件 %s 的上一版本也失败", plugin_id)
            return ReloadReceipt(
                ok=False,
                code=ErrorCode.RELOAD_ROLLED_BACK.value,
                message=(
                    f"新版本激活失败，已回退到上一版本：{exc}"
                    if rollback_ok
                    else f"新版本激活失败且上一版本也未能恢复：{exc}"
                ),
                plugin_id=plugin_id,
                state_migration_warning=export_warning,
                old_instance_token=old_token,
                new_instance_token=rollback_token,
                rolled_back=rollback_ok,
            )

        state_restored, restore_warning = self._apply_restored_state(new_instance, state)
        if new_manifest is not None and new_directory is not None:
            self._sources[plugin_id] = _PluginSource(
                manifest=new_manifest, directory=new_directory, origin=new_origin, is_trial=trial
            )
        warnings = "；".join(item for item in (export_warning, restore_warning) if item)
        try:
            self.events.publish(
                EVENT_KERNEL_PLUGIN_RELOADED,
                {
                    "plugin_id": plugin_id,
                    "instance_token": new_instance.instance_token,
                    "previous_instance_token": old_token,
                    "state_restored": bool(state_restored),
                },
            )
        except Exception:  # noqa: BLE001 - 订阅者异常不得破坏重载结果
            _LOGGER.exception("发布插件重载事件失败（plugin_id=%s）", plugin_id)
        return ReloadReceipt(
            ok=True,
            code=ErrorCode.OK.value,
            message="热重载完成。",
            plugin_id=plugin_id,
            state_restored=state_restored,
            state_migration_warning=warnings,
            old_instance_token=old_token,
            new_instance_token=new_instance.instance_token,
            rolled_back=False,
        )

    # ------------------------------------------------------------------ 核心提供者状态与回退
    def core_service_status(self) -> List[Dict[str, Any]]:
        """供设置页「核心服务提供者」展示的当前状态快照。"""
        policy = self._ensure_policy()
        statuses: List[Dict[str, Any]] = []
        required_ids = set()
        if self._discovered is not None and self._discovered.product_manifest is not None:
            required_ids = set(self._discovered.product_manifest.required_core_services)
        manifests = self._catalog_manifests()
        for service_id, default_provider in policy.defaults.items():
            active_provider = self.services.owner_of(service_id) or ""
            impl = self.services.lookup(service_id)
            healthy: Optional[bool] = None
            if impl is not None:
                try:
                    check = getattr(impl, "health_check", None)
                    with caller_scope("kernel"):
                        healthy = bool(check()) if callable(check) else True
                except Exception:
                    healthy = False
            quarantined = bool(
                active_provider and self.recovery.is_quarantined(service_id, active_provider)
            ) if active_provider else False
            selected = policy.effective_provider(service_id)
            if self.recovery.is_quarantined(service_id, selected):
                quarantined = True
            candidates = list(provider_policy_module.list_core_provider_candidates(manifests.values(), service_id))
            quarantined_candidates: List[Dict[str, str]] = []
            for candidate in candidates:
                if not self.recovery.is_quarantined(service_id, candidate):
                    continue
                entry = self.recovery.quarantine_entry(service_id, candidate)
                quarantined_candidates.append(
                    {
                        "plugin_id": candidate,
                        "reason": str(getattr(entry, "reason", "") or getattr(entry, "error", "") or "启动或运行期崩溃"),
                    }
                )
            statuses.append(
                {
                    "service_id": service_id,
                    "required": service_id in required_ids if required_ids else True,
                    "default_provider": default_provider,
                    "selected_provider": selected,
                    "active_provider": active_provider,
                    "active": impl is not None,
                    "healthy": healthy,
                    "quarantined": quarantined,
                    "quarantined_candidates": quarantined_candidates,
                    "overridden": policy.override_of(service_id) is not None,
                    "candidates": candidates,
                }
            )
        return statuses

    def record_provider_health_success(self, service_id: str) -> None:
        """健康自检成功后清零连续失败计数。"""
        self._health_failure_counts.pop(str(service_id), None)

    def record_provider_health_failure(
        self, service_id: str, *, error: Optional[BaseException] = None
    ) -> Optional[FallbackReceipt]:
        """记录一次健康自检失败；连续达到阈值时自动隔离并回退默认提供者。"""
        sid = str(service_id)
        count = self._health_failure_counts.get(sid, 0) + 1
        threshold = max(1, int(getattr(self, "health_failure_threshold", 3)))
        if count < threshold:
            self._health_failure_counts[sid] = count
            return None
        self._health_failure_counts.pop(sid, None)
        return self.fallback_core_provider(
            sid,
            error=error,
            error_message=f"连续 {count} 次健康自检失败",
            source="health_threshold",
            reason=f"连续 {count} 次健康自检失败",
        )

    def _handle_core_fatal_error(self, service_id: str, exc: BaseException) -> bool:
        receipt = self.fallback_core_provider(
            service_id,
            error=exc,
            source="runtime_fatal",
            reason="运行期致命错误",
        )
        return bool(receipt.ok)

    def fallback_core_provider(
        self,
        service_id: str,
        *,
        error: Optional[BaseException] = None,
        error_message: str = "",
        traceback_text: str = "",
        source: str = "runtime_fatal",
        reason: str = "",
    ) -> FallbackReceipt:
        """运行期致命故障事务性回退：快照 → 隔离 → 默认激活 → 重新绑定/通知。"""
        policy = self._ensure_policy()
        sid = str(service_id)
        if sid not in policy.defaults:
            return FallbackReceipt(False, ErrorCode.INVALID_PARAMS.value, f"未知的核心服务：{service_id}", sid)
        default_pid = policy.default_provider(sid)
        entry = self.services.entry(sid)
        failing_pid = entry.owner_plugin_id if entry is not None else policy.effective_provider(sid)
        if not failing_pid or failing_pid == default_pid:
            self.recovery.add_notice(
                "error",
                f"随附默认提供者 {default_pid} 发生致命错误，无法自动回退到其他默认实现。",
                service_id=sid,
                plugin_id=default_pid,
                action_label="查看诊断",
                action_kind="view_diagnostics",
                details={"error": recovery_module.exception_summary(error) or error_message},
            )
            return FallbackReceipt(
                False,
                ErrorCode.PROVIDER_CONFLICT.value,
                "随附默认提供者发生致命错误，无法回退到自身。",
                sid,
                failing_pid,
                default_pid,
            )

        old_instance = self._active_by_id.get(failing_pid)
        state: Optional[Dict[str, Any]] = None
        state_exported = False
        if old_instance is not None and old_instance.active:
            state, _warning = self._capture_plugin_state(old_instance)
            state_exported = state is not None

        self.recovery.quarantine_provider(
            sid,
            failing_pid,
            source=source,
            reason=reason,
            error=error,
            error_message=error_message,
            traceback_text=traceback_text,
        )
        policy.reset_after_failure(sid, failing_pid)
        if old_instance is not None and old_instance.active:
            old_instance.deactivate(reason="crashed")

        # 激活随附默认提供者（全新实例）。
        default_instance = self._active_by_id.get(default_pid)
        if default_instance is None or not default_instance.active:
            default_entry = self._catalog.get(default_pid)
            if default_entry is None:
                self.recovery.add_notice(
                    "error",
                    f"核心服务 {sid} 的故障提供者 {failing_pid} 已隔离，但找不到随附默认提供者 {default_pid}。",
                    service_id=sid,
                    plugin_id=failing_pid,
                    action_label="查看诊断",
                    action_kind="view_diagnostics",
                )
                return FallbackReceipt(
                    False,
                    ErrorCode.PLUGIN_NOT_LOADED.value,
                    f"找不到随附默认提供者 {default_pid}。",
                    sid,
                    failing_pid,
                    default_pid,
                    state_exported,
                )
            try:
                default_instance = self.activate_manifest(
                    default_entry.manifest,
                    default_entry.directory,
                    origin=default_entry.origin,
                )
            except Exception as exc:  # noqa: BLE001
                self.recovery.add_notice(
                    "error",
                    f"核心服务 {sid} 回退默认提供者 {default_pid} 时激活失败：{exc}",
                    service_id=sid,
                    plugin_id=default_pid,
                    action_label="查看诊断",
                    action_kind="view_diagnostics",
                    details={"error": recovery_module.exception_summary(exc)},
                )
                return FallbackReceipt(
                    False,
                    ErrorCode.ACTIVATION_FAILED.value,
                    f"默认提供者 {default_pid} 激活失败：{exc}",
                    sid,
                    failing_pid,
                    default_pid,
                    state_exported,
                )
        state_restored, _restore_warning = self._apply_restored_state(default_instance, state)
        if not self.services.has(sid):
            return FallbackReceipt(
                False,
                ErrorCode.ACTIVATION_FAILED.value,
                f"默认提供者 {default_pid} 未注册核心服务 {sid}。",
                sid,
                failing_pid,
                default_pid,
                state_exported,
                state_restored,
            )
        fallback_message = f"核心服务 {sid} 的提供者 {failing_pid} 发生致命错误，已自动隔离并回退到随附默认提供者 {default_pid}。"
        self.recovery.add_notice(
            "warning",
            fallback_message,
            service_id=sid,
            plugin_id=failing_pid,
            action_label="查看诊断",
            action_kind="view_diagnostics",
            details={
                "error": recovery_module.exception_summary(error) or error_message,
                "fallback_plugin_id": default_pid,
                "reenable_plugin_id": failing_pid,
            },
        )
        self._notify_shell_recovery_notice("已自动回退默认提供者", fallback_message)
        return FallbackReceipt(
            True,
            ErrorCode.OK.value,
            f"已回退到默认提供者 {default_pid}。",
            sid,
            failing_pid,
            default_pid,
            state_exported,
            state_restored,
        )

    # ------------------------------------------------------------------ 启动
    def _declares_core_provider(self, manifest: PluginManifestV2, service_id: str) -> bool:
        for decl in manifest.provides_services:
            if (
                decl.service_id == service_id
                and decl.role is ServiceRole.CORE_PROVIDER
                and compat_module.version_declaration_accepts(decl.version, "2.0")
            ):
                return True
        return False

    def disable_all_external_plugins(self) -> int:
        """停用存储根中全部已启用外部插件（安全恢复窗口一键自救用）。"""
        disabled = 0
        try:
            entries = self.plugin_store.list_installed()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("安全恢复读取已安装插件列表失败")
            return 0
        for entry in entries:
            if not entry.enabled:
                continue
            try:
                self.plugin_store.set_enabled(entry.plugin_id, False)
                disabled += 1
            except Exception:  # noqa: BLE001
                _LOGGER.exception("停用外部插件 %s 失败", entry.plugin_id)
        return disabled

    def _disable_crashed_external_plugin(self, plugin_id: str, reason: str) -> None:
        """上次启动遗留哨兵命中外部插件时，自动持久化停用避免二次启动崩死循环。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        try:
            state = self.plugin_store.read_state()
            entry = state.entries.get(pid)
            if entry is not None and entry.enabled:
                self.plugin_store.set_enabled(pid, False)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("自动停用故障外部插件 %s 失败", pid)
        try:
            self.plugin_manager().note_error(pid, reason)
        except Exception:  # noqa: BLE001
            pass

    def boot(
        self,
        *,
        discovered: Optional[discovery_module.DiscoveryResult] = None,
        defer_sentinel_clear: bool = False,
    ) -> BootReceipt:
        """引导内核：遗留哨兵处理 → 静态发现 → 分阶段 DAG 激活 → 健康自检与回退。"""
        if discovered is None:
            discovered = discovery_module.discover_all(
                product_manifest_path=self.product_manifest_path,
                builtin_root=self.builtin_root,
                external_roots=self.external_plugin_roots if self.load_external_plugins else (),
                app_version=self.app_version,
            )
        if not self.load_external_plugins:
            store_plugins: Tuple[discovery_module.DiscoveredPlugin, ...] = ()
            store_issues: Tuple[discovery_module.DiscoveryIssue, ...] = ()
            bundled_only = tuple(
                item for item in discovered.plugins
                if item.origin is PluginOrigin.BUNDLED or item.plugin_id.startswith("builtin.")
            )
            discovered = discovery_module.DiscoveryResult(
                plugins=bundled_only,
                issues=discovered.issues,
                skipped=discovered.skipped,
                product_manifest=discovered.product_manifest,
            )
        else:
            try:
                store_plugins, store_issues = self.plugin_manager().discover_installed(enabled_only=True)
            except Exception as exc:  # noqa: BLE001 - 存储异常不阻塞随附插件启动
                store_plugins = ()
                store_issues = (
                    discovery_module.DiscoveryIssue(
                        source="store",
                        plugin_id="",
                        code=ErrorCode.INVALID_PARAMS.value,
                        message=f"读取插件存储失败：{exc}",
                        directory=str(self.plugin_store.root),
                    ),
                )
        if store_plugins or store_issues:
            existing_ids = {item.plugin_id for item in discovered.plugins}
            merged_plugins = list(discovered.plugins)
            merged_issues = list(discovered.issues)
            merged_issues.extend(store_issues)
            for item in store_plugins:
                if item.plugin_id in existing_ids:
                    merged_issues.append(
                        discovery_module.DiscoveryIssue(
                            source="store",
                            plugin_id=item.plugin_id,
                            code=ErrorCode.FILE_EXISTS.value,
                            message=f"插件 {item.plugin_id} 与随附或其他外部插件重复，已跳过存储根版本。",
                            directory=str(item.directory),
                        )
                    )
                    continue
                existing_ids.add(item.plugin_id)
                merged_plugins.append(item)
            discovered = discovery_module.DiscoveryResult(
                plugins=tuple(merged_plugins),
                issues=tuple(merged_issues),
                skipped=discovered.skipped,
                product_manifest=discovered.product_manifest,
            )
        self._discovered = discovered
        issues = list(discovered.issues)
        product = discovered.product_manifest
        if product is None:
            self.recovery.add_notice(
                "error",
                "随附插件清单缺失或损坏，内核以最小安全恢复模式启动。",
                action_label="重置",
                action_kind="reset_providers",
            )
            self._boot_receipt = BootReceipt(
                ok=False,
                healthy=False,
                safe_mode=True,
                code=ErrorCode.MANIFEST_INVALID.value,
                message="随附插件清单缺失或损坏，内核以最小安全恢复模式启动。",
                notices=tuple(self.recovery.notices()),
                issues=tuple(issues),
            )
            return self._boot_receipt

        defaults = product.defaults
        policy = self.configure_policy(defaults)
        self._register_kernel_services()
        if policy.last_error:
            self.recovery.add_notice("warning", policy.last_error)

        # 1. 遗留启动哨兵：上次非默认核心提供者或外部插件在健康态前原生硬崩溃。
        leftover = self.recovery.consume_boot_sentinel()
        quarantined: List[Tuple[str, str]] = []
        excluded_ids: set = set()
        if leftover.error:
            self.recovery.add_notice("warning", leftover.error)
        for sid, pid in leftover.entries:
            if sid not in defaults:
                continue
            self.recovery.quarantine_provider(
                sid,
                pid,
                source="boot_sentinel",
                reason="上次启动写入哨兵后未进入健康态，判定为原生硬崩溃",
                error_message="上次启动未正常完成",
            )
            policy.reset_after_failure(sid, pid)
            quarantined.append((sid, pid))
            self.recovery.add_notice(
                "warning",
                f"上次启动时核心服务 {sid} 的提供者 {pid} 未正常完成启动，已自动隔离并回退到随附默认提供者。",
                service_id=sid,
                plugin_id=pid,
                action_label="查看诊断",
                action_kind="view_diagnostics",
                details={"source": "boot_sentinel"},
            )
        for ext_pid in leftover.external_plugins:
            if ext_pid.startswith("builtin."):
                continue
            excluded_ids.add(ext_pid)
            self._disable_crashed_external_plugin(
                ext_pid,
                "上次启动期间发生异常崩溃，已自动停用。",
            )
            self.recovery.quarantine_provider(
                "external.plugin",
                ext_pid,
                source="boot_sentinel",
                reason="上次启动加载该外部插件后未进入健康态，已自动停用",
                error_message="上次启动未正常完成",
            )
            quarantined.append(("external.plugin", ext_pid))
            self.recovery.add_notice(
                "warning",
                f"检测到上次启动异常中断，已自动停用外部插件 {ext_pid} 以确保主程序正常打开。可在「设置 → 插件管理」排查后重新启用。",
                service_id="external.plugin",
                plugin_id=ext_pid,
                action_label="查看诊断",
                action_kind="view_diagnostics",
                details={"source": "boot_sentinel"},
            )

        # 2. 填充目录。
        self._catalog = discovered.by_id()
        for plugin_id, item in self._catalog.items():
            self._sources.setdefault(
                plugin_id,
                _PluginSource(manifest=item.manifest, directory=item.directory, origin=item.origin),
            )

        errors: List[str] = []
        activated_ids: List[str] = []
        plan_code = ""
        pending_non_default: List[Tuple[str, str]] = []
        external_sentinel_ids: List[str] = []
        critical_errors: List[str] = []
        pending_core: List[str] = []
        unhealthy_core: List[str] = []
        missing_core: List[str] = []

        def _is_phase1(pid: str, item: discovery_module.DiscoveredPlugin, chosen_map: Mapping[str, str]) -> bool:
            if item.origin is PluginOrigin.BUNDLED or pid.startswith("builtin."):
                return True
            if pid in chosen_map.values():
                return True
            return False

        try:
            # 阶段一：随附插件与当前选中的核心提供者（确保主程序先稳定就绪）。
            for _attempt in range(6):
                policy = self._ensure_policy()
                chosen = policy.effective_providers()
                # 覆盖项指向的提供者若不存在/未声明该核心服务，直接回退默认。
                restart = False
                for sid, pid in list(chosen.items()):
                    default = policy.default_provider(sid)
                    if pid == default:
                        continue
                    disc = self._catalog.get(pid)
                    if disc is None or not self._declares_core_provider(disc.manifest, sid):
                        policy.reset_after_failure(sid, pid)
                        self.recovery.add_notice(
                            "warning",
                            f"所选核心服务 {sid} 的提供者 {pid} 不可用，已回退到随附默认提供者 {default}。",
                            service_id=sid,
                            plugin_id=pid,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                        restart = True
                if restart:
                    continue

                phase1_catalog = {
                    pid: item.manifest
                    for pid, item in self._catalog.items()
                    if pid not in excluded_ids and _is_phase1(pid, item, chosen)
                }
                active_manifests = select_active_manifests(
                    phase1_catalog,
                    chosen_core_providers=chosen,
                )
                plan = resolve_activation_order(active_manifests, chosen_core_providers=chosen)
                if not plan.ok:
                    plan_code = plan.code
                    errors.append(plan.message)
                    new_blame = [pid for pid in plan.blame if pid not in excluded_ids]
                    if new_blame:
                        for pid in new_blame:
                            excluded_ids.add(pid)
                        self.recovery.add_notice(
                            "warning",
                            f"插件依赖规划失败，已跳过相关插件继续启动：{plan.message}",
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                        continue
                    break

                todo = [
                    pid for pid in plan.order
                    if pid not in self._active_by_id and pid not in excluded_ids
                ]
                if not todo:
                    break

                retry_loop = False
                for pid in todo:
                    disc = self._catalog[pid]
                    non_default_sids = [
                        decl.service_id
                        for decl in disc.manifest.provides_services
                        if decl.role is ServiceRole.CORE_PROVIDER
                        and decl.service_id in chosen
                        and chosen[decl.service_id] == pid
                        and policy.default_provider(decl.service_id) != pid
                    ]
                    if non_default_sids:
                        for sid in non_default_sids:
                            if (sid, pid) not in pending_non_default:
                                pending_non_default.append((sid, pid))
                        self.recovery.write_boot_sentinel(
                            pending_non_default, external_plugins=external_sentinel_ids
                        )
                    try:
                        self.activate_manifest(disc.manifest, disc.directory, origin=disc.origin)
                    except KeyboardInterrupt:
                        raise
                    except BaseException as exc:  # noqa: BLE001
                        if non_default_sids:
                            for sid in non_default_sids:
                                self.recovery.quarantine_provider(
                                    sid,
                                    pid,
                                    source="startup_exception",
                                    reason="启动激活抛出异常",
                                    error=exc,
                                )
                                policy.reset_after_failure(sid, pid)
                                if (sid, pid) not in quarantined:
                                    quarantined.append((sid, pid))
                                self.recovery.add_notice(
                                    "warning",
                                    f"核心服务 {sid} 的提供者 {pid} 启动失败，已自动隔离并回退到随附默认提供者。",
                                    service_id=sid,
                                    plugin_id=pid,
                                    action_label="查看诊断",
                                    action_kind="view_diagnostics",
                                    details={"error": recovery_module.exception_summary(exc)},
                                )
                                pending_non_default = [
                                    item for item in pending_non_default if item != (sid, pid)
                                ]
                            self.recovery.write_boot_sentinel(
                                pending_non_default, external_plugins=external_sentinel_ids
                            )
                            retry_loop = True
                            break
                        excluded_ids.add(pid)
                        message = f"插件 {pid} 激活失败：{exc}"
                        errors.append(message)
                        try:
                            self.plugin_manager().note_error(pid, str(exc))
                        except Exception:  # noqa: BLE001 - 错误摘要记录不得影响启动流程
                            _LOGGER.exception("记录插件 %s 启动错误失败", pid)
                        is_default_core = any(
                            decl.role is ServiceRole.CORE_PROVIDER
                            and decl.service_id in defaults
                            and policy.default_provider(decl.service_id) == pid
                            for decl in disc.manifest.provides_services
                        )
                        if is_default_core:
                            critical_errors.append(message)
                        self.recovery.add_notice(
                            "error" if is_default_core else "warning",
                            f"插件 {pid} 启动激活失败：{exc}",
                            plugin_id=pid,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                        retry_loop = True
                        break
                    else:
                        activated_ids.append(pid)
                        try:
                            self.plugin_manager().clear_error(pid)
                        except Exception:  # noqa: BLE001
                            pass

                if retry_loop:
                    continue

                # 健康自检阶段：非默认提供者不健康 → 隔离并回退默认。
                health_restart = False
                check_services = [item.service_id for item in product.core_services] or list(ALL_CORE_SERVICES)
                for sid in check_services:
                    impl = self.services.lookup(sid)
                    owner = self.services.owner_of(sid) or ""
                    default_pid = policy.default_provider(sid)
                    if impl is None:
                        continue
                    try:
                        check = getattr(impl, "health_check", None)
                        with caller_scope("kernel"):
                            healthy = bool(check()) if callable(check) else True
                    except Exception as exc:  # noqa: BLE001
                        healthy = False
                        failure_exc: Optional[BaseException] = exc
                    else:
                        failure_exc = None if healthy else LifecycleError(
                            ErrorCode.ACTIVATION_FAILED, f"核心服务 {sid} 启动健康自检返回 False。"
                        )
                    if healthy:
                        continue
                    if owner and owner != default_pid:
                        self.recovery.quarantine_provider(
                            sid,
                            owner,
                            source="startup_health",
                            reason="启动健康自检失败",
                            error=failure_exc,
                        )
                        policy.reset_after_failure(sid, owner)
                        if (sid, owner) not in quarantined:
                            quarantined.append((sid, owner))
                        inst = self._active_by_id.get(owner)
                        if inst is not None and inst.active:
                            inst.deactivate(reason="crashed")
                        pending_non_default = [item for item in pending_non_default if item != (sid, owner)]
                        self.recovery.add_notice(
                            "warning",
                            f"核心服务 {sid} 的提供者 {owner} 启动健康自检失败，已自动隔离并回退到随附默认提供者 {default_pid}。",
                            service_id=sid,
                            plugin_id=owner,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                        health_restart = True
                    else:
                        if self.recovery.is_quarantined(sid, owner) and owner and owner != default_pid:
                            health_restart = True
                            continue
                        unhealthy_core.append(sid)
                        critical_errors.append(f"核心服务 {sid} 健康自检失败。")
                        self.recovery.add_notice(
                            "error",
                            f"核心服务 {sid} 的提供者启动健康自检失败。",
                            service_id=sid,
                            plugin_id=owner,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                if health_restart:
                    self.recovery.write_boot_sentinel(
                        pending_non_default, external_plugins=external_sentinel_ids
                    )
                    continue
                break

            # 阶段二：逐个激活外部插件（失败绝不消耗阶段一重试额度或拖垮后续插件）。
            if self.load_external_plugins:
                policy = self._ensure_policy()
                chosen = policy.effective_providers()
                ext_excluded: set = set(excluded_ids)
                ext_order: List[str] = []
                # 解析外部插件 DAG（以已激活服务作为 extra），最多剔除坏依赖直到收敛。
                for _ext_pass in range(max(1, len(self._catalog) + 1)):
                    ext_manifests = {
                        pid: item.manifest
                        for pid, item in self._catalog.items()
                        if pid not in ext_excluded
                        and pid not in self._active_by_id
                        and not _is_phase1(pid, item, chosen)
                    }
                    if not ext_manifests:
                        break
                    ext_selected = select_active_manifests(ext_manifests, chosen_core_providers=chosen)
                    ext_plan = resolve_activation_order(
                        ext_selected,
                        chosen_core_providers=chosen,
                        available_services_extra=self.services.service_ids(),
                    )
                    if ext_plan.ok:
                        ext_order = list(ext_plan.order)
                        break
                    plan_code = plan_code or ext_plan.code
                    errors.append(ext_plan.message)
                    new_blame = [pid for pid in ext_plan.blame if pid not in ext_excluded]
                    if not new_blame:
                        break
                    for pid in new_blame:
                        ext_excluded.add(pid)
                        self.recovery.add_notice(
                            "warning",
                            f"外部插件 {pid} 依赖冲突或缺失，已跳过：{ext_plan.message}",
                            plugin_id=pid,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )

                for pid in ext_order:
                    if pid in self._active_by_id or pid in excluded_ids or pid in ext_excluded:
                        continue
                    disc = self._catalog.get(pid)
                    if disc is None:
                        continue
                    if pid not in external_sentinel_ids:
                        external_sentinel_ids.append(pid)
                    self.recovery.write_boot_sentinel(
                        pending_non_default, external_plugins=external_sentinel_ids
                    )
                    try:
                        self.activate_manifest(disc.manifest, disc.directory, origin=disc.origin)
                    except KeyboardInterrupt:
                        raise
                    except BaseException as exc:  # noqa: BLE001 - 外部插件任何异常/sys.exit均不得杀进程
                        excluded_ids.add(pid)
                        external_sentinel_ids = [item for item in external_sentinel_ids if item != pid]
                        self.recovery.write_boot_sentinel(
                            pending_non_default, external_plugins=external_sentinel_ids
                        )
                        message = f"外部插件 {pid} 激活失败：{exc}"
                        errors.append(message)
                        try:
                            self.plugin_manager().note_error(pid, str(exc))
                        except Exception:  # noqa: BLE001
                            _LOGGER.exception("记录插件 %s 启动错误失败", pid)
                        self.recovery.add_notice(
                            "warning",
                            f"外部插件 {pid} 启动激活失败，已跳过：{exc}",
                            plugin_id=pid,
                            action_label="查看诊断",
                            action_kind="view_diagnostics",
                        )
                    else:
                        activated_ids.append(pid)
                        try:
                            self.plugin_manager().clear_error(pid)
                        except Exception:  # noqa: BLE001
                            pass
        except KeyboardInterrupt:
            raise
        except BaseException as exc:  # noqa: BLE001 - 引导阶段绝不裸崩
            critical_errors.append(f"内核引导异常：{exc}")
            _LOGGER.exception("内核引导异常")

        # 3. 汇总核心服务缺失/挂起状态。
        policy = self._ensure_policy()
        check_services = [item.service_id for item in product.core_services] or list(ALL_CORE_SERVICES)
        for sid in check_services:
            if self.services.lookup(sid) is None:
                selected = policy.effective_provider(sid)
                disc = self._catalog.get(selected)
                if disc is None:
                    missing_core.append(sid)
                    pending_core.append(sid)
                elif selected in excluded_ids:
                    pending_core.append(sid)
                else:
                    pending_core.append(sid)

        required_ids = set(product.required_core_services) if product.core_services else set()
        missing_or_pending_required = [
            sid for sid in check_services
            if sid in required_ids and self.services.lookup(sid) is None
        ]
        if missing_or_pending_required and not critical_errors:
            critical_errors.append(
                f"缺少必需核心服务：{'、'.join(missing_or_pending_required)}。"
            )
        safe_mode = bool(critical_errors) or bool(missing_or_pending_required)
        healthy_required = not critical_errors and not missing_or_pending_required and not unhealthy_core
        # 严格健康口径：全部核心服务都存在且健康（含可选服务）。
        strict_healthy = (
            not critical_errors
            and not unhealthy_core
            and all(
                self.services.lookup(sid) is not None
                for sid in check_services
            )
        )
        if safe_mode:
            self.recovery.add_notice(
                "error",
                "内核启动遇到关键故障，已进入最小安全恢复模式。",
                action_label="重置",
                action_kind="reset_providers",
            )
        elif not defer_sentinel_clear:
            # 正常启动完成（非延迟清除模式）：清除哨兵，避免下次误判。
            self.recovery.clear_boot_sentinel()
        self._booted = True
        receipt = BootReceipt(
            ok=not safe_mode,
            healthy=bool(healthy_required),
            safe_mode=safe_mode,
            code=ErrorCode.OK.value if not safe_mode else ErrorCode.ACTIVATION_FAILED.value,
            message="启动完成。" if not safe_mode else "；".join(critical_errors[:3]),
            activated=tuple(activated_ids),
            quarantined=tuple(quarantined),
            notices=tuple(self.recovery.notices()),
            missing_core=tuple(missing_core),
            pending_core=tuple(dict.fromkeys(pending_core)),
            unhealthy_core=tuple(unhealthy_core),
            issues=tuple(issues),
            plan_code=plan_code,
            errors=tuple(errors) + tuple(critical_errors),
        )
        self._boot_receipt = receipt
        return receipt

    @property
    def boot_receipt(self) -> Optional[BootReceipt]:
        return self._boot_receipt


__all__ = [
    "BootReceipt",
    "BatchActivationResult",
    "FallbackReceipt",
    "KernelRuntime",
    "KernelSettingsStore",
    "LifecycleError",
    "PlanResult",
    "PluginInstance",
    "ReloadReceipt",
    "load_plugin_object",
    "resolve_activation_order",
    "select_active_manifests",
]
