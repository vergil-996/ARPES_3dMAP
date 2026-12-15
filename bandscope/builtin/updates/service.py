# -*- coding: utf-8 -*-
"""`IUpdateService`（`core.updates`）实现：GitHub 与 MatElab 更新源、官方插件目录。

保留旧 `UpdateController` / `extensions.catalog` 的核心行为：

- 更新源可选 GitHub（默认）与 MatElab，选择与 MatElab 账号保存在插件设置存储里；
- `check_for_update()` 同步查询当前源的最新正式版并返回结构化映射（失败也不抛异常）；
- `fetch_official_catalog()` 从当前源取签名目录并验签后写入缓存；网络/验签失败时回退
  到「上次验证通过的缓存」并如实标注来源；插件包下载与校验逻辑保留在
  `catalog.CatalogClient` 供内核安装事务使用；
- 更新检查频率/跳过版本/失败与新版提示的贪睡时间记录键与旧实现保持一致。

本服务不创建界面控件；更新设置页由 `create_settings_page()` 按 `ext.settings_pages`
贡献创建。状态与缓存由本实例管理，`shutdown()` 停止后台检查线程（页面侧持有）。
"""
from __future__ import annotations

import base64
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.app_metadata import APP_NAME, APP_VERSION, current_build_flavor
from bandscope.builtin.updates.catalog import (
    STATUS_INCOMPATIBLE,
    STATUS_INSTALLABLE,
    STATUS_NOT_IN_CATALOG,
    STATUS_UPDATE_AVAILABLE,
    STATUS_UP_TO_DATE,
    Catalog,
    CatalogClient,
    CatalogMatch,
    catalog_cache_dir,
    cached_verified_at,
    match_catalog_entry,
    read_cached_catalog,
    store_cached_catalog,
)
from bandscope.builtin.updates.matelab_source import MatelabCredentials, MatelabReleaseClient
from bandscope.builtin.updates.sources import (
    DEFAULT_SOURCE,
    SOURCE_LABELS,
    SOURCE_MATELAB,
    SOURCE_SETTING,
    normalize_source,
)
from bandscope.builtin.updates.update_service import (
    GitHubReleaseClient,
    ReleaseInfo,
    UpdateCheckResult,
    UpdateError,
)
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import CORE_UPDATES, SERVICE_CONTRACT_VERSION
from bandscope.contracts.ui import CommandReceipt

#: 检查频率与提示贪睡设置键（与旧实现保持一致）。
CHECK_INTERVAL = timedelta(hours=12)
FAILURE_SNOOZE_INTERVAL = timedelta(days=3)
NEW_VERSION_SNOOZE_INTERVAL = timedelta(days=7)
LAST_CHECK_SETTING = "updates/last_check_utc"
SKIPPED_VERSION_SETTING = "updates/skipped_version"
FAILURE_SNOOZE_SETTING = "updates/failure_snooze_until_utc"
NEW_VERSION_SNOOZE_SETTING = "updates/new_version_snooze_until_utc"
MATELAB_USERNAME_SETTING = "updates/matelab_username"
#: 密码仅做 base64 混淆存储（界面会明确告知）；token 不落盘。
MATELAB_PASSWORD_SETTING = "updates/matelab_password_b64"


class _MutableDictStore:
    """没有宿主设置存储时的进程内兜底实现。"""

    def __init__(self) -> None:
        self._data: Dict[str, Any] = {}

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value

    def delete(self, key: str) -> None:
        self._data.pop(key, None)


class _SettingsAdapter:
    """把 `PluginSettingsStore` 适配成旧 `QSettings` 风格的 `value/setValue/remove`。"""

    def __init__(self, store: Any) -> None:
        self._store = store

    def value(self, key: str, default: Any = "", type: Any = None) -> Any:
        raw = self._store.get(key, None)
        if raw is None:
            return default
        if type is str:
            return str(raw)
        return raw

    def setValue(self, key: str, value: Any) -> None:
        self._store.set(key, value)

    def remove(self, key: str) -> None:
        delete = getattr(self._store, "delete", None)
        if callable(delete):
            delete(key)
        else:
            self._store.set(key, None)


class UpdateService:
    """`IUpdateService` 的随附默认实现。"""

    def __init__(
        self,
        ctx: Any = None,
        *,
        settings_store: Any = None,
        app_version: Optional[str] = None,
        flavor: Optional[str] = None,
        cache_dir: Optional[Path] = None,
        github_client: Any = None,
        matelab_client_factory: Optional[Callable[..., Any]] = None,
        catalog_client_factory: Optional[Callable[..., Any]] = None,
        client_factory: Optional[Callable[[str], Any]] = None,
        opener: Optional[Callable[..., object]] = None,
        trusted_keys: Optional[Mapping[str, str]] = None,
    ) -> None:
        self._ctx = ctx
        self.logger = getattr(ctx, "logger", None) if ctx is not None else None
        store = settings_store
        if store is None and ctx is not None:
            try:
                store = ctx.settings_store()
            except Exception:
                store = None
        self._store = store if store is not None else _MutableDictStore()
        self._settings = _SettingsAdapter(self._store)
        self._app_version = str(app_version or APP_VERSION)
        self._flavor = str(flavor or current_build_flavor())
        self._cache_dir = Path(cache_dir) if cache_dir else None
        self._trusted_keys = trusted_keys
        self._github_client = github_client
        self._matelab_client_factory = matelab_client_factory
        self._catalog_client_factory = catalog_client_factory
        self._client_factory = client_factory
        self._opener = opener
        self._healthy = True
        self._last_catalog: Optional[Catalog] = None

    # -- 基本属性 ---------------------------------------------------------

    @property
    def app_version(self) -> str:
        return self._app_version

    @property
    def flavor(self) -> str:
        return self._flavor

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        publish = getattr(self._ctx, "publish", None)
        if not callable(publish):
            return
        try:
            publish(topic, dict(payload))
        except Exception:
            pass

    # -- 更新源管理 -------------------------------------------------------

    def current_source(self) -> str:
        return normalize_source(self._settings.value(SOURCE_SETTING, DEFAULT_SOURCE))

    def available_sources(self) -> Sequence[str]:
        return tuple(SOURCE_LABELS.keys())

    def source_labels(self) -> Mapping[str, str]:
        return dict(SOURCE_LABELS)

    def source_label(self, source: Optional[str] = None) -> str:
        key = normalize_source(source if source is not None else self.current_source())
        return SOURCE_LABELS.get(key, key)

    def set_source(self, source: str) -> str:
        normalized = normalize_source(source)
        previous = self.current_source()
        if normalized != previous:
            self._settings.setValue(SOURCE_SETTING, normalized)
            self._publish("builtin.updates.source_changed", {"source": normalized})
        return normalized

    def save_settings(self, source: str, credentials: Optional[MatelabCredentials] = None) -> CommandReceipt:
        """保存更新源与 MatElab 账号（`credentials=None` 表示清除本机账号）。"""
        normalized = normalize_source(source)
        self.set_source(normalized)
        if credentials is None:
            self.clear_matelab_credentials()
        else:
            if not isinstance(credentials, MatelabCredentials):
                try:
                    credentials = MatelabCredentials(
                        username=str(getattr(credentials, "username", "")),
                        password=str(getattr(credentials, "password", "")),
                    )
                except Exception as exc:  # noqa: BLE001
                    return CommandReceipt(False, ErrorCode.INVALID_PARAMS.value, str(exc))
            if not credentials.username:
                return CommandReceipt(False, ErrorCode.INVALID_PARAMS.value, "MatElab 用户名不能为空。")
            self.store_matelab_credentials(credentials)
        return CommandReceipt(
            True,
            ErrorCode.OK.value,
            "更新设置已保存。",
            result={"source": normalized},
        )

    # -- MatElab 凭证 -----------------------------------------------------

    def stored_matelab_credentials(self) -> Optional[MatelabCredentials]:
        username = str(self._settings.value(MATELAB_USERNAME_SETTING, "") or "")
        encoded = str(self._settings.value(MATELAB_PASSWORD_SETTING, "") or "")
        if not username or not encoded:
            return None
        try:
            password = base64.b64decode(encoded.encode("ascii")).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        return MatelabCredentials(username=username, password=password)

    def stored_matelab_username(self) -> str:
        return str(self._settings.value(MATELAB_USERNAME_SETTING, "") or "")

    def store_matelab_credentials(self, credentials: MatelabCredentials) -> None:
        self._settings.setValue(MATELAB_USERNAME_SETTING, credentials.username)
        encoded = base64.b64encode(credentials.password.encode("utf-8")).decode("ascii")
        self._settings.setValue(MATELAB_PASSWORD_SETTING, encoded)

    def clear_matelab_credentials(self) -> None:
        self._settings.remove(MATELAB_USERNAME_SETTING)
        self._settings.remove(MATELAB_PASSWORD_SETTING)

    # -- 源客户端 ---------------------------------------------------------

    def _github(self) -> Any:
        if self._github_client is None:
            self._github_client = GitHubReleaseClient(opener=self._opener)
        return self._github_client

    def _matelab(self) -> Any:
        provider = self.stored_matelab_credentials
        if self._matelab_client_factory is not None:
            try:
                return self._matelab_client_factory(provider)
            except TypeError:
                return self._matelab_client_factory()
        return MatelabReleaseClient(provider, opener=self._opener)

    def _active_client(self) -> Any:
        source = self.current_source()
        if self._client_factory is not None:
            return self._client_factory(source)
        if source == SOURCE_MATELAB:
            return self._matelab()
        return self._github()

    def create_catalog_client(self) -> Any:
        if self._catalog_client_factory is not None:
            try:
                return self._catalog_client_factory(self._active_client())
            except TypeError:
                return self._catalog_client_factory()
        return CatalogClient(
            self._active_client(),
            opener=self._opener,
            trusted_keys=self._trusted_keys,
        )

    # -- 检查更新 ---------------------------------------------------------

    def _timestamp(self, key: str) -> Optional[datetime]:
        value = self._settings.value(key, "", type=str)
        if not value:
            return None
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment

    def _store_timestamp(self, key: str, moment: datetime) -> None:
        self._settings.setValue(key, moment.isoformat().replace("+00:00", "Z"))

    def _record_check_time(self) -> None:
        self._store_timestamp(LAST_CHECK_SETTING, datetime.now(timezone.utc))

    def automatic_check_due(self, now: Optional[datetime] = None) -> bool:
        last_check = self._timestamp(LAST_CHECK_SETTING)
        if last_check is None:
            return True
        return (now or datetime.now(timezone.utc)) - last_check >= CHECK_INTERVAL

    def snooze_for(self, key: str, interval: timedelta, now: Optional[datetime] = None) -> None:
        self._store_timestamp(key, (now or datetime.now(timezone.utc)) + interval)

    def _snooze_active(self, key: str, now: Optional[datetime] = None) -> bool:
        deadline = self._timestamp(key)
        return deadline is not None and (now or datetime.now(timezone.utc)) < deadline

    def check_for_update(self) -> Mapping[str, Any]:
        """同步查询当前源的最新正式版并返回结构化映射；任何失败都以 `ok=False` 返回。"""
        source = self.current_source()
        source_label = SOURCE_LABELS.get(source, source)
        try:
            client = self._active_client()
            result = client.check_for_update(self._app_version, self._flavor)
        except Exception as exc:  # noqa: BLE001 - 网络/登录/格式错误都转成可展示回执
            self._record_check_time()
            return {
                "ok": False,
                "code": "update_check_failed",
                "message": str(exc),
                "source": source,
                "source_label": source_label,
                "current_version": self._app_version,
                "flavor": self._flavor,
                "update_available": False,
                "latest_version": "",
                "release": {},
                "installer": None,
            }
        self._record_check_time()
        release = getattr(result, "release", None)
        installer = getattr(result, "installer", None)
        release_mapping: Dict[str, Any] = {}
        if release is not None:
            release_mapping = {
                "version": str(getattr(release, "version", "") or ""),
                "tag_name": str(getattr(release, "tag_name", "") or ""),
                "title": str(getattr(release, "title", "") or ""),
                "notes": str(getattr(release, "notes", "") or ""),
                "page_url": str(getattr(release, "page_url", "") or ""),
                "published_at": str(getattr(release, "published_at", "") or ""),
            }
        installer_mapping = None
        if installer is not None:
            installer_mapping = {
                "name": str(getattr(installer, "name", "") or ""),
                "size": int(getattr(installer, "size", 0) or 0),
                "sha256": str(getattr(installer, "sha256", "") or ""),
                "download_url": str(getattr(installer, "download_url", "") or ""),
            }
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "source": source,
            "source_label": source_label,
            "current_version": self._app_version,
            "flavor": self._flavor,
            "update_available": bool(getattr(result, "update_available", False)),
            "latest_version": release_mapping.get("version", ""),
            "release": release_mapping,
            "installer": installer_mapping,
        }

    # -- 官方插件目录 -----------------------------------------------------

    def _cache_directory(self) -> Path:
        return catalog_cache_dir(self._cache_dir)

    def _catalog_mapping(
        self,
        catalog: Catalog,
        *,
        origin: str,
        verified_at: str,
        message: str,
        source: str,
        source_label: str,
        installed_versions: Optional[Mapping[str, str]],
    ) -> Dict[str, Any]:
        installed = {str(key): str(value) for key, value in (installed_versions or {}).items()}
        plugin_ids = sorted({entry.plugin_id for entry in catalog.entries} | set(installed))
        entries: List[Dict[str, Any]] = []
        for plugin_id in plugin_ids:
            installed_version = installed.get(plugin_id, "")
            match = match_catalog_entry(
                catalog,
                plugin_id,
                installed_version=installed_version,
                app_version=catalog.host_version,
            )
            entry = match.entry
            row: Dict[str, Any] = {
                "plugin_id": plugin_id,
                "name": entry.name if entry is not None else plugin_id,
                "version": entry.version if entry is not None else "",
                "requires_app": entry.requires_app if entry is not None else "",
                "api_version": entry.api_version if entry is not None else "",
                "notes": entry.notes if entry is not None else "",
                "signed": bool(entry.signed) if entry is not None else False,
                "installed_version": installed_version,
                "status": match.status,
                "can_install": bool(match.can_install),
                "reason": match.reason,
                "status_text": _status_text(match, installed_version),
            }
            entries.append(row)
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": message,
            "source": source,
            "source_label": source_label,
            "origin": origin,
            "verified_at": verified_at,
            "host_version": catalog.host_version,
            "revision": catalog.revision,
            "entries": entries,
        }

    def fetch_official_catalog(
        self,
        *,
        installed_versions: Optional[Mapping[str, str]] = None,
        refresh: bool = True,
        destination_dir: Optional[Path] = None,
    ) -> Mapping[str, Any]:
        """取当前源的签名目录并缓存；`refresh=False` 只读缓存。

        返回映射可直接交给插件管理界面；`installed_versions` 为 `{plugin_id: version}`，
        用于计算每个插件在目录里的匹配结论（可安装 / 可更新 / 已最新 / 不兼容）。
        """
        source = self.current_source()
        source_label = SOURCE_LABELS.get(source, source)
        error = ""
        if refresh:
            try:
                client = self.create_catalog_client()
                fetched = client.fetch_catalog(destination_dir=destination_dir)
                directory = self._cache_directory()
                stored = store_cached_catalog(
                    fetched.catalog,
                    fetched.payload,
                    fetched.signature,
                    directory=directory,
                    verified_at=fetched.verified_at,
                    trusted_keys=self._trusted_keys,
                )
                self._last_catalog = fetched.catalog
                if not stored:
                    message = "本机缓存修订号更高，保留较新的缓存。"
                    newer = read_cached_catalog(directory, trusted_keys=self._trusted_keys)
                    if newer is not None and newer.revision > fetched.catalog.revision:
                        return self._catalog_mapping(
                            newer,
                            origin="cache",
                            verified_at=cached_verified_at(directory),
                            message=message,
                            source=source,
                            source_label=source_label,
                            installed_versions=installed_versions,
                        )
                    return self._catalog_mapping(
                        fetched.catalog,
                        origin="network",
                        verified_at=fetched.verified_at,
                        message=message,
                        source=source,
                        source_label=source_label,
                        installed_versions=installed_versions,
                    )
                return self._catalog_mapping(
                    fetched.catalog,
                    origin="network",
                    verified_at=fetched.verified_at,
                    message="",
                    source=source,
                    source_label=source_label,
                    installed_versions=installed_versions,
                )
            except Exception as exc:  # noqa: BLE001 - 网络/验签失败回退缓存
                error = str(exc)
        directory = self._cache_directory()
        cached = read_cached_catalog(directory, trusted_keys=self._trusted_keys)
        if cached is not None:
            verified_at = cached_verified_at(directory)
            message = (
                f"无法获取官方目录，显示上次验证通过的缓存：{error}" if error else ""
            )
            return self._catalog_mapping(
                cached,
                origin="cache",
                verified_at=verified_at,
                message=message,
                source=source,
                source_label=source_label,
                installed_versions=installed_versions,
            )
        message = error or "尚未获取官方目录，请先刷新目录。"
        return {
            "ok": False,
            "code": "catalog_unavailable",
            "message": message,
            "source": source,
            "source_label": source_label,
            "origin": "",
            "verified_at": "",
            "host_version": "",
            "revision": 0,
            "entries": [],
        }

    # -- 健康与关闭 -------------------------------------------------------

    def create_settings_page(self, parent: Any = None, _ctx: Any = None) -> Any:
        from bandscope.builtin.updates.settings_page import UpdatesSettingsPage

        return UpdatesSettingsPage(self, parent if hasattr(parent, "layout") else None)

    def health_check(self) -> bool:
        if not self._healthy:
            return False
        try:
            return self.current_source() in SOURCE_LABELS
        except Exception:
            return False

    def shutdown(self) -> None:
        self._healthy = False


def _status_text(match: CatalogMatch, installed_version: str) -> str:
    if match.status == STATUS_UPDATE_AVAILABLE and match.entry is not None:
        return f"可更新：{installed_version or '—'} → {match.entry.version}"
    if match.status == STATUS_INSTALLABLE and match.entry is not None:
        text = f"可安装：{match.entry.version}"
        if match.reason:
            text += f"（{match.reason}）"
        return text
    if match.status == STATUS_UP_TO_DATE:
        return f"已是最新（{installed_version or '—'}）"
    if match.status == STATUS_INCOMPATIBLE:
        return f"不兼容：{match.reason}"
    if match.status == STATUS_NOT_IN_CATALOG:
        return "官方目录中没有此插件（可能是本地安装或历史包）。"
    return "无法确认。"
