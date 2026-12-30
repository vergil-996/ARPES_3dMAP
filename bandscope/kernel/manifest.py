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

from bandscope.contracts.agent import ACTION_ACCESS_MIN_APP, ACTION_ACCESS_VERSION, ACTION_SCOPES

from bandscope.contracts.errors import ErrorCode, LegacyPluginRejected, ManifestError
from bandscope.contracts.plugin import (
    API_VERSION,
    DependencyDeclaration,
    DependencyTargetKind,
    ExtensionContributionDeclaration,
    ExtensionPointDefinition,
    MANIFEST_VERSION,
    PluginContributions,
    PluginExtensionsDeclaration,
    PluginManifestV2,
    PluginOrigin,
    RESERVED_ID_PREFIX,
    SelfTestDeclaration,
    ServiceDeclaration,
    ServiceRole,
    validate_contribution_id,
    validate_extension_point_id,
    validate_plugin_id,
)
from bandscope.contracts.services import (
    CONTRIBUTION_FIELD_TO_EXTENSION_POINT,
    OFFICIAL_EXTENSION_POINT_OWNERS,
    PUBLIC_EXTENSION_POINT_SPECS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.kernel import compat as compat_module

MANIFEST_FILENAME = "plugin.json"

#: 唯一来源：直接从公共契约映射生成，含 ``source_transforms`` 等全部 10 项。
_CONTRIBUTION_FIELDS: Tuple[str, ...] = tuple(CONTRIBUTION_FIELD_TO_EXTENSION_POINT.keys())

#: 2.0.5 旧宿主仅识别这 9 项 contributes 字段；使用 ``source_transforms`` 或 ``extensions`` 需排除 2.0.5。
_LEGACY_205_CONTRIBUTION_FIELDS = frozenset(
    field for field in _CONTRIBUTION_FIELDS if field != "source_transforms"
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


def _parse_extensions(
    raw: Any,
    problems: List[str],
    *,
    plugin_id: str,
    consumes_services: Sequence[ServiceDeclaration],
) -> PluginExtensionsDeclaration:
    if raw is None:
        return PluginExtensionsDeclaration()
    if not isinstance(raw, Mapping):
        problems.append("extensions 必须是对象")
        return PluginExtensionsDeclaration()
    allowed_keys = ("defines", "contributes", "dependencies")
    unknown = [key for key in raw if key not in allowed_keys]
    if unknown:
        problems.append(f"extensions 含未知字段：{', '.join(sorted(str(k) for k in unknown))}")

    defines: List[ExtensionPointDefinition] = []
    seen_defines: set[str] = set()
    raw_defines = raw.get("defines")
    if raw_defines is not None:
        if not isinstance(raw_defines, list):
            problems.append("extensions.defines 必须是数组")
        else:
            for index, entry in enumerate(raw_defines):
                where = f"extensions.defines[{index}]"
                if not isinstance(entry, Mapping):
                    problems.append(f"{where} 必须是对象")
                    continue
                point_id = entry.get("id")
                id_probs = validate_extension_point_id(
                    point_id if isinstance(point_id, str) else "",
                    owner_plugin_id=plugin_id,
                    official_owners=OFFICIAL_EXTENSION_POINT_OWNERS,
                )
                if id_probs:
                    for item in id_probs:
                        problems.append(f"{where}.id：{item}")
                    continue
                point_id = str(point_id).strip()
                if point_id in seen_defines:
                    problems.append(f"{where}.id 重复定义：{point_id}")
                    continue
                seen_defines.add(point_id)
                version = entry.get("version")
                if not isinstance(version, str) or not version.strip():
                    problems.append(f"{where}.version 必须是非空字符串")
                    continue
                if compat_module.sortable_version(version) is None:
                    problems.append(f"{where}.version 不是有效的 PEP 440 版本号：{version!r}")
                    continue
                description = entry.get("description", "")
                if not isinstance(description, str):
                    problems.append(f"{where}.description 必须是字符串")
                    continue
                invocation = entry.get("invocation", "controlled")
                if invocation not in ("controlled", "legacy"):
                    problems.append(f"{where}.invocation 必须是 controlled 或 legacy")
                    continue
                input_schema = entry.get("input_schema", {})
                output_schema = entry.get("output_schema", {})
                if not isinstance(input_schema, Mapping):
                    problems.append(f"{where}.input_schema 必须是对象")
                    continue
                if not isinstance(output_schema, Mapping):
                    problems.append(f"{where}.output_schema 必须是对象")
                    continue
                defines.append(
                    ExtensionPointDefinition(
                        id=point_id,
                        version=version.strip(),
                        description=description,
                        input_schema=dict(input_schema),
                        output_schema=dict(output_schema),
                        invocation=invocation,
                        owner_plugin_id=plugin_id,
                    )
                )

    contributes: List[ExtensionContributionDeclaration] = []
    seen_contributes: set[Tuple[str, str]] = set()
    raw_contributes = raw.get("contributes")
    if raw_contributes is not None:
        if not isinstance(raw_contributes, list):
            problems.append("extensions.contributes 必须是数组")
        else:
            for index, entry in enumerate(raw_contributes):
                where = f"extensions.contributes[{index}]"
                if not isinstance(entry, Mapping):
                    problems.append(f"{where} 必须是对象")
                    continue
                point_id = entry.get("point")
                point_probs = validate_extension_point_id(
                    point_id if isinstance(point_id, str) else "",
                    owner_plugin_id="",
                    official_owners=OFFICIAL_EXTENSION_POINT_OWNERS,
                )
                if point_probs:
                    for item in point_probs:
                        problems.append(f"{where}.point：{item}")
                    continue
                point_id = str(point_id).strip()
                contrib_id = entry.get("id")
                cid_probs = validate_contribution_id(
                    contrib_id if isinstance(contrib_id, str) else "",
                    owner_plugin_id=plugin_id,
                )
                if cid_probs:
                    for item in cid_probs:
                        problems.append(f"{where}.id：{item}")
                    continue
                contrib_id = str(contrib_id).strip()
                if (point_id, contrib_id) in seen_contributes:
                    problems.append(f"{where} 重复贡献：({point_id}, {contrib_id})")
                    continue
                seen_contributes.add((point_id, contrib_id))
                accepts = entry.get("accepts")
                if not isinstance(accepts, str) or not accepts.strip():
                    problems.append(f"{where}.accepts 必须是非空版本范围字符串")
                    continue
                parsed_accepts = compat_module.parse_requires_app(accepts)
                if not parsed_accepts.valid:
                    problems.append(f"{where}.accepts 无法解析：{parsed_accepts.error}")
                    continue
                version = entry.get("version")
                if not isinstance(version, str) or not version.strip():
                    problems.append(f"{where}.version 必须是非空字符串")
                    continue
                if compat_module.sortable_version(version) is None:
                    problems.append(f"{where}.version 不是有效的 PEP 440 版本号：{version!r}")
                    continue
                entry_key = entry.get("entry")
                if not isinstance(entry_key, str) or not entry_key.strip():
                    problems.append(f"{where}.entry 必须是非空字符串")
                    continue
                entry_key = entry_key.strip()
                if ":" in entry_key or "/" in entry_key or "\\" in entry_key:
                    problems.append(f"{where}.entry 只能是插件内注册键，不得包含模块或路径分隔符：{entry_key!r}")
                    continue
                param_version = str(entry.get("param_version", "1")).strip() or "1"
                description = entry.get("description", "")
                if not isinstance(description, str):
                    problems.append(f"{where}.description 必须是字符串")
                    continue
                raw_dims = entry.get("applicable_dims", ())
                if raw_dims is None:
                    raw_dims = ()
                if not isinstance(raw_dims, (list, tuple)) or any(
                    not isinstance(item, str) or not item.strip() for item in raw_dims
                ):
                    problems.append(f"{where}.applicable_dims 必须是非空字符串数组")
                    continue
                metadata = entry.get("metadata", {})
                if metadata is None:
                    metadata = {}
                if not isinstance(metadata, Mapping):
                    problems.append(f"{where}.metadata 必须是对象")
                    continue
                contributes.append(
                    ExtensionContributionDeclaration(
                        point=point_id,
                        accepts=accepts.strip(),
                        id=contrib_id,
                        version=version.strip(),
                        entry=entry_key,
                        param_version=param_version,
                        description=description,
                        applicable_dims=tuple(item.strip() for item in raw_dims),
                        metadata=dict(metadata),
                    )
                )

    dependencies: List[DependencyDeclaration] = []
    seen_deps: set[Tuple[str, str]] = set()
    consumes_by_id = {item.service_id: item for item in consumes_services}
    raw_deps = raw.get("dependencies")
    if raw_deps is not None:
        if not isinstance(raw_deps, list):
            problems.append("extensions.dependencies 必须是数组")
        else:
            for index, entry in enumerate(raw_deps):
                where = f"extensions.dependencies[{index}]"
                if not isinstance(entry, Mapping):
                    problems.append(f"{where} 必须是对象")
                    continue
                kind_raw = entry.get("kind")
                try:
                    kind = DependencyTargetKind(str(kind_raw))
                except ValueError:
                    problems.append(f"{where}.kind 必须是 plugin、service 或 extension_point")
                    continue
                target = entry.get("target")
                if not isinstance(target, str) or not target.strip():
                    problems.append(f"{where}.target 必须是非空字符串")
                    continue
                target = target.strip()
                if (kind.value, target) in seen_deps:
                    problems.append(f"{where} 重复依赖声明：{kind.value}:{target}")
                    continue
                seen_deps.add((kind.value, target))
                version = entry.get("version", "")
                if version is None:
                    version = ""
                if not isinstance(version, str):
                    problems.append(f"{where}.version 必须是字符串")
                    continue
                version = version.strip()
                if version:
                    parsed_ver = compat_module.parse_requires_app(version)
                    if not parsed_ver.valid:
                        problems.append(f"{where}.version 无法解析：{parsed_ver.error}")
                        continue
                required = entry.get("required", False)
                if not isinstance(required, bool):
                    problems.append(f"{where}.required 必须是布尔值")
                    continue
                reason = entry.get("reason", "")
                if not isinstance(reason, str):
                    problems.append(f"{where}.reason 必须是字符串")
                    continue
                if kind is DependencyTargetKind.SERVICE and target in consumes_by_id:
                    legacy = consumes_by_id[target]
                    legacy_required = not legacy.optional
                    version_conflict = bool(version) and version != legacy.version
                    if required != legacy_required or version_conflict:
                        problems.append(
                            f"consumes_services 与 {where} 对服务 {target} 的声明冲突："
                            f"consumes_services(optional={legacy.optional}, version={legacy.version!r}) vs "
                            f"extensions.dependencies(required={required}, version={version!r})"
                        )
                        continue
                dependencies.append(
                    DependencyDeclaration(
                        kind=kind,
                        target=target,
                        version=version,
                        required=required,
                        reason=reason,
                    )
                )

    return PluginExtensionsDeclaration(
        defines=tuple(defines),
        contributes=tuple(contributes),
        dependencies=tuple(dependencies),
    )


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
    extensions = _parse_extensions(
        payload.get("extensions"),
        problems,
        plugin_id=plugin_id,
        consumes_services=consumes,
    )
    selftest = _parse_selftest(payload.get("selftest"), problems, source_dir=source_dir)

    uses_new_manifest_features = (not extensions.is_empty) or bool(contributions.source_transforms)
    if uses_new_manifest_features and origin is not PluginOrigin.BUNDLED:
        if isinstance(requires_app, str) and requires_app.strip():
            if not compat_module.requires_app_at_least(
                requires_app, compat_module.EXTENSIONS_MIN_APP_VERSION
            ):
                problems.append(
                    f"使用 extensions 或 contributes.source_transforms 的插件必须在 requires_app 中排除旧版宿主 "
                    f"{compat_module.PRE_EXTENSIONS_APP_VERSION} 及更早版本（例如 >=2.0.6,<3.0.0），当前为 {requires_app!r}"
                )

    access: Dict[str, str] = {}
    access_version = 0
    if "action_access" in payload:
        declaration = payload["action_access"]
        if not isinstance(declaration, Mapping):
            problems.append("action_access 必须是对象")
        else:
            if set(declaration) - {"version", "actions"}:
                problems.append("action_access 含未知字段")
            version_number = declaration.get("version")
            if type(version_number) is not int or version_number != ACTION_ACCESS_VERSION:
                problems.append("不支持的 action_access.version")
            access_version = ACTION_ACCESS_VERSION
            actions = declaration.get("actions", {})
            if not isinstance(actions, Mapping):
                problems.append("action_access.actions 必须是动作 ID 到使用范围的映射")
            else:
                declared = set(contributions.agent_tools) | set(contributions.canvas_tools)
                declared.update(item.id for item in extensions.contributes)
                for key, scope in actions.items():
                    if key not in declared or scope not in ACTION_SCOPES:
                        problems.append(f"未声明的动作或无效的使用范围：{key!r} / {scope!r}")
                    else:
                        access[key] = scope
        if origin is not PluginOrigin.BUNDLED and not compat_module.requires_app_at_least(
            requires_app, ACTION_ACCESS_MIN_APP
        ):
            problems.append(f"action_access 要求 requires_app 的下限至少为 {ACTION_ACCESS_MIN_APP}")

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
        extensions=extensions,
        permissions=tuple(permissions),
        selftest=selftest,
        origin=origin,
        action_access_version=access_version,
        action_access=access,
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


# --------------------------------------------------------------------------- 静态跨清单扩展兼容检查


@dataclass(frozen=True)
class StaticExtensionCheckIssue:
    """跨清单静态检查发现的单条问题或告警。"""

    code: str
    severity: str  # "error" | "warning"
    plugin_id: str
    message: str
    target: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "plugin_id": self.plugin_id,
            "target": self.target,
            "message": self.message,
        }


@dataclass(frozen=True)
class StaticContributionStatus:
    """静态检查解析出的单条扩展贡献状态。"""

    plugin_id: str
    point_id: str
    contribution_id: str
    version: str
    accepts: str
    entry: str
    owner_plugin_id: str
    point_version: str
    compatible: bool
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "point_id": self.point_id,
            "contribution_id": self.contribution_id,
            "version": self.version,
            "accepts": self.accepts,
            "entry": self.entry,
            "owner_plugin_id": self.owner_plugin_id,
            "point_version": self.point_version,
            "compatible": self.compatible,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ExtensionCompatibilityReport:
    """只读清单即可生成的跨插件扩展点、贡献与依赖兼容报告（绝不导入源码）。"""

    ok: bool
    points: Tuple[ExtensionPointDefinition, ...] = ()
    contributions: Tuple[StaticContributionStatus, ...] = ()
    issues: Tuple[StaticExtensionCheckIssue, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "points": [item.to_dict() for item in self.points],
            "contributions": [item.to_dict() for item in self.contributions],
            "issues": [item.to_dict() for item in self.issues],
        }


def inspect_manifest_extensions(
    sources: Sequence[PluginManifestV2 | Path | str],
    *,
    app_version: str = compat_module.KERNEL_APP_VERSION,
    include_builtin_specs: bool = True,
) -> ExtensionCompatibilityReport:
    """静态读取一组清单或目录，核对扩展点定义、贡献版本兼容与必需依赖。

    绝不导入任何插件 Python 源码。
    """
    manifests: List[PluginManifestV2] = []
    issues: List[StaticExtensionCheckIssue] = []

    for item in sources:
        if isinstance(item, PluginManifestV2):
            manifests.append(item)
            continue
        path = Path(item)
        if path.is_dir():
            loaded = load_manifest_dir(path, app_version=app_version)
        else:
            loaded = load_manifest_file(path, app_version=app_version)
        if not loaded.ok or loaded.manifest is None:
            issues.append(
                StaticExtensionCheckIssue(
                    code=loaded.code,
                    severity="error",
                    plugin_id=path.name,
                    message=loaded.message,
                )
            )
            continue
        manifests.append(loaded.manifest)

    manifests_by_id: Dict[str, PluginManifestV2] = {}
    for manifest in manifests:
        if manifest.id in manifests_by_id:
            issues.append(
                StaticExtensionCheckIssue(
                    code=ErrorCode.PROVIDER_CONFLICT.value,
                    severity="error",
                    plugin_id=manifest.id,
                    target=manifest.id,
                    message=f"发现重复的插件 ID：{manifest.id}",
                )
            )
            continue
        manifests_by_id[manifest.id] = manifest

    points_by_id: Dict[str, ExtensionPointDefinition] = {}
    if include_builtin_specs:
        for spec in PUBLIC_EXTENSION_POINT_SPECS:
            points_by_id[spec.point_id] = ExtensionPointDefinition(
                id=spec.point_id,
                version=spec.default_version,
                description=spec.description,
                invocation=spec.invocation,
                owner_plugin_id=spec.owner_plugin_id,
            )

    for manifest in manifests_by_id.values():
        for definition in manifest.extensions.defines:
            existing = points_by_id.get(definition.id)
            if existing is not None and existing.owner_plugin_id and existing.owner_plugin_id != manifest.id:
                issues.append(
                    StaticExtensionCheckIssue(
                        code=ErrorCode.CONTRIBUTION_CONFLICT.value,
                        severity="error",
                        plugin_id=manifest.id,
                        target=definition.id,
                        message=(
                            f"扩展点 {definition.id} 已被 {existing.owner_plugin_id} 定义，"
                            f"插件 {manifest.id} 不可重复定义"
                        ),
                    )
                )
                continue
            points_by_id[definition.id] = ExtensionPointDefinition(
                id=definition.id,
                version=definition.version,
                description=definition.description,
                input_schema=definition.input_schema,
                output_schema=definition.output_schema,
                invocation=definition.invocation,
                owner_plugin_id=manifest.id,
            )

    services_by_id: Dict[str, List[Tuple[str, ServiceDeclaration]]] = {}
    for manifest in manifests_by_id.values():
        for svc in manifest.provides_services:
            services_by_id.setdefault(svc.service_id, []).append((manifest.id, svc))

    contrib_statuses: List[StaticContributionStatus] = []
    seen_global_contribs: Dict[Tuple[str, str], str] = {}
    for manifest in manifests_by_id.values():
        for contrib in manifest.extensions.contributes:
            key = (contrib.point, contrib.id)
            if key in seen_global_contribs:
                other = seen_global_contribs[key]
                msg = f"贡献 {contrib.id} 在扩展点 {contrib.point} 上与插件 {other} 重复"
                issues.append(
                    StaticExtensionCheckIssue(
                        code=ErrorCode.CONTRIBUTION_CONFLICT.value,
                        severity="error",
                        plugin_id=manifest.id,
                        target=contrib.id,
                        message=msg,
                    )
                )
                contrib_statuses.append(
                    StaticContributionStatus(
                        plugin_id=manifest.id,
                        point_id=contrib.point,
                        contribution_id=contrib.id,
                        version=contrib.version,
                        accepts=contrib.accepts,
                        entry=contrib.entry,
                        owner_plugin_id=other,
                        point_version="",
                        compatible=False,
                        reason=msg,
                    )
                )
                continue
            seen_global_contribs[key] = manifest.id

            target_def = points_by_id.get(contrib.point)
            if target_def is None:
                msg = f"目标扩展点 {contrib.point} 未定义"
                issues.append(
                    StaticExtensionCheckIssue(
                        code=ErrorCode.EXTENSION_POINT_NOT_FOUND.value,
                        severity="warning",
                        plugin_id=manifest.id,
                        target=contrib.point,
                        message=msg,
                    )
                )
                contrib_statuses.append(
                    StaticContributionStatus(
                        plugin_id=manifest.id,
                        point_id=contrib.point,
                        contribution_id=contrib.id,
                        version=contrib.version,
                        accepts=contrib.accepts,
                        entry=contrib.entry,
                        owner_plugin_id="",
                        point_version="",
                        compatible=False,
                        reason=msg,
                    )
                )
                continue

            compat_ok, reason = compat_module.evaluate_extension_version_compat(
                contrib.accepts, target_def.version
            )
            if not compat_ok:
                issues.append(
                    StaticExtensionCheckIssue(
                        code=ErrorCode.VERSION_INCOMPATIBLE.value,
                        severity="warning",
                        plugin_id=manifest.id,
                        target=contrib.point,
                        message=f"贡献 {contrib.id} 与 {contrib.point} 不兼容：{reason}",
                    )
                )
            contrib_statuses.append(
                StaticContributionStatus(
                    plugin_id=manifest.id,
                    point_id=contrib.point,
                    contribution_id=contrib.id,
                    version=contrib.version,
                    accepts=contrib.accepts,
                    entry=contrib.entry,
                    owner_plugin_id=target_def.owner_plugin_id,
                    point_version=target_def.version,
                    compatible=compat_ok,
                    reason=reason,
                )
            )

    # 校验依赖声明（必需依赖缺失/版本不符为 error；可选依赖为 warning）
    for manifest in manifests_by_id.values():
        for dep in manifest.extensions.dependencies:
            severity = "error" if dep.required else "warning"
            if dep.kind is DependencyTargetKind.PLUGIN:
                target_manifest = manifests_by_id.get(dep.target)
                if target_manifest is None:
                    issues.append(
                        StaticExtensionCheckIssue(
                            code=ErrorCode.MISSING_DEPENDENCY.value,
                            severity=severity,
                            plugin_id=manifest.id,
                            target=dep.target,
                            message=f"插件 {manifest.id} 依赖的插件 {dep.target} 未安装",
                        )
                    )
                elif dep.version and not compat_module.version_declaration_accepts(
                    dep.version, target_manifest.version
                ):
                    issues.append(
                        StaticExtensionCheckIssue(
                            code=ErrorCode.VERSION_INCOMPATIBLE.value,
                            severity=severity,
                            plugin_id=manifest.id,
                            target=dep.target,
                            message=(
                                f"插件 {manifest.id} 要求插件 {dep.target} 版本 {dep.version}，"
                                f"当前为 {target_manifest.version}"
                            ),
                        )
                    )
            elif dep.kind is DependencyTargetKind.EXTENSION_POINT:
                point_def = points_by_id.get(dep.target)
                if point_def is None:
                    issues.append(
                        StaticExtensionCheckIssue(
                            code=ErrorCode.MISSING_DEPENDENCY.value,
                            severity=severity,
                            plugin_id=manifest.id,
                            target=dep.target,
                            message=f"插件 {manifest.id} 依赖的扩展点 {dep.target} 未定义",
                        )
                    )
                elif dep.version:
                    ok_ver, ver_reason = compat_module.evaluate_extension_version_compat(
                        dep.version, point_def.version
                    )
                    if not ok_ver:
                        issues.append(
                            StaticExtensionCheckIssue(
                                code=ErrorCode.VERSION_INCOMPATIBLE.value,
                                severity=severity,
                                plugin_id=manifest.id,
                                target=dep.target,
                                message=f"插件 {manifest.id} 依赖的扩展点 {dep.target} 版本不兼容：{ver_reason}",
                            )
                        )
            elif dep.kind is DependencyTargetKind.SERVICE:
                providers = services_by_id.get(dep.target, [])
                if not providers:
                    issues.append(
                        StaticExtensionCheckIssue(
                            code=ErrorCode.MISSING_DEPENDENCY.value,
                            severity=severity,
                            plugin_id=manifest.id,
                            target=dep.target,
                            message=f"插件 {manifest.id} 依赖的服务 {dep.target} 无提供者",
                        )
                    )
                elif dep.version and not any(
                    compat_module.version_declaration_accepts(dep.version, decl.version)
                    for _, decl in providers
                ):
                    issues.append(
                        StaticExtensionCheckIssue(
                            code=ErrorCode.VERSION_INCOMPATIBLE.value,
                            severity=severity,
                            plugin_id=manifest.id,
                            target=dep.target,
                            message=f"插件 {manifest.id} 要求服务 {dep.target} 版本 {dep.version}，无兼容提供者",
                        )
                    )

    has_errors = any(issue.severity == "error" for issue in issues)
    return ExtensionCompatibilityReport(
        ok=not has_errors,
        points=tuple(sorted(points_by_id.values(), key=lambda item: item.id)),
        contributions=tuple(contrib_statuses),
        issues=tuple(issues),
    )
