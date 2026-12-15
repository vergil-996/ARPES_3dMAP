# -*- coding: utf-8 -*-
"""Manifest v2 静态解析与校验（绝不导入插件源码）。

清单数据模型的唯一定义在 ``bandscope.contracts.plugin.PluginManifestV2``；
本模块只负责读取、校验并返回该模型（R0 裁定第 1 条）。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from packaging.version import InvalidVersion, Version

from bandscope.contracts.errors import ErrorCode, LegacyPluginRejected, ManifestError
from bandscope.contracts.plugin import (
    API_VERSION,
    MANIFEST_VERSION,
    PluginContributions,
    PluginManifestV2,
    PluginOrigin,
    RESERVED_ID_PREFIX,
    SelfTestDeclaration,
    ServiceDeclaration,
    ServiceRole,
    validate_plugin_id,
)
from bandscope.contracts.services import SERVICE_CONTRACT_VERSION
from bandscope.kernel import compat as compat_module

MANIFEST_FILENAME = "plugin.json"

_CONTRIBUTION_FIELDS: Tuple[str, ...] = (
    "ui_slots",
    "page_types",
    "canvas_tools",
    "exporters",
    "agent_tools",
    "settings_pages",
    "volume_display_hooks",
    "shell_regions",
    "canvas_test_surfaces",
)

#: 2.0 自测文件白名单（打包与清单校验共用）。
SELFTEST_FILES: Tuple[str, ...] = ("tests/selftest.json", "tests/ui_selftest.py")


@dataclass(frozen=True)
class ManifestLoadResult:
    """静态清单读取与校验的结构化结果。"""

    ok: bool
    code: str
    message: str
    manifest: Optional[PluginManifestV2] = None
    path: Optional[Path] = None
    problems: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "path": str(self.path) if self.path is not None else None,
            "problems": list(self.problems),
        }


def _fail(code: ErrorCode, message: str, *, problems: Sequence[str] = (), path: Optional[Path] = None) -> ManifestLoadResult:
    return ManifestLoadResult(
        ok=False,
        code=code.value,
        message=message,
        manifest=None,
        path=path,
        problems=tuple(problems) or (message,),
    )


def _safe_relative_path(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    text = value.strip().replace("\\", "/")
    if not text or text.startswith("/") or text.endswith("/"):
        return None
    parts = text.split("/")
    for part in parts:
        if not part or part in (".", "..") or part.startswith("."):
            return None
    return text


def _parse_service_declarations(
    raw: Any,
    *,
    field_name: str,
    problems: List[str],
    is_provides: bool = True,
) -> Tuple[ServiceDeclaration, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        problems.append(f"{field_name} 必须是数组")
        return ()
    items: List[ServiceDeclaration] = []
    seen = set()
    for index, entry in enumerate(raw):
        where = f"{field_name}[{index}]"
        if not isinstance(entry, Mapping):
            problems.append(f"{where} 必须是对象")
            continue
        service_id = entry.get("service_id")
        if not isinstance(service_id, str) or not service_id.strip():
            problems.append(f"{where}.service_id 必须是非空字符串")
            continue
        service_id = service_id.strip()
        if service_id in seen:
            problems.append(f"{where}.service_id 重复：{service_id}")
            continue
        seen.add(service_id)
        version = entry.get("version")
        if not isinstance(version, str) or not version.strip():
            problems.append(f"{where}.version 必须是非空字符串")
            continue
        role_value = entry.get("role", ServiceRole.EXTENSION.value)
        try:
            role = ServiceRole(role_value)
        except ValueError:
            problems.append(f"{where}.role 必须是 extension 或 core_provider")
            continue
        optional = entry.get("optional", False)
        if not isinstance(optional, bool):
            problems.append(f"{where}.optional 必须是布尔值")
            continue
        if service_id.startswith("core."):
            if is_provides and role is not ServiceRole.CORE_PROVIDER:
                problems.append(f"{where}：核心服务 {service_id} 必须以 role=core_provider 声明")
                continue
            if service_id in (
                "core.shell", "core.workspace", "core.data", "core.compute",
                "core.canvas", "core.persistence", "core.export", "core.updates", "core.agent",
            ) and not compat_module.version_declaration_accepts(version, SERVICE_CONTRACT_VERSION):
                problems.append(
                    f"{where}：核心服务 {service_id} 的声明版本 {version!r} 不满足契约版本 {SERVICE_CONTRACT_VERSION}"
                )
                continue
        items.append(ServiceDeclaration(service_id=service_id, version=version.strip(), role=role, optional=optional))
    return tuple(items)


def _parse_contributions(raw: Any, problems: List[str]) -> PluginContributions:
    if raw is None:
        return PluginContributions()
    if not isinstance(raw, Mapping):
        problems.append("contributes 必须是对象")
        return PluginContributions()
    unknown = [key for key in raw if key not in _CONTRIBUTION_FIELDS]
    if unknown:
        problems.append(f"contributes 含未知字段：{', '.join(sorted(str(k) for k in unknown))}")
    values: Dict[str, Tuple[str, ...]] = {}
    for field_name in _CONTRIBUTION_FIELDS:
        value = raw.get(field_name)
        if value is None:
            values[field_name] = ()
            continue
        if not isinstance(value, (list, tuple)):
            problems.append(f"contributes.{field_name} 必须是字符串数组")
            values[field_name] = ()
            continue
        cleaned: List[str] = []
        for item in value:
            if not isinstance(item, str) or not item.strip():
                problems.append(f"contributes.{field_name} 只能包含非空字符串")
                continue
            cleaned.append(item.strip())
        values[field_name] = tuple(cleaned)
    return PluginContributions(**values)


def _parse_selftest(raw: Any, problems: List[str], *, source_dir: Optional[Path]) -> SelfTestDeclaration:
    if raw is None:
        return SelfTestDeclaration()
    if not isinstance(raw, Mapping):
        problems.append("selftest 必须是对象")
        return SelfTestDeclaration()
    numeric = raw.get("numeric")
    interaction = raw.get("interaction")
    parsed_numeric: Optional[str] = None
    parsed_interaction: Optional[str] = None
    for label, value, suffix in (("numeric", numeric, ".json"), ("interaction", interaction, ".py")):
        if value is None:
            continue
        relative = _safe_relative_path(value)
        if relative is None or not relative.endswith(suffix):
            problems.append(f"selftest.{label} 必须是安全的相对路径且以 {suffix} 结尾")
            continue
        if relative != f"tests/{Path(relative).name}" and not relative.startswith("tests/"):
            problems.append(f"selftest.{label} 必须位于 tests/ 目录：{relative}")
            continue
        if relative not in SELFTEST_FILES:
            problems.append(f"selftest.{label} 不在 2.0 自测白名单 {SELFTEST_FILES} 中：{relative}")
            continue
        if source_dir is not None and not (Path(source_dir) / relative).is_file():
            problems.append(f"selftest.{label} 声明的文件不存在：{relative}")
            continue
        if label == "numeric":
            parsed_numeric = relative
        else:
            parsed_interaction = relative
    return SelfTestDeclaration(numeric=parsed_numeric, interaction=parsed_interaction)


def validate_manifest_payload(
    payload: Any,
    *,
    origin: Optional[PluginOrigin] = None,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    source_dir: Optional[Path] = None,
) -> ManifestLoadResult:
    """静态校验一份 ``plugin.json`` 内容；任何问题都转成结构化结果。"""
    if not isinstance(payload, Mapping):
        return _fail(ErrorCode.MANIFEST_INVALID, "插件清单顶层必须是 JSON 对象。")

    legacy = compat_module.check_legacy(payload, app_version=app_version)
    if legacy is not None:
        return _fail(ErrorCode.LEGACY_API_UNSUPPORTED, legacy.message)

    problems: List[str] = []
    if payload.get("manifest_version") != MANIFEST_VERSION or isinstance(payload.get("manifest_version"), bool):
        problems.append(f"manifest_version 必须为整数 {MANIFEST_VERSION}")

    api_version = payload.get("api_version")
    if not isinstance(api_version, str) or not api_version.strip():
        problems.append(f"api_version 必须为字符串 {API_VERSION!r}")
    elif not compat_module.is_supported_api_version(api_version):
        problems.append(f"api_version {api_version!r} 不在支持的 2.x 范围内")

    requires_app = payload.get("requires_app")
    if not isinstance(requires_app, str) or not requires_app.strip():
        problems.append("requires_app 必须是非空字符串")
    else:
        requirement = compat_module.parse_requires_app(requires_app)
        if not requirement.valid:
            problems.append(f"requires_app 无法解析：{requirement.error}")
        elif not requirement.accepts(str(app_version)):
            problems.append(f"requires_app {requires_app!r} 不满足当前主程序版本 {app_version}")

    plugin_id = payload.get("id")
    if not isinstance(plugin_id, str) or not plugin_id.strip():
        problems.append("id 必须是非空字符串")
        plugin_id = ""
    else:
        plugin_id = plugin_id.strip()
        id_problems = validate_plugin_id(plugin_id, origin=origin)
        for item in id_problems:
            if plugin_id.startswith(RESERVED_ID_PREFIX) and origin is not PluginOrigin.BUNDLED:
                return _fail(
                    ErrorCode.RESERVED_PLUGIN_ID,
                    f"外部插件不得使用保留前缀 builtin.*：{plugin_id}",
                    problems=tuple(id_problems),
                    path=Path(source_dir) / MANIFEST_FILENAME if source_dir is not None else None,
                )
            problems.append(item)

    name = payload.get("name")
    if not isinstance(name, str) or not name.strip():
        problems.append("name 必须是非空字符串")
        name = ""

    version = payload.get("version")
    if not isinstance(version, str) or not version.strip():
        problems.append("version 必须是非空字符串")
    else:
        try:
            Version(version.strip())
        except InvalidVersion:
            problems.append(f"version 不是有效的 PEP 440 版本号：{version!r}")

    entry_point = payload.get("entry_point")
    entry_module = entry_symbol = ""
    if not isinstance(entry_point, str) or ":" not in entry_point:
        problems.append("entry_point 必须形如 module:Symbol")
    else:
        module_part, symbol_part = entry_point.split(":", 1)
        module_part = module_part.strip()
        symbol_part = symbol_part.strip()
        module_ok = bool(module_part) and all(
            part.isidentifier() for part in module_part.split(".")
        )
        if not module_ok or not symbol_part.isidentifier():
            problems.append(f"entry_point 非法：{entry_point!r}")
        else:
            entry_module, entry_symbol = module_part, symbol_part
            if source_dir is not None:
                entry_file = Path(source_dir) / f"{module_part.replace('.', '/')}.py"
                if not entry_file.is_file():
                    problems.append(f"找不到入口模块：{module_part.replace('.', '/')}.py")

    description = payload.get("description", "")
    if not isinstance(description, str):
        problems.append("description 必须是字符串")
        description = ""
    author = payload.get("author", "")
    if not isinstance(author, str):
        problems.append("author 必须是字符串")
        author = ""

    provides = _parse_service_declarations(
        payload.get("provides_services"), field_name="provides_services", problems=problems, is_provides=True
    )
    consumes = _parse_service_declarations(
        payload.get("consumes_services"), field_name="consumes_services", problems=problems, is_provides=False
    )
    contributions = _parse_contributions(payload.get("contributes"), problems)
    selftest = _parse_selftest(payload.get("selftest"), problems, source_dir=source_dir)

    permissions_raw = payload.get("permissions", [])
    permissions: List[str] = []
    if permissions_raw is None:
        permissions_raw = []
    if not isinstance(permissions_raw, (list, tuple)):
        problems.append("permissions 必须是字符串数组")
    else:
        for item in permissions_raw:
            if not isinstance(item, str) or not item.strip():
                problems.append("permissions 只能包含非空字符串")
                continue
            permissions.append(item.strip())

    manifest_path = Path(source_dir) / MANIFEST_FILENAME if source_dir is not None else None
    if problems:
        return _fail(
            ErrorCode.MANIFEST_INVALID,
            "插件清单校验失败：" + "；".join(problems[:3]),
            problems=tuple(problems),
            path=manifest_path,
        )

    manifest = PluginManifestV2(
        id=plugin_id,
        name=name.strip(),
        version=version.strip(),
        entry_point=f"{entry_module}:{entry_symbol}",
        description=description,
        author=author,
        manifest_version=MANIFEST_VERSION,
        api_version=api_version.strip(),
        requires_app=requires_app.strip(),
        provides_services=provides,
        consumes_services=consumes,
        contributes=contributions,
        permissions=tuple(permissions),
        selftest=selftest,
        origin=origin,
    )
    return ManifestLoadResult(
        ok=True,
        code=ErrorCode.OK.value,
        message="",
        manifest=manifest,
        path=manifest_path,
    )


def load_manifest_file(
    path: str | Path,
    *,
    origin: Optional[PluginOrigin] = None,
    app_version: str = compat_module.KERNEL_APP_VERSION,
) -> ManifestLoadResult:
    """读取并校验一份 ``plugin.json`` 文件（静态解析，不导入源码）。"""
    manifest_path = Path(path)
    source_dir = manifest_path.parent if manifest_path.name == MANIFEST_FILENAME else manifest_path.parent
    try:
        raw = manifest_path.read_bytes()
    except OSError as exc:
        return _fail(ErrorCode.MANIFEST_INVALID, f"无法读取插件清单：{exc}", path=manifest_path)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        return _fail(ErrorCode.MANIFEST_INVALID, f"插件清单不是有效的 UTF-8 文本：{exc}", path=manifest_path)
    try:
        payload = json.loads(text)
    except ValueError as exc:
        return _fail(ErrorCode.MANIFEST_INVALID, f"插件清单不是有效的 JSON：{exc}", path=manifest_path)
    result = validate_manifest_payload(payload, origin=origin, app_version=app_version, source_dir=source_dir)
    if result.manifest is None and result.code == ErrorCode.MANIFEST_INVALID.value:
        return ManifestLoadResult(
            ok=False,
            code=result.code,
            message=result.message,
            manifest=None,
            path=manifest_path,
            problems=result.problems,
        )
    return ManifestLoadResult(
        ok=result.ok,
        code=result.code,
        message=result.message,
        manifest=result.manifest,
        path=manifest_path,
        problems=result.problems,
    )


def load_manifest_dir(
    directory: str | Path,
    *,
    origin: Optional[PluginOrigin] = None,
    app_version: str = compat_module.KERNEL_APP_VERSION,
) -> ManifestLoadResult:
    """从插件目录读取 ``plugin.json``。"""
    plugin_dir = Path(directory)
    manifest_path = plugin_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return _fail(
            ErrorCode.MANIFEST_INVALID,
            f"插件目录缺少 {MANIFEST_FILENAME}：{plugin_dir}",
            path=manifest_path,
        )
    return load_manifest_file(manifest_path, origin=origin, app_version=app_version)


def require_manifest_payload(
    payload: Any,
    *,
    origin: Optional[PluginOrigin] = None,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    source_dir: Optional[Path] = None,
) -> PluginManifestV2:
    """校验失败时抛出 ``BandScopeError`` 子类（``LegacyPluginRejected`` / ``ManifestError``）。"""
    result = validate_manifest_payload(payload, origin=origin, app_version=app_version, source_dir=source_dir)
    if result.ok and result.manifest is not None:
        return result.manifest
    if result.code == ErrorCode.LEGACY_API_UNSUPPORTED.value:
        raise LegacyPluginRejected(result.message)
    raise ManifestError(ErrorCode(result.code), result.message, details={"problems": list(result.problems)})


def split_entry_point(manifest: PluginManifestV2) -> Tuple[str, str]:
    """返回 (entry_module, entry_symbol)。"""
    module_part, symbol_part = manifest.entry_point.split(":", 1)
    return module_part.strip(), symbol_part.strip()
