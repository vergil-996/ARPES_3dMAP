# -*- coding: utf-8 -*-
"""BandScope 2.0 统一异常层级与稳定错误码。

纯数据模块：零 Qt/VTK 导入，导入无副作用。所有服务回执、Agent 与 MCP 返回
都使用这里定义的英文错误码，并附带可直接展示给用户的中文 ``message``。

错误码取值与 ``docs/plans/full-pluginization-contracts.md`` §5 一一对应；``ok``
是回执里的成功码（见 §4.2 ``WorkspaceReceipt``），不属于错误。
"""
from __future__ import annotations

from enum import Enum
from typing import Any, Dict, Mapping, Optional


class ErrorCode(str, Enum):
    """稳定英文错误码。取值即回执与日志里出现的字符串。"""

    # 内核与生命周期
    LEGACY_API_UNSUPPORTED = "legacy_api_unsupported"
    MANIFEST_INVALID = "manifest_invalid"
    RESERVED_PLUGIN_ID = "reserved_plugin_id"
    MISSING_DEPENDENCY = "missing_dependency"
    CYCLIC_DEPENDENCY = "cyclic_dependency"
    SIGNATURE_INVALID = "signature_invalid"
    PROVIDER_CONFLICT = "provider_conflict"
    PROVIDER_QUARANTINED = "provider_quarantined"
    STALE_INSTANCE = "stale_instance"
    PLUGIN_NOT_LOADED = "plugin_not_loaded"
    ACTIVATION_FAILED = "activation_failed"
    RELOAD_ROLLED_BACK = "reload_rolled_back"
    EXTENSION_POINT_NOT_FOUND = "extension_point_not_found"
    CONTRIBUTION_NOT_FOUND = "contribution_not_found"
    CONTRIBUTION_CONFLICT = "contribution_conflict"
    VERSION_INCOMPATIBLE = "version_incompatible"
    PLUGIN_SUSPENDED = "plugin_suspended"
    REVISION_CONFLICT = "revision_conflict"
    MISSING_STEP_CONFIRMATION = "missing_step_confirmation"

    # 工作区与视图
    VIEW_LIMIT = "view_limit"
    SOURCE_NOT_FOUND = "source_not_found"
    INACTIVE_SOURCE = "inactive_source"
    PAGE_NOT_FOUND = "page_not_found"
    VIEW_NOT_FOUND = "view_not_found"
    NO_SOURCE_PAGE = "no_source_page"
    PROTECTED_PAGE = "protected_page"
    UNSUPPORTED_PAGE_KIND = "unsupported_page_kind"
    VIEW_NOT_OPEN = "view_not_open"

    # 数据与计算
    INPUT_UNAVAILABLE = "input_unavailable"
    DATA_GENERATION_STALE = "data_generation_stale"
    RESOURCE_LIMIT = "resource_limit"
    INVALID_PARAMS = "invalid_params"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"
    TASK_BUSY = "task_busy"
    OUTPUT_VALIDATION_FAILED = "output_validation_failed"

    # 画布与交互
    SURFACE_UNAVAILABLE = "surface_unavailable"
    TOOL_NOT_REGISTERED = "tool_not_registered"
    TOOL_PREEMPTED = "tool_preempted"
    INVALID_COORDINATES = "invalid_coordinates"
    OVERLAY_INVALID = "overlay_invalid"

    # 持久化、导出与授权
    RECIPE_INVALID = "recipe_invalid"
    PLUGIN_PROVIDER_MISSING = "plugin_provider_missing"
    UNSUPPORTED_FORMAT = "unsupported_format"
    FILE_EXISTS = "file_exists"
    NOT_AUTHORIZED = "not_authorized"
    CONFIRMATION_REQUIRED = "confirmation_required"
    SELFTEST_REQUIRED = "selftest_required"
    SELFTEST_FAILED = "selftest_failed"

    # 成功回执码（不是错误）
    OK = "ok"


class BandScopeError(Exception):
    """所有契约层异常的公共基类。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str = "",
        *,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(message or code.value)
        self.code = code
        self.message = message or code.value
        self.details: Dict[str, Any] = dict(details or {})

    def to_receipt(self) -> Dict[str, Any]:
        """转成可直接放进服务回执或 Agent/MCP 返回的纯数据字典。"""
        return {"ok": False, "code": self.code.value, "message": self.message, "details": dict(self.details)}


class _FixedCodeError(BandScopeError):
    """错误码固定的异常基类。"""

    _CODE = ErrorCode.OK

    def __init__(self, message: str = "", *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(self._CODE, message, details=details)


class ContractError(BandScopeError):
    """插件或核心服务提供者违反已冻结契约。"""


class StalePluginInstanceError(_FixedCodeError):
    """滞后回调命中已停用/已替换的插件实例。

    服务代理封口后必须立即抛出本异常（或返回 ``stale_instance`` 回执），
    绝不修改宿主状态。
    """

    _CODE = ErrorCode.STALE_INSTANCE


class CoreServiceFatalError(BandScopeError):
    """非默认核心提供者在运行期抛出致命错误，触发内核事务性回退。"""


class ManifestError(BandScopeError):
    """插件清单缺失字段、类型错误或声明互相矛盾。"""


class LegacyPluginRejected(_FixedCodeError):
    """面向 BandScope 1.x 旧接口（API 1–7）的插件被统一拦截。"""

    _CODE = ErrorCode.LEGACY_API_UNSUPPORTED


class ResourceLimitError(_FixedCodeError):
    """输入或输出超出统一资源预算。"""

    _CODE = ErrorCode.RESOURCE_LIMIT


class TaskCancelledError(_FixedCodeError):
    """任务被协作式取消。"""

    _CODE = ErrorCode.CANCELLED


class TaskTimeoutError(_FixedCodeError):
    """任务超出声明的时限。"""

    _CODE = ErrorCode.TIMEOUT


class NotAuthorizedError(_FixedCodeError):
    """当前授权档位不允许该操作。"""

    _CODE = ErrorCode.NOT_AUTHORIZED


class ConfirmationRequiredError(_FixedCodeError):
    """该操作在任何档位都必须由用户在界面上确认。"""

    _CODE = ErrorCode.CONFIRMATION_REQUIRED


class SelftestRequiredError(_FixedCodeError):
    """免确认热加载前必须先通过静态检查与离屏自测。"""

    _CODE = ErrorCode.SELFTEST_REQUIRED


class SelftestFailedError(_FixedCodeError):
    """离屏自测未通过。"""

    _CODE = ErrorCode.SELFTEST_FAILED


class ExtensionPointNotFoundError(_FixedCodeError):
    """请求的扩展点不存在或尚未定义。"""

    _CODE = ErrorCode.EXTENSION_POINT_NOT_FOUND


class ContributionNotFoundError(_FixedCodeError):
    """请求的扩展贡献不存在或已失效。"""

    _CODE = ErrorCode.CONTRIBUTION_NOT_FOUND


class VersionIncompatibleError(_FixedCodeError):
    """扩展点、贡献或依赖的版本不兼容。"""

    _CODE = ErrorCode.VERSION_INCOMPATIBLE


class RevisionConflictError(_FixedCodeError):
    """写入目标的修订号已过期。"""

    _CODE = ErrorCode.REVISION_CONFLICT
