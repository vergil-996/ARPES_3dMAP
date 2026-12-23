# -*- coding: utf-8 -*-
"""插件协议 2.0 的契约一致性测试替身（Wave 1 并行开发用）。

R0-Integrator 提供。R2–R5 用它在不依赖内核实现的前提下激活自己的随附插件并断言
行为；R1 必须让真实内核通过同一套 ``run_conformance()`` 检查，从而保证「测试替身
里通过」与「真实内核里通过」语义一致。

本模块只实现 ``bandscope/contracts/plugin.py`` 冻结的语义，不含任何业务逻辑。

实例句柄约定（测试侧约定，不是契约变更）：``activate(plugin)`` 返回的对象必须提供
``context``（PluginContext）、``deactivate()`` 与只读 ``active``。
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.plugin import (
    Disposable,
    PluginContext,
    PluginOrigin,
    PluginSettingsStore,
    StateSnapshot,
)

__all__ = [
    "HarnessKernel",
    "HarnessPluginInstance",
    "HarnessSettingsStore",
    "RecordingPlugin",
    "run_conformance",
]


class _ProbeService:
    """一致性检查用的最小服务实现。"""

    def __init__(self, service_id: str) -> None:
        self.id = service_id

    def ping(self) -> str:
        return "pong"


class HarnessSettingsStore:
    """按 plugin_id 隔离的内存键值存储。"""

    def __init__(self) -> None:
        self._values: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._values.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._values[key] = value

    def delete(self, key: str) -> None:
        self._values.pop(key, None)

    def all(self) -> Mapping[str, Any]:
        return dict(self._values)

    def clear(self) -> None:
        self._values.clear()


class _ServiceProxy:
    """带实例封口的服务句柄：实例停用后，任何滞后调用立即抛 StalePluginInstanceError。"""

    def __init__(self, impl: Any, instance: "HarnessPluginInstance") -> None:
        self._impl = impl
        self._instance = instance

    def _guard(self) -> None:
        if not self._instance.active:
            raise StalePluginInstanceError(
                f"插件实例 {self._instance.plugin_id} 已停用，滞后调用被拒绝"
            )

    def __getattr__(self, name: str) -> Any:
        self._guard()
        attr = getattr(self._impl, name)
        if callable(attr):
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                self._guard()
                return attr(*args, **kwargs)

            return wrapper
        return attr


class HarnessPluginInstance:
    """一次插件激活的句柄。"""

    def __init__(
        self,
        kernel: "HarnessKernel",
        plugin: Any,
        *,
        plugin_id: str,
        version: str,
        origin: PluginOrigin,
        is_trial: bool,
        data_dir: Path,
    ) -> None:
        self._kernel = kernel
        self._plugin = plugin
        self.plugin_id = plugin_id
        self.version = version
        self.origin = origin
        self.is_trial = is_trial
        self.instance_token = uuid.uuid4().hex
        self.data_dir = data_dir
        self.logger = logging.getLogger(f"harness.{plugin_id}")
        self._active = True
        self._deactivate_calls = 0
        self._disposables: List[Disposable] = []
        self._services: List[str] = []
        self._context = _HarnessContext(self)

    @property
    def context(self) -> PluginContext:
        return self._context

    @property
    def active(self) -> bool:
        return self._active

    @property
    def deactivate_calls(self) -> int:
        return self._deactivate_calls

    # -- 供上下文调用 -------------------------------------------------

    def _track(self, disposable: Disposable) -> Disposable:
        self._disposables.append(disposable)
        return disposable

    def _release_all(self) -> None:
        while self._disposables:
            self._disposables.pop().release()

    def _seal(self) -> None:
        self._active = False

    def deactivate(self) -> None:
        if self._deactivate_calls:
            return
        self._deactivate_calls += 1
        try:
            self._plugin.deactivate()
        finally:
            self._seal()
            self._release_all()
            for service_id in self._services:
                self._kernel._unregister_service(service_id, self)
            self._services.clear()


class _HarnessContext:
    """PluginContext 的测试替身实现。"""

    def __init__(self, instance: HarnessPluginInstance) -> None:
        self._instance = instance

    # -- 契约属性 -----------------------------------------------------
    @property
    def plugin_id(self) -> str:
        return self._instance.plugin_id

    @property
    def version(self) -> str:
        return self._instance.version

    @property
    def origin(self) -> PluginOrigin:
        return self._instance.origin

    @property
    def is_trial(self) -> bool:
        return self._instance.is_trial

    @property
    def instance_token(self) -> str:
        return self._instance.instance_token

    @property
    def data_dir(self) -> Path:
        return self._instance.data_dir

    @property
    def logger(self) -> logging.Logger:
        return self._instance.logger

    # -- 契约方法 -----------------------------------------------------
    def get_service(self, service_id: str, *, required: bool = True) -> Any:
        if not self._instance.active:
            raise StalePluginInstanceError(f"插件实例 {self.plugin_id} 已停用")
        impl = self._instance._kernel._lookup_service(service_id)
        if impl is None:
            if required:
                raise KeyError(f"未注册的服务：{service_id}")
            return None
        return _ServiceProxy(impl, self._instance)

    def register_service(self, service_id: str, impl: Any, *, version: str) -> Disposable:
        kernel = self._instance._kernel
        kernel._register_service(service_id, impl, self._instance)
        self._instance._services.append(service_id)

        def release() -> None:
            kernel._unregister_service(service_id, self._instance)
            if service_id in self._instance._services:
                self._instance._services.remove(service_id)

        return self._instance._track(Disposable(release, label=f"service:{service_id}"))

    def contributions(self, extension_point: str) -> Sequence[Any]:
        if not self._instance.active:
            raise StalePluginInstanceError(f"插件实例 {self.plugin_id} 已停用")
        return tuple(self._instance._kernel.contributions(extension_point))

    def contribute(self, extension_point: str, item: Any) -> Disposable:
        kernel = self._instance._kernel
        kernel._add_contribution(extension_point, item, self._instance)

        def release() -> None:
            kernel._remove_contribution(extension_point, item, self._instance)

        return self._instance._track(Disposable(release, label=f"contribute:{extension_point}"))

    def subscribe(self, event_topic: str, handler: Callable[..., None]) -> Disposable:
        kernel = self._instance._kernel
        kernel._add_subscriber(event_topic, handler, self._instance)

        def release() -> None:
            kernel._remove_subscriber(event_topic, handler, self._instance)

        return self._instance._track(Disposable(release, label=f"subscribe:{event_topic}"))

    def publish(self, event_topic: str, payload: Mapping[str, Any]) -> None:
        if not self._instance.active:
            raise StalePluginInstanceError(f"插件实例 {self.plugin_id} 已停用")
        self._instance._kernel._publish(event_topic, payload, self._instance)

    def track(self, disposable: Disposable) -> Disposable:
        return self._instance._track(disposable)

    def settings_store(self) -> PluginSettingsStore:
        return self._instance._kernel._settings_for(self.plugin_id)

    @property
    def extensions(self) -> Any:
        if not self._instance.active:
            raise StalePluginInstanceError(f"插件实例 {self.plugin_id} 已停用")
        return self._instance._kernel._extensions_hub(self._instance)


class HarnessKernel:
    """最小内核替身：服务注册表、扩展点、事件总线与插件实例生命周期。"""

    def __init__(self, *, data_root: Optional[Path] = None) -> None:
        self._services: Dict[str, Tuple[Any, HarnessPluginInstance]] = {}
        self._defined_points: Dict[str, Any] = {}
        self._managed_contribs: Dict[str, Dict[str, Any]] = {}
        self._ext_subscribers: Dict[str, List[Tuple[Callable[..., None], HarnessPluginInstance]]] = {}
        self._contributions: Dict[str, List[Tuple[Any, HarnessPluginInstance]]] = {}
        self._subscribers: Dict[str, List[Tuple[Callable[..., None], HarnessPluginInstance]]] = {}
        self._events: List[Tuple[str, Mapping[str, Any]]] = []
        self._settings: Dict[str, HarnessSettingsStore] = {}
        self._instances: List[HarnessPluginInstance] = []
        self._data_root = Path(data_root) if data_root else Path(".local") / "harness-data"

    def _extensions_hub(self, instance: HarnessPluginInstance) -> Any:
        kernel = self

        class _Hub:
            def define_point(self, point_id: str, *, version: str, description: str = "", **kwargs: Any) -> Disposable:
                from bandscope.contracts.plugin import ExtensionPointDescriptor
                desc = ExtensionPointDescriptor(
                    point_id=point_id, version=version, owner_plugin_id=instance.plugin_id, description=description
                )
                kernel._defined_points[point_id] = desc
                def _rel() -> None:
                    if kernel._defined_points.get(point_id) is desc:
                        kernel._defined_points.pop(point_id, None)
                return instance._track(Disposable(_rel, label=f"define_point:{point_id}"))

            def register(self, point_id: str, contribution_id: str, handler: Callable[..., Any], **kwargs: Any) -> Disposable:
                from bandscope.contracts.plugin import ExtensionContributionDescriptor
                desc = ExtensionContributionDescriptor(
                    point_id=point_id,
                    contribution_id=contribution_id,
                    version=str(kwargs.get("version", "1.0")),
                    owner_plugin_id=instance.plugin_id,
                    display_name=str(kwargs.get("display_name", "")),
                    description=str(kwargs.get("description", "")),
                    param_version=str(kwargs.get("param_version", "1")),
                    accepts=str(kwargs.get("accepts", "")),
                    entry=str(kwargs.get("entry", "")),
                    applicable_dims=tuple(kwargs.get("applicable_dims", ()) or ()),
                    metadata=dict(kwargs.get("metadata") or {}),
                )
                bucket = kernel._managed_contribs.setdefault(point_id, {})
                bucket[contribution_id] = (desc, handler, instance)
                def _rel() -> None:
                    cur = kernel._managed_contribs.get(point_id, {})
                    if cur.get(contribution_id) and cur[contribution_id][2] is instance:
                        cur.pop(contribution_id, None)
                return instance._track(Disposable(_rel, label=f"ext:{point_id}:{contribution_id}"))

            def list_points(self, *, available_only: bool = False) -> Sequence[Any]:
                return tuple(kernel._defined_points.values())

            def get_point(self, point_id: str) -> Any:
                return kernel._defined_points.get(point_id)

            def list(self, point_id: str, *, available_only: bool = True) -> Sequence[Any]:
                return tuple(rec[0] for rec in kernel._managed_contribs.get(point_id, {}).values())

            def resolve(self, point_id: str, contribution_id: str) -> Any:
                rec = kernel._managed_contribs.get(point_id, {}).get(contribution_id)
                if rec is None:
                    raise KeyError(f"{point_id}/{contribution_id}")
                desc, handler, owner = rec
                class _Handle:
                    descriptor = desc
                    def is_valid(self) -> bool:
                        return owner.active and kernel._managed_contribs.get(point_id, {}).get(contribution_id) is rec
                    def invoke(self, request: Any = None, *, cancel: Any = None, progress: Any = None, **kw: Any) -> Any:
                        if not self.is_valid():
                            raise StalePluginInstanceError("句柄已失效")
                        return handler(request, cancel=cancel, progress=progress, **kw)
                _Handle.point_id = point_id
                _Handle.contribution_id = contribution_id
                _Handle.owner_plugin_id = owner.plugin_id
                _Handle.owner_token = owner.instance_token
                return _Handle()

            def subscribe(self, point_id: str, handler: Callable[[Mapping[str, Any]], None]) -> Disposable:
                bucket = kernel._ext_subscribers.setdefault(point_id, [])
                pair = (handler, instance)
                bucket.append(pair)
                def _rel() -> None:
                    if pair in bucket:
                        bucket.remove(pair)
                return instance._track(Disposable(_rel, label=f"ext_sub:{point_id}"))

        return _Hub()

    # -- 生命周期 -----------------------------------------------------
    def activate(
        self,
        plugin: Any,
        *,
        plugin_id: str = "harness.plugin",
        version: str = "0.0.0",
        origin: PluginOrigin = PluginOrigin.BUNDLED,
        is_trial: bool = False,
    ) -> HarnessPluginInstance:
        instance = HarnessPluginInstance(
            self,
            plugin,
            plugin_id=plugin_id,
            version=version,
            origin=origin,
            is_trial=is_trial,
            data_dir=self._data_root / plugin_id,
        )
        self._instances.append(instance)
        try:
            plugin.activate(instance.context)
        except Exception:
            # 激活失败：逆序释放本次已注册的全部句柄，保证零半残留。
            instance._seal()
            instance._release_all()
            self._instances.remove(instance)
            raise
        return instance

    def shutdown(self) -> None:
        for instance in reversed(list(self._instances)):
            instance.deactivate()
        self._instances.clear()

    # -- 查询 ---------------------------------------------------------
    def service(self, service_id: str) -> Any:
        entry = self._services.get(service_id)
        return entry[0] if entry else None

    def contributions(self, extension_point: str) -> List[Any]:
        return [item for item, _ in self._contributions.get(extension_point, [])]

    def events(self, topic: Optional[str] = None) -> List[Tuple[str, Mapping[str, Any]]]:
        if topic is None:
            return list(self._events)
        return [entry for entry in self._events if entry[0] == topic]

    def instances(self) -> Sequence[HarnessPluginInstance]:
        return tuple(self._instances)

    # -- 内部 ---------------------------------------------------------
    def _register_service(self, service_id: str, impl: Any, owner: HarnessPluginInstance) -> None:
        if service_id in self._services:
            raise ValueError(f"服务已被注册：{service_id}")
        self._services[service_id] = (impl, owner)

    def _unregister_service(self, service_id: str, owner: HarnessPluginInstance) -> None:
        entry = self._services.get(service_id)
        if entry is not None and entry[1] is owner:
            del self._services[service_id]

    def _lookup_service(self, service_id: str) -> Any:
        entry = self._services.get(service_id)
        return entry[0] if entry else None

    def _add_contribution(self, point: str, item: Any, owner: HarnessPluginInstance) -> None:
        self._contributions.setdefault(point, []).append((item, owner))

    def _remove_contribution(self, point: str, item: Any, owner: HarnessPluginInstance) -> None:
        entries = self._contributions.get(point, [])
        for index, (existing, existing_owner) in enumerate(entries):
            if existing is item and existing_owner is owner:
                del entries[index]
                return

    def _add_subscriber(self, topic: str, handler: Callable[..., None], owner: HarnessPluginInstance) -> None:
        self._subscribers.setdefault(topic, []).append((handler, owner))

    def _remove_subscriber(self, topic: str, handler: Callable[..., None], owner: HarnessPluginInstance) -> None:
        entries = self._subscribers.get(topic, [])
        for index, (existing, existing_owner) in enumerate(entries):
            if existing is handler and existing_owner is owner:
                del entries[index]
                return

    def _publish(self, topic: str, payload: Mapping[str, Any], owner: HarnessPluginInstance) -> None:
        self._events.append((topic, dict(payload)))
        for handler, handler_owner in list(self._subscribers.get(topic, [])):
            if handler_owner.active:
                handler(dict(payload))

    def _settings_for(self, plugin_id: str) -> HarnessSettingsStore:
        store = self._settings.get(plugin_id)
        if store is None:
            store = HarnessSettingsStore()
            self._settings[plugin_id] = store
        return store


class RecordingPlugin:
    """记录激活期行为的最小插件，用于一致性检查。"""

    def __init__(self, *, fail_on_activate: bool = False, fail_on_restore: bool = False) -> None:
        self.fail_on_activate = fail_on_activate
        self.fail_on_restore = fail_on_restore
        self.activate_calls = 0
        self.deactivate_calls = 0
        self.released: List[str] = []
        self.ctx: Optional[PluginContext] = None
        self.received: List[Mapping[str, Any]] = []
        self.disposables: Dict[str, Disposable] = {}

    def activate(self, ctx: PluginContext) -> None:
        self.activate_calls += 1
        self.ctx = ctx
        self.disposables["first"] = ctx.track(
            Disposable(lambda: self.released.append("first"), label="first")
        )
        self.disposables["contribute"] = ctx.contribute("harness.point", {"plugin": ctx.plugin_id})
        self.disposables["subscribe"] = ctx.subscribe("harness.topic", self.received.append)
        self.disposables["service"] = ctx.register_service(
            f"harness.service.{ctx.plugin_id}", _ProbeService(ctx.plugin_id), version="2.0"
        )
        self.disposables["second"] = ctx.track(
            Disposable(lambda: self.released.append("second"), label="second")
        )
        if self.fail_on_activate:
            raise RuntimeError("激活失败（一致性检查用）")

    def deactivate(self) -> None:
        self.deactivate_calls += 1

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1, "marker": "state"}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        if self.fail_on_restore:
            raise RuntimeError("恢复失败（一致性检查用）")


def run_conformance(activate: Callable[..., Any]) -> List[str]:
    """对任意 ``activate(plugin, ...)` 实现跑一遍 PluginContext 语义一致性检查。

    返回问题列表；空列表表示通过。真实内核与本模块的 ``HarnessKernel.activate``
    都必须通过。
    """
    problems: List[str] = []

    def check(condition: bool, message: str) -> None:
        if not condition:
            problems.append(message)

    # 1. 契约属性与基本注册往返
    plugin = RecordingPlugin()
    instance = activate(plugin, plugin_id="conformance.a")
    ctx = instance.context
    check(bool(ctx.plugin_id), "context.plugin_id 为空")
    check(bool(ctx.instance_token), "context.instance_token 为空")
    check(ctx.origin is not None, "context.origin 缺失")
    check(isinstance(ctx.is_trial, bool), "context.is_trial 不是布尔值")
    check(isinstance(ctx.data_dir, Path), "context.data_dir 不是 Path")
    check(ctx.logger is not None, "context.logger 缺失")
    check(plugin.activate_calls == 1, "activate 未被调用一次")
    handle = ctx.get_service("harness.service.conformance.a")
    check(getattr(handle, "id", None) == "conformance.a", "register_service/get_service 往返失败")
    check(handle.ping() == "pong", "服务句柄方法调用失败")
    contributed = ctx.contributions("harness.point")
    check(
        any(isinstance(item, dict) and item.get("plugin") == "conformance.a" for item in contributed),
        "contributions() 未返回本插件刚注册的贡献项",
    )
    check(
        all(not item.released for item in plugin.disposables.values()),
        "激活完成时不应有句柄已被释放",
    )

    # 2. 事件与扩展点
    ctx.publish("harness.topic", {"n": 1})
    check(plugin.received and plugin.received[-1].get("n") == 1, "subscribe/publish 未送达")

    # 3. 停用：至多一次、逆序释放、封口
    instance.deactivate()
    instance.deactivate()
    check(plugin.deactivate_calls == 1, f"deactivate 被调用 {plugin.deactivate_calls} 次，应至多一次")
    check(plugin.released == ["second", "first"], f"句柄未按 LIFO 逆序释放：{plugin.released}")
    check(
        all(item.released for item in plugin.disposables.values()),
        "停用后仍有未释放的句柄",
    )
    check(not instance.active, "停用后实例仍为 active")
    try:
        ctx.contributions("harness.point")
        problems.append("停用后 contributions() 未抛 StalePluginInstanceError")
    except StalePluginInstanceError:
        pass
    try:
        handle.ping()
        problems.append("停用前取得的服务句柄在停用后仍可调用")
    except StalePluginInstanceError:
        pass
    try:
        ctx.get_service("harness.service.conformance.a")
        problems.append("停用后 get_service 未抛 StalePluginInstanceError")
    except StalePluginInstanceError:
        pass
    try:
        ctx.publish("harness.topic", {"n": 2})
        problems.append("停用后 publish 未抛 StalePluginInstanceError")
    except StalePluginInstanceError:
        pass

    # 4. 激活失败：本次已注册句柄全部释放，零半残留
    failing = RecordingPlugin(fail_on_activate=True)
    try:
        activate(failing, plugin_id="conformance.fail")
        problems.append("激活抛异常未被传播")
    except RuntimeError:
        pass
    check(failing.released == ["second", "first"], f"激活失败未逆序释放：{failing.released}")

    # 5. 设置存储按 plugin_id 隔离
    first = activate(RecordingPlugin(), plugin_id="conformance.s1")
    second = activate(RecordingPlugin(), plugin_id="conformance.s2")
    first.context.settings_store().set("k", "v1")
    check(second.context.settings_store().get("k") is None, "设置存储未按 plugin_id 隔离")
    first.deactivate()
    second.deactivate()

    # 6. 状态快照形状
    snapshot = RecordingPlugin().export_state()
    check(isinstance(snapshot, dict) and "schema_version" in snapshot, "export_state 缺少 schema_version")

    return problems
