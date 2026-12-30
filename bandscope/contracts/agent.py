# -*- coding: utf-8 -*-
"""Agent 2.0 契约：动态工具贡献、统一三档授权与离屏自测驱动。

纯数据模块：零 Qt/VTK 导入，导入无副作用。聊天工具集、离线参考与 MCP 工具列表
全部由实时注册表动态生成，不得在实现里手工硬编码枚举。

JSON 口径：``op_class``、授权档位与裁决在 Agent/MCP 返回里统一使用枚举的
小写取值（如 ``"first_load"``、``"auto"``、``"require_ui_confirm"``）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Callable, Dict, Mapping, Optional, Protocol, Sequence, Tuple


class AuthorizationClass(str, Enum):
    """操作类别。授权裁决按类别查表，模型永远不能自批强制确认类。"""

    READ = "read"
    PROJECT_EDIT = "project_edit"
    FIX_CODE = "fix_code"
    SENSITIVE = "sensitive"
    FIRST_LOAD = "first_load"
    RELOAD = "reload"
    EXPORT = "export"
    INSTALL = "install"
    REPLACE_CORE_PROVIDER = "replace_core_provider"
    CHOICE = "choice"


class AuthorizationLevel(str, Enum):
    """三档授权。"""

    ASK = "ask"
    AUTO = "auto"
    ALWAYS = "always"


class AuthorizationDecision(str, Enum):
    """一次操作在给定档位下的裁决结果。"""

    #: 每次询问用户。
    ASK = "ask"
    #: 自动放行。
    AUTO = "auto"
    #: 条件自动：必须先通过静态检查与离屏自测（内容摘要一致）。
    AUTO_IF_SELFTEST = "auto_if_selftest"
    #: 任何档位都强制界面点击确认，模型永不可自批。
    REQUIRE_UI_CONFIRM = "require_ui_confirm"
    #: 任何档位都强制用户选择，模型永不可替用户拍板。
    REQUIRE_USER_CHOICE = "require_user_choice"


#: 契约规范 §4.6.3 的完整三档授权矩阵。实现必须查这张表，不得各自解释。
AUTHORIZATION_MATRIX: Mapping[AuthorizationClass, Mapping[AuthorizationLevel, AuthorizationDecision]] = {
    AuthorizationClass.READ: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO,
    },
    AuthorizationClass.PROJECT_EDIT: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO,
    },
    AuthorizationClass.FIX_CODE: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO,
    },
    AuthorizationClass.SENSITIVE: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO,
    },
    AuthorizationClass.FIRST_LOAD: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO_IF_SELFTEST,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO_IF_SELFTEST,
    },
    AuthorizationClass.RELOAD: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.AUTO_IF_SELFTEST,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO_IF_SELFTEST,
    },
    AuthorizationClass.EXPORT: {
        AuthorizationLevel.ASK: AuthorizationDecision.ASK,
        AuthorizationLevel.AUTO: AuthorizationDecision.ASK,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.AUTO,
    },
    AuthorizationClass.INSTALL: {
        AuthorizationLevel.ASK: AuthorizationDecision.REQUIRE_UI_CONFIRM,
        AuthorizationLevel.AUTO: AuthorizationDecision.REQUIRE_UI_CONFIRM,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.REQUIRE_UI_CONFIRM,
    },
    AuthorizationClass.REPLACE_CORE_PROVIDER: {
        AuthorizationLevel.ASK: AuthorizationDecision.REQUIRE_UI_CONFIRM,
        AuthorizationLevel.AUTO: AuthorizationDecision.REQUIRE_UI_CONFIRM,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.REQUIRE_UI_CONFIRM,
    },
    AuthorizationClass.CHOICE: {
        AuthorizationLevel.ASK: AuthorizationDecision.REQUIRE_USER_CHOICE,
        AuthorizationLevel.AUTO: AuthorizationDecision.REQUIRE_USER_CHOICE,
        AuthorizationLevel.ALWAYS: AuthorizationDecision.REQUIRE_USER_CHOICE,
    },
}


def authorization_decision(op_class: AuthorizationClass, level: AuthorizationLevel) -> AuthorizationDecision:
    """查表返回裁决结果。未知类别或档位直接抛错，不做静默降级。"""
    try:
        return AUTHORIZATION_MATRIX[op_class][level]
    except KeyError as exc:
        raise ValueError(f"未知的授权类别或档位：{op_class!r} / {level!r}") from exc


def requires_user_confirmation(op_class: AuthorizationClass) -> bool:
    """该类别是否在任何档位都必须由用户在界面上确认。"""
    decisions = AUTHORIZATION_MATRIX.get(op_class, {})
    return any(
        decision in (AuthorizationDecision.REQUIRE_UI_CONFIRM, AuthorizationDecision.REQUIRE_USER_CHOICE)
        for decision in decisions.values()
    )


def requires_selftest(op_class: AuthorizationClass, level: AuthorizationLevel) -> bool:
    """该类别在给定档位下是否必须先通过静态检查与离屏自测。"""
    return authorization_decision(op_class, level) is AuthorizationDecision.AUTO_IF_SELFTEST


ACTION_SCOPES = ("manual", "internal", "external")
ACTION_ACCESS_VERSION = 1
ACTION_ACCESS_MIN_APP = "2.3.0"


@dataclass(frozen=True)
class AgentToolContribution:
    """``agent.tools`` 扩展点的贡献项。

    必须且只能提供 ``handler``（直接可调用）与 ``command_id``（经外壳命令表执行）之一，
    否则 Agent 拿到贡献后无法执行。``to_dict()`` 不含 ``handler``，可直接用于
    工具列表与离线参考。
    """

    tool_id: str
    title: str
    description_plain: str
    handler: Optional[Callable[[Mapping[str, Any]], Any]] = None
    command_id: Optional[str] = None
    parameters_schema: Mapping[str, Any] = field(default_factory=dict)
    unit_constraints: Mapping[str, Any] = field(default_factory=dict)
    #: None 表示适用于任意页型。
    applicable_page_kinds: Optional[Tuple[str, ...]] = None
    op_class: AuthorizationClass = AuthorizationClass.READ
    examples: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # JSON-backed plugins may supply the public string value. Normalize
        # it once so authorization and catalog serialization agree.
        if not isinstance(self.op_class, AuthorizationClass):
            object.__setattr__(self, "op_class", AuthorizationClass(self.op_class))
        if (self.handler is None) == (self.command_id is None):
            raise ValueError("AgentToolContribution 必须且只能提供 handler 或 command_id 之一")
        if self.command_id is not None and not self.command_id.strip():
            raise ValueError("command_id 不能为空字符串")
        for field_name in ("tool_id", "title", "description_plain"):
            if not getattr(self, field_name).strip():
                raise ValueError(f"{field_name} 不能为空")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tool_id": self.tool_id,
            "title": self.title,
            "description_plain": self.description_plain,
            "command_id": self.command_id,
            "parameters_schema": dict(self.parameters_schema),
            "unit_constraints": dict(self.unit_constraints),
            "applicable_page_kinds": None if self.applicable_page_kinds is None else list(self.applicable_page_kinds),
            "op_class": self.op_class.value,
            "examples": list(self.examples),
        }


@dataclass(frozen=True)
class SelfTestReport:
    """离屏自测的结构化报告。

    ``content_sha256`` 绑定当前工程内容摘要：代码一改，旧通过状态立即作废。
    """

    project_id: str
    content_sha256: str
    numeric_passed: bool
    interaction_passed: bool
    static_check_passed: bool = True
    details: Mapping[str, Any] = field(default_factory=dict)
    duration_seconds: float = 0.0

    @property
    def passed(self) -> bool:
        return self.static_check_passed and self.numeric_passed and self.interaction_passed

    def to_dict(self) -> Dict[str, Any]:
        return {
            "project_id": self.project_id,
            "content_sha256": self.content_sha256,
            "numeric_passed": self.numeric_passed,
            "interaction_passed": self.interaction_passed,
            "static_check_passed": self.static_check_passed,
            "passed": self.passed,
            "details": dict(self.details),
            "duration_seconds": self.duration_seconds,
        }


class TestHarnessDriver(Protocol):
    """离屏子进程 GUI/交互自测宿主交给 ``tests/ui_selftest.py::run`` 的驱动。

    子进程运行在 ``QT_QPA_PLATFORM=offscreen`` 下：2D 画布使用真实
    ``BandScopeFigureCanvas``，3D 画布使用 ``OffscreenCanvas3DTestSurface``
    （禁止在 offscreen 平台上嵌入原生 Win32 QVTK 窗口）。
    """

    def load_synthetic_data(self, kind: str) -> str:
        """``kind`` 取 ``"2d"``、``"3d"``、``"4d_scan"``。返回数据源 ID。"""

    def find_slot_widgets(self, slot_id: str, anchor_id: Optional[str] = None) -> Sequence[Any]:
        ...

    def click_widget(self, object_name_or_text: str) -> bool:
        ...

    def set_control_value(self, object_name: str, value: Any) -> bool:
        ...

    def dispatch_2d_pointer(
        self,
        view_id: str,
        phase: str,
        *,
        data_xy: Optional[Tuple[float, float]] = None,
        button: str = "left",
        modifiers: Sequence[str] = (),
    ) -> str:
        """返回工具回执（``consume`` / ``pass_through``）。"""

    def dispatch_3d_pointer(
        self,
        view_id: str,
        phase: str,
        *,
        viewport_xy: Optional[Tuple[float, float]] = None,
        ray: Optional[Any] = None,
        button: str = "left",
        modifiers: Sequence[str] = (),
    ) -> str:
        ...

    def workspace(self) -> Mapping[str, Any]:
        """视图数、空视图槽状态、复制页独立性、自定义交互页挂载与可见性。"""

    def overlays(self, view_id: str) -> Sequence[Mapping[str, Any]]:
        ...

    def trigger_hot_reload(self) -> Mapping[str, Any]:
        ...

    def unload_plugin(self) -> Mapping[str, Any]:
        """卸载后必须无泄漏线程、定时器或未释放句柄。"""
