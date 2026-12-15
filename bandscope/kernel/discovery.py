# -*- coding: utf-8 -*-
"""随附插件与外部插件的静态发现（绝不导入插件源码）。

随附插件只从 ``bandscope/builtin/product_manifest.json``（R0 维护）读取，且仅
纳入 ``status`` 为 ``in_progress`` / ``implemented`` 的条目。本模块只读取 JSON
与目录清单，不执行任何插件 Python 代码。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode, ManifestError
from bandscope.contracts.plugin import PluginManifestV2, PluginOrigin
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module

PRODUCT_MANIFEST_FILENAME = "product_manifest.json"

#: 可加载的随附条目状态。
LOADABLE_STATUSES: Tuple[str, ...] = ("in_progress", "implemented")


@dataclass(frozen=True)
class CoreServiceDefault:
    service_id: str
    required: bool
    default_provider: str


@dataclass(frozen=True)
class BundledEntry:
    id: str
    directory: str
    title: str
    status: str
    required: bool
    provides_services: Tuple[str, ...]
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProductManifest:
    manifest_version: int
    product: str
    contracts_version: str
    target_app_version: str
    core_services: Tuple[CoreServiceDefault, ...]
    bundled_plugins: Tuple[BundledEntry, ...]
    path: Optional[Path] = None

    @property
    def defaults(self) -> Dict[str, str]:
        return {item.service_id: item.default_provider for item in self.core_services}

    @property
    def required_core_services(self) -> Tuple[str, ...]:
        return tuple(item.service_id for item in self.core_services if item.required)

    @property
    def optional_core_services(self) -> Tuple[str, ...]:
        return tuple(item.service_id for item in self.core_services if not item.required)

    def entry_for_id(self, plugin_id: str) -> Optional[BundledEntry]:
        for entry in self.bundled_plugins:
            if entry.id == plugin_id:
                return entry
        return None

    def entry_for_directory(self, directory: str) -> Optional[BundledEntry]:
        for entry in self.bundled_plugins:
            if entry.directory == directory:
                return entry
        return None

    def loadable_entries(self) -> Tuple[BundledEntry, ...]:
        return tuple(entry for entry in self.bundled_plugins if entry.status in LOADABLE_STATUSES)


@dataclass(frozen=True)
class DiscoveredPlugin:
    manifest: PluginManifestV2
    directory: Path
    origin: PluginOrigin
    bundled_entry: Optional[BundledEntry] = None

    @property
    def plugin_id(self) -> str:
        return self.manifest.id


@dataclass(frozen=True)
class DiscoveryIssue:
    source: str
    plugin_id: str
    code: str
    message: str
    directory: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "source": self.source,
            "plugin_id": self.plugin_id,
            "code": self.code,
            "message": self.message,
            "directory": self.directory,
        }


@dataclass(frozen=True)
class DiscoveryResult:
    plugins: Tuple[DiscoveredPlugin, ...] = ()
    issues: Tuple[DiscoveryIssue, ...] = ()
    skipped: Tuple[str, ...] = ()
    product_manifest: Optional[ProductManifest] = None

    def by_id(self) -> Dict[str, DiscoveredPlugin]:
        return {item.plugin_id: item for item in self.plugins}


def default_builtin_root() -> Path:
    return Path(__file__).resolve().parents[1] / "builtin"


def default_product_manifest_path() -> Path:
    return default_builtin_root() / PRODUCT_MANIFEST_FILENAME


def load_product_manifest(path: Optional[str | Path] = None) -> ProductManifest:
    """读取并校验随附插件总清单；损坏时抛 ``ManifestError``。"""
    manifest_path = Path(path) if path is not None else default_product_manifest_path()
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ManifestError(ErrorCode.MANIFEST_INVALID, f"无法读取随附插件清单：{exc}") from exc
    except ValueError as exc:
        raise ManifestError(ErrorCode.MANIFEST_INVALID, f"随附插件清单不是有效的 JSON：{exc}") from exc
    if not isinstance(payload, Mapping):
        raise ManifestError(ErrorCode.MANIFEST_INVALID, "随附插件清单顶层必须是对象。")
    manifest_version = payload.get("manifest_version")
    if manifest_version != 2 or isinstance(manifest_version, bool):
        raise ManifestError(ErrorCode.MANIFEST_INVALID, "随附插件清单 manifest_version 必须为 2。")

    core_services: List[CoreServiceDefault] = []
    seen_services = set()
    raw_services = payload.get("core_services", [])
    if not isinstance(raw_services, list):
        raise ManifestError(ErrorCode.MANIFEST_INVALID, "随附插件清单 core_services 必须是数组。")
    for index, item in enumerate(raw_services):
        if not isinstance(item, Mapping):
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"core_services[{index}] 必须是对象。")
        service_id = item.get("service_id")
        provider = item.get("default_provider")
        if not isinstance(service_id, str) or not service_id.strip():
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"core_services[{index}].service_id 无效。")
        if not isinstance(provider, str) or not provider.strip():
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"core_services[{index}].default_provider 无效。")
        if service_id in seen_services:
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"core_services 重复声明：{service_id}。")
        seen_services.add(service_id)
        required = bool(item.get("required", True))
        core_services.append(CoreServiceDefault(service_id=service_id.strip(), required=required, default_provider=provider.strip()))

    entries: List[BundledEntry] = []
    seen_ids = set()
    seen_dirs = set()
    raw_entries = payload.get("bundled_plugins", [])
    if not isinstance(raw_entries, list):
        raise ManifestError(ErrorCode.MANIFEST_INVALID, "随附插件清单 bundled_plugins 必须是数组。")
    for index, item in enumerate(raw_entries):
        if not isinstance(item, Mapping):
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins[{index}] 必须是对象。")
        plugin_id = item.get("id")
        directory = item.get("directory")
        status = item.get("status", "planned")
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins[{index}].id 无效。")
        if not isinstance(directory, str) or not directory.strip() or "/" in directory or "\\" in directory or directory in (".", ".."):
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins[{index}].directory 无效。")
        if status not in ("planned", "in_progress", "implemented"):
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins[{index}].status 无效：{status!r}。")
        if plugin_id in seen_ids:
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins id 重复：{plugin_id}。")
        if directory in seen_dirs:
            raise ManifestError(ErrorCode.MANIFEST_INVALID, f"bundled_plugins directory 重复：{directory}。")
        seen_ids.add(plugin_id)
        seen_dirs.add(directory)
        provides: List[str] = []
        raw_provides = item.get("provides_services", [])
        if isinstance(raw_provides, list):
            for svc in raw_provides:
                if isinstance(svc, Mapping) and isinstance(svc.get("service_id"), str):
                    provides.append(svc["service_id"].strip())
        entries.append(
            BundledEntry(
                id=plugin_id.strip(),
                directory=directory.strip(),
                title=str(item.get("title") or ""),
                status=str(status),
                required=bool(item.get("required", False)),
                provides_services=tuple(provides),
                raw=dict(item),
            )
        )

    for item in core_services:
        entry = next((e for e in entries if e.id == item.default_provider), None)
        if entry is None:
            raise ManifestError(
                ErrorCode.MANIFEST_INVALID,
                f"核心服务 {item.service_id} 的默认提供者 {item.default_provider} 未在随附插件清单中登记。",
            )
        if item.service_id not in entry.provides_services:
            raise ManifestError(
                ErrorCode.MANIFEST_INVALID,
                f"默认提供者 {entry.id} 未在 provides_services 中声明 {item.service_id}。",
            )

    return ProductManifest(
        manifest_version=2,
        product=str(payload.get("product") or "BandScope"),
        contracts_version=str(payload.get("contracts_version") or ""),
        target_app_version=str(payload.get("target_app_version") or compat_module.KERNEL_APP_VERSION),
        core_services=tuple(core_services),
        bundled_plugins=tuple(entries),
        path=manifest_path,
    )


def discover_bundled(
    *,
    product_manifest_path: Optional[str | Path] = None,
    builtin_root: Optional[str | Path] = None,
    app_version: Optional[str] = None,
) -> DiscoveryResult:
    """静态发现随附插件；只纳入 ``in_progress`` / ``implemented`` 条目。"""
    root = Path(builtin_root) if builtin_root is not None else default_builtin_root()
    manifest_path = Path(product_manifest_path) if product_manifest_path is not None else root / PRODUCT_MANIFEST_FILENAME
    try:
        product = load_product_manifest(manifest_path)
    except ManifestError as exc:
        return DiscoveryResult(
            issues=(
                DiscoveryIssue(
                    source="bundled",
                    plugin_id="",
                    code=exc.code.value,
                    message=exc.message,
                    directory=str(root),
                ),
            ),
        )
    version = str(app_version or product.target_app_version or compat_module.KERNEL_APP_VERSION)
    plugins: List[DiscoveredPlugin] = []
    issues: List[DiscoveryIssue] = []
    skipped: List[str] = []
    for entry in product.bundled_plugins:
        if entry.status not in LOADABLE_STATUSES:
            skipped.append(entry.id)
            continue
        directory = root / entry.directory
        if not directory.is_dir():
            issues.append(
                DiscoveryIssue(
                    source="bundled",
                    plugin_id=entry.id,
                    code=ErrorCode.MANIFEST_INVALID.value,
                    message=f"随附插件 {entry.id} 目录不存在：{directory}",
                    directory=str(directory),
                )
            )
            continue
        result = manifest_module.load_manifest_dir(directory, origin=PluginOrigin.BUNDLED, app_version=version)
        if not result.ok or result.manifest is None:
            issues.append(
                DiscoveryIssue(
                    source="bundled",
                    plugin_id=entry.id,
                    code=result.code,
                    message=result.message,
                    directory=str(directory),
                )
            )
            continue
        manifest = result.manifest
        if manifest.id != entry.id:
            issues.append(
                DiscoveryIssue(
                    source="bundled",
                    plugin_id=entry.id,
                    code=ErrorCode.MANIFEST_INVALID.value,
                    message=f"随附插件目录 {entry.directory} 的清单 id 为 {manifest.id}，与总清单 {entry.id} 不一致。",
                    directory=str(directory),
                )
            )
            continue
        declared = {item.service_id for item in manifest.provides_services}
        expected = set(entry.provides_services)
        if declared != expected:
            issues.append(
                DiscoveryIssue(
                    source="bundled",
                    plugin_id=entry.id,
                    code=ErrorCode.MANIFEST_INVALID.value,
                    message=f"随附插件 {entry.id} 声明的服务与总清单不一致。",
                    directory=str(directory),
                )
            )
            continue
        plugins.append(DiscoveredPlugin(manifest=manifest, directory=directory, origin=PluginOrigin.BUNDLED, bundled_entry=entry))
    return DiscoveryResult(
        plugins=tuple(plugins),
        issues=tuple(issues),
        skipped=tuple(skipped),
        product_manifest=product,
    )


def discover_external_root(
    root: str | Path,
    *,
    origin: PluginOrigin = PluginOrigin.LOCAL_UNSIGNED,
    app_version: str = compat_module.KERNEL_APP_VERSION,
) -> DiscoveryResult:
    """扫描一个外部插件根目录下的子目录（每个子目录含 plugin.json）。"""
    base = Path(root)
    plugins: List[DiscoveredPlugin] = []
    issues: List[DiscoveryIssue] = []
    if not base.is_dir():
        return DiscoveryResult()
    try:
        children = sorted((item for item in base.iterdir() if item.is_dir()), key=lambda p: p.name.casefold())
    except OSError as exc:
        return DiscoveryResult(
            issues=(DiscoveryIssue(source="external", plugin_id="", code=ErrorCode.MANIFEST_INVALID.value, message=f"无法读取插件目录：{exc}", directory=str(base)),)
        )
    for child in children:
        if child.name.startswith(".") or child.name == "__pycache__":
            continue
        if not (child / manifest_module.MANIFEST_FILENAME).is_file():
            continue
        result = manifest_module.load_manifest_dir(child, origin=origin, app_version=app_version)
        if not result.ok or result.manifest is None:
            # 尽量记录声明的插件 id，便于诊断。
            declared_id = ""
            try:
                raw = json.loads((child / manifest_module.MANIFEST_FILENAME).read_text(encoding="utf-8-sig"))
                if isinstance(raw, Mapping) and isinstance(raw.get("id"), str):
                    declared_id = raw["id"]
            except Exception:
                declared_id = ""
            issues.append(
                DiscoveryIssue(
                    source="external",
                    plugin_id=declared_id or child.name,
                    code=result.code,
                    message=result.message,
                    directory=str(child),
                )
            )
            continue
        manifest = result.manifest
        plugins.append(DiscoveredPlugin(manifest=manifest, directory=child, origin=origin))
    return DiscoveryResult(plugins=tuple(plugins), issues=tuple(issues))


def discover_all(
    *,
    product_manifest_path: Optional[str | Path] = None,
    builtin_root: Optional[str | Path] = None,
    external_roots: Sequence[str | Path] = (),
    app_version: Optional[str] = None,
) -> DiscoveryResult:
    """合并随附与外部发现结果；重复 ID 记录问题并保留先发现者。"""
    bundled = discover_bundled(product_manifest_path=product_manifest_path, builtin_root=builtin_root, app_version=app_version)
    version = app_version or (bundled.product_manifest.target_app_version if bundled.product_manifest else compat_module.KERNEL_APP_VERSION)
    plugins: List[DiscoveredPlugin] = list(bundled.plugins)
    issues: List[DiscoveryIssue] = list(bundled.issues)
    skipped: List[str] = list(bundled.skipped)
    seen_ids = {item.plugin_id for item in plugins}
    for root in external_roots:
        ext = discover_external_root(root, origin=PluginOrigin.LOCAL_UNSIGNED, app_version=version)
        issues.extend(ext.issues)
        for item in ext.plugins:
            if item.plugin_id in seen_ids:
                issues.append(
                    DiscoveryIssue(
                        source="external",
                        plugin_id=item.plugin_id,
                        code=ErrorCode.MANIFEST_INVALID.value,
                        message=f"插件 ID 重复：{item.plugin_id}（已忽略该外部目录 {item.directory}）",
                        directory=str(item.directory),
                    )
                )
                continue
            seen_ids.add(item.plugin_id)
            plugins.append(item)
    return DiscoveryResult(
        plugins=tuple(plugins),
        issues=tuple(issues),
        skipped=tuple(skipped),
        product_manifest=bundled.product_manifest,
    )
