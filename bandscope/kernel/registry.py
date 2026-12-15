# -*- coding: utf-8 -*-
"""内核注册表：ServiceRegistry、ExtensionPointRegistry、EventBus 与封口服务代理。

所有跨插件协作只经这三张注册表；插件不持有其他插件的内部对象。核心服务代理在
运行期捕获 ``CoreServiceFatalError`` 后交由内核回调执行事务性回退，并按服务 ID
动态解析最新提供者，从而使消费者无需手工重新绑定。
"""
from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import CoreServiceFatalError, ErrorCode, StalePluginInstanceError
from bandscope.contracts.plugin import Disposable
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
