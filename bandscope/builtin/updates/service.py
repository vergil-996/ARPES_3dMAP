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
import os
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.app_metadata import APP_NAME, APP_VERSION, current_build_flavor, is_frozen_build
from bandscope.builtin.updates import downloads, net
from bandscope.builtin.updates.catalog import (
    MAX_PLUGIN_PACKAGE_BYTES,
    NET_SIGNATURE_LIMIT,
    STATUS_INCOMPATIBLE,
    STATUS_INSTALLABLE,
    STATUS_NOT_IN_CATALOG,
    STATUS_UPDATE_AVAILABLE,
    STATUS_UP_TO_DATE,
    Catalog,
    CatalogAsset,
    CatalogClient,
    CatalogMatch,
    catalog_cache_dir,
    checked_cache_files,
    cached_verified_at,
    match_catalog_entry,
    read_cached_catalog,
    store_cached_catalog,
)
from bandscope.builtin.updates.trust import (
    PURPOSE_PLUGIN,
    TrustError,
    sidecar_path,
    verify_file,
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
    ReleaseAsset,
    ReleaseInfo,
    UpdateCheckResult,
    UpdateError,
)
from bandscope.builtin.updates.upgrade import (
    PluginImpactReport,
    evaluate_upgrade,
    format_impact,
)
from bandscope.contracts.errors import ErrorCode
from bandscope.kernel.caller import current_caller_plugin_id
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

#: 官方目录包下载失败时的稳定错误码（与内核安装回执可区分）。
CODE_UNTRUSTED_URL = "untrusted_download_url"
CODE_DOWNLOAD_FAILED = "download_failed"
CODE_INTEGRITY_FAILED = "download_integrity_failed"
CODE_ENTRY_NOT_FOUND = "catalog_entry_not_found"
#: 应用安装包下载/校验/启动失败时的稳定错误码。
CODE_INSTALLER_MISSING = "installer_missing"
CODE_INSTALLER_DOWNLOAD_FAILED = "installer_download_failed"
CODE_INSTALLER_INTEGRITY_FAILED = "installer_integrity_failed"
CODE_INSTALLER_VERIFICATION_FAILED = "installer_verification_failed"
CODE_INSTALLER_LAUNCH_FAILED = "installer_launch_failed"
#: 更新检查 / 下载进行中修改更新源或账号时返回的稳定错误码（G6-046）。
CODE_UPDATE_BUSY = "update_busy"
#: 更新源切换后旧源在途目录请求被丢弃时的稳定错误码（G6-045）。
CODE_CATALOG_SOURCE_CHANGED = "catalog_source_changed"
BUSY_SETTINGS_MESSAGE = "正在检查或下载更新，请结束后再修改更新源或账号。"


class _OfficialPackageError(Exception):
    """下载/校验流程里的可预期失败，带稳定 code。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


def _major_version(value: Any) -> str:
    """版本号的主版本段（只取数字），用于判断目录是否面向同一代宿主。"""
    text = str(value or "").strip()
    if not text:
        return ""
    head = text.lstrip("vV").split(".", 1)[0]
    return "".join(ch for ch in head if ch.isdigit())


def _official_failure(code: str, message: str) -> Dict[str, Any]:
    return {
        "ok": False,
        "code": str(code),
        "message": str(message),
        "path": "",
        "signature_path": "",
    }


def _catalog_asset_mapping(asset: Any) -> Optional[Dict[str, Any]]:
    if asset is None:
        return None
    return {
        "name": str(getattr(asset, "name", "") or ""),
        "url": str(getattr(asset, "url", "") or ""),
        "size": int(getattr(asset, "size", 0) or 0),
        "sha256": str(getattr(asset, "sha256", "") or ""),
    }


def _parse_official_asset(value: Any, what: str, *, limit: int) -> CatalogAsset:
    """把条目里的包/签名资源映射校验成 CatalogAsset；只接受可信 HTTPS 地址。"""
    if not isinstance(value, Mapping):
        raise _OfficialPackageError(ErrorCode.INVALID_PARAMS.value, f"{what}缺少下载信息。")
    name = str(value.get("name") or "").strip()
    url = str(value.get("url") or "").strip()
    if not net.valid_filename(name):
        raise _OfficialPackageError(
            ErrorCode.INVALID_PARAMS.value, f"{what}的文件名无效：{name!r}"
        )
    if not url:
        raise _OfficialPackageError(ErrorCode.INVALID_PARAMS.value, f"{what}缺少下载地址。")
    try:
        net.ensure_https_download_url(url)
    except net.UntrustedHostError as exc:
        raise _OfficialPackageError(CODE_UNTRUSTED_URL, f"{what}的下载地址不可信：{exc}") from exc
    try:
        size = int(value.get("size") or 0)
    except (TypeError, ValueError) as exc:
        raise _OfficialPackageError(
            ErrorCode.INVALID_PARAMS.value, f"{what}的大小无效。"
        ) from exc
    if size < 0 or size > limit:
        raise _OfficialPackageError(
            ErrorCode.INVALID_PARAMS.value,
            f"{what}的大小超出允许范围：{size} 字节。",
        )
    sha256 = net.normalize_sha256(value.get("sha256"))
    if not sha256:
        raise _OfficialPackageError(
            ErrorCode.INVALID_PARAMS.value, f"{what}缺少有效的 SHA-256。"
        )
    return CatalogAsset(name=name, url=url, size=size, sha256=sha256)


def _remove_downloaded_files(
    written: Mapping[Path, tuple[int, int]],
    created_dir: Optional[Path],
) -> None:
    """失败时只撤回本次已交付文件，临时件由流式下载负责。"""
    for path, identity in written.items():
        net.discard_created(path, identity)
    if created_dir is not None:
        try:
            created_dir.rmdir()
        except OSError:
            pass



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
        installed_plugins_provider: Optional[Callable[[], Any]] = None,
        installer_dir: Optional[Path] = None,
        signer_sha256: Optional[str] = None,
        installer_verifier: Optional[Callable[..., Any]] = None,
        installer_launcher: Optional[Callable[..., Any]] = None,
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
        self._matelab_client: Any = None
        self._matelab_client_factory = matelab_client_factory
        self._catalog_client_factory = catalog_client_factory
        self._client_factory = client_factory
        self._opener = opener
        self._installed_plugins_provider = installed_plugins_provider
        self._installer_dir = Path(installer_dir) if installer_dir else None
        self._signer_sha256 = signer_sha256
        self._installer_verifier = installer_verifier
        self._installer_launcher = installer_launcher
        self._healthy = True
        self._last_catalog: Optional[Catalog] = None
        self._last_check_result: Optional[UpdateCheckResult] = None
        self._controller: Any = None
        self._source_epoch = 0
        self._in_flight = 0
        get_service = getattr(ctx, "get_service", None)
        self._storage = get_service("kernel.storage_paths", required=False) if callable(get_service) else None
        self._installers: dict[Path, dict] = {}
        self._verified: set[Path] = set()
        self._packages: dict[str, tuple[Path, dict]] = {}
        self._package_lock = threading.RLock()
        self._package_timer: Optional[threading.Timer] = None
        self._stop_cleanup = threading.Event()
        self._cleanup_thread: Optional[threading.Thread] = None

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

    def is_busy(self) -> bool:
        """是否有更新检查 / 下载 / 提示对话正在进行（G6-046 忙碌保护）。"""
        if self._in_flight > 0:
            return True
        controller = self._controller
        if controller is not None:
            getter = getattr(controller, "is_busy", None)
            if callable(getter):
                try:
                    if bool(getter()):
                        return True
                except Exception:
                    pass
        return False

    def _clear_catalog_cache(self) -> None:
        """移除旧更新源验证通过的目录缓存文件（含签名边车与元数据）。"""
        targets = checked_cache_files(self._cache_directory())
        for target in targets:
            try:
                if target.is_file():
                    target.unlink()
            except OSError:
                pass

    def _apply_source_change(self, previous: str, normalized: str) -> None:
        self._clear_catalog_cache()
        self._settings.setValue(SOURCE_SETTING, normalized)
        self._source_epoch += 1
        # 清理旧源的活动目录快照 / 缓存与控制器里的 release / 影响缓存。
        self._last_catalog = None
        self._last_check_result = None
        self._matelab_client = None
        controller = self._controller
        handler = getattr(controller, "on_source_changed", None)
        if callable(handler):
            try:
                handler(normalized)
            except Exception:
                pass
        self._publish("builtin.updates.source_changed", {"source": normalized})

    def set_source_receipt(self, source: str) -> CommandReceipt:
        """切换更新源并返回可提示回执；检查 / 下载进行中拒绝切换（G6-045/046）。"""
        normalized = normalize_source(source)
        previous = self.current_source()
        if normalized == previous:
            return CommandReceipt(
                True,
                ErrorCode.OK.value,
                "更新源未变化。",
                result={"source": normalized},
            )
        if self.is_busy():
            return CommandReceipt(False, CODE_UPDATE_BUSY, BUSY_SETTINGS_MESSAGE)
        try:
            self._apply_source_change(previous, normalized)
        except (OSError, ValueError) as exc:
            return CommandReceipt(False, CODE_DOWNLOAD_FAILED, f"无法确认插件目录位置，未切换更新源：{exc}")
        return CommandReceipt(
            True,
            ErrorCode.OK.value,
            "更新源已切换。",
            result={"source": normalized},
        )

    def set_source(self, source: str) -> str:
        receipt = self.set_source_receipt(source)
        if not receipt.ok:
            return self.current_source()
        return normalize_source(source)

    def save_settings(self, source: str, credentials: Optional[MatelabCredentials] = None) -> CommandReceipt:
        """保存更新源与 MatElab 账号（`credentials=None` 表示清除本机账号）。"""
        normalized = normalize_source(source)
        if self.is_busy():
            return CommandReceipt(False, CODE_UPDATE_BUSY, BUSY_SETTINGS_MESSAGE)
        source_receipt = self.set_source_receipt(normalized)
        if not source_receipt.ok:
            return source_receipt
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
        self._matelab_client = None

    def clear_matelab_credentials(self) -> None:
        self._settings.remove(MATELAB_USERNAME_SETTING)
        self._settings.remove(MATELAB_PASSWORD_SETTING)
        self._matelab_client = None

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
        if self._matelab_client is None:
            self._matelab_client = MatelabReleaseClient(provider, opener=self._opener)
        return self._matelab_client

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
            storage=self._storage,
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

    def skipped_version(self) -> str:
        return str(self._settings.value(SKIPPED_VERSION_SETTING, "") or "")

    def skip_version(self, version: str) -> None:
        self._settings.setValue(SKIPPED_VERSION_SETTING, str(version or ""))

    def clear_skipped_version(self) -> None:
        self._settings.remove(SKIPPED_VERSION_SETTING)

    def new_version_snoozed(self, now: Optional[datetime] = None) -> bool:
        return self._snooze_active(NEW_VERSION_SNOOZE_SETTING, now=now)

    def snooze_new_version(self, now: Optional[datetime] = None) -> None:
        self.snooze_for(NEW_VERSION_SNOOZE_SETTING, NEW_VERSION_SNOOZE_INTERVAL, now=now)

    def failure_snoozed(self, now: Optional[datetime] = None) -> bool:
        return self._snooze_active(FAILURE_SNOOZE_SETTING, now=now)

    def snooze_failure(self, now: Optional[datetime] = None) -> None:
        self.snooze_for(FAILURE_SNOOZE_SETTING, FAILURE_SNOOZE_INTERVAL, now=now)

    def should_prompt_for_version(
        self,
        version: str,
        *,
        manual: bool,
        now: Optional[datetime] = None,
    ) -> bool:
        """后台检查受“跳过此版本 / 一周内不再提示”约束；手动检查始终提示。"""
        if manual:
            return True
        if self.skipped_version() == str(version or ""):
            return False
        if self.new_version_snoozed(now=now):
            return False
        return True

    def check_for_update(self) -> Mapping[str, Any]:
        """同步查询当前源的最新正式版并返回结构化映射；任何失败都以 `ok=False` 返回。"""
        self._in_flight += 1
        try:
            return self._run_check_for_update()
        finally:
            self._in_flight = max(0, self._in_flight - 1)

    def _run_check_for_update(self) -> Mapping[str, Any]:
        source = self.current_source()
        source_label = SOURCE_LABELS.get(source, source)
        try:
            client = self._active_client()
            result = client.check_for_update(self._app_version, self._flavor)
        except Exception as exc:  # noqa: BLE001 - 网络/登录/格式错误都转成可展示回执
            self._record_check_time()
            self._last_check_result = None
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
        self._last_check_result = result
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

    # -- 升级影响评估 -----------------------------------------------------

    def installed_plugins(self) -> Tuple[Any, ...]:
        """返回已安装插件视图序列（由插件激活时注入的只读发现器提供）。"""
        provider = self._installed_plugins_provider
        if provider is None:
            return ()
        try:
            return tuple(provider() or ())
        except Exception as exc:  # noqa: BLE001 - 发现失败降级为无插件信息
            self._log_warning("读取已安装插件清单失败：%s", exc)
            return ()

    def _log_warning(self, message: str, *args: Any) -> None:
        logger = self.logger
        if logger is None:
            return
        try:
            logger.warning(message, *args)
        except Exception:
            pass

    def _foreign_catalog_reason(self, catalog: Optional[Catalog], target_version: str) -> str:
        """缓存目录若面向其他宿主大版本，不能用来评估本次升级影响。

        1.x 时期留在本机的目录缓存（host.app_version 为 1.x）会把全部插件误判为
        「升级后暂停加载」；此时按「目录不可用」处理，让影响评估如实标注兼容性无法确认。
        """
        if catalog is None or not target_version:
            return ""
        host_major = _major_version(getattr(catalog, "host_version", ""))
        target_major = _major_version(target_version)
        if host_major and target_major and host_major != target_major:
            return (
                f"本地缓存的官方插件目录面向宿主 {getattr(catalog, 'host_version', '')}，"
                f"与目标版本 {target_version} 不是同一大版本，已忽略。"
            )
        return ""

    def _catalog_for_upgrade(
        self, *, refresh: bool = True, target_version: str = ""
    ) -> Tuple[Optional[Catalog], str]:
        """取用于升级评估的目录对象；失败回退上次验证通过的缓存并返回失败原因。"""
        if not refresh:
            if self._last_catalog is not None:
                return self._last_catalog, ""
            cached = read_cached_catalog(self._cache_directory(), trusted_keys=self._trusted_keys)
            if cached is not None:
                reason = self._foreign_catalog_reason(cached, target_version)
                if reason:
                    self._log_warning("%s", reason)
                    return None, reason
                self._last_catalog = cached
                return cached, ""
            return None, "尚未获取官方插件目录。"
        error = ""
        epoch = self._source_epoch
        try:
            client = self.create_catalog_client()
            fetched = client.fetch_catalog(destination_dir=None)
            if epoch != self._source_epoch:
                return None, "更新源已切换，已忽略旧源的插件目录结果。"
            self._last_catalog = fetched.catalog
            try:
                store_cached_catalog(
                    fetched.catalog,
                    fetched.payload,
                    fetched.signature,
                    directory=self._cache_directory(),
                    verified_at=fetched.verified_at,
                    trusted_keys=self._trusted_keys,
                )
            except Exception as exc:  # noqa: BLE001 - 缓存写失败不影响本次评估
                self._log_warning("写入官方目录缓存失败：%s", exc)
            return fetched.catalog, ""
        except Exception as exc:  # noqa: BLE001 - 网络/验签失败回退缓存
            error = str(exc)
        if epoch != self._source_epoch:
            return None, "更新源已切换，已忽略旧源的插件目录结果。"
        cached = read_cached_catalog(self._cache_directory(), trusted_keys=self._trusted_keys)
        if cached is not None:
            reason = self._foreign_catalog_reason(cached, target_version)
            if reason:
                self._log_warning("%s", reason)
                return None, reason
            self._last_catalog = cached
            return cached, error
        return None, error or "尚未获取官方插件目录。"

    def evaluate_plugin_impact(
        self,
        target_version: str,
        *,
        installed: Any = None,
        catalog: Optional[Catalog] = None,
        refresh_catalog: bool = True,
    ) -> Dict[str, Any]:
        """评估已安装插件在目标宿主版本上的影响（只读清单，不导入插件代码）。

        返回映射供更新提示直接展示：`ok` / `report` / `text` /
        `catalog_available` / `catalog_error` / `has_blocking`。
        """
        catalog_error = ""
        if catalog is None:
            try:
                catalog, catalog_error = self._catalog_for_upgrade(
                    refresh=refresh_catalog,
                    target_version=str(target_version or self._app_version),
                )
            except Exception as exc:  # noqa: BLE001
                catalog = None
                catalog_error = str(exc)
        if installed is None:
            installed = self.installed_plugins()
        try:
            report: PluginImpactReport = evaluate_upgrade(
                installed,
                catalog,
                target_version=str(target_version or self._app_version),
            )
        except Exception as exc:  # noqa: BLE001 - 评估失败不阻断更新提示
            return {
                "ok": False,
                "code": "upgrade_impact_failed",
                "message": str(exc),
                "report": None,
                "text": "",
                "catalog_available": catalog is not None,
                "catalog_error": catalog_error or str(exc),
                "has_blocking": False,
            }
        text = format_impact(report)
        if catalog_error:
            text = f"{text}\n（插件目录获取失败：{catalog_error}）"
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "report": report,
            "text": text,
            "catalog_available": bool(report.catalog_available),
            "catalog_error": catalog_error,
            "has_blocking": bool(report.has_blocking),
        }

    # -- 应用安装包下载 / 校验 / 启动 --------------------------------------

    @staticmethod
    def _coerce_release_asset(installer: Any) -> Optional[ReleaseAsset]:
        if installer is None:
            return None
        if isinstance(installer, ReleaseAsset):
            return installer
        if isinstance(installer, Mapping):
            name = str(installer.get("name") or "").strip()
            url = str(installer.get("download_url") or "").strip()
            if not name and not url:
                return None
            try:
                size = int(installer.get("size") or 0)
            except (TypeError, ValueError):
                size = 0
            return ReleaseAsset(
                name=name,
                download_url=url,
                size=max(0, size),
                sha256=str(installer.get("sha256") or ""),
            )
        name = str(getattr(installer, "name", "") or "")
        url = str(getattr(installer, "download_url", "") or "")
        if not name and not url:
            return None
        try:
            size = int(getattr(installer, "size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        return ReleaseAsset(
            name=name,
            download_url=url,
            size=max(0, size),
            sha256=str(getattr(installer, "sha256", "") or ""),
        )

    def download_installer(
        self,
        installer: Any,
        *,
        destination_dir: Optional[Path] = None,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        """后台下载新版安装包（带进度回调）；失败以 `ok=False` 回执返回。"""
        self._in_flight += 1
        try:
            return self._run_download_installer(
                installer,
                destination_dir=destination_dir,
                progress=progress,
            )
        finally:
            self._in_flight = max(0, self._in_flight - 1)

    def _run_download_installer(
        self,
        installer: Any,
        *,
        destination_dir: Optional[Path] = None,
        progress: Optional[Callable[[int, int], None]] = None,
    ) -> Dict[str, Any]:
        asset = self._coerce_release_asset(installer)
        if asset is None:
            return {
                "ok": False,
                "code": CODE_INSTALLER_MISSING,
                "message": f"Release 中没有适用于 {self._flavor} 的安装包。",
                "path": "",
                "sha256": "",
                "name": "",
            }
        from bandscope.builtin.updates import update_service as update_service_module

        managed = destination_dir is None and self._installer_dir is None
        try:
            if managed:
                root = (Path(self._storage.path("updates")) if self._storage is not None
                        else update_service_module.update_cache_dir())
                directory = downloads.new_task(root)
            else:
                directory = Path(destination_dir) if destination_dir is not None else self._installer_dir
                directory.mkdir(parents=True, exist_ok=True)
            if not net.valid_filename(asset.name) or os.path.lexists(directory / asset.name):
                raise FileExistsError("安装包文件名无效或已存在，未覆盖。")
        except (OSError, ValueError) as exc:
            return {
                "ok": False,
                "code": CODE_INSTALLER_DOWNLOAD_FAILED,
                "message": f"无法创建更新下载目录：{exc}",
                "path": "",
                "sha256": "",
                "name": asset.name,
            }
        try:
            client = self._active_client()
            path, digest = client.download_installer(
                asset,
                destination_dir=directory,
                progress=progress,
            )
            if managed:
                path = Path(path)
                if (path != directory / asset.name or not net.normalize_sha256(digest)
                        or digest != net.normalize_sha256(asset.sha256)):
                    raise net.DownloadIntegrityError("下载结果与所选安装包不符。")
                self._installers[path] = downloads.record(directory, {path: digest}, flavor=self._flavor)
        except Exception as exc:  # noqa: BLE001 - 网络/摘要/格式错误都转成回执
            if managed:
                try:
                    directory.rmdir()  # 已交付的完整文件保留。
                except OSError:
                    pass
            if isinstance(exc, net.UntrustedHostError):
                code = CODE_UNTRUSTED_URL
            elif isinstance(exc, (net.DownloadIntegrityError,)):
                code = CODE_INSTALLER_INTEGRITY_FAILED
            else:
                code = CODE_INSTALLER_DOWNLOAD_FAILED
            return {
                "ok": False,
                "code": code,
                "message": str(exc),
                "path": "",
                "sha256": "",
                "name": asset.name,
            }
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "path": str(path),
            "sha256": str(digest or ""),
            "name": asset.name,
        }

    def verify_installer(self, path: Any, expected_sha256: str) -> Dict[str, Any]:
        """启动安装前的 SHA-256 二次校验与 Windows 数字签名核对。"""
        from bandscope.builtin.updates import update_service as update_service_module

        self._verified.discard(Path(path))
        try:
            verifier = self._installer_verifier
            if verifier is not None:
                verification = verifier(Path(path), str(expected_sha256))
            else:
                trusted = (
                    self._signer_sha256
                    if self._signer_sha256 is not None
                    else update_service_module.TRUSTED_SIGNER_CERT_SHA256
                )
                verification = update_service_module.verify_installer(
                    Path(path),
                    str(expected_sha256),
                    trusted_signer_sha256=trusted,
                )
            marker = self._installers.get(Path(path))
            if marker:
                if verification.sha256 != marker["files"][0]["sha256"]:
                    raise net.DownloadIntegrityError("安装包二次校验与原下载记录不符。")
                self._verified.add(Path(path))
        except Exception as exc:  # noqa: BLE001 - 校验失败转成明确回执
            return {
                "ok": False,
                "code": CODE_INSTALLER_VERIFICATION_FAILED,
                "message": str(exc),
                "sha256": "",
                "signature_status": "",
                "signature_valid": False,
            }
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "sha256": str(getattr(verification, "sha256", "") or ""),
            "signature_status": str(getattr(verification, "signature_status", "") or ""),
            "signature_valid": bool(getattr(verification, "signature_valid", False)),
        }

    def launch_installer(self, path: Any) -> Dict[str, Any]:
        """启动已校验的安装程序；失败返回明确回执。"""
        from bandscope.builtin.updates import update_service as update_service_module

        try:
            target = Path(path)
            marker = self._installers.get(target)
            if marker and target not in self._verified:
                raise UpdateError("请先校验安装包。")
            download_id = downloads.prepare_launch(target, marker) if marker else ""
            launcher = self._installer_launcher
            if launcher is not None:
                launcher(target)
            else:
                update_service_module.launch_installer(target, download_id=download_id)
        except Exception as exc:  # noqa: BLE001
            return {
                "ok": False,
                "code": CODE_INSTALLER_LAUNCH_FAILED,
                "message": str(exc),
            }
        return {"ok": True, "code": ErrorCode.OK.value, "message": ""}

    # -- 控制器绑定 -------------------------------------------------------

    @property
    def controller(self) -> Any:
        return self._controller

    def attach_controller(self, controller: Any) -> None:
        self._controller = controller

    def detach_controller(self, controller: Any) -> None:
        if self._controller is controller:
            self._controller = None

    # -- 官方插件目录 -----------------------------------------------------

    def _cache_directory(self) -> Path:
        if self._cache_dir is None and self._storage is not None:
            return Path(self._storage.path("catalog"))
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
                "localized": dict(getattr(entry, "localized", {}) or {}),
                "signed": bool(entry.signed) if entry is not None else False,
                "package": _catalog_asset_mapping(entry.package) if entry is not None else None,
                "signature": _catalog_asset_mapping(entry.signature) if entry is not None else None,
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
        if destination_dir is not None and current_caller_plugin_id() not in (None, "kernel", "builtin.updates"):
            return {"ok": False, "code": "not_authorized", "entries": [],
                    "message": "插件不能为官方目录指定本地下载路径。"}
        source = self.current_source()
        source_label = SOURCE_LABELS.get(source, source)
        epoch = self._source_epoch
        error = ""
        if refresh:
            try:
                client = self.create_catalog_client()
                fetched = client.fetch_catalog(destination_dir=destination_dir)
                if epoch != self._source_epoch or self.current_source() != source:
                    # 旧源的在途目录结果在切源后必须丢弃，不写入新源缓存、不返回旧源条目。
                    current_source = self.current_source()
                    current_label = SOURCE_LABELS.get(current_source, current_source)
                    return {
                        "ok": False,
                        "code": CODE_CATALOG_SOURCE_CHANGED,
                        "message": "更新源已切换，已丢弃旧源的插件目录结果。",
                        "source": current_source,
                        "source_label": current_label,
                        "origin": "",
                        "verified_at": "",
                        "host_version": "",
                        "revision": 0,
                        "entries": [],
                    }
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
        if epoch != self._source_epoch or self.current_source() != source:
            current_source = self.current_source()
            current_label = SOURCE_LABELS.get(current_source, current_source)
            return {
                "ok": False,
                "code": CODE_CATALOG_SOURCE_CHANGED,
                "message": "更新源已切换，已丢弃旧源的插件目录结果。",
                "source": current_source,
                "source_label": current_label,
                "origin": "",
                "verified_at": "",
                "host_version": "",
                "revision": 0,
                "entries": [],
            }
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

    # -- 官方插件包下载（CCR-3） -------------------------------------------

    def _package_download_root(self) -> Path:
        if self._storage is not None:
            return Path(self._storage.path("downloads"))
        data_dir = None
        if self._ctx is not None:
            try:
                data_dir = getattr(self._ctx, "data_dir", None)
            except Exception:  # noqa: BLE001
                data_dir = None
        base = Path(data_dir) if data_dir else self._cache_directory()
        return base / "downloads"

    def _prepare_download_dir(self, target_dir: str) -> Tuple[Path, Optional[Path]]:
        text = str(target_dir or "").strip()
        if text:
            folder = Path(text)
            folder.mkdir(parents=True, exist_ok=True)
            return folder, None
        root = self._package_download_root()
        folder = downloads.new_task(root, plugin=True)
        return folder, folder

    def _catalog_entry_from_verified_catalog(self, plugin_id: str, version: str) -> Any:
        """条目只带 id/version 时，从已验证目录（内存或缓存）补全包资源。"""
        if not plugin_id:
            raise _OfficialPackageError(ErrorCode.INVALID_PARAMS.value, "官方目录条目缺少插件 ID。")
        catalogs: List[Catalog] = []
        if self._last_catalog is not None:
            catalogs.append(self._last_catalog)
        cached = read_cached_catalog(self._cache_directory(), trusted_keys=self._trusted_keys)
        if cached is not None:
            catalogs.append(cached)
        for catalog_obj in catalogs:
            candidates = list(catalog_obj.for_plugin(plugin_id))
            if version:
                candidates = [item for item in candidates if str(item.version) == version]
            if not candidates:
                continue
            if not version:
                stable = catalog_obj.stable_versions(plugin_id)
                if stable:
                    return stable[-1]
            return candidates[-1]
        wanted = f"{plugin_id} {version}".strip()
        raise _OfficialPackageError(
            CODE_ENTRY_NOT_FOUND,
            f"已验证的官方目录缓存里没有找到 {wanted} 的插件包资源，请刷新目录后重试。",
        )

    def _resolve_official_entry(self, entry: Any) -> Tuple[CatalogAsset, Optional[CatalogAsset]]:
        if not isinstance(entry, Mapping):
            raise _OfficialPackageError(ErrorCode.INVALID_PARAMS.value, "官方目录条目必须是映射。")
        plugin_id = str(entry.get("plugin_id") or entry.get("id") or "").strip()
        version = str(entry.get("version") or "").strip()
        raw_package = entry.get("package")
        if isinstance(raw_package, Mapping):
            package = _parse_official_asset(
                raw_package, f"{plugin_id or '插件'} 的插件包", limit=MAX_PLUGIN_PACKAGE_BYTES
            )
            raw_signature = entry.get("signature")
            signature: Optional[CatalogAsset] = None
            if raw_signature:
                signature = _parse_official_asset(
                    raw_signature, f"{plugin_id or '插件'} 的签名", limit=NET_SIGNATURE_LIMIT
                )
            elif bool(entry.get("signed")):
                raise _OfficialPackageError(
                    ErrorCode.INVALID_PARAMS.value,
                    f"{plugin_id or '插件'} 标记为已签名，但条目缺少签名资源。",
                )
            return package, signature
        selected = self._catalog_entry_from_verified_catalog(plugin_id, version)
        return selected.package, selected.signature

    def _download_verified_asset(self, asset: CatalogAsset, target: Path, *, max_bytes: int) -> None:
        if self.current_source() == SOURCE_MATELAB:
            # 目录中为公开地址，MatElab 按同一签名目录中的文件名和摘要取件。
            stream = self._active_client().open_asset(
                asset.name, expected_size=asset.size, expected_sha256=asset.sha256
            )
        else:
            stream = net.open_stream(
                asset.url,
                opener=self._opener,
                timeout=net.DEFAULT_TIMEOUT_SECONDS,
                accept="application/octet-stream",
                user_agent=f"{APP_NAME}/{APP_VERSION}",
            )
        with stream as response:
            geturl = getattr(response, "geturl", None)
            final_url = str(geturl() or "") if callable(geturl) else ""
            if final_url and self.current_source() != SOURCE_MATELAB:
                try:
                    net.ensure_https_download_url(final_url)
                except net.UntrustedHostError as exc:
                    raise _OfficialPackageError(
                        CODE_UNTRUSTED_URL, f"下载重定向到了不受信任的地址：{exc}"
                    ) from exc
            net.save_stream(
                response,
                target,
                max_bytes=max_bytes,
                expected_size=asset.size,
                expected_sha256=asset.sha256,
            )

    def download_official_package(
        self,
        entry: Mapping[str, Any],
        *,
        target_dir: str = "",
    ) -> Mapping[str, Any]:
        """下载官方目录条目引用的插件包与签名 sidecar，并核对摘要与签名。

        CCR-3（Wave 5）：外壳「从官方目录安装」先经本方法把包落到本地并验证，
        再把路径交给 `kernel.plugin_admin.install_package`。只接受 `net.py`
        主机白名单内的 HTTPS 地址；任何失败都会清理半成品并返回 `ok=False`。

        调用方限制（R0 收紧 CCR-3 的信任面）：只有外壳插件管理页、内核内部路径与本插件
        可以调用；其余插件即使经服务代理拿到本方法也会被拒绝，避免任意插件借宿主把
        自己指定的资源写进任意目录。
        """
        caller = current_caller_plugin_id()
        if caller not in (None, "kernel", "builtin.shell", "builtin.updates"):
            return {
                "ok": False,
                "code": "not_authorized",
                "message": "只有外壳插件管理页可以下载官方目录插件包。",
                "path": "",
                "signature_path": "",
            }
        try:
            package, signature = self._resolve_official_entry(entry)
            if not package.name.lower().endswith(".bsplugin"):
                raise _OfficialPackageError(ErrorCode.INVALID_PARAMS.value, "无效的插件包文件名。")
        except _OfficialPackageError as exc:
            return _official_failure(exc.code, exc.message)
        try:
            folder, created_dir = self._prepare_download_dir(target_dir)
        except (OSError, ValueError) as exc:
            return _official_failure(CODE_DOWNLOAD_FAILED, f"无法创建插件包下载目录：{exc}")
        package_path = folder / package.name
        signature_path = sidecar_path(package_path)
        written: dict[Path, tuple[int, int]] = {}
        download_id = ""
        self._in_flight += 1
        try:
            if os.path.lexists(package_path) or os.path.lexists(signature_path):
                raise _OfficialPackageError(CODE_DOWNLOAD_FAILED, "目标文件或签名已存在，未覆盖。")
            try:
                self._download_verified_asset(
                    package, package_path, max_bytes=MAX_PLUGIN_PACKAGE_BYTES
                )
                written[package_path] = net.file_identity(package_path)
            except _OfficialPackageError:
                raise
            except net.DownloadIntegrityError as exc:
                raise _OfficialPackageError(CODE_INTEGRITY_FAILED, str(exc)) from exc
            except net.UntrustedHostError as exc:
                raise _OfficialPackageError(CODE_UNTRUSTED_URL, str(exc)) from exc
            except net.NetworkError as exc:
                raise _OfficialPackageError(CODE_DOWNLOAD_FAILED, str(exc)) from exc
            except OSError as exc:
                raise _OfficialPackageError(CODE_DOWNLOAD_FAILED, f"写入插件包失败：{exc}") from exc
            signature_result = ""
            if signature is not None:
                try:
                    self._download_verified_asset(
                        signature, signature_path, max_bytes=NET_SIGNATURE_LIMIT
                    )
                    written[signature_path] = net.file_identity(signature_path)
                except _OfficialPackageError:
                    raise
                except net.DownloadIntegrityError as exc:
                    raise _OfficialPackageError(CODE_INTEGRITY_FAILED, str(exc)) from exc
                except net.UntrustedHostError as exc:
                    raise _OfficialPackageError(CODE_UNTRUSTED_URL, str(exc)) from exc
                except net.NetworkError as exc:
                    raise _OfficialPackageError(CODE_DOWNLOAD_FAILED, str(exc)) from exc
                except OSError as exc:
                    raise _OfficialPackageError(
                        CODE_DOWNLOAD_FAILED, f"写入插件包签名失败：{exc}"
                    ) from exc
                try:
                    # 与内核 trust.py 同口径：内置公钥、用途前缀 plugin、协议版本 1。
                    verify_file(
                        package_path,
                        purpose=PURPOSE_PLUGIN,
                        trusted_keys=self._trusted_keys,
                    )
                except TrustError as exc:
                    raise _OfficialPackageError(
                        ErrorCode.SIGNATURE_INVALID.value, f"插件包验签失败：{exc}"
                    ) from exc
                signature_result = str(signature_path)
            if created_dir is not None:
                files = {package_path: package.sha256}
                if signature is not None:
                    files[signature_path] = signature.sha256
                marker = downloads.record(folder, files)
                download_id = marker["id"]
                self._packages[download_id] = (folder, marker)
        except _OfficialPackageError as exc:
            _remove_downloaded_files(written, created_dir)
            return _official_failure(exc.code, exc.message)
        except (OSError, ValueError) as exc:
            _remove_downloaded_files(written, created_dir)
            return _official_failure(CODE_DOWNLOAD_FAILED, f"无法保存插件包下载记录：{exc}")
        finally:
            self._in_flight = max(0, self._in_flight - 1)
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": "",
            "path": str(package_path),
            "signature_path": signature_result,
            "download_id": download_id,
        }

    def _package_installed(self, payload: Mapping[str, Any]) -> None:
        # shell.* 由内核限制为当前外壳提供者，未成功安装、外部保存和未知编号均不处理。
        uid = str(payload.get("download_id", ""))
        with self._package_lock:
            task = self._packages.get(uid)
            if task is None:
                return
            pending = dict(self._settings.value("pending_package_cleanup", {}))
            pending[uid] = {"proof": downloads.plugin_proof(task[1]), "checked": False}
            self._settings.setValue("pending_package_cleanup", pending)
            self._packages.pop(uid)
        self._retry_packages()

    def _retry_packages(self, attempt: int = 0) -> None:
        """确认单与下载目录分离，锁定后限次重试，正常重启也会继续处理。"""
        with self._package_lock:
            if not self._healthy:
                return
            if attempt:
                self._package_timer = None
            key = "pending_package_cleanup"
            try:
                pending = dict(self._settings.value(key, {}))
                if not pending:
                    return
                roots = [self._package_download_root()]
                previous = getattr(self._storage, "previous_caches", None)
                if callable(previous):
                    roots.extend(Path(p) / "downloads" for p in previous())
                for uid, confirmation in list(pending.items()):
                    def mark_checked():
                        pending[uid] = dict(confirmation, checked=True)
                        self._settings.setValue(key, dict(pending))
                    try:
                        downloads.finish_plugin(tuple(roots), uid, confirmation["proof"],
                                                confirmation["checked"] is True, mark_checked)
                    except OSError:
                        continue
                    except (ValueError, TypeError, KeyError, IndexError) as exc:
                        self._log_warning("保留已变化的插件下载：%s", exc)
                    del pending[uid]
                if not pending:
                    self._settings.remove(key)
                    return
                self._settings.setValue(key, pending)
            except (OSError, ValueError, TypeError, RuntimeError) as exc:
                self._log_warning("插件下载清理暂缓：%s", exc)
            delays = (3, 15, 60)
            if attempt < len(delays) and self._package_timer is None and self._healthy:
                self._package_timer = threading.Timer(delays[attempt], self._retry_packages, (attempt + 1,))
                self._package_timer.daemon = True
                self._package_timer.start()

    def _storage_ready(self, payload: Mapping[str, Any]) -> None:
        """内核确认主窗口启动与迁移完成后，再异步核对安装回执。"""
        if (self._storage is None or not self._healthy or not is_frozen_build()
                or self._cleanup_thread is not None):
            return
        try:
            roots = [Path(self._storage.path("updates"))]
            previous = getattr(self._storage, "previous_caches", None)
            if callable(previous):
                roots.extend(Path(root) / "updates" for root in previous())
            receipts = Path(self._storage.path("receipts"))
        except (OSError, ValueError, RuntimeError) as exc:
            self._log_warning("无法确认更新目录，已保留安装包：%s", exc)
            return
        args = (tuple(dict.fromkeys(roots)), receipts, Path(sys.executable), self._app_version, self._flavor)

        def collect() -> None:
            self._retry_packages()
            # Inno 的 ssDone 可能比新进程晚，且 Windows 可能尚未释放安装器。
            for delay in (0, 3, 15, 60):
                if self._stop_cleanup.wait(delay) or not downloads.finish_installers(*args):
                    break

        self._cleanup_thread = threading.Thread(target=collect, name="BandScope-update-cleanup")
        self._cleanup_thread.start()

    # -- 插件升级影响预览与安全切换（阶段 4D） ----------------------------------

    def preview_plugin_upgrade_impact(
        self,
        plugin_id: str,
        *,
        plugin_manager: Any = None,
        target_version: str = "",
        target_manifest: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """组合官方目录兼容性与内核依赖/运行任务预检，供更新前向用户展示完整影响。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "plugin_id 不能为空。"}
        impact: Dict[str, Any] = {
            "ok": True,
            "plugin_id": pid,
            "target_version": str(target_version or ""),
            "direct_dependents": [],
            "indirect_dependents": [],
            "suspend_order": [],
            "degraded_contributions": [],
            "running_tasks": [],
            "requires_confirmation": False,
        }
        if plugin_manager is not None and hasattr(plugin_manager, "preview_impact"):
            try:
                raw = plugin_manager.preview_impact(pid, action="upgrade")
                if isinstance(raw, Mapping):
                    impact.update(dict(raw))
                    impact["ok"] = True
            except Exception as exc:
                impact["ok"] = False
                impact["code"] = ErrorCode.INVALID_PARAMS.value
                impact["message"] = f"无法计算更新影响：{exc}"
                return impact
        if isinstance(target_manifest, Mapping):
            impact["target_requires_app"] = str(target_manifest.get("requires_app") or "")
        return impact

    def upgrade_plugin_package(
        self,
        package_path: Any,
        *,
        plugin_manager: Any,
        signature_path: Any = None,
        task_mode: str = "wait",
        drain_timeout: float = 10.0,
        confirmed: bool = False,
    ) -> Any:
        """在保留来源/验签/防降级规则的前提下，经安全排空协议执行插件包升级（失败自动回滚）。"""
        if plugin_manager is None or not hasattr(plugin_manager, "install_package"):
            return {
                "ok": False,
                "code": ErrorCode.INPUT_UNAVAILABLE.value,
                "message": "内核插件管理器不可用。",
            }
        kwargs: Dict[str, Any] = {
            "replace": True,
            "task_mode": str(task_mode or "wait"),
            "drain_timeout": float(drain_timeout),
            "confirmed": bool(confirmed),
        }
        if signature_path is not None:
            kwargs["signature_path"] = signature_path
        return plugin_manager.install_package(package_path, **kwargs)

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
        self._stop_cleanup.set()
        if self._package_timer is not None:
            self._package_timer.cancel()
        if self._cleanup_thread is not None:
            self._cleanup_thread.join(timeout=2)
        controller = self._controller
        self._controller = None
        if controller is not None:
            try:
                controller.shutdown()
            except Exception:
                pass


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
