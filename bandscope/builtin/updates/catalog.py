# -*- coding: utf-8 -*-
"""官方插件目录（2.0 协议）：解析、验签、缓存、版本选择与下载。

从旧 `bandscope.extensions.catalog` 迁入 `builtin.updates` 并按 2.0 清单协议适配：

- 目录仍跟随主程序 Release 发布，是唯一的在线插件来源；目录自身签名（用途前缀
  `plugins-index`），验签失败就禁用本次在线安装；
- 目录只列**不可变** Release 资源地址；同一 `id/version` 出现不同内容直接拒绝；
- 稳定目录默认只推荐稳定版本（不选预发布、不自动降级）；本地非标准版本仍可展示，
  但不参与在线“最新版本”比较；
- 2.0 条目声明 `requires_app`（PEP 440 版本区间，如 `>=2.0.0,<3.0.0`）与字符串
  `api_version`（如 `"2.0"`）；宿主在 `host` 段声明目标 `app_version` 与
  `api_versions` 集合；
- 签名校验与缓存逻辑完整保留：sidecar `.sig`、`catalog_cache_dir()` 跟随扩展根隔离、
  修订号低于缓存时拒绝替换、损坏缓存读取为空。

本模块不导入 Qt；界面线程与进度由调用方负责。
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Protocol, Sequence, Tuple

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from bandscope.app_metadata import APP_NAME, APP_VERSION
from bandscope.builtin.updates import net
from bandscope.builtin.updates.trust import (
    PURPOSE_CATALOG,
    PURPOSE_PLUGIN,
    TrustError,
    sidecar_path,
    verify_file,
)
from bandscope.builtin.updates.update_service import GitHubReleaseClient, ReleaseInfo
from bandscope.contracts.plugin import PLUGIN_ID_PATTERN, RESERVED_ID_PREFIX

CATALOG_FILENAME = "plugins-index.json"
CATALOG_SCHEMA = 1

#: 目录自身的下载上限（计划规定 2 MiB）。
MAX_CATALOG_BYTES = 2 * 1024 * 1024
#: 单个插件包的下载上限（与解包上限一致：64 MiB）。
MAX_PLUGIN_PACKAGE_BYTES = 64 * 1024 * 1024
#: 签名 sidecar 的下载上限；只装一个 Base64 签名。
NET_SIGNATURE_LIMIT = 8 * 1024

STATUS_INSTALLABLE = "installable"
STATUS_UPDATE_AVAILABLE = "update_available"
STATUS_UP_TO_DATE = "up_to_date"
STATUS_INCOMPATIBLE = "incompatible"
STATUS_NOT_IN_CATALOG = "not_in_catalog"


class CatalogError(Exception):
    """目录缺失、结构不合法、验签失败或与本地状态冲突。"""


# --------------------------------------------------------------------------- 版本与兼容判定


@dataclass(frozen=True)
class CompatibilityVerdict:
    ok: bool
    reason: str = ""


def parse_version(value) -> Optional[Version]:
    text = str(value or "").strip()
    if text[:1] in ("v", "V"):
        text = text[1:]
    if not text:
        return None
    try:
        return Version(text)
    except InvalidVersion:
        return None


def is_prerelease(value) -> bool:
    parsed = parse_version(value)
    return bool(parsed is not None and parsed.is_prerelease)


def sortable_version(value) -> Optional[Version]:
    return parse_version(value)


def compare_versions(left, right) -> int:
    left_parsed = parse_version(left)
    right_parsed = parse_version(right)
    if left_parsed is None or right_parsed is None:
        raise CatalogError(f"无法比较版本号：{left!r} 与 {right!r}")
    if left_parsed == right_parsed:
        return 0
    return -1 if left_parsed < right_parsed else 1


def normalize_api_version(value) -> str:
    """统一接口版本文本：`2.0` / `"2.0"` / `2` / `"2"` 均归一成字符串。"""
    if isinstance(value, bool) or value is None:
        raise CatalogError("接口版本无效。")
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return str(value).strip()
    if isinstance(value, int):
        return str(value)
    text = str(value).strip()
    if not text:
        raise CatalogError("接口版本无效。")
    return text


def _parse_api_version(value, what: str) -> str:
    if isinstance(value, bool) or value is None:
        raise CatalogError(f"{what}必须是接口版本字符串。")
    try:
        return normalize_api_version(value)
    except CatalogError as exc:
        raise CatalogError(f"{what}必须是接口版本字符串。") from exc


def requires_app_matches(requires_app: str, app_version: str) -> bool:
    spec_text = str(requires_app or "").strip()
    if not spec_text:
        return False
    try:
        specifier = SpecifierSet(spec_text)
    except InvalidSpecifier:
        return False
    version = parse_version(app_version)
    if version is None:
        return False
    try:
        return bool(specifier.contains(version, prereleases=True))
    except InvalidSpecifier:
        return False


def evaluate_compatibility(
    *,
    requires_app: str,
    api_version,
    app_version: str,
    supported_apis: Sequence[str],
) -> CompatibilityVerdict:
    """2.0 兼容判定：应用版本区间 + 接口版本集合。"""
    if not requires_app_matches(requires_app, app_version):
        return CompatibilityVerdict(
            False,
            f"需要应用版本 {requires_app or '（未声明）'}，目标宿主为 {app_version}。",
        )
    try:
        api_text = normalize_api_version(api_version)
    except CatalogError:
        return CompatibilityVerdict(False, "插件没有声明有效的接口版本。")
    supported = set()
    for item in supported_apis or ():
        try:
            supported.add(normalize_api_version(item))
        except CatalogError:
            continue
    if api_text not in supported:
        wanted = "、".join(sorted(supported)) or "（空）"
        return CompatibilityVerdict(
            False,
            f"需要接口版本 {api_text}，目标宿主只支持 {wanted}。",
        )
    return CompatibilityVerdict(True, "")


# --------------------------------------------------------------------------- 数据模型


@dataclass(frozen=True)
class CatalogAsset:
    """目录里指向某个不可变 Release 资源的引用。"""

    name: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class CatalogEntry:
    """一条插件版本记录（2.0 协议）。"""

    plugin_id: str
    name: str
    version: str
    requires_app: str
    api_version: str
    package: CatalogAsset
    signature: Optional[CatalogAsset] = None
    notes: str = ""
    localized: Mapping[str, Mapping[str, str]] = field(default_factory=dict, hash=False)

    def _localized(self, language: str, key: str, original: str) -> str:
        return (self.localized.get(language, {}).get(key)
                or self.localized.get("en", {}).get(key) or original)

    def localized_name(self, language: str) -> str:
        return self._localized(language, "name", self.name)

    def localized_notes(self, language: str) -> str:
        return self._localized(language, "notes", self.notes)

    @property
    def signed(self) -> bool:
        """是否带有可验证的签名资源；没有的按“历史未签名包”对待。"""
        return self.signature is not None

    @property
    def sortable_version(self) -> Optional[Version]:
        return sortable_version(self.version)


@dataclass(frozen=True)
class Catalog:
    """解析后的官方目录。"""

    revision: int
    generated_at: str
    host_version: str
    host_api_versions: Tuple[str, ...]
    entries: Tuple[CatalogEntry, ...]
    schema: int = CATALOG_SCHEMA

    def for_plugin(self, plugin_id: str) -> List[CatalogEntry]:
        return [entry for entry in self.entries if entry.plugin_id == plugin_id]

    def stable_versions(self, plugin_id: str) -> List[CatalogEntry]:
        """该插件可排序的稳定版本，按版本升序。"""
        items = [
            entry
            for entry in self.for_plugin(plugin_id)
            if entry.sortable_version is not None and not is_prerelease(entry.version)
        ]
        return sorted(items, key=lambda entry: entry.sortable_version)


# --------------------------------------------------------------------------- 解析与校验


def _require_mapping(value, what: str) -> dict:
    if not isinstance(value, dict):
        raise CatalogError(f"{what}必须是 JSON 对象。")
    return value


def _parse_int(value, what: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise CatalogError(f"{what}必须是整数。") from exc


def _parse_asset(value, what: str, *, limit: int) -> CatalogAsset:
    data = _require_mapping(value, what)
    name = str(data.get("name") or "").strip()
    url = str(data.get("url") or "").strip()
    if not net.valid_filename(name):
        raise CatalogError(f"{what}的文件名无效：{name!r}")
    if not url:
        raise CatalogError(f"{what}缺少下载地址。")
    try:
        net.ensure_https_download_url(url)
    except net.NetworkError as exc:
        raise CatalogError(f"{what}的下载地址不可信：{exc}") from exc
    size = _parse_int(data.get("size") or 0, f"{what}的大小")
    if size < 0 or size > limit:
        raise CatalogError(f"{what}的大小超出允许范围：{size} 字节。")
    sha256 = net.normalize_sha256(data.get("sha256"))
    if not sha256:
        raise CatalogError(f"{what}缺少有效的 SHA-256。")
    return CatalogAsset(name=name, url=url, size=size, sha256=sha256)


def _parse_plugin_id(value) -> str:
    text = str(value or "").strip()
    if not PLUGIN_ID_PATTERN.fullmatch(text):
        raise CatalogError(f"插件 ID 无效：{value!r}")
    if text.startswith(RESERVED_ID_PREFIX):
        raise CatalogError(f"目录不能提供保留的随附插件 ID：{text}")
    return text


def _parse_localized(value) -> dict[str, dict[str, str]]:
    """Optional display metadata. Keep original fields for older signed catalogues."""
    result = {}
    if isinstance(value, dict):
        for locale, fields in value.items():
            if isinstance(fields, dict):
                result[locale] = {
                    key: fields[key].strip() for key in ("name", "notes")
                    if isinstance(fields.get(key), str) and fields[key].strip()
                }
    return result


def _parse_entry(value) -> CatalogEntry:
    data = _require_mapping(value, "插件记录")
    plugin_id = _parse_plugin_id(data.get("id"))
    version_text = str(data.get("version") or "").strip()
    if parse_version(version_text) is None:
        raise CatalogError(f"{plugin_id} 的版本号无效：{version_text!r}")
    signature = None
    if data.get("signature"):
        signature = _parse_asset(
            data["signature"], f"{plugin_id} 的签名", limit=NET_SIGNATURE_LIMIT
        )
    return CatalogEntry(
        plugin_id=plugin_id,
        name=str(data.get("name") or plugin_id),
        version=version_text,
        requires_app=str(data.get("requires_app") or ""),
        api_version=_parse_api_version(data.get("api_version"), f"{plugin_id} 的 api_version"),
        package=_parse_asset(
            data.get("package"), f"{plugin_id} 的插件包", limit=MAX_PLUGIN_PACKAGE_BYTES
        ),
        signature=signature,
        notes=str(data.get("notes") or ""),
        localized=_parse_localized(data.get("localized")),
    )


def parse_catalog(payload) -> Catalog:
    """解析目录字节；结构不合法、schema 未知或记录自相矛盾都直接拒绝。"""
    if isinstance(payload, (bytes, bytearray)):
        try:
            text = bytes(payload).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CatalogError("插件目录不是有效的 UTF-8 文本。") from exc
    else:
        text = str(payload)
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise CatalogError("插件目录不是有效的 JSON。") from exc
    data = _require_mapping(raw, "插件目录")

    schema = _parse_int(data.get("schema"), "目录 schema")
    if schema != CATALOG_SCHEMA:
        raise CatalogError(
            f"插件目录 schema {schema} 不受支持（当前支持 {CATALOG_SCHEMA}）。"
        )
    revision = _parse_int(data.get("revision"), "目录修订号")
    host = _require_mapping(data.get("host"), "目录的宿主信息")
    host_version = str(host.get("app_version") or "").strip()
    if not host_version:
        raise CatalogError("目录没有声明目标宿主版本。")
    raw_apis = host.get("api_versions")
    if raw_apis is None:
        raw_apis = host.get("api_version")
    if isinstance(raw_apis, (str, int)):
        raw_apis = [raw_apis]
    if not isinstance(raw_apis, (list, tuple)) or not raw_apis:
        raise CatalogError("目录没有声明支持的接口版本集合。")
    host_apis = tuple(_parse_api_version(item, "宿主接口版本") for item in raw_apis)

    raw_entries = data.get("plugins")
    if not isinstance(raw_entries, list):
        raise CatalogError("插件目录的 plugins 必须是列表。")
    entries: List[CatalogEntry] = []
    seen: dict = {}
    for item in raw_entries:
        entry = _parse_entry(item)
        key = (entry.plugin_id, entry.version)
        previous = seen.get(key)
        if previous is not None and previous.package.sha256 != entry.package.sha256:
            # 同一 id/version 出现不同内容：历史聚合出错，不能默默挑一个。
            raise CatalogError(
                f"目录里 {entry.plugin_id} {entry.version} 出现了不同内容的包；"
                "聚合历史记录时必须保持同一版本内容不变。"
            )
        seen[key] = entry
        entries.append(entry)
    return Catalog(
        revision=revision,
        generated_at=str(data.get("generated_at") or ""),
        host_version=host_version,
        host_api_versions=host_apis,
        entries=tuple(entries),
        schema=schema,
    )


def load_catalog(path, *, trusted_keys=None) -> Catalog:
    """读取并**验签**一份目录文件；签名不过就不返回内容。"""
    target = Path(path)
    try:
        payload = target.read_bytes()
    except OSError as exc:
        raise CatalogError(f"无法读取插件目录：{exc}") from exc
    if len(payload) > MAX_CATALOG_BYTES:
        raise CatalogError("插件目录超出大小上限，已拒绝。")
    try:
        verify_file(target, purpose=PURPOSE_CATALOG, trusted_keys=trusted_keys)
    except TrustError as exc:
        raise CatalogError(f"插件目录验签失败：{exc}") from exc
    return parse_catalog(payload)


# --------------------------------------------------------------------------- 缓存


def _default_data_root() -> Path:
    """隔离友好的应用数据根：测试设置 `BANDSCOPE_EXTENSION_ROOT` 时跟随其父目录。"""
    override = os.environ.get("BANDSCOPE_EXTENSION_ROOT", "").strip()
    if override:
        root = Path(override).expanduser()
        if root.name.lower() == "extensions":
            return root.parent
        return root
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME


def catalog_cache_dir(directory: Optional[Path] = None) -> Path:
    """目录缓存的落点：默认跟随扩展根隔离，也允许显式目录。"""
    if directory is not None:
        return Path(directory)
    return _default_data_root() / "plugins"


def _cache_meta_path(directory: Path) -> Path:
    return Path(directory) / f"{CATALOG_FILENAME}.meta"


def checked_cache_files(folder: Path) -> tuple[Path, Path, Path]:
    """三件套一起预检，任一位置有链接就不读写、清理其他文件。"""
    net.check_directory(folder)
    index = folder / CATALOG_FILENAME
    files = (index, sidecar_path(index), _cache_meta_path(folder))
    for path in files:
        try:
            net.file_identity(path, single_link=True)
        except FileNotFoundError:
            pass
    return files


def read_cached_catalog(
    directory: Optional[Path] = None, *, trusted_keys=None
) -> Optional[Catalog]:
    """读取本地缓存的目录；缓存缺失、损坏或验签失败时返回 None（不抛异常）。"""
    folder = catalog_cache_dir(directory)
    try:
        path, _, _ = checked_cache_files(folder)
        payload = path.read_bytes()
        catalog = parse_catalog(payload)
    except (OSError, ValueError, CatalogError):
        return None
    # 缓存也要能验签：断网时展示的仍是“最后一次验证通过”的内容。
    try:
        verify_file(path, purpose=PURPOSE_CATALOG, trusted_keys=trusted_keys)
    except TrustError:
        return None
    return catalog


def cached_verified_at(directory: Optional[Path] = None) -> str:
    folder = catalog_cache_dir(directory)
    try:
        _, _, meta = checked_cache_files(folder)
        payload = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(payload.get("verified_at") or "") if isinstance(payload, dict) else ""


def store_cached_catalog(
    catalog: Catalog,
    payload: bytes,
    signature: bytes,
    *,
    directory: Optional[Path] = None,
    verified_at: str = "",
    trusted_keys: Optional[Mapping[str, str]] = None,
) -> bool:
    """写入缓存；修订号低于本机已接受值时拒绝替换。返回是否写入。"""
    folder = catalog_cache_dir(directory)
    targets = checked_cache_files(folder)
    existing = read_cached_catalog(folder, trusted_keys=trusted_keys)
    if existing is not None and catalog.revision < existing.revision:
        return False
    folder.mkdir(parents=True, exist_ok=True)
    meta = json.dumps({"revision": catalog.revision, "verified_at": verified_at},
                      ensure_ascii=False, indent=2).encode("utf-8")
    # 所有内容先在同目录独立写好，避免跟随被换入的文件链接或截断已有文件。
    with ExitStack() as cleanup:
        staged = []
        for content in (payload, signature, meta):
            with tempfile.NamedTemporaryFile(dir=folder, prefix=".bandscope-", delete=False) as f:
                temporary = Path(f.name)
                cleanup.callback(net.discard_created, temporary, net.file_identity(temporary))
                f.write(content)
                staged.append(temporary)
        checked_cache_files(folder)
        for source, target in zip(staged, targets):
            os.replace(source, target)
    return True


# --------------------------------------------------------------------------- 版本选择


@dataclass(frozen=True)
class CatalogMatch:
    """某个插件在目录里的匹配结论。"""

    plugin_id: str
    status: str
    entry: Optional[CatalogEntry] = None
    installed_version: str = ""
    reason: str = ""

    @property
    def can_install(self) -> bool:
        return self.entry is not None and self.status in (
            STATUS_INSTALLABLE,
            STATUS_UPDATE_AVAILABLE,
        )


def match_catalog_entry(
    catalog: Catalog,
    plugin_id: str,
    *,
    installed_version: str = "",
    app_version: str,
    supported_apis: Optional[Sequence[str]] = None,
) -> CatalogMatch:
    """为一个插件挑出目录里最合适的版本。

    `app_version` / `supported_apis` 是**目标宿主**的声明：主程序升级评估要传目录里
    写明的未来宿主版本与接口集合，不能拿当前接口当未来接口。
    """
    apis = tuple(supported_apis if supported_apis is not None else catalog.host_api_versions)
    entries = catalog.for_plugin(plugin_id)
    if not entries:
        return CatalogMatch(plugin_id, STATUS_NOT_IN_CATALOG, installed_version=installed_version)

    installed = sortable_version(installed_version)
    compatible: List[CatalogEntry] = []
    reasons: List[str] = []
    stable = catalog.stable_versions(plugin_id)
    for entry in stable:
        if installed is not None and compare_versions(entry.version, installed_version) <= 0:
            # 不自动降级，也不把同版本重复当成更新。
            continue
        verdict = evaluate_compatibility(
            requires_app=entry.requires_app,
            api_version=entry.api_version,
            app_version=app_version,
            supported_apis=apis,
        )
        if verdict.ok:
            compatible.append(entry)
        else:
            reasons.append(f"{entry.version}：{verdict.reason}")

    if compatible:
        best = compatible[-1]
        if installed is None:
            # 本地版本不可比（历史非标准版本）：不当作“有更新”，只说可以安装官方版本。
            reason = ""
            if installed_version:
                reason = (
                    f"本地安装的是非标准版本 {installed_version}，无法与在线版本比较；"
                    f"安装 {best.version} 会更换来源。"
                )
            return CatalogMatch(
                plugin_id,
                STATUS_INSTALLABLE,
                entry=best,
                installed_version=installed_version,
                reason=reason,
            )
        return CatalogMatch(
            plugin_id,
            STATUS_UPDATE_AVAILABLE,
            entry=best,
            installed_version=installed_version,
        )

    if installed is not None and stable:
        # 已装到最新且兼容：稳定版本里没有更高的可选版本。
        highest = stable[-1]
        if compare_versions(highest.version, installed_version) <= 0:
            return CatalogMatch(
                plugin_id,
                STATUS_UP_TO_DATE,
                entry=highest,
                installed_version=installed_version,
            )

    reason = reasons[-1] if reasons else "目录里没有适用于当前宿主与接口的版本。"
    return CatalogMatch(
        plugin_id,
        STATUS_INCOMPATIBLE,
        installed_version=installed_version,
        reason=reason,
    )


# --------------------------------------------------------------------------- 下载


@dataclass(frozen=True)
class FetchedCatalog:
    """刚取回并通过验签的目录，连同原始字节（缓存要原样保存）。"""

    catalog: Catalog
    payload: bytes
    signature: bytes
    verified_at: str = ""


@dataclass(frozen=True)
class DownloadedPackage:
    """下载并验证通过的插件包。"""

    entry: CatalogEntry
    path: Path
    sha256: str
    verified: bool


class CatalogSource(Protocol):
    """目录来源协议：更新源客户端只要能给出最新 Release 或专用目录记录即可。"""

    def fetch_latest_release(self) -> ReleaseInfo:
        ...


class CatalogClient:
    """从当前更新源取目录、下载插件包。

    所有下载都走 :mod:`bandscope.builtin.updates.net` 的主机白名单、大小上限与摘要校验；
    目录必须验签通过才会被解析，插件包必须与目录声明的名字、大小、摘要一致。
    """

    def __init__(
        self,
        release_client: Optional[CatalogSource] = None,
        *,
        timeout: int = net.DEFAULT_TIMEOUT_SECONDS,
        opener: Optional[Callable[..., object]] = None,
        trusted_keys: Optional[Mapping[str, str]] = None,
        storage=None,
    ) -> None:
        self.release_client = release_client or GitHubReleaseClient(timeout=timeout)
        self.timeout = int(timeout)
        self._opener = opener
        self._trusted_keys = trusted_keys
        self._storage = storage
        #: 源若提供目录记录发现与按名取件就用它；否则退回 GitHub 的地址直取。
        self._catalog_release_fetcher = getattr(self.release_client, "fetch_catalog_release", None)
        self._source_opener = getattr(self.release_client, "open_asset", None)
        if not callable(self._catalog_release_fetcher):
            self._catalog_release_fetcher = None
        if not callable(self._source_opener):
            self._source_opener = None

    @property
    def source_label(self) -> str:
        """状态行展示用的来源名称。"""
        return str(getattr(self.release_client, "source_label", "") or "GitHub Release")

    def _open(self, url: str):
        return net.open_stream(
            url,
            opener=self._opener,
            timeout=self.timeout,
            accept="application/octet-stream",
            user_agent=f"{APP_NAME}/{APP_VERSION}",
        )

    def _release_for_catalog(self):
        """目录所在的记录：源提供专用发现时用它，否则取最新 Release。"""
        if self._catalog_release_fetcher is not None:
            return self._catalog_release_fetcher()
        return self.release_client.fetch_latest_release()

    def _open_asset(self, name: str, url: str, *, expected_size: int = 0, expected_sha256: str = ""):
        """按名字向源取件；源不支持按名取件时退回目录里声明的地址。"""
        if self._source_opener is not None:
            return self._source_opener(
                name, expected_size=expected_size, expected_sha256=expected_sha256
            )
        return self._open(url)

    def _require_source_digest(self, asset, what: str) -> None:
        """源提供的资产必须带摘要：缺摘要时 `save_stream` 会跳过校验。"""
        if self._source_opener is None:
            return
        if not net.normalize_sha256(asset.sha256):
            raise CatalogError(f"{what}缺少 SHA-256 摘要，已拒绝使用未验证内容。")

    def fetch_catalog(self, destination_dir: Optional[Path] = None) -> FetchedCatalog:
        """取当前来源里的签名目录；验签失败不返回任何内容。"""
        release = self._release_for_catalog()
        assets = {asset.name: asset for asset in release.assets}
        index_asset = assets.get(CATALOG_FILENAME)
        if index_asset is None:
            raise CatalogError(
                f"最新 Release 没有提供插件目录（{CATALOG_FILENAME}）；"
                "本次不能在线安装插件。"
            )
        signature_asset = assets.get(f"{CATALOG_FILENAME}.sig")
        if signature_asset is None:
            raise CatalogError("插件目录缺少签名文件，已拒绝使用未验证内容。")
        self._require_source_digest(index_asset, "插件目录")
        self._require_source_digest(signature_asset, "插件目录签名")

        with ExitStack() as stack:
            if destination_dir is not None:
                folder = Path(destination_dir)
                folder.mkdir(parents=True, exist_ok=True)
            elif self._storage is not None:
                folder = Path(self._storage.allocate_temp("catalog"))
                stack.callback(self._storage.release_temp, str(folder))
                stack.callback(self._remove_empty, folder)
            else:
                folder = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="bandscope-catalog-")))
            with ExitStack() as written:
                result = self._fetch_into(folder, index_asset, signature_asset, written)
                if destination_dir is not None:
                    written.pop_all()  # 仅用户指定目录下的成功下载交给调用者。
                return result

    @staticmethod
    def _remove_empty(folder: Path) -> None:
        try:
            folder.rmdir()
        except OSError:
            pass

    def _fetch_into(self, folder, index_asset, signature_asset, written: ExitStack) -> FetchedCatalog:
        index_path = folder / CATALOG_FILENAME
        with self._open_asset(
            CATALOG_FILENAME,
            index_asset.download_url,
            expected_size=index_asset.size,
            expected_sha256=index_asset.sha256,
        ) as stream:
            # 目录自己也签名，所以这里只按大小与声明摘要校验，验签在下面统一做。
            net.save_stream(
                stream,
                index_path,
                max_bytes=MAX_CATALOG_BYTES,
                expected_size=index_asset.size,
                expected_sha256=index_asset.sha256,
            )
            written.callback(net.discard_created, index_path, net.file_identity(index_path))
        signature_path = sidecar_path(index_path)
        with self._open_asset(
            signature_asset.name,
            signature_asset.download_url,
            expected_size=signature_asset.size,
            expected_sha256=signature_asset.sha256,
        ) as stream:
            net.save_stream(
                stream,
                signature_path,
                max_bytes=NET_SIGNATURE_LIMIT,
                expected_size=signature_asset.size,
                expected_sha256=signature_asset.sha256,
            )
            written.callback(net.discard_created, signature_path, net.file_identity(signature_path))
        catalog = load_catalog(index_path, trusted_keys=self._trusted_keys)
        return FetchedCatalog(
            catalog=catalog,
            payload=index_path.read_bytes(),
            signature=signature_path.read_bytes(),
            verified_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def download_package(
        self,
        entry: CatalogEntry,
        destination_dir: Path,
        *,
        progress: Optional[Callable[[int, int], None]] = None,
        cancelled: Optional[Callable[[], bool]] = None,
    ) -> DownloadedPackage:
        """下载 `entry` 的包与签名；任何不一致都抛错且不留半截文件。"""
        folder = Path(destination_dir)
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / entry.package.name
        if not net.valid_filename(entry.package.name) or os.path.lexists(sidecar_path(target)):
            raise CatalogError("插件文件名无效或签名已存在，未覆盖。")
        with ExitStack() as written:
            result = self._download_into(entry, target, written, progress, cancelled)
            written.pop_all()
            return result

    def _download_into(self, entry, target, written: ExitStack, progress, cancelled) -> DownloadedPackage:
        with self._open_asset(
            entry.package.name,
            entry.package.url,
            expected_size=entry.package.size,
            expected_sha256=entry.package.sha256,
        ) as stream:
            path, digest = net.save_stream(
                stream,
                target,
                max_bytes=MAX_PLUGIN_PACKAGE_BYTES,
                expected_size=entry.package.size,
                expected_sha256=entry.package.sha256,
                progress=progress,
                cancelled=cancelled,
            )
            written.callback(net.discard_created, path, net.file_identity(path))
        verified = False
        if entry.signature is not None:
            signature_target = sidecar_path(path)
            with self._open_asset(
                entry.signature.name,
                entry.signature.url,
                expected_size=entry.signature.size,
                expected_sha256=entry.signature.sha256,
            ) as stream:
                net.save_stream(
                    stream,
                    signature_target,
                    max_bytes=NET_SIGNATURE_LIMIT,
                    expected_size=entry.signature.size,
                    expected_sha256=entry.signature.sha256,
                )
                written.callback(net.discard_created, signature_target, net.file_identity(signature_target))
            try:
                verify_file(path, purpose=PURPOSE_PLUGIN, trusted_keys=self._trusted_keys)
            except TrustError as exc:
                raise CatalogError(f"插件包验签失败：{exc}") from exc
            verified = True
        return DownloadedPackage(entry=entry, path=path, sha256=digest, verified=verified)
