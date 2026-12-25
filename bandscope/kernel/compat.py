# -*- coding: utf-8 -*-
"""BandScope 2.0 版本与兼容判定（纯数据，不导入任何插件源码）。

规则（包装在 ``bandscope.contracts.plugin.PluginManifestV2`` 之上）：

- 旧版清单（缺少 ``manifest_version``、``api_version`` 为整数 1–7 或
  ``requires_app`` 不满足 2.0.0）统一返回 ``LegacyPluginRejected`` 结构化结果，
  ``code = "legacy_api_unsupported"``，绝不尝试加载。
- 2.0 清单的 ``api_version`` 必须匹配内核支持的 2.x 范围（首版 ``"2.0"``）。
- ``requires_app`` 走 ``packaging.specifiers.SpecifierSet``；裸版本按精确匹配。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Optional, Tuple

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from bandscope.contracts.errors import ErrorCode, LegacyPluginRejected
from bandscope.contracts.plugin import API_VERSION

#: 内核目标应用版本。
KERNEL_APP_VERSION = "2.2.1"

#: 引入 ``extensions`` 扩展声明段与 ``contributes.source_transforms`` 的最低宿主版本。
EXTENSIONS_MIN_APP_VERSION = "2.0.6"
#: 最后一个不支持 ``extensions`` 段与 ``contributes.source_transforms`` 的旧版宿主。
PRE_EXTENSIONS_APP_VERSION = "2.0.5"

#: 内核支持的插件协议版本集合（首版只支持 2.0）。
SUPPORTED_API_VERSIONS: Tuple[str, ...] = (API_VERSION,)

#: 旧版 API 整数集合（1–7）。
LEGACY_API_VERSIONS: Tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)

_RANGE_CHARS = set("<>=!~,")


@dataclass(frozen=True)
class AppRequirement:
    """``requires_app`` 的解析结果。"""

    raw: str
    exact: bool = True
    version: Optional[Version] = None
    specifier: Optional[SpecifierSet] = None
    error: str = ""

    @property
    def valid(self) -> bool:
        return not self.error

    def accepts(self, app_version: str) -> bool:
        if not self.valid:
            return False
        try:
            candidate = Version(str(app_version).strip())
        except InvalidVersion:
            return False
        if self.exact:
            if self.version is None:
                return False
            return SpecifierSet(f"=={self.version}").contains(candidate)
        assert self.specifier is not None
        return self.specifier.contains(candidate)

    def describe(self) -> str:
        if not self.valid:
            return f"{self.raw}（无效声明：{self.error}）"
        return self.raw


def parse_requires_app(value: Any) -> AppRequirement:
    """解析 ``requires_app``；非法声明返回带 ``error`` 的结果，不抛异常。"""
    text = str(value or "").strip()
    if not text:
        return AppRequirement("", error="未声明所需的主程序版本")
    if any(char in _RANGE_CHARS for char in text):
        try:
            specifier = SpecifierSet(text)
        except InvalidSpecifier:
            return AppRequirement(text, exact=False, error=f"不是有效的版本范围：{text!r}")
        if not list(specifier):
            return AppRequirement(text, exact=False, error=f"版本范围为空：{text!r}")
        return AppRequirement(text, exact=False, specifier=specifier)
    try:
        version = Version(text)
    except InvalidVersion:
        return AppRequirement(text, error=f"不是有效的版本号：{text!r}")
    return AppRequirement(text, exact=True, version=version)


def version_declaration_accepts(declared: Any, target: str) -> bool:
    """判断一条版本声明（裸版本或范围）是否接受 ``target``。"""
    return parse_requires_app(declared).accepts(str(target))


def requires_app_excludes_version(requires_app: Any, excluded_version: str) -> bool:
    """判断 ``requires_app`` 是否合法且明确排除指定旧宿主版本。"""
    req = parse_requires_app(requires_app)
    if not req.valid:
        return False
    return not req.accepts(str(excluded_version))


def requires_app_at_least(requires_app: Any, min_version: str) -> bool:
    """判断 ``requires_app`` 是否合法且要求宿主版本不低于 ``min_version``（防止绕过如 ``>=2.0.0,!=2.0.5``）。"""
    req = parse_requires_app(requires_app)
    if not req.valid:
        return False
    target = sortable_version(min_version)
    if target is None:
        return False
    if req.exact:
        return req.version is not None and req.version >= target
    assert req.specifier is not None
    has_lower_bound = False
    for spec in req.specifier:
        op = spec.operator
        raw_v = spec.version
        if op in (">=", "~="):
            v = sortable_version(raw_v)
            if v is not None and v >= target:
                has_lower_bound = True
        elif op == ">":
            v = sortable_version(raw_v)
            if v is not None and (
                v >= target
                or (
                    len(target.release) >= 3
                    and len(v.release) >= 3
                    and v.release[:2] == target.release[:2]
                    and v.release[2] >= target.release[2] - 1
                )
            ):
                has_lower_bound = True
        elif op in ("==", "===") and not raw_v.endswith(".*"):
            v = sortable_version(raw_v)
            if v is not None and v >= target:
                has_lower_bound = True
    if not has_lower_bound:
        return False
    probes = ["0.0.1", "1.0.0"]
    if len(target.release) >= 3:
        major, minor, patch = target.release[0], target.release[1], target.release[2]
        for p in range(0, patch):
            probes.append(f"{major}.{minor}.{p}")
    return all(not req.accepts(p) for p in probes)


def evaluate_extension_version_compat(accepts: Any, point_version: Any) -> Tuple[bool, str]:
    """检查贡献声明的 ``accepts`` 范围是否兼容扩展点定义版本。"""
    req = parse_requires_app(accepts)
    if not req.valid:
        return False, f"无效的版本范围 {accepts!r}：{req.error}"
    pv = sortable_version(point_version)
    if pv is None:
        return False, f"无效的扩展点版本 {point_version!r}"
    if not req.accepts(str(pv)):
        return False, f"扩展点版本 {pv} 不满足贡献要求的 {req.describe()}"
    return True, ""


def is_supported_api_version(value: Any) -> bool:
    """``api_version`` 是否为内核支持的 2.x 字符串。"""
    if not isinstance(value, str):
        return False
    text = value.strip()
    if not text:
        return False
    if text in SUPPORTED_API_VERSIONS:
        return True
    # 允许 2.x：主版本必须为 2，其余为点分数字。
    parts = text.split(".")
    if len(parts) < 2 or parts[0] != "2":
        return False
    return all(part.isdigit() for part in parts[1:])


def _legacy_api_label(api_version: Any) -> str:
    if isinstance(api_version, bool):
        return "1"
    if isinstance(api_version, int):
        return str(api_version)
    if isinstance(api_version, str) and api_version.strip():
        return api_version.strip()
    return "1"


def legacy_message(api_version: Any) -> str:
    """统一的旧接口拒绝文案（与契约规范 §2.1 一致）。"""
    label = _legacy_api_label(api_version)
    return f"该插件面向 BandScope 1.x 旧接口（API {label}），BandScope 2.0 需要 2.0 协议的新版插件。"


def is_legacy_api_value(api_version: Any) -> bool:
    """``api_version`` 是否为旧版整数 1–7（或等价数字字符串）。"""
    if isinstance(api_version, bool):
        return False
    if isinstance(api_version, int):
        return api_version in LEGACY_API_VERSIONS
    if isinstance(api_version, str):
        text = api_version.strip()
        if text.isdigit():
            try:
                return int(text) in LEGACY_API_VERSIONS
            except ValueError:
                return False
    return False


def check_legacy(
    payload: Mapping[str, Any],
    *,
    app_version: str = KERNEL_APP_VERSION,
) -> Optional[LegacyPluginRejected]:
    """若清单属于 1.x 旧协议，返回 ``LegacyPluginRejected``；否则返回 None。

    绝不抛出、绝不导入插件源码。缺失 ``requires_app`` 或格式非法留给
    ``manifest.py`` 以 ``manifest_invalid`` 报告。
    """
    if not isinstance(payload, Mapping):
        return None
    manifest_version = payload.get("manifest_version")
    api_version = payload.get("api_version")
    if manifest_version != 2 or isinstance(manifest_version, bool):
        return LegacyPluginRejected(legacy_message(api_version))
    if is_legacy_api_value(api_version):
        return LegacyPluginRejected(legacy_message(api_version))
    requires_app = payload.get("requires_app")
    if isinstance(requires_app, str) and requires_app.strip():
        requirement = parse_requires_app(requires_app)
        if requirement.valid and not requirement.accepts(str(app_version)):
            return LegacyPluginRejected(
                f"该插件需要主程序 {requirement.describe()}，当前为 {app_version}。"
            )
    return None


@dataclass(frozen=True)
class CompatVerdict:
    """一次插件清单兼容判定的结果。"""

    ok: bool
    code: str = ErrorCode.OK.value
    message: str = ""
    legacy: bool = False
    api_ok: bool = True
    app_ok: bool = True
    details: Mapping[str, Any] = field(default_factory=dict)


def evaluate_compatibility(
    *,
    api_version: Any,
    requires_app: Any,
    app_version: str = KERNEL_APP_VERSION,
    supported_apis: Iterable[str] = SUPPORTED_API_VERSIONS,
) -> CompatVerdict:
    """判断 2.0 清单的接口版本与主程序版本声明。"""
    supported = tuple(str(item) for item in supported_apis)
    if is_legacy_api_value(api_version):
        message = legacy_message(api_version)
        return CompatVerdict(
            ok=False,
            code=ErrorCode.LEGACY_API_UNSUPPORTED.value,
            message=message,
            legacy=True,
            api_ok=False,
        )
    if not isinstance(api_version, str) or not api_version.strip():
        return CompatVerdict(
            ok=False,
            code=ErrorCode.MANIFEST_INVALID.value,
            message="插件清单缺少字符串类型的 api_version。",
            api_ok=False,
        )
    text = api_version.strip()
    if text not in supported and not (text.startswith("2.") and all(p.isdigit() for p in text.split(".")[1:])):
        return CompatVerdict(
            ok=False,
            code=ErrorCode.MANIFEST_INVALID.value,
            message=f"不支持的插件接口版本：{api_version!r}（当前支持 {'、'.join(supported)}）。",
            api_ok=False,
        )
    requirement = parse_requires_app(requires_app)
    if not requirement.valid:
        if not str(requires_app or "").strip():
            return CompatVerdict(
                ok=False,
                code=ErrorCode.MANIFEST_INVALID.value,
                message="插件清单缺少 requires_app 声明。",
                app_ok=False,
            )
        return CompatVerdict(
            ok=False,
            code=ErrorCode.LEGACY_API_UNSUPPORTED.value,
            message=legacy_message(api_version),
            legacy=True,
            app_ok=False,
        )
    if not requirement.accepts(str(app_version)):
        message = f"该插件需要主程序 {requirement.describe()}，当前为 {app_version}。"
        return CompatVerdict(
            ok=False,
            code=ErrorCode.LEGACY_API_UNSUPPORTED.value,
            message=message,
            legacy=True,
            app_ok=False,
        )
    return CompatVerdict(ok=True)


def sortable_version(value: Any) -> Optional[Version]:
    try:
        return Version(str(value or "").strip())
    except InvalidVersion:
        return None


def compare_versions(left: Any, right: Any) -> Optional[int]:
    left_version = sortable_version(left)
    right_version = sortable_version(right)
    if left_version is None or right_version is None:
        return None
    if left_version == right_version:
        return 0
    return -1 if left_version < right_version else 1
