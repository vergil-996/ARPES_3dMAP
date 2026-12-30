# -*- coding: utf-8 -*-
"""内核注册表：ServiceRegistry、ExtensionPointRegistry、EventBus 与封口服务代理。

所有跨插件协作只经这三张注册表；插件不持有其他插件的内部对象。核心服务代理在
运行期捕获 ``CoreServiceFatalError`` 后交由内核回调执行事务性回退，并按服务 ID
动态解析最新提供者，从而使消费者无需手工重新绑定。
"""
from __future__ import annotations

import contextlib
import inspect
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from bandscope.contracts.errors import (
    BandScopeError,
    ContributionNotFoundError,
    CoreServiceFatalError,
    ErrorCode,
    ExtensionPointNotFoundError,
    NotAuthorizedError,
    StalePluginInstanceError,
    VersionIncompatibleError,
)
from bandscope.contracts.plugin import (
    Disposable,
    ExtensionContributionDescriptor,
    ExtensionInvocationContext,
    ExtensionPointDescriptor,
    validate_contribution_id,
    validate_extension_point_id,
)
from bandscope.contracts.services import OFFICIAL_EXTENSION_POINT_OWNERS
from bandscope.kernel import compat as compat_module
from bandscope.kernel.caller import caller_scope

_LOGGER = logging.getLogger("bandscope.kernel.registry")


class RegistryError(Exception):
    """注册表内部错误基类（带稳定错误码）。"""

    def __init__(self, code: ErrorCode, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = dict(details or {})


class ServiceRegistryError(RegistryError):
    """服务注册/查找错误。"""


@dataclass(frozen=True)
class ServiceEntry:
    service_id: str
    impl: Any
    version: str
    owner_plugin_id: str
    owner_token: str
    role: str = "extension"


@dataclass(frozen=True)
class ContributionRecord:
    extension_point: str
    item: Any
    owner_plugin_id: str
    owner_token: str


@dataclass(frozen=True)
class SubscriberRecord:
    topic: str
    handler: Callable[..., None]
    owner_plugin_id: str
    owner_token: str


class ServiceRegistry:
    """服务注册表：同一 service_id 只允许一个当前提供者。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._entries: Dict[str, ServiceEntry] = {}
        self._authorizers: Dict[str, Callable[..., Any]] = {}
        self._fatal_handler: Optional[Callable[[str, BaseException], bool]] = None

    def set_call_authorizer(self, service_id: str, authorizer: Optional[Callable[..., Any]]) -> None:
        """注册按调用方实例鉴权的服务调用授权器；返回 None 表示清除。"""
        with self._lock:
            if authorizer is None:
                self._authorizers.pop(str(service_id), None)
            else:
                self._authorizers[str(service_id)] = authorizer

    def authorize_call(
        self,
        service_id: str,
        caller: Any,
        name: str,
        args: Tuple[Any, ...],
        kwargs: Mapping[str, Any],
    ) -> Tuple[bool, Any]:
        with self._lock:
            authorizer = self._authorizers.get(str(service_id))
        if authorizer is None:
            return True, None
        result = authorizer(caller, name, args, dict(kwargs or {}))
        if isinstance(result, tuple) and len(result) == 2 and isinstance(result[0], bool):
            return result[0], result[1]
        return bool(result), None

    def set_fatal_handler(self, handler: Optional[Callable[[str, BaseException], bool]]) -> None:
        """注册运行期致命错误回调：返回 True 表示已回退可重试。"""
        with self._lock:
            self._fatal_handler = handler

    @property
    def fatal_handler(self) -> Optional[Callable[[str, BaseException], bool]]:
        return self._fatal_handler

    def register(
        self,
        service_id: str,
        impl: Any,
        *,
        version: str = "",
        owner_plugin_id: str = "",
        owner_token: str = "",
        role: str = "extension",
    ) -> Disposable:
        if not isinstance(service_id, str) or not service_id.strip():
            raise ServiceRegistryError(ErrorCode.INVALID_PARAMS, "service_id 必须是非空字符串。")
        with self._lock:
            if service_id in self._entries:
                existing = self._entries[service_id]
                raise ServiceRegistryError(
                    ErrorCode.PROVIDER_CONFLICT,
                    f"服务 {service_id} 已被 {existing.owner_plugin_id or '未知插件'} 注册。",
                    details={"service_id": service_id, "owner_plugin_id": existing.owner_plugin_id},
                )
            entry = ServiceEntry(
                service_id=service_id,
                impl=impl,
                version=str(version or ""),
                owner_plugin_id=str(owner_plugin_id or ""),
                owner_token=str(owner_token or ""),
                role=str(role or "extension"),
            )
            self._entries[service_id] = entry

        def release() -> None:
            self.unregister(service_id, owner_token=owner_token)

        return Disposable(release, label=f"service:{service_id}")

    def unregister(self, service_id: str, *, owner_token: Optional[str] = None, force: bool = False) -> bool:
        with self._lock:
            entry = self._entries.get(service_id)
            if entry is None:
                return False
            if not force and owner_token is not None and entry.owner_token != owner_token:
                return False
            del self._entries[service_id]
            self._authorizers.pop(service_id, None)
            return True

    def unregister_owner(self, owner_token: str) -> int:
        if not owner_token:
            return 0
        removed = 0
        with self._lock:
            for service_id in [key for key, entry in self._entries.items() if entry.owner_token == owner_token]:
                del self._entries[service_id]
                removed += 1
        return removed

    def lookup(self, service_id: str) -> Any:
        with self._lock:
            entry = self._entries.get(service_id)
            return entry.impl if entry is not None else None

    def entry(self, service_id: str) -> Optional[ServiceEntry]:
        with self._lock:
            return self._entries.get(service_id)

    def owner_of(self, service_id: str) -> Optional[str]:
        entry = self.entry(service_id)
        return entry.owner_plugin_id if entry is not None else None

    def has(self, service_id: str) -> bool:
        with self._lock:
            return service_id in self._entries

    def service_ids(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._entries))

    def entries(self) -> Tuple[ServiceEntry, ...]:
        with self._lock:
            return tuple(self._entries[key] for key in sorted(self._entries))

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._authorizers.clear()


class ExtensionPointRegistry:
    """扩展点注册表：按注册顺序保存贡献项，支持按所属实例精确撤销。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._records: Dict[str, List[ContributionRecord]] = {}

    def add(
        self,
        extension_point: str,
        item: Any,
        *,
        owner_plugin_id: str = "",
        owner_token: str = "",
    ) -> Disposable:
        if not isinstance(extension_point, str) or not extension_point.strip():
            raise RegistryError(ErrorCode.INVALID_PARAMS, "extension_point 必须是非空字符串。")
        record = ContributionRecord(
            extension_point=extension_point,
            item=item,
            owner_plugin_id=str(owner_plugin_id or ""),
            owner_token=str(owner_token or ""),
        )
        with self._lock:
            self._records.setdefault(extension_point, []).append(record)

        def release() -> None:
            self.remove(extension_point, item, owner_token=owner_token)

        return Disposable(release, label=f"contribute:{extension_point}")

    def remove(self, extension_point: str, item: Any, *, owner_token: Optional[str] = None) -> bool:
        with self._lock:
            items = self._records.get(extension_point)
            if not items:
                return False
            for index, record in enumerate(items):
                if record.item is item and (owner_token is None or record.owner_token == owner_token):
                    del items[index]
                    if not items:
                        self._records.pop(extension_point, None)
                    return True
            return False

    def clear_owner(self, owner_token: str) -> int:
        if not owner_token:
            return 0
        removed = 0
        with self._lock:
            for point in list(self._records):
                items = self._records[point]
                kept = [record for record in items if record.owner_token != owner_token]
                removed += len(items) - len(kept)
                if kept:
                    self._records[point] = kept
                else:
                    self._records.pop(point, None)
        return removed

    def contributions(self, extension_point: str) -> Tuple[Any, ...]:
        with self._lock:
            return tuple(record.item for record in self._records.get(extension_point, ()))

    def records(self, extension_point: str) -> Tuple[ContributionRecord, ...]:
        with self._lock:
            return tuple(self._records.get(extension_point, ()))

    def all_records(self) -> Tuple[ContributionRecord, ...]:
        with self._lock:
            result: List[ContributionRecord] = []
            for point in sorted(self._records):
                result.extend(self._records[point])
            return tuple(result)

    def clear(self) -> None:
        with self._lock:
            self._records.clear()

    def points(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._records))


# --------------------------------------------------------------------------- 受控扩展点目录


@dataclass
class _ManagedPointRecord:
    point_id: str
    version: str
    owner_plugin_id: str
    owner_token: str
    description: str
    input_schema: Dict[str, Any]
    output_schema: Dict[str, Any]
    input_validator: Optional[Callable[[Any], Any]]
    output_validator: Optional[Callable[[Any], Any]]
    owner_active: Callable[[], bool]


@dataclass
class _ManagedContributionRecord:
    point_id: str
    contribution_id: str
    handler: Callable[..., Any]
    version: str
    accepts: str
    entry: str
    param_version: str
    display_name: str
    description: str
    applicable_dims: Tuple[str, ...]
    metadata: Dict[str, Any]
    owner_plugin_id: str
    owner_token: str
    owner_version: str
    owner_active: Callable[[], bool]


@dataclass(frozen=True)
class _ExtensionSubscriberRecord:
    point_id: str
    handler: Callable[[Mapping[str, Any]], None]
    owner_plugin_id: str
    owner_token: str


def _invoke_contribution_handler(
    handler: Callable[..., Any],
    request: Any,
    inv_ctx: ExtensionInvocationContext,
    extra_kwargs: Mapping[str, Any],
) -> Any:
    """以兼容签名调用受控贡献处理器，不向外部泄露其他插件的管理上下文。"""
    try:
        sig = inspect.signature(handler)
    except (TypeError, ValueError):
        return handler(request, cancel=inv_ctx.cancel, progress=inv_ctx.progress, **dict(extra_kwargs))

    params = list(sig.parameters.values())
    has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params)
    kw_names = {
        p.name
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    }
    pos_params = [
        p
        for p in params
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    call_kwargs: Dict[str, Any] = {}
    if has_var_kw:
        call_kwargs.update(extra_kwargs)
        if "cancel" in kw_names or "cancel" not in extra_kwargs:
            call_kwargs.setdefault("cancel", inv_ctx.cancel)
        if "progress" in kw_names or "progress" not in extra_kwargs:
            call_kwargs.setdefault("progress", inv_ctx.progress)
        if "context" in kw_names:
            call_kwargs.setdefault("context", inv_ctx)
        if "ctx" in kw_names:
            call_kwargs.setdefault("ctx", inv_ctx)
    else:
        for k, v in extra_kwargs.items():
            if k in kw_names:
                call_kwargs[k] = v
        if "cancel" in kw_names:
            call_kwargs.setdefault("cancel", inv_ctx.cancel)
        if "progress" in kw_names:
            call_kwargs.setdefault("progress", inv_ctx.progress)
        if "context" in kw_names:
            call_kwargs.setdefault("context", inv_ctx)
        if "ctx" in kw_names:
            call_kwargs.setdefault("ctx", inv_ctx)

    if len(pos_params) == 0:
        return handler(**call_kwargs)
    if len(pos_params) == 1:
        first_name = pos_params[0].name
        if first_name in call_kwargs:
            return handler(**call_kwargs)
        return handler(request, **call_kwargs)
    # 2+ positional args: pass (request, inv_ctx) if second isn't already bound via kwargs
    second_name = pos_params[1].name
    if second_name not in call_kwargs:
        return handler(request, inv_ctx, **call_kwargs)
    return handler(request, **call_kwargs)


class ManagedExtensionCatalog:
    """受控扩展点与贡献共享目录：支持任意加载顺序、版本校验、原子发布与代次句柄。"""

    def __init__(
        self,
        *,
        on_change: Optional[Callable[[Mapping[str, Any]], None]] = None,
        logger: Optional[logging.Logger] = None,
        access: Any = None,
    ) -> None:
        self._access = access
        self._lock = threading.RLock()
        self._in_flight_cond = threading.Condition(self._lock)
        self._points: Dict[str, _ManagedPointRecord] = {}
        self._contributions: Dict[Tuple[str, str], _ManagedContributionRecord] = {}
        self._subscribers: Dict[str, List[_ExtensionSubscriberRecord]] = {}
        self._paused_plugins: Set[str] = set()
        self._in_flight: Dict[str, int] = {}
        self._batch_depth = 0
        self._pending_changes: List[Dict[str, Any]] = []
        self._on_change = on_change
        self._logger = logger or _LOGGER

    # -- 原子通知批处理 ---------------------------------------------------

    @contextlib.contextmanager
    def batch_notifications(self) -> Iterator[None]:
        """在插件激活期间缓存变更通知，成功后一次性发布；异常时丢弃。"""
        with self._lock:
            self._batch_depth += 1
        failed = False
        try:
            yield
        except BaseException:
            failed = True
            with self._lock:
                self._batch_depth = max(0, self._batch_depth - 1)
                if self._batch_depth == 0:
                    self._pending_changes.clear()
            raise
        finally:
            if not failed:
                to_emit: List[Dict[str, Any]] = []
                with self._lock:
                    self._batch_depth = max(0, self._batch_depth - 1)
                    if self._batch_depth == 0 and self._pending_changes:
                        to_emit = list(self._pending_changes)
                        self._pending_changes.clear()
                for event in to_emit:
                    self._dispatch_change(event)

    def _emit_change(self, event: Dict[str, Any]) -> None:
        with self._lock:
            if self._batch_depth > 0:
                self._pending_changes.append(event)
                return
        self._dispatch_change(event)

    def _dispatch_change(self, event: Dict[str, Any]) -> None:
        point_id = str(event.get("point_id") or "")
        with self._lock:
            targets = list(self._subscribers.get(point_id, ())) + list(self._subscribers.get("*", ()))
        for rec in targets:
            try:
                with caller_scope(rec.owner_plugin_id or None):
                    rec.handler(dict(event))
            except Exception:  # noqa: BLE001
                self._logger.exception(
                    "扩展目录订阅者处理 %s 变更时抛错（插件 %s）", point_id, rec.owner_plugin_id
                )
        if self._on_change is not None:
            try:
                self._on_change(dict(event))
            except Exception:  # noqa: BLE001
                self._logger.exception("发布扩展目录全局变更事件失败")

    # -- 暂停与在途调用排空 ------------------------------------------------

    def pause_plugin(self, plugin_id: str) -> None:
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._paused_plugins.add(pid)

    def resume_plugin(self, plugin_id: str) -> None:
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        with self._lock:
            self._paused_plugins.discard(pid)

    def is_paused(self, plugin_id: str) -> bool:
        with self._lock:
            return str(plugin_id or "") in self._paused_plugins

    def in_flight_count(self, plugin_id: str) -> int:
        with self._lock:
            return int(self._in_flight.get(str(plugin_id or ""), 0))

    def wait_for_owner_exit(self, plugin_id: str, *, timeout: float = 5.0) -> bool:
        """等待涉及指定插件的所有在途受控贡献调用退出。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return True
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._in_flight_cond:
            while self._in_flight.get(pid, 0) > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    return False
                self._in_flight_cond.wait(timeout=min(0.05, remaining))
            return True

    def _enter_in_flight(self, plugin_ids: Sequence[str]) -> Tuple[str, ...]:
        unique = tuple(sorted({str(pid) for pid in plugin_ids if str(pid)}))
        with self._in_flight_cond:
            for pid in unique:
                self._in_flight[pid] = self._in_flight.get(pid, 0) + 1
        return unique

    def _exit_in_flight(self, plugin_ids: Tuple[str, ...]) -> None:
        with self._in_flight_cond:
            for pid in plugin_ids:
                current = self._in_flight.get(pid, 0) - 1
                if current <= 0:
                    self._in_flight.pop(pid, None)
                else:
                    self._in_flight[pid] = current
            self._in_flight_cond.notify_all()

    # -- 定义扩展点与注册贡献 -----------------------------------------------

    def has_point(self, point_id: str) -> bool:
        with self._lock:
            return str(point_id) in self._points

    def define_point(
        self,
        point_id: str,
        *,
        version: str,
        owner_plugin_id: str,
        owner_token: str,
        owner_active: Callable[[], bool],
        description: str = "",
        input_validator: Optional[Callable[[Any], Any]] = None,
        output_validator: Optional[Callable[[Any], Any]] = None,
        input_schema: Optional[Mapping[str, Any]] = None,
        output_schema: Optional[Mapping[str, Any]] = None,
    ) -> Disposable:
        problems = validate_extension_point_id(
            point_id,
            owner_plugin_id=owner_plugin_id,
            official_owners=OFFICIAL_EXTENSION_POINT_OWNERS,
        )
        if problems:
            raise RegistryError(ErrorCode.INVALID_PARAMS, "；".join(problems))
        if compat_module.sortable_version(version) is None:
            raise RegistryError(ErrorCode.INVALID_PARAMS, f"扩展点版本非法：{version!r}")
        pid = str(point_id).strip()
        record = _ManagedPointRecord(
            point_id=pid,
            version=str(version).strip(),
            owner_plugin_id=str(owner_plugin_id),
            owner_token=str(owner_token),
            description=str(description or ""),
            input_schema=dict(input_schema or {}),
            output_schema=dict(output_schema or {}),
            input_validator=input_validator if callable(input_validator) else None,
            output_validator=output_validator if callable(output_validator) else None,
            owner_active=owner_active,
        )
        with self._lock:
            existing = self._points.get(pid)
            if existing is not None and existing.owner_token != owner_token:
                raise RegistryError(
                    ErrorCode.CONTRIBUTION_CONFLICT,
                    f"扩展点 {pid} 已被插件 {existing.owner_plugin_id} 定义。",
                    details={"point_id": pid, "owner_plugin_id": existing.owner_plugin_id},
                )
            self._points[pid] = record

        self._emit_change(
            {
                "action": "point_defined",
                "point_id": pid,
                "owner_plugin_id": record.owner_plugin_id,
                "version": record.version,
            }
        )

        def release() -> None:
            removed = False
            with self._lock:
                cur = self._points.get(pid)
                if cur is record:
                    del self._points[pid]
                    removed = True
            if removed:
                self._emit_change(
                    {
                        "action": "point_removed",
                        "point_id": pid,
                        "owner_plugin_id": record.owner_plugin_id,
                    }
                )

        return Disposable(release, label=f"define_point:{pid}")

    def register_contribution(
        self,
        point_id: str,
        contribution_id: str,
        handler: Callable[..., Any],
        *,
        owner_plugin_id: str,
        owner_token: str,
        owner_version: str,
        owner_active: Callable[[], bool],
        version: str = "1.0",
        accepts: str = "",
        entry: str = "",
        param_version: str = "1",
        display_name: str = "",
        description: str = "",
        applicable_dims: Sequence[str] = (),
        metadata: Optional[Mapping[str, Any]] = None,
    ) -> Disposable:
        if not callable(handler):
            raise RegistryError(ErrorCode.INVALID_PARAMS, "贡献处理器必须可调用。")
        point_probs = validate_extension_point_id(
            point_id,
            owner_plugin_id="",
            official_owners=OFFICIAL_EXTENSION_POINT_OWNERS,
        )
        if point_probs:
            raise RegistryError(ErrorCode.INVALID_PARAMS, "；".join(point_probs))
        cid_probs = validate_contribution_id(contribution_id, owner_plugin_id=owner_plugin_id)
        if cid_probs:
            raise RegistryError(ErrorCode.INVALID_PARAMS, "；".join(cid_probs))
        if compat_module.sortable_version(version) is None:
            raise RegistryError(ErrorCode.INVALID_PARAMS, f"贡献版本非法：{version!r}")
        accepts_str = str(accepts or "").strip()
        if accepts_str and not compat_module.parse_requires_app(accepts_str).valid:
            raise RegistryError(ErrorCode.INVALID_PARAMS, f"accepts 版本范围非法：{accepts_str!r}")
        pid = str(point_id).strip()
        cid = str(contribution_id).strip()
        key = (pid, cid)
        record = _ManagedContributionRecord(
            point_id=pid,
            contribution_id=cid,
            handler=handler,
            version=str(version).strip(),
            accepts=accepts_str,
            entry=str(entry or ""),
            param_version=str(param_version or "1"),
            display_name=str(display_name or cid),
            description=str(description or ""),
            applicable_dims=tuple(str(item).strip() for item in (applicable_dims or ()) if str(item).strip()),
            metadata=dict(metadata or {}),
            owner_plugin_id=str(owner_plugin_id),
            owner_token=str(owner_token),
            owner_version=str(owner_version or ""),
            owner_active=owner_active,
        )
        with self._lock:
            existing = self._contributions.get(key)
            if existing is not None and existing.owner_token != owner_token:
                raise RegistryError(
                    ErrorCode.CONTRIBUTION_CONFLICT,
                    f"贡献 {cid} 在扩展点 {pid} 上已被 {existing.owner_plugin_id} 注册。",
                    details={"point_id": pid, "contribution_id": cid, "owner_plugin_id": existing.owner_plugin_id},
                )
            self._contributions[key] = record

        self._emit_change(
            {
                "action": "contribution_registered",
                "point_id": pid,
                "contribution_id": cid,
                "owner_plugin_id": record.owner_plugin_id,
                "version": record.version,
            }
        )

        def release() -> None:
            removed = False
            with self._lock:
                cur = self._contributions.get(key)
                if cur is record:
                    del self._contributions[key]
                    removed = True
            if removed:
                self._emit_change(
                    {
                        "action": "contribution_removed",
                        "point_id": pid,
                        "contribution_id": cid,
                        "owner_plugin_id": record.owner_plugin_id,
                    }
                )

        return Disposable(release, label=f"ext:{pid}:{cid}")

    # -- 描述符计算与目录查询 -----------------------------------------------

    def _evaluate_contribution(
        self, record: _ManagedContributionRecord
    ) -> ExtensionContributionDescriptor:
        point = self._points.get(record.point_id)
        available = True
        reason = ""
        point_version = ""
        if not record.owner_active():
            available = False
            reason = f"提供插件 {record.owner_plugin_id} 未激活"
        elif record.owner_plugin_id in self._paused_plugins:
            available = False
            reason = f"提供插件 {record.owner_plugin_id} 正在切换版本"
        elif point is None:
            available = False
            reason = f"目标扩展点 {record.point_id} 尚未定义"
        elif not point.owner_active():
            available = False
            reason = f"扩展点 {record.point_id} 的定义插件 {point.owner_plugin_id} 未激活"
        elif point.owner_plugin_id in self._paused_plugins:
            available = False
            reason = f"扩展点 {record.point_id} 正在切换版本"
        else:
            point_version = point.version
            if record.accepts:
                ok, ver_reason = compat_module.evaluate_extension_version_compat(record.accepts, point.version)
                if not ok:
                    available = False
                    reason = ver_reason
        return ExtensionContributionDescriptor(
            point_id=record.point_id,
            contribution_id=record.contribution_id,
            version=record.version,
            owner_plugin_id=record.owner_plugin_id,
            display_name=record.display_name,
            description=record.description,
            param_version=record.param_version,
            accepts=record.accepts,
            entry=record.entry,
            owner_version=record.owner_version,
            point_version=point_version,
            available=available,
            unavailable_reason=reason,
            applicable_dims=record.applicable_dims,
            metadata=dict(record.metadata),
        )

    def _describe_point(self, record: _ManagedPointRecord) -> ExtensionPointDescriptor:
        active = bool(record.owner_active()) and (record.owner_plugin_id not in self._paused_plugins)
        reason = ""
        if not record.owner_active():
            reason = f"定义插件 {record.owner_plugin_id} 未激活"
        elif record.owner_plugin_id in self._paused_plugins:
            reason = f"定义插件 {record.owner_plugin_id} 正在切换版本"
        return ExtensionPointDescriptor(
            point_id=record.point_id,
            version=record.version,
            owner_plugin_id=record.owner_plugin_id,
            description=record.description,
            input_schema=dict(record.input_schema),
            output_schema=dict(record.output_schema),
            invocation="controlled",
            available=active,
            unavailable_reason=reason,
        )

    def list_points(self, *, available_only: bool = False) -> Tuple[ExtensionPointDescriptor, ...]:
        with self._lock:
            items = [self._describe_point(self._points[key]) for key in sorted(self._points)]
        if available_only:
            items = [item for item in items if item.available]
        return tuple(items)

    def get_point(self, point_id: str) -> Optional[ExtensionPointDescriptor]:
        with self._lock:
            rec = self._points.get(str(point_id))
            return self._describe_point(rec) if rec is not None else None

    def list_contributions(
        self, point_id: Optional[str] = None, *, available_only: bool = True
    ) -> Tuple[ExtensionContributionDescriptor, ...]:
        with self._lock:
            records = [
                rec
                for rec in self._contributions.values()
                if point_id is None or rec.point_id == str(point_id)
            ]
            descriptors = [self._evaluate_contribution(rec) for rec in records]
        if self._access is not None:
            descriptors = [d for d in descriptors
                           if self._access.allows_extension(d.owner_plugin_id, d.contribution_id)]
        if available_only:
            descriptors = [d for d in descriptors if d.available]
        descriptors.sort(key=lambda item: (item.point_id, item.contribution_id))
        return tuple(descriptors)

    def resolve(
        self,
        point_id: str,
        contribution_id: str,
        *,
        caller: Any,
    ) -> Any:
        """按点与贡献 ID 解析绑定到当前实例代次的受控调用句柄。"""
        guard = _sealed_guard(caller)
        guard()
        pid = str(point_id).strip()
        cid = str(contribution_id).strip()
        with self._lock:
            point_rec = self._points.get(pid)
            if point_rec is None:
                raise ExtensionPointNotFoundError(f"扩展点 {pid} 尚未定义。")
            contrib_rec = self._contributions.get((pid, cid))
            if contrib_rec is None:
                raise ContributionNotFoundError(f"扩展点 {pid} 中找不到贡献 {cid}。")
            desc = self._evaluate_contribution(contrib_rec)
            if not desc.available:
                if "版本" in desc.unavailable_reason and "切换" not in desc.unavailable_reason:
                    raise VersionIncompatibleError(desc.unavailable_reason)
                raise ContributionNotFoundError(f"贡献 {cid} 当前不可用：{desc.unavailable_reason}")

        catalog = self
        bound_point_token = point_rec.owner_token
        bound_contrib_token = contrib_rec.owner_token
        bound_point_rec = point_rec
        bound_contrib_rec = contrib_rec
        caller_plugin = _sealed_caller_plugin_id(caller) or ""
        allowed = (self._access.capture(desc.owner_plugin_id, cid)
                   if self._access is not None else lambda: True)
        if not allowed():
            raise NotAuthorizedError("此入口无权调用该扩展。")

        class _ControlledHandle:
            __slots__ = ()

            @property
            def descriptor(self) -> ExtensionContributionDescriptor:
                return desc

            @property
            def point_id(self) -> str:
                return pid

            @property
            def contribution_id(self) -> str:
                return cid

            @property
            def owner_plugin_id(self) -> str:
                return bound_contrib_rec.owner_plugin_id

            @property
            def owner_token(self) -> str:
                return bound_contrib_token

            def is_valid(self) -> bool:
                if not allowed():
                    return False
                try:
                    guard()
                except StalePluginInstanceError:
                    return False
                with catalog._lock:
                    cur_point = catalog._points.get(pid)
                    cur_contrib = catalog._contributions.get((pid, cid))
                    if cur_point is not bound_point_rec or cur_contrib is not bound_contrib_rec:
                        return False
                    if cur_point.owner_token != bound_point_token or cur_contrib.owner_token != bound_contrib_token:
                        return False
                    if not cur_point.owner_active() or not cur_contrib.owner_active():
                        return False
                    if (
                        cur_point.owner_plugin_id in catalog._paused_plugins
                        or cur_contrib.owner_plugin_id in catalog._paused_plugins
                    ):
                        return False
                    if cur_contrib.accepts:
                        ok, _ = compat_module.evaluate_extension_version_compat(
                            cur_contrib.accepts, cur_point.version
                        )
                        if not ok:
                            return False
                return True

            def invoke(
                self,
                request: Any = None,
                *,
                cancel: Any = None,
                progress: Any = None,
                **kwargs: Any,
            ) -> Any:
                guard()
                if not allowed():
                    raise NotAuthorizedError("该扩展的调用授权已失效。")
                with catalog._lock:
                    cur_point = catalog._points.get(pid)
                    cur_contrib = catalog._contributions.get((pid, cid))
                    if cur_point is not bound_point_rec or cur_contrib is not bound_contrib_rec:
                        raise StalePluginInstanceError(
                            f"扩展贡献句柄 {pid}/{cid} 已失效（提供者已重载或停用），请重新查询解析。"
                        )
                    if not cur_point.owner_active() or not cur_contrib.owner_active():
                        raise StalePluginInstanceError(
                            f"扩展贡献 {pid}/{cid} 的实例已停用，句柄不可继续调用。"
                        )
                    if (
                        cur_point.owner_plugin_id in catalog._paused_plugins
                        or cur_contrib.owner_plugin_id in catalog._paused_plugins
                    ):
                        raise BandScopeError(
                            ErrorCode.TASK_BUSY,
                            f"插件 {cur_contrib.owner_plugin_id} 正在等待版本切换，暂不接收新调用。",
                        )
                    if cur_contrib.accepts:
                        ok, reason = compat_module.evaluate_extension_version_compat(
                            cur_contrib.accepts, cur_point.version
                        )
                        if not ok:
                            raise VersionIncompatibleError(reason)
                    in_val = cur_point.input_validator
                    out_val = cur_point.output_validator

                    # 和暂停判断共用临界区。两端校验均可能进入插件代码。
                    tracked = catalog._enter_in_flight(
                        (bound_contrib_rec.owner_plugin_id, bound_point_rec.owner_plugin_id, caller_plugin)
                    )
                try:
                    check_cancel = getattr(cancel, "raise_if_cancelled", None)
                    if callable(check_cancel):
                        check_cancel()
                    validated_request = in_val(request) if in_val is not None else request
                    inv_ctx = ExtensionInvocationContext(
                        caller_plugin_id=caller_plugin,
                        point_id=pid,
                        contribution_id=cid,
                        cancel=cancel,
                        progress=progress,
                        metadata=dict(bound_contrib_rec.metadata),
                    )
                    if callable(check_cancel):
                        check_cancel()
                    if not self.is_valid():
                        raise StalePluginInstanceError(f"扩展贡献 {pid}/{cid} 输入校验期间已失效。")
                    with caller_scope(bound_contrib_rec.owner_plugin_id or None):
                        output = _invoke_contribution_handler(
                            bound_contrib_rec.handler,
                            validated_request,
                            inv_ctx,
                            kwargs,
                        )
                    if callable(check_cancel):
                        check_cancel()
                    if not self.is_valid():
                        raise StalePluginInstanceError(f"扩展贡献 {pid}/{cid} 在执行期间已失效。")
                    if out_val is not None:
                        output = out_val(output)
                    if callable(check_cancel):
                        check_cancel()
                    if not self.is_valid():
                        raise StalePluginInstanceError(f"扩展贡献 {pid}/{cid} 输出校验期间已失效。")
                    return output
                finally:
                    catalog._exit_in_flight(tracked)

            def __repr__(self) -> str:
                return f"ControlledContributionHandle({pid!r}, {cid!r}, owner={bound_contrib_rec.owner_plugin_id!r})"

        _ControlledHandle.__name__ = "ControlledContributionHandle"
        return _ControlledHandle()

    def subscribe(
        self,
        point_id: str,
        handler: Callable[[Mapping[str, Any]], None],
        *,
        owner_plugin_id: str = "",
        owner_token: str = "",
    ) -> Disposable:
        if not callable(handler):
            raise RegistryError(ErrorCode.INVALID_PARAMS, "扩展目录订阅处理器必须可调用。")
        pid = str(point_id or "*").strip() or "*"
        rec = _ExtensionSubscriberRecord(
            point_id=pid,
            handler=handler,
            owner_plugin_id=str(owner_plugin_id or ""),
            owner_token=str(owner_token or ""),
        )
        with self._lock:
            self._subscribers.setdefault(pid, []).append(rec)

        def release() -> None:
            with self._lock:
                bucket = self._subscribers.get(pid)
                if bucket and rec in bucket:
                    bucket.remove(rec)
                    if not bucket:
                        self._subscribers.pop(pid, None)

        return Disposable(release, label=f"ext_subscribe:{pid}")

    def clear_owner(self, owner_token: str) -> int:
        if not owner_token:
            return 0
        removed = 0
        events: List[Dict[str, Any]] = []
        with self._lock:
            for pid in [k for k, rec in self._points.items() if rec.owner_token == owner_token]:
                rec = self._points.pop(pid)
                removed += 1
                events.append({"action": "point_removed", "point_id": pid, "owner_plugin_id": rec.owner_plugin_id})
            for key in [k for k, rec in self._contributions.items() if rec.owner_token == owner_token]:
                rec = self._contributions.pop(key)
                removed += 1
                events.append(
                    {
                        "action": "contribution_removed",
                        "point_id": rec.point_id,
                        "contribution_id": rec.contribution_id,
                        "owner_plugin_id": rec.owner_plugin_id,
                    }
                )
            for pid in list(self._subscribers):
                bucket = self._subscribers[pid]
                kept = [r for r in bucket if r.owner_token != owner_token]
                removed += len(bucket) - len(kept)
                if kept:
                    self._subscribers[pid] = kept
                else:
                    self._subscribers.pop(pid, None)
        for ev in events:
            self._emit_change(ev)
        return removed

    def point_count(self) -> int:
        with self._lock:
            return len(self._points)

    def contribution_count(self) -> int:
        with self._lock:
            return len(self._contributions)

    def subscriber_count(self) -> int:
        with self._lock:
            return sum(len(items) for items in self._subscribers.values())

    def clear(self) -> None:
        with self._lock:
            self._points.clear()
            self._contributions.clear()
            self._subscribers.clear()
            self._paused_plugins.clear()
            self._pending_changes.clear()
            self._batch_depth = 0


def make_extension_hub_proxy(catalog: ManagedExtensionCatalog, instance: Any) -> Any:
    """为插件实例构造封口的 ``ctx.extensions`` 门面（无下划线属性，不泄漏内核对象）。"""
    guard = _sealed_guard(instance)
    owner_active = lambda: bool(getattr(instance, "active", False))  # noqa: E731

    class _BoundExtensionHub:
        __slots__ = ()

        def __getattribute__(self, name: str) -> Any:
            if name.startswith("_"):
                raise AttributeError(name)
            return object.__getattribute__(self, name)

        def define_point(
            self,
            point_id: str,
            *,
            version: str,
            description: str = "",
            input_validator: Optional[Callable[[Any], Any]] = None,
            output_validator: Optional[Callable[[Any], Any]] = None,
            input_schema: Optional[Mapping[str, Any]] = None,
            output_schema: Optional[Mapping[str, Any]] = None,
        ) -> Disposable:
            guard()
            disp = catalog.define_point(
                point_id,
                version=version,
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
                owner_active=owner_active,
                description=description,
                input_validator=input_validator,
                output_validator=output_validator,
                input_schema=input_schema,
                output_schema=output_schema,
            )
            return instance._track(disp)

        def register(
            self,
            point_id: str,
            contribution_id: str,
            handler: Callable[..., Any],
            *,
            version: str = "1.0",
            accepts: str = "",
            entry: str = "",
            param_version: str = "1",
            display_name: str = "",
            description: str = "",
            applicable_dims: Sequence[str] = (),
            metadata: Optional[Mapping[str, Any]] = None,
        ) -> Disposable:
            guard()
            disp = catalog.register_contribution(
                point_id,
                contribution_id,
                handler,
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
                owner_version=instance.version,
                owner_active=owner_active,
                version=version,
                accepts=accepts,
                entry=entry,
                param_version=param_version,
                display_name=display_name,
                description=description,
                applicable_dims=applicable_dims,
                metadata=metadata,
            )
            return instance._track(disp)

        def list_points(self, *, available_only: bool = False) -> Tuple[ExtensionPointDescriptor, ...]:
            guard()
            return catalog.list_points(available_only=available_only)

        def get_point(self, point_id: str) -> Optional[ExtensionPointDescriptor]:
            guard()
            return catalog.get_point(point_id)

        def list(self, point_id: str, *, available_only: bool = True) -> Tuple[ExtensionContributionDescriptor, ...]:
            guard()
            return catalog.list_contributions(point_id, available_only=available_only)

        def resolve(self, point_id: str, contribution_id: str) -> Any:
            guard()
            return catalog.resolve(point_id, contribution_id, caller=instance)

        def subscribe(self, point_id: str, handler: Callable[[Mapping[str, Any]], None]) -> Disposable:
            guard()
            disp = catalog.subscribe(
                point_id,
                handler,
                owner_plugin_id=instance.plugin_id,
                owner_token=instance.instance_token,
            )
            return instance._track(disp)

    _BoundExtensionHub.__name__ = "ExtensionHub"
    return _BoundExtensionHub()


class EventBus:
    """同步事件总线：单个订阅者抛错不会打断其他订阅者或发布方。"""

    def __init__(self, logger: Optional[logging.Logger] = None) -> None:
        self._lock = threading.RLock()
        self._subscribers: Dict[str, List[SubscriberRecord]] = {}
        self._logger = logger or _LOGGER

    def subscribe(
        self,
        topic: str,
        handler: Callable[..., None],
        *,
        owner_plugin_id: str = "",
        owner_token: str = "",
    ) -> Disposable:
        if not isinstance(topic, str) or not topic.strip():
            raise RegistryError(ErrorCode.INVALID_PARAMS, "event_topic 必须是非空字符串。")
        if not callable(handler):
            raise RegistryError(ErrorCode.INVALID_PARAMS, "事件处理器必须可调用。")
        record = SubscriberRecord(
            topic=topic,
            handler=handler,
            owner_plugin_id=str(owner_plugin_id or ""),
            owner_token=str(owner_token or ""),
        )
        with self._lock:
            self._subscribers.setdefault(topic, []).append(record)

        def release() -> None:
            self.unsubscribe(topic, handler, owner_token=owner_token)

        return Disposable(release, label=f"subscribe:{topic}")

    def unsubscribe(self, topic: str, handler: Callable[..., None], *, owner_token: Optional[str] = None) -> bool:
        with self._lock:
            records = self._subscribers.get(topic)
            if not records:
                return False
            for index, record in enumerate(records):
                if record.handler is handler and (owner_token is None or record.owner_token == owner_token):
                    del records[index]
                    if not records:
                        self._subscribers.pop(topic, None)
                    return True
            return False

    def clear_owner(self, owner_token: str) -> int:
        if not owner_token:
            return 0
        removed = 0
        with self._lock:
            for topic in list(self._subscribers):
                records = self._subscribers[topic]
                kept = [record for record in records if record.owner_token != owner_token]
                removed += len(records) - len(kept)
                if kept:
                    self._subscribers[topic] = kept
                else:
                    self._subscribers.pop(topic, None)
        return removed

    def publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        data = dict(payload or {})
        with self._lock:
            targets = list(self._subscribers.get(topic, ()))
        for record in targets:
            try:
                with caller_scope(record.owner_plugin_id or None):
                    record.handler(data)
            except Exception:  # noqa: BLE001 - 单个订阅者故障不得打断事件分发
                self._logger.exception(
                    "事件订阅者处理 %s 时抛错（插件 %s）", topic, record.owner_plugin_id or "未知"
                )

    def subscriber_count(self, topic: Optional[str] = None) -> int:
        with self._lock:
            if topic is None:
                return sum(len(items) for items in self._subscribers.values())
            return len(self._subscribers.get(topic, ()))

    def topics(self) -> Tuple[str, ...]:
        with self._lock:
            return tuple(sorted(self._subscribers))

    def subscription_count_for_owner(self, owner_plugin_id: str) -> int:
        owner = str(owner_plugin_id or "")
        if not owner:
            return 0
        with self._lock:
            return sum(
                1
                for records in self._subscribers.values()
                for record in records
                if record.owner_plugin_id == owner
            )

    def clear(self) -> None:
        with self._lock:
            self._subscribers.clear()


_SEALED_STATES = ("deactivating", "inactive", "failed")


def _sealed_guard(caller: Any) -> Callable[[], None]:
    """返回调用方实例封口检查函数（不持有可变属性）。"""

    def guard() -> None:
        state = str(getattr(caller, "state", "active") or "active")
        if not getattr(caller, "active", False) or state in _SEALED_STATES:
            plugin_id = getattr(caller, "plugin_id", "未知插件")
            raise StalePluginInstanceError(f"插件实例 {plugin_id} 已停用，滞后调用被拒绝")

    return guard


def _sealed_caller_plugin_id(caller: Any) -> Optional[str]:
    text = str(getattr(caller, "plugin_id", "") or "").strip()
    return text or None


def _caller_context_of(caller: Any) -> Any:
    try:
        return getattr(caller, "context", None)
    except Exception:  # noqa: BLE001 - 已封口实例的上下文不可读时按未知处理
        return None


class _AttributeProxyBase:
    """属性代理标记基类（实例无任何属性）。"""

    __slots__ = ()


class _DeniedProxyBase:
    """拒绝代理标记基类（实例无任何属性）。"""

    __slots__ = ()


def _proxy_value_of(item: Any) -> Any:
    if isinstance(item, _AttributeProxyBase):
        return type(item)._proxy_value(item)
    return item


class ServiceProxy:
    """带调用方实例封口的服务句柄。

    - 注册表、调用方实例与服务 ID 全部保存在闭包里；代理实例本身无实例属性
      （`__slots__ = ()`），且任何 `_` 开头属性名一律抛 AttributeError，
      避免下划线属性绕过封口或泄漏原始实现。
    - 调用方实例一旦进入 deactivating / inactive / failed，任何属性读取或方法调用都立即
      抛 `StalePluginInstanceError`，绝不触达提供者。
    - 服务目标按 service_id 动态解析：核心提供者运行期回退后，已缓存的代理会
      自动绑定到新的默认提供者。
    - 每次跨插件方法调用与属性访问期间，以调用方实例的 `plugin_id` 设置内核调用方
      上下文（`bandscope.kernel.caller`），供被调服务按真实归属记录资源。
    - 非可调用属性不原样返回：同样包装成带封口、调用方上下文与授权检查的属性代理。
    - 可按 service_id 注册调用授权器（如 `kernel.provider_admin` 仅允许
      `builtin.shell`），授权器拒绝时返回其给出的结构化回执而不触达提供者。
    - 对 `core.*` 服务的调用捕获 `CoreServiceFatalError`，触发内核事务性回退，
      回退成功时无缝重试一次。
    """

    __slots__ = ()

    def __init__(self, *args: Any, **kwargs: Any) -> None:  # pragma: no cover - 占位
        pass

    def __new__(cls, registry: ServiceRegistry, service_id: str, caller: Any) -> "ServiceProxy":
        guard = _sealed_guard(caller)
        caller_id = lambda: _sealed_caller_plugin_id(caller)  # noqa: E731
        sid = str(service_id)

        def authorize(name: str, args: Tuple[Any, ...], kwargs: Mapping[str, Any]):
            return registry.authorize_call(sid, caller, name, args, kwargs)

        def resolve_root() -> Any:
            guard()
            impl = registry.lookup(sid)
            if impl is None:
                raise KeyError(f"未注册的服务：{sid}")
            return impl

        def resolve_path(path: Tuple[str, ...]) -> Any:
            target = resolve_root()
            plugin_id = caller_id()
            with caller_scope(plugin_id, context=_caller_context_of(caller)):
                for part in path:
                    target = getattr(target, part)
            return target

        def invoke_path(
            path: Tuple[str, ...], args: Tuple[Any, ...], kwargs: Mapping[str, Any]
        ) -> Any:
            guard()
            method_name = path[-1] if path else ""
            allowed, denial = authorize(method_name, args, kwargs)
            if not allowed:
                return denial
            plugin_id = caller_id()

            def invoke() -> Any:
                target = resolve_root()
                for part in path:
                    target = getattr(target, part)
                return target(*args, **dict(kwargs))

            try:
                with caller_scope(plugin_id, context=_caller_context_of(caller)):
                    return invoke()
            except CoreServiceFatalError as exc:
                if not sid.startswith("core."):
                    raise
                handler = registry.fatal_handler
                if handler is None:
                    raise
                recovered = handler(sid, exc)
                if not recovered:
                    raise
                with caller_scope(plugin_id, context=_caller_context_of(caller)):
                    return invoke()

        def make_denied(name: str) -> Any:
            def denied_call(*args: Any, **kwargs: Any) -> Any:
                guard()
                allowed, denial = authorize(name, args, kwargs)
                if not allowed:
                    return denial
                return invoke_path((name,), args, kwargs)

            class _BoundDeniedAttribute(_DeniedProxyBase):
                __slots__ = ()

                def __getattribute__(self, attr: str) -> Any:
                    if attr.startswith("_"):
                        raise AttributeError(attr)
                    return object.__getattribute__(self, attr)

                def __getattr__(self, attr: str) -> Any:
                    if attr.startswith("_"):
                        raise AttributeError(attr)
                    return make_denied(attr)

                def __call__(self, *call_args: Any, **call_kwargs: Any) -> Any:
                    return denied_call(*call_args, **call_kwargs)

                def __getitem__(self, key: Any) -> Any:
                    return denied_call(key)

                def __repr__(self) -> str:
                    return f"ServiceAccessDenied({sid!r}.{name})"

            _BoundDeniedAttribute.__name__ = "_DeniedAttribute"
            return _BoundDeniedAttribute()

        def make_attribute(path: Tuple[str, ...]) -> Any:
            current_path = tuple(path)

            def value() -> Any:
                return resolve_path(current_path)

            def call_value(*args: Any, **kwargs: Any) -> Any:
                return invoke_path(current_path, args, kwargs)

            class _BoundAttributeProxy(_AttributeProxyBase):
                __slots__ = ()

                def __getattribute__(self, attr: str) -> Any:
                    if attr.startswith("_"):
                        raise AttributeError(attr)
                    return object.__getattribute__(self, attr)

                def _proxy_value(self) -> Any:
                    return value()

                def __getattr__(self, attr: str) -> Any:
                    if attr.startswith("_"):
                        raise AttributeError(attr)
                    guard()
                    plugin_id = caller_id()
                    with caller_scope(plugin_id, context=_caller_context_of(caller)):
                        raw_attr = resolve_path(current_path + (attr,))
                    allowed, _denial = authorize(attr, (), {})
                    if not allowed:
                        return make_denied(attr)
                    if callable(raw_attr):
                        def wrapper(*args: Any, **kwargs: Any) -> Any:
                            return invoke_path(current_path + (attr,), args, kwargs)

                        wrapper.__name__ = getattr(raw_attr, "__name__", attr)
                        wrapper.__doc__ = getattr(raw_attr, "__doc__", None)
                        return wrapper
                    return make_attribute(current_path + (attr,))

                def __call__(self, *args: Any, **kwargs: Any) -> Any:
                    return call_value(*args, **kwargs)

                def __getitem__(self, key: Any) -> Any:
                    return value()[key]

                def __iter__(self):
                    return iter(value())

                def __len__(self) -> int:
                    return len(value())

                def __contains__(self, item: Any) -> bool:
                    return item in value()

                def __bool__(self) -> bool:
                    return bool(value())

                def __str__(self) -> str:
                    return str(value())

                def __int__(self) -> int:
                    return int(value())

                def __float__(self) -> float:
                    return float(value())

                def __eq__(self, other: Any) -> bool:
                    return value() == _proxy_value_of(other)

                def __ne__(self, other: Any) -> bool:
                    return value() != _proxy_value_of(other)

                def __lt__(self, other: Any) -> bool:
                    return value() < _proxy_value_of(other)

                def __le__(self, other: Any) -> bool:
                    return value() <= _proxy_value_of(other)

                def __gt__(self, other: Any) -> bool:
                    return value() > _proxy_value_of(other)

                def __ge__(self, other: Any) -> bool:
                    return value() >= _proxy_value_of(other)

                def __repr__(self) -> str:
                    path_text = ".".join(current_path)
                    return f"ServiceAttributeProxy({sid!r}.{path_text})"

            _BoundAttributeProxy.__name__ = "_ServiceAttributeProxy"
            return _BoundAttributeProxy()

        class _BoundServiceProxy(cls):
            __slots__ = ()

            def __getattribute__(self, attr: str) -> Any:
                if attr.startswith("_"):
                    raise AttributeError(attr)
                return object.__getattribute__(self, attr)

            @property
            def service_id(self) -> str:
                return sid

            @property
            def instance_token(self) -> str:
                return str(getattr(caller, "instance_token", ""))

            def __getattr__(self, name: str) -> Any:
                if name.startswith("_"):
                    raise AttributeError(name)
                guard()
                plugin_id = caller_id()
                with caller_scope(plugin_id, context=_caller_context_of(caller)):
                    target = resolve_root()
                    attr = getattr(target, name)
                allowed, _denial = authorize(name, (), {})
                if not allowed:
                    return make_denied(name)
                if callable(attr):
                    def wrapper(*args: Any, **kwargs: Any) -> Any:
                        return invoke_path((name,), args, kwargs)

                    wrapper.__name__ = getattr(attr, "__name__", name)
                    wrapper.__doc__ = getattr(attr, "__doc__", None)
                    return wrapper
                return make_attribute((name,))

            def __repr__(self) -> str:
                return f"ServiceProxy({sid!r}, caller={getattr(caller, 'plugin_id', '')!r})"

        _BoundServiceProxy.__name__ = "ServiceProxy"
        _BoundServiceProxy.__qualname__ = "ServiceProxy"
        return object.__new__(_BoundServiceProxy)


def make_settings_store_proxy(store: Any, caller: Any) -> Any:
    """为 `settings_store()` 返回的对象加实例封口与调用方上下文，不泄漏原始存储。"""

    guard = _sealed_guard(caller)
    caller_id = lambda: _sealed_caller_plugin_id(caller)  # noqa: E731

    def call(name: str, *args: Any, **kwargs: Any) -> Any:
        guard()
        method = getattr(store, name)
        plugin_id = caller_id()
        with caller_scope(plugin_id, context=_caller_context_of(caller)):
            return method(*args, **kwargs)

    class _SettingsStoreProxy:
        __slots__ = ()

        def __getattribute__(self, attr: str) -> Any:
            if attr.startswith("_"):
                raise AttributeError(attr)
            return object.__getattribute__(self, attr)

        @property
        def plugin_id(self) -> str:
            guard()
            return str(getattr(store, "plugin_id", "") or getattr(caller, "plugin_id", ""))

        def get(self, key: str, default: Any = None) -> Any:
            return call("get", key, default)

        def set(self, key: str, value: Any) -> None:
            call("set", key, value)

        def delete(self, key: str) -> None:
            call("delete", key)

        def all(self) -> Mapping[str, Any]:
            return call("all")

        def clear(self) -> None:
            call("clear")

        def __repr__(self) -> str:
            return f"SealedSettingsStore({getattr(caller, 'plugin_id', '')!r})"

    _SettingsStoreProxy.__name__ = "SealedSettingsStore"
    return _SettingsStoreProxy()


def make_disposable(label: str, release: Callable[[], None]) -> Disposable:
    return Disposable(release, label=label)


def new_token() -> str:
    return uuid.uuid4().hex
