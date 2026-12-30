# -*- coding: utf-8 -*-
"""插件协议 2.0：清单、基类、上下文与资源句柄。

纯数据模块：零 Qt/VTK 导入，导入无副作用。随附插件与外部插件实现完全相同的
``BandScopePlugin`` 接口；``origin`` 由内核按发现路径与验签结果赋值，
插件在 ``plugin.json`` 里自填的来源或权限声明一律不被信任。
"""
from __future__ import annotations

import abc
import logging
import re
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol, Sequence, Tuple, runtime_checkable

#: 清单版本号。2.0 彻底废弃旧版整数 ``api_version``（1/2/3/5/6/7）。
MANIFEST_VERSION = 2

#: 首版支持的插件协议版本。
API_VERSION = "2.0"

#: 2.0 插件统一声明的应用版本范围。
REQUIRES_APP = ">=2.0.0,<3.0.0"

#: 使用新扩展点 / 依赖声明段时要求的最低宿主版本（排除 2.0.5 及更旧宿主）。
EXTENSIONS_MIN_APP_VERSION = "2.0.6"
EXTENSIONS_REQUIRES_APP = ">=2.0.6,<3.0.0"

#: 仅 ``origin == "bundled"`` 可用的插件 ID 前缀。
RESERVED_ID_PREFIX = "builtin."

#: 插件 ID 命名规则。
PLUGIN_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")

#: 扩展点 / 贡献后缀命名规则。
EXTENSION_SUFFIX_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]{0,63}$")


class PluginOrigin(str, Enum):
    """插件来源分级，由内核赋值。"""

    BUNDLED = "bundled"
    OFFICIAL_SIGNED = "official_signed"
    LOCAL_UNSIGNED = "local_unsigned"
    TRIAL = "trial"


class ServiceRole(str, Enum):
    """``provides_services`` 的角色。"""

    EXTENSION = "extension"
    CORE_PROVIDER = "core_provider"


class DependencyTargetKind(str, Enum):
    """``extensions.dependencies`` 的目标类型。"""

    PLUGIN = "plugin"
    SERVICE = "service"
    EXTENSION_POINT = "extension_point"


class Disposable:
    """一次注册（服务、扩展点、事件订阅、叠加层……）的释放句柄。

    释放幂等：重复调用只生效一次。内核按 LIFO 逆序释放插件实例追踪的全部句柄。
    """

    __slots__ = ("_release", "_released", "label")

    def __init__(self, release: Callable[[], None], *, label: str = "") -> None:
        self._release = release
        self._released = False
        self.label = label

    @property
    def released(self) -> bool:
        return self._released

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._release()

    def __enter__(self) -> "Disposable":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


def noop_disposable(label: str = "") -> Disposable:
    """不需要释放动作的注册句柄。"""
    return Disposable(lambda: None, label=label)


@dataclass(frozen=True)
class ServiceDeclaration:
    """``provides_services`` / ``consumes_services`` 的单条声明。"""

    service_id: str
    version: str
    role: ServiceRole = ServiceRole.EXTENSION
    optional: bool = False


@dataclass(frozen=True)
class PluginContributions:
    """``contributes`` 段：插件向 10 个公共扩展点声明的贡献 ID。"""

    ui_slots: Tuple[str, ...] = ()
    page_types: Tuple[str, ...] = ()
    canvas_tools: Tuple[str, ...] = ()
    exporters: Tuple[str, ...] = ()
    agent_tools: Tuple[str, ...] = ()
    settings_pages: Tuple[str, ...] = ()
    volume_display_hooks: Tuple[str, ...] = ()
    shell_regions: Tuple[str, ...] = ()
    canvas_test_surfaces: Tuple[str, ...] = ()
    source_transforms: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ExtensionPointDefinition:
    """``extensions.defines`` 的单条扩展点静态定义。"""

    id: str
    version: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    invocation: str = "controlled"
    owner_plugin_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "version": self.version,
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "invocation": self.invocation,
            "owner_plugin_id": self.owner_plugin_id,
        }


@dataclass(frozen=True)
class ExtensionContributionDeclaration:
    """``extensions.contributes`` 的单条静态贡献声明。"""

    point: str
    accepts: str
    id: str
    version: str
    entry: str
    param_version: str = "1"
    description: str = ""
    applicable_dims: Tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "point": self.point,
            "accepts": self.accepts,
            "id": self.id,
            "version": self.version,
            "entry": self.entry,
            "param_version": self.param_version,
            "description": self.description,
            "applicable_dims": list(self.applicable_dims),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class DependencyDeclaration:
    """``extensions.dependencies`` 的单条依赖声明；默认可选（``required=False``）。"""

    kind: DependencyTargetKind
    target: str
    version: str = ""
    required: bool = False
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind.value,
            "target": self.target,
            "version": self.version,
            "required": self.required,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class PluginExtensionsDeclaration:
    """``extensions`` 段：自定义/具名扩展点定义、受控贡献与统一依赖声明。"""

    defines: Tuple[ExtensionPointDefinition, ...] = ()
    contributes: Tuple[ExtensionContributionDeclaration, ...] = ()
    dependencies: Tuple[DependencyDeclaration, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not (self.defines or self.contributes or self.dependencies)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "defines": [item.to_dict() for item in self.defines],
            "contributes": [item.to_dict() for item in self.contributes],
            "dependencies": [item.to_dict() for item in self.dependencies],
        }


@dataclass(frozen=True)
class ExtensionPointDescriptor:
    """运行期扩展点目录的只读描述。"""

    point_id: str
    version: str
    owner_plugin_id: str
    description: str = ""
    input_schema: Mapping[str, Any] = field(default_factory=dict)
    output_schema: Mapping[str, Any] = field(default_factory=dict)
    invocation: str = "controlled"
    available: bool = True
    unavailable_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "point_id": self.point_id,
            "version": self.version,
            "owner_plugin_id": self.owner_plugin_id,
            "description": self.description,
            "input_schema": dict(self.input_schema),
            "output_schema": dict(self.output_schema),
            "invocation": self.invocation,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
        }


@dataclass(frozen=True)
class ExtensionContributionDescriptor:
    """运行期扩展贡献目录的只读描述。"""

    point_id: str
    contribution_id: str
    version: str
    owner_plugin_id: str
    display_name: str = ""
    description: str = ""
    param_version: str = "1"
    accepts: str = ""
    entry: str = ""
    owner_version: str = ""
    point_version: str = ""
    available: bool = True
    unavailable_reason: str = ""
    applicable_dims: Tuple[str, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "point_id": self.point_id,
            "contribution_id": self.contribution_id,
            "display_name": self.display_name or self.contribution_id,
            "description": self.description,
            "version": self.version,
            "param_version": self.param_version,
            "accepts": self.accepts,
            "entry": self.entry,
            "owner_plugin_id": self.owner_plugin_id,
            "owner_version": self.owner_version,
            "point_version": self.point_version,
            "available": self.available,
            "unavailable_reason": self.unavailable_reason,
            "applicable_dims": list(self.applicable_dims),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class ExtensionInvocationContext:
    """受控贡献调用时传给实现方的最小上下文（不含其他插件的 PluginContext）。"""

    caller_plugin_id: str
    point_id: str
    contribution_id: str
    cancel: Any = None
    progress: Any = None
    metadata: Mapping[str, Any] = field(default_factory=dict)


@runtime_checkable
class ExtensionContributionHandle(Protocol):
    """绑定到当前实例代次的受控扩展调用句柄。"""

    @property
    def descriptor(self) -> ExtensionContributionDescriptor:
        ...

    @property
    def point_id(self) -> str:
        ...

    @property
    def contribution_id(self) -> str:
        ...

    @property
    def owner_plugin_id(self) -> str:
        ...

    @property
    def owner_token(self) -> str:
        ...

    def is_valid(self) -> bool:
        ...

    def invoke(
        self,
        request: Any = None,
        *,
        cancel: Any = None,
        progress: Any = None,
        **kwargs: Any,
    ) -> Any:
        ...


@runtime_checkable
class IExtensionHub(Protocol):
    """``PluginContext.extensions``：扩展点定义、受控注册、目录查询、解析与变更订阅。"""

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
        ...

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
        ...

    def list_points(self, *, available_only: bool = False) -> Sequence[ExtensionPointDescriptor]:
        ...

    def get_point(self, point_id: str) -> Optional[ExtensionPointDescriptor]:
        ...

    def list(self, point_id: str, *, available_only: bool = True) -> Sequence[ExtensionContributionDescriptor]:
        ...

    def resolve(self, point_id: str, contribution_id: str) -> ExtensionContributionHandle:
        ...

    def subscribe(self, point_id: str, handler: Callable[[Mapping[str, Any]], None]) -> Disposable:
        ...


@dataclass(frozen=True)
class SelfTestDeclaration:
    """``selftest`` 段：数值自测与离屏交互自测入口。"""

    numeric: Optional[str] = None
    interaction: Optional[str] = None


@dataclass(frozen=True)
class PluginManifestV2:
    """``plugin.json``（``manifest_version: 2``）解析后的纯数据形态。

    R0 裁定：本结构是清单的唯一数据定义，由 ``bandscope/kernel/manifest.py``
    负责解析与静态校验，其余模块（打包、目录、Agent 契约自省、架构守护测试）
    一律复用它，避免出现第二份清单模型。
    """

    id: str
    name: str
    version: str
    entry_point: str
    description: str = ""
    author: str = ""
    manifest_version: int = MANIFEST_VERSION
    api_version: str = API_VERSION
    requires_app: str = REQUIRES_APP
    provides_services: Tuple[ServiceDeclaration, ...] = ()
    consumes_services: Tuple[ServiceDeclaration, ...] = ()
    contributes: PluginContributions = field(default_factory=PluginContributions)
    extensions: PluginExtensionsDeclaration = field(default_factory=PluginExtensionsDeclaration)
    permissions: Tuple[str, ...] = ()
    selftest: SelfTestDeclaration = field(default_factory=SelfTestDeclaration)
    #: 由内核按发现路径与验签结果赋值，不取自 ``plugin.json``。
    origin: Optional[PluginOrigin] = None
    #: 0 为旧声明。版本 1 中未列出的动作仅供手动使用。
    action_access_version: int = 0
    action_access: Mapping[str, str] = field(default_factory=dict)

    @property
    def declares_core_provider(self) -> bool:
        return any(
            isinstance(item, ServiceDeclaration)
            and item.role is ServiceRole.CORE_PROVIDER
            and item.service_id.startswith("core.")
            for item in self.provides_services
        )


@dataclass(frozen=True)
class StateSnapshot:
    """热重载或提供者切换时传递的轻量状态快照。

    ``payload`` 必须是纯 JSON 兼容字典。
    """

    plugin_id: str
    instance_token: str
    schema_version: int
    payload: Mapping[str, Any]


@runtime_checkable
class PluginSettingsStore(Protocol):
    """按 ``plugin_id`` 隔离的持久化键值存储。"""

    def get(self, key: str, default: Any = None) -> Any:
        ...

    def set(self, key: str, value: Any) -> None:
        ...

    def delete(self, key: str) -> None:
        ...

    def all(self) -> Mapping[str, Any]:
        ...

    def clear(self) -> None:
        ...


@runtime_checkable
class PluginContext(Protocol):
    """内核在 ``activate()`` 时交给插件的唯一上下文。

    所有注册返回的 ``Disposable`` 都由上下文自动追踪；``activate`` 抛异常时
    内核逆序释放本次已注册的全部句柄，保证零半残留。插件进入 ``deactivating`` /
    ``inactive`` 之后，任何滞后回调经 ``get_service`` 取得的句柄都会立即抛
    ``StalePluginInstanceError`` 或返回 ``stale_instance`` 回执。
    """

    plugin_id: str
    version: str
    origin: PluginOrigin
    is_trial: bool
    instance_token: str
    #: 只读资源根目录；禁止写入临时副本目录。
    data_dir: Path
    logger: logging.Logger

    def get_service(self, service_id: str, *, required: bool = True) -> Any:
        ...

    def register_service(self, service_id: str, impl: Any, *, version: str) -> Disposable:
        ...

    def contribute(self, extension_point: str, item: Any) -> Disposable:
        ...

    def contributions(self, extension_point: str) -> Sequence[Any]:
        """只读查询扩展点当前的全部贡献项（按注册顺序）。

        插件的分派逻辑（页面构造、工具解析、导出器选择等）必须经这里读取注册表，
        不得自行维护第二份清单。
        """

    def subscribe(self, event_topic: str, handler: Callable[..., None]) -> Disposable:
        ...

    def publish(self, event_topic: str, payload: Mapping[str, Any]) -> None:
        ...

    def track(self, disposable: Disposable) -> Disposable:
        ...

    def settings_store(self) -> PluginSettingsStore:
        ...

    @property
    def extensions(self) -> IExtensionHub:
        ...


class BandScopePlugin(abc.ABC):
    """所有随附插件与外部插件的唯一公共基类。不强制任何 UI 面板方法。"""

    @abc.abstractmethod
    def activate(self, ctx: PluginContext) -> None:
        """注册服务、扩展点、UI 贡献与事件订阅。

        若本方法抛异常，内核自动逆序释放本次已注册的全部句柄。
        """

    def deactivate(self) -> None:
        """可选清理钩子（停止自管资源）。

        内核在调用之后会自动封口 ``PluginContext`` 并释放全部由上下文追踪的
        ``Disposable``。每个实例保证至多调用一次。
        """
        return None

    def export_state(self) -> Optional[Dict[str, Any]]:
        """可选：热重载（Trial Reload）或提供者切换时的轻量可序列化状态快照。

        必须返回纯 JSON 兼容字典并带 ``schema_version``。
        """
        return None

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """可选：在热重载新实例 ``activate()`` 之后由内核调用。

        若抛出异常，内核记录告警并让新实例保持干净默认态，不得导致重载失败崩溃。
        """
        return None


def validate_plugin_id(plugin_id: str, *, origin: Optional[PluginOrigin] = None) -> List[str]:
    """返回插件 ID 的问题列表（空列表表示通过）。纯函数，便于内核与测试复用。"""
    problems: List[str] = []
    if not isinstance(plugin_id, str) or not PLUGIN_ID_PATTERN.match(plugin_id):
        problems.append("id 必须匹配 ^[a-z][a-z0-9_.-]{1,63}$")
        return problems
    if plugin_id.startswith(RESERVED_ID_PREFIX) and origin is not PluginOrigin.BUNDLED:
        problems.append("builtin.* 前缀仅允许出现在 origin == bundled 的随附插件中")
    return problems


def validate_extension_point_id(
    point_id: str,
    *,
    owner_plugin_id: str = "",
    official_owners: Optional[Mapping[str, str]] = None,
) -> List[str]:
    """校验扩展点 ID 的命名与所有权。"""
    problems: List[str] = []
    if not isinstance(point_id, str) or not point_id.strip():
        return ["扩展点 id 必须是非空字符串"]
    text = point_id.strip()
    owners = dict(official_owners or {})
    if text in owners:
        expected_owner = owners[text]
        if owner_plugin_id and owner_plugin_id != expected_owner:
            problems.append(
                f"公共扩展点 {text} 归属 {expected_owner}，插件 {owner_plugin_id} 无权定义"
            )
        return problems
    if text.startswith(("ext.", "ui.", "agent.", "core.", "kernel.")):
        problems.append(f"扩展点 {text} 使用了保留前缀，未登记为公共扩展点")
        return problems
    if ":" not in text:
        problems.append(f"插件自定义扩展点必须使用 <plugin_id>:<name> 形式：{text}")
        return problems
    prefix, suffix = text.split(":", 1)
    if not PLUGIN_ID_PATTERN.match(prefix) or not EXTENSION_SUFFIX_PATTERN.match(suffix):
        problems.append(f"扩展点 id 格式非法：{text}")
        return problems
    if owner_plugin_id and prefix != owner_plugin_id:
        problems.append(f"扩展点 {text} 命名空间必须与定义插件 {owner_plugin_id} 一致")
    return problems


def validate_contribution_id(contribution_id: str, *, owner_plugin_id: str = "") -> List[str]:
    """校验贡献 ID 的命名与所有权（必须归属插件自身命名空间）。"""
    problems: List[str] = []
    if not isinstance(contribution_id, str) or not contribution_id.strip():
        return ["贡献 id 必须是非空字符串"]
    text = contribution_id.strip()
    if ":" in text:
        prefix, suffix = text.split(":", 1)
    elif "." in text:
        prefix, suffix = text.split(".", 1)
    else:
        return [f"贡献 id 必须包含插件命名空间前缀（<plugin_id>:<name>）：{text}"]
    if not suffix or not EXTENSION_SUFFIX_PATTERN.match(suffix):
        problems.append(f"贡献 id 后缀格式非法：{text}")
    if owner_plugin_id and not (text.startswith(f"{owner_plugin_id}:") or text.startswith(f"{owner_plugin_id}.")):
        problems.append(f"贡献 {text} 必须位于插件 {owner_plugin_id} 的命名空间下")
    return problems
