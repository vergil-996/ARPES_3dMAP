# -*- coding: utf-8 -*-
"""「插件管理」设置页：已安装 / 官方目录 / 制作工程 / 条目级设置入口。

插件运行时的安装、启用/停用、卸载、工程导入由内核提供。冻结契约没有给出内核插件
管理服务的签名，因此这里把界面依赖抽象成 `PluginAdminBackend`：

- 默认实现 `DefaultPluginAdminBackend` 优先发现内核可能注册的
  `kernel.plugin_admin` 服务；官方目录经 `core.updates` 服务（`IUpdateService.fetch_official_catalog()`）
  获取，不跨插件导入 `builtin.updates` 的内部模块。
- 没有内核管理服务时如实降级为只读/不可用回执，不伪造安装结果。
- 测试或后续集成可通过 `ShellService.bind_plugin_admin()` 注入替身/真实后端。
"""
from __future__ import annotations

import inspect
import weakref
from dataclasses import dataclass, field, replace
from bandscope.core import i18n
from bandscope.ui.i18n import display_text
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt, QUrl
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTabWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.builtin.shell.topics import EVENT_UPDATES_SOURCE_CHANGED
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_UPDATES,
    EVENT_KERNEL_EXTENSIONS_CHANGED,
    EVENT_KERNEL_PLUGIN_RESUMED,
    EVENT_KERNEL_PLUGIN_SUSPENDED,
)
from bandscope.contracts.ui import CommandReceipt

#: 内核可选的插件管理服务 ID（R1 内核就绪后注册即可被自动发现）。
KERNEL_PLUGIN_ADMIN_SERVICE = "kernel.plugin_admin"
KERNEL_EXTENSION_CATALOG_SERVICE = "kernel.extension_catalog"

#: 更新服务切换官方目录来源时发布的事件主题（由 builtin.updates 发布）。
UPDATE_SOURCE_CHANGED_TOPIC = EVENT_UPDATES_SOURCE_CHANGED

#: 插件的条目级设置页匹配约定：`page_id` 以 `<plugin_id>:` 或 `<plugin_id>.` 开头。
CATALOG_COLUMNS = ("名称", "版本", "状态", "来源")


@dataclass(frozen=True)
class InstalledPluginInfo:
    """已安装插件条目（界面展示与操作定位用）。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    enabled: bool = True
    status_text: str = ""
    origin: str = ""
    description: str = ""
    location: str = ""
    settings_page_id: str = ""
    error: str = ""
    source_label: str = ""
    removable: bool = True
    localized: Mapping[str, Mapping[str, str]] = field(default_factory=dict, hash=False)

    def resolved_status(self) -> str:
        if self.status_text:
            return self.status_text
        if self.error:
            return f"运行出错：{self.error}"
        return "已启用" if self.enabled else "已停用"


@dataclass(frozen=True)
class AuthoringProjectInfo:
    plugin_id: str
    name: str = ""
    path: str = ""
    status: str = ""
    digest: str = ""
    version: str = ""


@dataclass(frozen=True)
class CatalogEntryView:
    """官方目录里的一行（由 `core.updates` 服务返回的映射转换而来）。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    status: str = ""
    status_text: str = ""
    can_install: bool = False
    signed: bool = False
    requires_app: str = ""
    api_version: str = ""
    notes: str = ""
    reason: str = ""
    package: Optional[Mapping[str, Any]] = None
    signature: Optional[Mapping[str, Any]] = None
    localized: Mapping[str, Mapping[str, str]] = field(default_factory=dict, hash=False)

    def resolved_status(self) -> str:
        if self.status_text:
            return self.status_text
        return self.status or ("可安装" if self.can_install else "无法确认")


@dataclass(frozen=True)
class CatalogSnapshot:
    ok: bool = False
    source: str = ""
    source_label: str = ""
    origin: str = ""
    verified_at: str = ""
    host_version: str = ""
    revision: int = 0
    message: str = ""
    entries: Tuple[CatalogEntryView, ...] = ()


def _plugin_text(record, field_name):
    original = (record.name or record.plugin_id) if field_name == "name" else (
        record.description if isinstance(record, InstalledPluginInfo) else record.notes)
    for code in (i18n.current_language(), "en"):
        row = record.localized.get(code, {}) if isinstance(record.localized, Mapping) else {}
        if isinstance(row, Mapping) and isinstance(row.get(field_name), str) and row[field_name]:
            return row[field_name]
    return original


def catalog_snapshot_from_mapping(
    mapping: Mapping[str, Any], *, fallback_source_label: str = ""
) -> CatalogSnapshot:
    """把 `IUpdateService.fetch_official_catalog()` 的映射转成界面快照。"""
    if not isinstance(mapping, Mapping):
        return CatalogSnapshot(ok=False, message="更新服务返回了无法识别的目录数据。")
    ok = bool(mapping.get("ok", True))
    entries: List[CatalogEntryView] = []
    for raw in mapping.get("entries") or ():
        if not isinstance(raw, Mapping):
            continue
        plugin_id = str(raw.get("plugin_id") or raw.get("id") or "")
        if not plugin_id:
            continue
        name = str(raw.get("name") or plugin_id)
        version = str(raw.get("version") or "")
        status = str(raw.get("status") or ("installable" if ok else ""))
        # 仅本地安装的插件只应出现在「已安装」页，不混入「官方目录」。
        if status == "not_in_catalog":
            continue
        can_install = bool(
            raw.get("can_install", status in ("installable", "update_available"))
        )
        status_text = str(raw.get("status_text") or "")
        if not status_text:
            if status == "update_available":
                status_text = f"可更新：{raw.get('installed_version', '—')} → {version}"
            elif status == "installable":
                status_text = f"可安装：{version}"
            elif status == "up_to_date":
                status_text = f"已是最新（{raw.get('installed_version') or '—'}）"
            elif status == "incompatible":
                status_text = f"不兼容：{raw.get('reason') or ''}".rstrip("：")
            else:
                status_text = status or "无法确认"
        raw_package = raw.get("package")
        raw_signature = raw.get("signature")
        entries.append(
            CatalogEntryView(
                plugin_id=plugin_id,
                name=name,
                version=version,
                status=status,
                status_text=status_text,
                can_install=can_install,
                signed=bool(raw.get("signed", raw.get("signature") is not None)),
                requires_app=str(raw.get("requires_app") or ""),
                api_version=str(raw.get("api_version") or ""),
                notes=str(raw.get("notes") or ""),
                localized=raw.get("localized") or {},
                reason=str(raw.get("reason") or ""),
                package=dict(raw_package) if isinstance(raw_package, Mapping) else None,
                signature=dict(raw_signature) if isinstance(raw_signature, Mapping) else None,
            )
        )
    return CatalogSnapshot(
        ok=ok,
        source=str(mapping.get("source") or ""),
        source_label=str(mapping.get("source_label") or fallback_source_label or ""),
        origin=str(mapping.get("origin") or mapping.get("source") or ""),
        verified_at=str(mapping.get("verified_at") or ""),
        host_version=str(mapping.get("host_version") or ""),
        revision=_safe_int(mapping.get("revision"), 0),
        message=str(mapping.get("message") or ""),
        entries=tuple(entries),
    )


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# --------------------------------------------------------------------------- 后端接口


class PluginAdminBackend:
    """插件管理页依赖的后端接口；未实现的动作返回明确失败回执。"""

    def list_installed(self) -> Sequence[InstalledPluginInfo]:
        return ()

    def list_projects(self) -> Sequence[AuthoringProjectInfo]:
        return ()

    def projects_directory(self) -> str:
        return ""

    def catalog_snapshot(self, *, refresh: bool = False) -> CatalogSnapshot:
        return CatalogSnapshot(ok=False, message="官方目录不可用：更新服务未启用。")

    def install_package(self, path: str, *, replace: bool = False) -> CommandReceipt:
        return self._unsupported("安装插件包")

    def set_enabled(self, plugin_id: str, enabled: bool) -> CommandReceipt:
        return self._unsupported("启用 / 停用插件")

    def uninstall(self, plugin_id: str) -> CommandReceipt:
        return self._unsupported("卸载插件")

    def preview_impact(self, plugin_id: str, *, action: str = "disable") -> Dict[str, Any]:
        return {
            "plugin_id": str(plugin_id),
            "action": str(action),
            "direct_dependents": [],
            "indirect_dependents": [],
            "suspend_order": [],
            "degraded_contributions": [],
            "running_tasks": [],
            "requires_confirmation": False,
        }

    def extension_catalog_snapshot(self) -> Dict[str, Any]:
        return {"points": [], "contributions": []}

    def import_project_folder(self, directory: str) -> CommandReceipt:
        return self._unsupported("从文件夹导入插件工程")

    def open_projects_directory(self) -> CommandReceipt:
        directory = self.projects_directory()
        return CommandReceipt(True, ErrorCode.OK.value, f"制作工程目录：{directory}", result=directory)

    def install_catalog_entry(self, entry: CatalogEntryView) -> CommandReceipt:
        return self._unsupported("从官方目录安装插件")

    def open_install_location(self, plugin_id: str) -> CommandReceipt:
        return self._unsupported("打开插件安装位置")

    @staticmethod
    def _unsupported(action: str) -> CommandReceipt:
        return CommandReceipt(
            False,
            ErrorCode.PLUGIN_NOT_LOADED.value,
            f"{action}需要内核插件管理接口（当前运行环境未提供）。",
        )


def _coerce_receipt(result: Any, *, fallback_code: str = "") -> CommandReceipt:
    if isinstance(result, CommandReceipt):
        return result
    if isinstance(result, Mapping):
        return CommandReceipt(
            bool(result.get("ok", False)),
            str(result.get("code") or fallback_code or "ok"),
            str(result.get("message") or ""),
            result.get("result"),
        )
    if isinstance(result, bool):
        return CommandReceipt(
            result,
            ErrorCode.OK.value if result else (fallback_code or "operation_failed"),
            "",
        )
    if result is None:
        return CommandReceipt(True, ErrorCode.OK.value, "")
    return CommandReceipt(True, ErrorCode.OK.value, str(result), result)


#: 后端到外壳上下文操作的弱引用映射（后端对象不持有可直接取回的外壳服务/上下文）。
_BACKEND_OPS: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()
_BACKEND_CONTEXTS: "weakref.WeakKeyDictionary[Any, Any]" = weakref.WeakKeyDictionary()


def catalog_entry_mapping(entry: Any) -> Dict[str, Any]:
    """把界面上的目录条目转成 `core.updates.download_official_package` 的条目映射。"""

    def field(name: str, default: Any = "") -> Any:
        if isinstance(entry, Mapping):
            return entry.get(name, default)
        return getattr(entry, name, default)

    plugin_id = str(field("plugin_id") or field("id") or "").strip()
    mapping: Dict[str, Any] = {
        "plugin_id": plugin_id,
        "id": plugin_id,
        "name": str(field("name") or plugin_id),
        "version": str(field("version") or "").strip(),
        "requires_app": str(field("requires_app") or ""),
        "api_version": str(field("api_version") or ""),
        "signed": bool(field("signed", False)),
    }
    package = field("package", None)
    if isinstance(package, Mapping):
        mapping["package"] = dict(package)
    signature = field("signature", None)
    if isinstance(signature, Mapping):
        mapping["signature"] = dict(signature)
    return mapping


def _receipt_path(result: Any) -> str:
    """从回执 result 里取出可打开的本地目录路径。"""
    if isinstance(result, Mapping):
        value = result.get("path") or result.get("location") or result.get("directory") or ""
        return str(value or "").strip()
    if result is None:
        return ""
    if isinstance(result, Path):
        return str(result)
    if isinstance(result, str):
        return result.strip()
    return str(result).strip()


class DefaultPluginAdminBackend(PluginAdminBackend):
    """默认后端：发现内核管理服务时委托；可经 `core.updates` 读取官方目录。"""

    def __init__(self, shell_service: Any) -> None:
        ctx = getattr(shell_service, "_ctx", None)

        def get_service(service_id: str) -> Any:
            if ctx is None:
                return None
            try:
                return ctx.get_service(service_id, required=False)
            except Exception:
                return None

        def data_dir() -> str:
            if ctx is None:
                return ""
            try:
                return str(ctx.data_dir)
            except Exception:
                return ""

        _BACKEND_OPS[self] = (get_service, data_dir)
        if ctx is not None:
            _BACKEND_CONTEXTS[self] = ctx

    def event_context(self) -> Any:
        return _BACKEND_CONTEXTS.get(self)

    def subscribe_event(self, topic: str, handler: Callable[..., Any]) -> Any:
        """经外壳插件上下文的事件总线订阅主题；无上下文时返回 None。"""
        ctx = _BACKEND_CONTEXTS.get(self)
        subscribe = getattr(ctx, "subscribe", None)
        if not callable(subscribe):
            return None
        try:
            return subscribe(str(topic), handler)
        except Exception:
            return None

    def _service(self, service_id: str) -> Any:
        if str(service_id) not in (CORE_UPDATES, KERNEL_PLUGIN_ADMIN_SERVICE, "kernel.action_access"):
            return None
        ops = _BACKEND_OPS.get(self)
        if ops is None:
            return None
        return ops[0](service_id)

    def _kernel_admin(self) -> Any:
        return self._service(KERNEL_PLUGIN_ADMIN_SERVICE)

    def _delegate(self, method_names: Sequence[str], *args: Any) -> Any:
        admin = self._kernel_admin()
        if admin is None:
            return None
        for name in method_names:
            method = getattr(admin, name, None)
            if callable(method):
                try:
                    return method(*args)
                except TypeError:
                    try:
                        return method()
                    except Exception:
                        return None
                except Exception as exc:  # noqa: BLE001
                    return CommandReceipt(False, "plugin_admin_failed", str(exc))
        return None

    # -- 查询 -------------------------------------------------------------

    def list_installed(self) -> Sequence[InstalledPluginInfo]:
        admin = self._kernel_admin()
        if admin is None:
            return ()
        method = getattr(admin, "list_installed", None) or getattr(admin, "plugins", None)
        if not callable(method):
            return ()
        try:
            raw = method()
        except Exception:
            return ()
        result: List[InstalledPluginInfo] = []
        for item in raw or ():
            info = self._coerce_installed(item)
            if info is not None:
                result.append(info)
        result.sort(key=lambda info: info.plugin_id)
        return tuple(result)

    @staticmethod
    def _coerce_installed(item: Any) -> Optional[InstalledPluginInfo]:
        if isinstance(item, InstalledPluginInfo):
            return item
        if isinstance(item, Mapping):
            plugin_id = str(item.get("plugin_id") or item.get("id") or "")
            if not plugin_id:
                return None
            return InstalledPluginInfo(
                plugin_id=plugin_id,
                name=str(item.get("name") or plugin_id),
                version=str(item.get("version") or ""),
                enabled=bool(item.get("enabled", True)),
                status_text=str(item.get("status_text") or ""),
                origin=str(item.get("origin") or ""),
                description=str(item.get("description") or ""),
                localized=item.get("localized") or {},
                location=str(item.get("location") or item.get("path") or ""),
                settings_page_id=str(item.get("settings_page_id") or ""),
                error=str(item.get("error") or ""),
                source_label=str(item.get("source_label") or ""),
                removable=bool(item.get("removable", True)),
            )
        plugin_id = str(getattr(item, "plugin_id", "") or getattr(item, "id", "") or "")
        if not plugin_id:
            return None
        return InstalledPluginInfo(
            plugin_id=plugin_id,
            name=str(getattr(item, "name", "") or getattr(item, "title", "") or plugin_id),
            version=str(getattr(item, "version", "") or ""),
            enabled=bool(getattr(item, "enabled", True)),
            status_text=str(getattr(item, "status_text", "") or ""),
            origin=str(getattr(item, "origin", "") or ""),
            description=str(getattr(item, "description", "") or ""),
            location=str(getattr(item, "location", "") or getattr(item, "path", "") or ""),
            settings_page_id=str(getattr(item, "settings_page_id", "") or ""),
            error=str(getattr(item, "error", "") or getattr(item, "last_error", "") or ""),
            source_label=str(getattr(item, "source_label", "") or ""),
            removable=bool(getattr(item, "removable", True)),
        )

    def list_projects(self) -> Sequence[AuthoringProjectInfo]:
        admin = self._kernel_admin()
        if admin is None:
            return ()
        method = getattr(admin, "list_projects", None)
        if not callable(method):
            return ()
        try:
            raw = method()
        except Exception:
            return ()
        result: List[AuthoringProjectInfo] = []
        for item in raw or ():
            if isinstance(item, AuthoringProjectInfo):
                result.append(item)
                continue
            if isinstance(item, Mapping):
                plugin_id = str(item.get("plugin_id") or item.get("id") or "")
                if plugin_id:
                    result.append(
                        AuthoringProjectInfo(
                            plugin_id=plugin_id,
                            name=str(item.get("name") or plugin_id),
                            path=str(item.get("path") or ""),
                            status=str(item.get("status") or ""),
                            digest=str(item.get("digest") or ""),
                            version=str(item.get("version") or ""),
                        )
                    )
                continue
            plugin_id = str(getattr(item, "plugin_id", "") or getattr(item, "id", "") or "")
            if plugin_id:
                result.append(
                    AuthoringProjectInfo(
                        plugin_id=plugin_id,
                        name=str(getattr(item, "name", "") or plugin_id),
                        path=str(getattr(item, "path", "") or ""),
                        status=str(getattr(item, "status", "") or ""),
                    )
                )
        return tuple(result)

    def projects_directory(self) -> str:
        admin = self._kernel_admin()
        if admin is not None:
            method = getattr(admin, "projects_directory", None)
            if callable(method):
                try:
                    value = method()
                    if value:
                        return str(value)
                except Exception:
                    pass
        ops = _BACKEND_OPS.get(self)
        if ops is not None:
            base = ops[1]()
            if base:
                try:
                    return str(Path(base) / "projects")
                except Exception:
                    pass
        return ""

    def catalog_snapshot(self, *, refresh: bool = False) -> CatalogSnapshot:
        updates = self._service(CORE_UPDATES)
        if updates is None:
            return CatalogSnapshot(ok=False, message="官方目录不可用：core.updates 服务未启用。")
        installed_versions = {
            info.plugin_id: info.version for info in self.list_installed()
        }
        fetch = getattr(updates, "fetch_official_catalog", None)
        if not callable(fetch):
            return CatalogSnapshot(ok=False, message="更新服务未实现官方目录接口。")
        mapping = None
        try:
            try:
                mapping = fetch(installed_versions=installed_versions, refresh=refresh)
            except TypeError:
                try:
                    mapping = fetch(refresh=refresh)
                except TypeError:
                    mapping = fetch()
        except Exception as exc:  # noqa: BLE001
            return CatalogSnapshot(ok=False, message=str(exc))
        return catalog_snapshot_from_mapping(mapping)

    # -- 动作 -------------------------------------------------------------

    def install_package(self, path: str, *, replace: bool = False) -> CommandReceipt:
        if replace:
            handled, result = self._install_package_via(self._kernel_admin(), str(path), replace=True)
            if not handled:
                return self._unsupported("更新安装插件包")
        else:
            result = self._delegate(("install_package", "install"), str(path))
        if result is None:
            return self._unsupported("安装插件包")
        return _coerce_receipt(result)

    def set_enabled(self, plugin_id: str, enabled: bool, *, confirmed: bool = False) -> CommandReceipt:
        admin = self._kernel_admin()
        if admin is not None:
            for name in ("set_enabled", "set_plugin_enabled"):
                fn = getattr(admin, name, None)
                if callable(fn):
                    try:
                        sig = inspect.signature(fn)
                        if "confirmed" in sig.parameters:
                            return _coerce_receipt(fn(str(plugin_id), bool(enabled), confirmed=bool(confirmed)))
                    except Exception:
                        pass
                    return _coerce_receipt(fn(str(plugin_id), bool(enabled)))
        return self._unsupported("启用 / 停用插件")

    def uninstall(self, plugin_id: str, *, confirmed: bool = False) -> CommandReceipt:
        admin = self._kernel_admin()
        if admin is not None:
            for name in ("uninstall", "remove_plugin"):
                fn = getattr(admin, name, None)
                if callable(fn):
                    try:
                        sig = inspect.signature(fn)
                        if "confirmed" in sig.parameters:
                            return _coerce_receipt(fn(str(plugin_id), confirmed=bool(confirmed)))
                    except Exception:
                        pass
                    return _coerce_receipt(fn(str(plugin_id)))
        return self._unsupported("卸载插件")

    def preview_impact(self, plugin_id: str, *, action: str = "disable") -> Dict[str, Any]:
        admin = self._kernel_admin()
        if admin is not None:
            fn = getattr(admin, "preview_impact", None)
            if callable(fn):
                try:
                    raw = fn(str(plugin_id), action=str(action))
                    if isinstance(raw, Mapping):
                        return dict(raw)
                except Exception:
                    pass
        return super().preview_impact(plugin_id, action=action)

    def extension_catalog_snapshot(self) -> Dict[str, Any]:
        cat = self._service(KERNEL_EXTENSION_CATALOG_SERVICE)
        if cat is not None and hasattr(cat, "snapshot"):
            try:
                raw = cat.snapshot()
                if isinstance(raw, Mapping):
                    return dict(raw)
            except Exception:
                pass
        return super().extension_catalog_snapshot()

    def import_project_folder(self, directory: str) -> CommandReceipt:
        result = self._delegate(("import_project_folder", "import_project"), str(directory))
        if result is None:
            return self._unsupported("从文件夹导入插件工程")
        return _coerce_receipt(result)

    def handoff_project(self, project: AuthoringProjectInfo) -> CommandReceipt:
        result = self._delegate(("handoff_project",), project.plugin_id, project.digest)
        return self._unsupported("交给助手") if result is None else _coerce_receipt(result)

    def action_ranges(self, plugin_id: str):
        access = self._service("kernel.action_access")
        return access.describe(plugin_id) if access else {}

    def set_action_range(self, plugin_id: str, key: str, scope: str):
        return self._service("kernel.action_access").restrict(plugin_id, key, scope)

    def open_projects_directory(self) -> CommandReceipt:
        result = self._delegate(("open_projects_directory",))
        if result is not None:
            return _coerce_receipt(result)
        return super().open_projects_directory()

    @staticmethod
    def _install_package_via(admin: Any, path: str, *, replace: bool) -> Tuple[bool, Any]:
        """调用内核 `install_package`；已安装同 ID 时在对方支持的情况下传 replace=True。"""
        method = getattr(admin, "install_package", None) or getattr(admin, "install", None)
        if not callable(method):
            return False, None
        accepts_replace: Optional[bool] = None
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            signature = None
        if signature is not None:
            accepts_replace = "replace" in signature.parameters or any(
                parameter.kind is inspect.Parameter.VAR_KEYWORD
                for parameter in signature.parameters.values()
            )
        if replace and accepts_replace is not False:
            try:
                return True, method(path, replace=True)
            except TypeError as exc:
                if "replace" not in str(exc):
                    return True, CommandReceipt(False, "plugin_admin_failed", str(exc))
                # 内核插件管理服务尚未提供 replace 参数：按现有方法名委托。
        try:
            return True, method(path)
        except Exception as exc:  # noqa: BLE001
            return True, CommandReceipt(False, "plugin_admin_failed", str(exc))

    def install_catalog_entry(self, entry: CatalogEntryView) -> CommandReceipt:
        """官方目录安装：先经 core.updates 下载并验签，成功后再交给内核安装。"""
        entry_map = catalog_entry_mapping(entry)
        plugin_id = entry_map["plugin_id"]
        updates = self._service(CORE_UPDATES)
        if updates is None:
            return CommandReceipt(
                False,
                ErrorCode.PLUGIN_NOT_LOADED.value,
                "从官方目录安装插件需要 core.updates 服务下载并校验插件包（当前运行环境未提供）。",
            )
        download = getattr(updates, "download_official_package", None)
        if not callable(download):
            return CommandReceipt(
                False,
                ErrorCode.PLUGIN_NOT_LOADED.value,
                "更新服务未实现官方插件包下载接口（download_official_package）。",
            )
        try:
            try:
                download_result = download(entry_map, target_dir="")
            except TypeError:
                download_result = download(entry_map)
        except Exception as exc:  # noqa: BLE001
            return CommandReceipt(False, "download_failed", str(exc))
        download_receipt = _coerce_receipt(download_result, fallback_code="download_failed")
        if not download_receipt.ok:
            return CommandReceipt(
                False,
                download_receipt.code or "download_failed",
                download_receipt.message or "官方插件包下载或校验失败。",
            )
        package_path = ""
        if isinstance(download_result, Mapping):
            package_path = str(download_result.get("path") or "").strip()
        elif isinstance(download_receipt.result, Mapping):
            package_path = str(download_receipt.result.get("path") or "").strip()
        if not package_path:
            return CommandReceipt(
                False,
                ErrorCode.INPUT_UNAVAILABLE.value,
                "官方插件包下载回执缺少插件包路径，未执行安装。",
            )
        admin = self._kernel_admin()
        if admin is None:
            return self._unsupported("从官方目录安装插件")
        installed = False
        if plugin_id:
            try:
                installed = any(
                    info.plugin_id == plugin_id for info in self.list_installed()
                )
            except Exception:  # noqa: BLE001
                installed = False
        handled, result = self._install_package_via(admin, package_path, replace=installed)
        if not handled:
            return self._unsupported("从官方目录安装插件")
        if result is None:
            return CommandReceipt(
                False, "plugin_admin_failed", "内核插件管理接口未返回安装结果。"
            )
        receipt = _coerce_receipt(result)
        download_id = download_result.get("download_id") if isinstance(download_result, Mapping) else None
        if receipt.ok and download_id:
            try:
                self.event_context().publish(
                    "shell.official_package_installed", {"download_id": download_id}
                )
            except Exception:
                # 文件收尾失败不逆转内核已经提交的安装事务。
                pass
        return receipt

    def open_install_location(self, plugin_id: str) -> CommandReceipt:
        result = self._delegate(("open_install_location",), str(plugin_id))
        if result is None:
            return self._unsupported("打开插件安装位置")
        return _coerce_receipt(result)


# --------------------------------------------------------------------------- 界面


class PluginManagerPage(QWidget):
    """可嵌入设置窗口的插件管理页。"""

    def __init__(
        self,
        shell_service: Any,
        parent: Optional[QWidget] = None,
        *,
        backend: Optional[PluginAdminBackend] = None,
        ctx: Any = None,
    ) -> None:
        super().__init__(parent)
        self._shell = shell_service
        self._ctx = ctx
        self._backend = backend if backend is not None else shell_service.plugin_admin()
        self._confirm_handler: Optional[Callable[[str, str], bool]] = None
        self._installed: List[InstalledPluginInfo] = []
        self._projects: List[AuthoringProjectInfo] = []
        self._catalog_rows: List[CatalogEntryView] = []
        self.catalog_snapshot = CatalogSnapshot()
        self._settings_buttons: Dict[str, QPushButton] = {}
        self._catalog_install_handler: Optional[Callable[[CatalogEntryView], CommandReceipt]] = None
        self._subscriptions: List[Any] = []
        self._catalog_request_token = 0
        self._catalog_source = ""
        self.setObjectName("PluginManagerPage")
        self.setProperty("noOuterScroll", True)
        self._build_ui()
        self._subscribe_catalog_source_changes()
        self._refresh()
        self._refresh_catalog(force=False)

    # -- 更新源事件订阅 ---------------------------------------------------
    def _catalog_source_subscribers(self) -> List[Callable[..., Any]]:
        handlers: List[Callable[..., Any]] = []
        ctx = self._ctx
        if ctx is not None:
            subscribe = getattr(ctx, "subscribe", None)
            if callable(subscribe):
                handlers.append(subscribe)
        shell = self._shell
        if shell is not None:
            subscribe = getattr(shell, "subscribe", None)
            if callable(subscribe):
                handlers.append(subscribe)
            shell_ctx = getattr(shell, "_ctx", None)
            if shell_ctx is not None:
                subscribe = getattr(shell_ctx, "subscribe", None)
                if callable(subscribe):
                    handlers.append(subscribe)
        backend = self._backend
        if backend is not None:
            subscribe_event = getattr(backend, "subscribe_event", None)
            if callable(subscribe_event):
                handlers.append(subscribe_event)
            context_getter = getattr(backend, "event_context", None)
            if callable(context_getter):
                try:
                    backend_ctx = context_getter()
                except Exception:
                    backend_ctx = None
                if backend_ctx is not None:
                    subscribe = getattr(backend_ctx, "subscribe", None)
                    if callable(subscribe):
                        handlers.append(subscribe)
        return handlers

    def _subscribe_catalog_source_changes(self) -> None:
        if self._subscriptions:
            return
        handler = self._on_update_source_changed
        self_ref = weakref.ref(self)
        for subscribe in self._catalog_source_subscribers():
            subscribed_any = False
            try:
                disposable = subscribe(UPDATE_SOURCE_CHANGED_TOPIC, handler)
                if disposable is not None:
                    self._subscriptions.append(disposable)
                    subscribed_any = True
            except Exception:
                pass
            for topic in (
                EVENT_KERNEL_EXTENSIONS_CHANGED,
                EVENT_KERNEL_PLUGIN_SUSPENDED,
                EVENT_KERNEL_PLUGIN_RESUMED,
            ):
                try:
                    disp = subscribe(
                        topic,
                        lambda _payload=None, _self=self_ref: _self()._refresh() if _self() is not None else None,
                    )
                    if disp is not None:
                        self._subscriptions.append(disp)
                        subscribed_any = True
                except Exception:
                    pass
            if subscribed_any:
                return

    def _release_catalog_source_subscription(self) -> None:
        for disposable in list(self._subscriptions):
            try:
                release = getattr(disposable, "release", None)
                if callable(release):
                    release()
                else:
                    unsubscribe = getattr(disposable, "dispose", None)
                    if callable(unsubscribe):
                        unsubscribe()
            except Exception:
                pass
        self._subscriptions.clear()

    def _clear_catalog_table(self) -> None:
        self.catalog_table.blockSignals(True)
        self.catalog_table.setRowCount(0)
        self.catalog_table.blockSignals(False)

    def _on_update_source_changed(self, payload: Any = None) -> None:
        """更新源切换：丢弃旧缓存 / 在途结果并立即从新源重取目录。"""
        source = ""
        if isinstance(payload, Mapping):
            source = str(payload.get("source") or "")
        elif payload is not None:
            source = str(payload)
        self._catalog_source = source
        self._catalog_request_token += 1
        self.catalog_snapshot = CatalogSnapshot(
            ok=False,
            source=source,
            message="更新源已切换，正在从新更新源获取官方目录…",
        )
        self._catalog_rows = []
        self._clear_catalog_table()
        self._update_catalog_status()
        self._update_catalog_details()
        self._refresh_catalog(force=True, expected_source=source)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self._subscribe_catalog_source_changes()

    # -- 构建 -------------------------------------------------------------

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(10)

        heading = QLabel("插件管理", self)
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(heading)

        self.location_label = QLabel("", self)
        self.location_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        self.location_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        layout.addWidget(self.location_label)

        top_actions = QHBoxLayout()
        top_actions.setSpacing(8)
        self.btn_open_projects = self._button(
            "打开制作目录", "secondary", self._open_projects_directory
        )
        self.btn_import_folder = self._button(
            "从文件夹导入", "secondary", self._on_import_folder_clicked
        )
        self.btn_refresh = self._button("刷新", "secondary", self._refresh)
        top_actions.addWidget(self.btn_open_projects)
        top_actions.addWidget(self.btn_import_folder)
        top_actions.addWidget(self.btn_refresh)
        top_actions.addStretch(1)
        layout.addLayout(top_actions)

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("PluginManagerTabs")
        self.tabs.addTab(self._build_installed_tab(), "已安装")
        self.catalog_tab_index = self.tabs.addTab(self._build_catalog_tab(), "官方目录")
        self.projects_tab_index = self.tabs.addTab(self._build_projects_tab(), "制作工程")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        layout.addWidget(self.tabs, 1)

        self.message_label = QLabel("", self)
        self.message_label.setObjectName("PluginManagerMessage")
        self.message_label.setWordWrap(True)
        self.message_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.message_label)

    def _button(self, text: str, kind: str, slot: Callable[[], None]) -> QPushButton:
        button = QPushButton(text, self)
        button.setCursor(Qt.PointingHandCursor)
        button.setMinimumHeight(32)
        button.setAutoDefault(False)
        theme.style_push_button(button, kind)
        button.clicked.connect(slot)
        return button

    def _build_installed_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(10)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_install = self._button("安装插件…", "secondary", self._on_install_clicked)
        bottom.addWidget(self.btn_install)
        bottom.addStretch(1)
        layout.addLayout(bottom)

        self.table = QTableWidget(0, 5, self)
        self.table.setObjectName("InstalledPluginsTable")
        self.table.setHorizontalHeaderLabels(["名称", "版本", "状态", "设置", "操作"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(48)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        layout.addWidget(self.table, 1)

        self.details = QLabel("选中一个插件查看详情。", self)
        self.details.setWordWrap(True)
        self.details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.details.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.details)

        self.installed_extension_details = QLabel("", self)
        self.installed_extension_details.setObjectName("InstalledPluginExtensionDetails")
        self.installed_extension_details.setWordWrap(True)
        self.installed_extension_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.installed_extension_details.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.installed_extension_details)
        self.table.itemSelectionChanged.connect(self._update_installed_extension_details)

        self.hint = QLabel("", self)
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.hint)
        return page

    def extension_details_for(self, plugin_id: str) -> Dict[str, Any]:
        """汇总指定插件的「定义的扩展点」「提供的功能」「需要的依赖」与恢复操作提示。"""
        pid = str(plugin_id or "").strip()
        try:
            snap = self._backend.extension_catalog_snapshot()
        except Exception:
            snap = {}
        points = [
            p for p in (snap.get("points") or ())
            if isinstance(p, Mapping) and str(p.get("owner_plugin_id") or "") == pid
        ]
        contribs = [
            c for c in (snap.get("contributions") or ())
            if isinstance(c, Mapping) and str(c.get("owner_plugin_id") or "") == pid
        ]
        deps: List[str] = []
        recovery_hint = ""
        for info in self._installed:
            if info.plugin_id == pid:
                if "暂停" in info.resolved_status():
                    recovery_hint = "恢复其所需的依赖插件后，本插件会自动恢复运行。"
                break
        for c in contribs:
            if not c.get("available", True) and c.get("unavailable_reason"):
                deps.append(f"{c.get('point_id')}（{c.get('unavailable_reason')}）")
            elif c.get("point_id"):
                deps.append(str(c.get("point_id")))
        return {
            "plugin_id": pid,
            "defined_points": points,
            "provided_contributions": contribs,
            "dependencies": deps,
            "recovery_hint": recovery_hint,
        }

    def _update_installed_extension_details(self) -> None:
        if not hasattr(self, "installed_extension_details"):
            return
        row = self.table.currentRow()
        if row < 0 or row >= len(self._installed):
            self.installed_extension_details.setText("")
            return
        info = self._installed[row]
        details = self.extension_details_for(info.plugin_id)
        defined_text = "、".join(
            f"{p.get('point_id')} v{p.get('version', '1.0')}" for p in details["defined_points"]
        ) or "无"
        provided_text = "、".join(
            f"{c.get('contribution_id')}（{'可用' if c.get('available', True) else c.get('unavailable_reason', '不可用')}）"
            for c in details["provided_contributions"]
        ) or "无"
        deps_text = "、".join(details["dependencies"]) or "无"
        lines = [
            f"定义的扩展点：{defined_text}",
            f"提供的功能：{provided_text}",
            f"需要的依赖：{deps_text}",
        ]
        if details["recovery_hint"]:
            lines.append(f"恢复操作：{details['recovery_hint']}")
        self.installed_extension_details.setText("\n".join(lines))

    @staticmethod
    def format_impact_confirmation(plugin_id: str, action_label: str, impact: Mapping[str, Any]) -> str:
        """把内核预检结果格式化为区分「整体暂停」「单项不可用」和「运行中任务」的确认文案。"""
        lines = [i18n.tr("确定{v1}插件「{v3}」？", scope="builtin.shell",
                         v1=display_text(action_label), v3=plugin_id)]
        suspend_all = list(impact.get("suspend_order") or ())
        if not suspend_all:
            suspend_all = list(impact.get("direct_dependents") or ()) + list(impact.get("indirect_dependents") or ())
        degraded = list(impact.get("degraded_contributions") or ())
        tasks = list(impact.get("running_tasks") or ())
        if suspend_all:
            lines.append(display_text("将整体暂停以下依赖插件：") + "、".join(str(p) for p in suspend_all))
        if degraded:
            labels = [
                f"{item.get('contribution_id') or item.get('point_id')}（{item.get('owner_plugin_id', '')}）"
                if isinstance(item, Mapping)
                else str(item)
                for item in degraded
            ]
            lines.append(display_text("以下可选功能将变为单项不可用：") + "、".join(labels))
        if tasks:
            lines.append(display_text(f"当前有 {len(tasks)} 个关联计算任务正在运行，切换前将安全等待或按选择取消。"))
        return "\n".join(lines)

    def _build_catalog_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(10)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.btn_catalog_refresh = self._button(
            "刷新目录", "secondary", self._on_catalog_refresh_clicked
        )
        top.addWidget(self.btn_catalog_refresh)
        self.catalog_status = QLabel("尚未获取官方目录。", self)
        self.catalog_status.setObjectName("CatalogStatusLabel")
        self.catalog_status.setWordWrap(True)
        self.catalog_status.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        top.addWidget(self.catalog_status, 1)
        layout.addLayout(top)

        self.catalog_table = QTableWidget(0, len(CATALOG_COLUMNS), self)
        self.catalog_table.setObjectName("CatalogPluginsTable")
        self.catalog_table.setHorizontalHeaderLabels(list(CATALOG_COLUMNS))
        self.catalog_table.verticalHeader().setVisible(False)
        self.catalog_table.verticalHeader().setDefaultSectionSize(44)
        self.catalog_table.setShowGrid(False)
        self.catalog_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.catalog_table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.catalog_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.catalog_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Stretch)
        header.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.catalog_table.itemSelectionChanged.connect(self._update_catalog_details)
        layout.addWidget(self.catalog_table, 1)

        self.catalog_details = QLabel("选中一个插件查看官方目录说明。", self)
        self.catalog_details.setWordWrap(True)
        self.catalog_details.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.catalog_details.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.catalog_details)

        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        self.btn_catalog_install = self._button(
            "安装 / 更新…", "primary", self._on_catalog_install_clicked
        )
        self.btn_catalog_install.setEnabled(False)
        bottom.addWidget(self.btn_catalog_install)
        bottom.addStretch(1)
        layout.addLayout(bottom)
        return page

    def _build_projects_tab(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 8, 0, 8)
        layout.setSpacing(10)
        self.projects_dir_label = QLabel("", self)
        self.projects_dir_label.setWordWrap(True)
        self.projects_dir_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.projects_dir_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        layout.addWidget(self.projects_dir_label)

        self.projects_table = QTableWidget(0, 3, self)
        self.projects_table.setObjectName("ProjectsTable")
        self.projects_table.setHorizontalHeaderLabels(["名称", "路径", "状态"])
        self.projects_table.verticalHeader().setVisible(False)
        self.projects_table.verticalHeader().setDefaultSectionSize(40)
        self.projects_table.setShowGrid(False)
        self.projects_table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.projects_table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        header = self.projects_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        layout.addWidget(self.projects_table, 1)
        self.btn_handoff = self._button("交给助手…", "secondary", self._handoff_selected)
        layout.addWidget(self.btn_handoff, 0, Qt.AlignLeft)

        self.projects_hint = QLabel(
            "制作工程保存在制作目录中；可从文件夹导入已有工程，或在插件条目上打开该插件的设置页。",
            self,
        )
        self.projects_hint.setWordWrap(True)
        self.projects_hint.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 12px;")
        layout.addWidget(self.projects_hint)
        return page

    # -- 确认与刷新 -------------------------------------------------------

    def _confirm(self, title: str, text: str) -> bool:
        if callable(self._confirm_handler):
            try:
                return bool(self._confirm_handler(title, text))
            except Exception:
                return False
        box = QMessageBox(self)
        box.setWindowTitle(display_text(title))
        box.setIcon(QMessageBox.Question)
        box.setTextFormat(Qt.PlainText)
        box.setText(display_text(text))
        yes = box.addButton("确认", QMessageBox.AcceptRole)
        no = box.addButton("取消", QMessageBox.RejectRole)
        box.setDefaultButton(no)
        box.setEscapeButton(no)
        box.exec_()
        return box.clickedButton() is yes

    # -- 刷新数据 ---------------------------------------------------------

    def _shell_specs(self) -> List[Any]:
        getter = getattr(self._shell, "settings_page_specs", None)
        if not callable(getter):
            return []
        try:
            return list(getter())
        except Exception:
            return []

    def _settings_page_for_plugin(self, plugin_id: str, explicit_page_id: str = "") -> str:
        """找出某个插件的条目级设置页 page_id；没有时返回空串。"""
        if explicit_page_id:
            return explicit_page_id
        prefix_colon = plugin_id + ":"
        prefix_dot = plugin_id + "."
        internal = {"builtin.shell:plugins", "builtin.shell:providers"}
        matches = []
        for spec in self._shell_specs():
            page_id = str(getattr(spec, "page_id", "") or "")
            if not page_id or page_id in internal:
                continue
            if page_id.startswith(prefix_colon) or page_id.startswith(prefix_dot):
                matches.append(spec)
        if not matches:
            return ""
        matches.sort(key=lambda spec: (float(getattr(spec, "order", 100.0)), str(spec.page_id)))
        return str(matches[0].page_id)

    def _refresh(self) -> None:
        self._refresh_installed()
        self._refresh_projects()
        try:
            self.location_label.setText(f"制作工程目录：{self._backend.projects_directory()}")
        except Exception:
            self.location_label.setText("")

    def _refresh_installed(self) -> None:
        try:
            records = list(self._backend.list_installed() or ())
        except Exception as exc:  # noqa: BLE001
            records = []
            self.message_label.setText(f"读取已安装插件失败：{exc}")
        self._installed = records
        self._settings_buttons.clear()
        for row in range(self.table.rowCount()):
            for column in (3, 4):
                existing = self.table.cellWidget(row, column)
                if existing is not None:
                    self.table.removeCellWidget(row, column)
                    existing.setParent(None)
                    existing.deleteLater()
        self.table.setRowCount(len(records))
        for row, info in enumerate(records):
            name_item = QTableWidgetItem(_plugin_text(info, "name"))
            name_item.setData(Qt.UserRole, info.plugin_id)
            name_item.setToolTip(_plugin_text(info, "notes") or info.plugin_id)
            self.table.setItem(row, 0, name_item)
            self.table.setItem(row, 1, QTableWidgetItem(info.version or "—"))
            self.table.setItem(row, 2, QTableWidgetItem(display_text(info.resolved_status())))

            settings_page_id = self._settings_page_for_plugin(
                info.plugin_id, info.settings_page_id
            )
            settings_button = QPushButton("设置", self.table)
            settings_button.setObjectName(f"pluginSettingsButton::{info.plugin_id}")
            settings_button.setCursor(Qt.PointingHandCursor)
            settings_button.setAutoDefault(False)
            settings_button.setEnabled(bool(settings_page_id))
            if not settings_page_id:
                settings_button.setToolTip("该插件没有贡献设置页。")
            else:
                settings_button.setToolTip(f"打开插件设置页：{settings_page_id}")
            theme.style_push_button(settings_button, "secondary")
            settings_button.clicked.connect(
                lambda _checked=False, pid=info.plugin_id: self._open_plugin_settings(pid)
            )
            self.table.setCellWidget(row, 3, settings_button)
            self._settings_buttons[info.plugin_id] = settings_button

            actions = QWidget(self.table)
            actions_layout = QHBoxLayout(actions)
            actions_layout.setContentsMargins(4, 2, 4, 2)
            actions_layout.setSpacing(6)
            ranges = getattr(self._backend, "action_ranges", None)
            if callable(ranges) and ranges(info.plugin_id):
                access = self._button("助手权限…", "secondary",
                                      lambda _checked=False, pid=info.plugin_id: self._edit_ranges(pid))
                access.setObjectName(f"pluginActionAccess::{info.plugin_id}")
                actions_layout.addWidget(access)
            location = QPushButton("位置", actions)
            location.setObjectName(f"pluginLocationButton::{info.plugin_id}")
            location.setCursor(Qt.PointingHandCursor)
            location.setAutoDefault(False)
            location.setToolTip("在文件管理器中打开该插件的安装位置。")
            theme.style_push_button(location, "secondary")
            location.clicked.connect(
                lambda _checked=False, pid=info.plugin_id: self._open_install_location(pid)
            )
            actions_layout.addWidget(location)
            toggle = QPushButton("停用" if info.enabled else "启用", actions)
            toggle.setObjectName(f"pluginToggleButton::{info.plugin_id}")
            toggle.setCursor(Qt.PointingHandCursor)
            toggle.setAutoDefault(False)
            theme.style_push_button(toggle, "secondary")
            toggle.clicked.connect(
                lambda _checked=False, pid=info.plugin_id, enabled=info.enabled: self._on_toggle(
                    pid, enabled
                )
            )
            actions_layout.addWidget(toggle)
            remove = QPushButton("卸载", actions)
            remove.setObjectName(f"pluginUninstallButton::{info.plugin_id}")
            remove.setCursor(Qt.PointingHandCursor)
            remove.setAutoDefault(False)
            remove.setEnabled(info.removable)
            theme.style_push_button(remove, "danger")
            remove.clicked.connect(
                lambda _checked=False, item=info: self._on_uninstall(
                    item.plugin_id, _plugin_text(item, "name")
                )
            )
            actions_layout.addWidget(remove)
            self.table.setCellWidget(row, 4, actions)

        if records:
            self.details.setText("选中一个插件查看详情，或在条目上直接打开设置页。")
            self.hint.setText(
                "安装、启用/停用、卸载或修改插件后，重启 BandScope 使设置完整生效。"
            )
        else:
            self.details.setText("尚未发现已安装插件。")
            self.hint.setText(
                "可在「官方目录」页查看可安装的官方插件，或点「安装插件…」选择本地插件包。"
            )

    def _edit_ranges(self, plugin_id: str) -> None:
        rows = self._backend.action_ranges(plugin_id)
        if not rows:
            self.hint.setText("当前没有已启用的动作，请刷新插件列表。")
            return
        labels = {"manual": "仅手动使用", "internal": "内置助手也能用", "external": "也允许外部助手使用"}
        dialog = QDialog(self)
        dialog.setWindowTitle("助手权限")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("只能在作者允许的范围内调整。每次调用仍需符合当前授权。"))
        for key, row in rows.items():
            line = QHBoxLayout()
            title = row["title"] + ("（沿用旧版设置）" if row["legacy"] else "")
            label = QLabel(title)
            label.setTextFormat(Qt.PlainText)
            line.addWidget(label, 1)
            combo = QComboBox(dialog)
            for value, caption in labels.items():
                combo.addItem(caption, value)
                if value == row["declared"]:
                    break
            combo.setCurrentIndex(combo.findData(row["scope"]))
            combo.activated.connect(lambda _, action=key, box=combo: self._change_range(plugin_id, action, box))
            line.addWidget(combo)
            layout.addLayout(line)
        close = QDialogButtonBox(QDialogButtonBox.Close, dialog)
        close.rejected.connect(dialog.reject)
        layout.addWidget(close)
        dialog.exec_()

    def _change_range(self, plugin_id: str, key: str, combo: QComboBox) -> None:
        try:
            self._backend.set_action_range(plugin_id, key, combo.currentData())
        except Exception as exc:
            self.hint.setText(f"权限未更新。{exc}")
        row = self._backend.action_ranges(plugin_id).get(key)
        combo.setCurrentIndex(combo.findData(row["scope"]) if row else -1)
        combo.setEnabled(bool(row))

    def _handoff_selected(self) -> None:
        row = self.projects_table.currentRow()
        if not 0 <= row < len(self._projects):
            self.projects_hint.setText("请先选中要继续修改的作品。")
            return
        project = self._projects[row]
        if not project.digest or not hasattr(self._backend, "handoff_project"):
            self.projects_hint.setText("无法核对这份工程，请检查完整性并刷新。")
            return
        if self._confirm("交给助手", f"将制作目录中的「{project.name}」{project.version} 复制给内置助手？"
                         "\n原件保留。此操作不会运行插件、上传文件或授予调用权限。"):
            self._report_receipt("交给助手", self._backend.handoff_project(project))

    def _refresh_projects(self) -> None:
        try:
            projects = list(self._backend.list_projects() or ())
        except Exception as exc:  # noqa: BLE001
            projects = []
            self.message_label.setText(f"读取制作工程失败：{exc}")
        self._projects = projects
        try:
            directory = self._backend.projects_directory()
        except Exception:
            directory = ""
        self.projects_dir_label.setText(f"制作工程目录：{directory or '（未配置）'}")
        self.projects_table.setRowCount(len(projects))
        for row, project in enumerate(projects):
            name_item = QTableWidgetItem(project.name or project.plugin_id)
            name_item.setData(Qt.UserRole, project.plugin_id)
            self.projects_table.setItem(row, 0, name_item)
            self.projects_table.setItem(row, 1, QTableWidgetItem(project.path or "—"))
            self.projects_table.setItem(row, 2, QTableWidgetItem(project.status or "—"))

    def _refresh_catalog(
        self, *, force: bool = False, expected_source: Optional[str] = None
    ) -> None:
        self._catalog_request_token += 1
        token = self._catalog_request_token
        source_token = str(expected_source or self._catalog_source or "")
        try:
            snapshot = self._backend.catalog_snapshot(refresh=bool(force))
            if not isinstance(snapshot, CatalogSnapshot):
                snapshot = catalog_snapshot_from_mapping(snapshot)
        except Exception as exc:  # noqa: BLE001
            snapshot = CatalogSnapshot(ok=False, message=str(exc))
        # 更新源切换后到达的旧请求结果一律丢弃，避免旧源条目回写界面。
        if token != self._catalog_request_token:
            return
        if source_token and snapshot.source and str(snapshot.source) != source_token:
            snapshot = CatalogSnapshot(
                ok=False,
                source=source_token,
                source_label=snapshot.source_label,
                message="更新源已切换，已丢弃旧更新源的目录结果。",
            )
        filtered_entries = tuple(
            entry for entry in snapshot.entries if entry.status != "not_in_catalog"
        )
        if len(filtered_entries) != len(snapshot.entries):
            snapshot = replace(snapshot, entries=filtered_entries)
        self.catalog_snapshot = snapshot
        self._catalog_rows = list(filtered_entries)
        previous = self._selected_catalog_plugin_id()
        self.catalog_table.blockSignals(True)
        self.catalog_table.setRowCount(len(self._catalog_rows))
        for row, entry in enumerate(self._catalog_rows):
            name_item = QTableWidgetItem(_plugin_text(entry, "name"))
            name_item.setData(Qt.UserRole, entry.plugin_id)
            name_item.setToolTip(_plugin_text(entry, "notes") or entry.plugin_id)
            self.catalog_table.setItem(row, 0, name_item)
            self.catalog_table.setItem(row, 1, QTableWidgetItem(entry.version or "—"))
            self.catalog_table.setItem(row, 2, QTableWidgetItem(display_text(entry.resolved_status())))
            source_text = "—"
            if entry.signed:
                source_text = "官方目录（已签名）"
            elif snapshot.ok or snapshot.entries:
                source_text = "官方目录"
            self.catalog_table.setItem(row, 3, QTableWidgetItem(display_text(source_text)))
        if previous:
            for row, entry in enumerate(self._catalog_rows):
                if entry.plugin_id == previous:
                    self.catalog_table.selectRow(row)
                    break
        self.catalog_table.blockSignals(False)
        self._update_catalog_status()
        self._update_catalog_details()

    def retranslate_ui(self) -> None:
        # Update existing rows only. A language change must not fetch a new
        # catalogue, change the selected plugin, or initiate an installation.
        for table, records in ((self.table, self._installed), (self.catalog_table, self._catalog_rows)):
            by_id = {item.plugin_id: item for item in records}
            for row in range(table.rowCount()):
                name = table.item(row, 0)
                info = by_id.get(name.data(Qt.UserRole)) if name else None
                if info is None:
                    continue
                name.setText(_plugin_text(info, "name"))
                name.setToolTip(_plugin_text(info, "notes") or info.plugin_id)
                if table.item(row, 2):
                    table.item(row, 2).setText(display_text(info.resolved_status()))
                if table is self.catalog_table and table.item(row, 3):
                    table.item(row, 3).setText(display_text(
                        "官方目录（已签名）" if info.signed else "官方目录"))
        self._update_catalog_status()
        self._update_catalog_details()

    def _update_catalog_status(self) -> None:
        snapshot = self.catalog_snapshot
        source_label = display_text(snapshot.source_label)
        source_text = f" · {source_label}" if source_label else ""
        if snapshot.entries:
            if snapshot.origin == "network":
                prefix = "目录已更新"
            elif snapshot.origin == "cache":
                prefix = "离线：显示上次验证通过的缓存"
            else:
                prefix = "官方目录"
            stamp = f"（{snapshot.verified_at}）" if snapshot.verified_at else ""
            host = f"；目标宿主 {snapshot.host_version}" if snapshot.host_version else ""
            text = f"{display_text(prefix)}{stamp}{display_text(host)}{source_text}"
            if snapshot.message:
                text += f" {display_text(snapshot.message)}"
        elif not snapshot.ok:
            text = display_text(snapshot.message or "无法获取官方目录。")
            if source_text:
                text += f"（{source_label}）" if i18n.current_language() == "zh" else f" ({source_label})"
        else:
            text = "官方目录为空。"
        self.catalog_status.setText(display_text(text))

    def _selected_catalog_entry(self) -> Optional[CatalogEntryView]:
        plugin_id = self._selected_catalog_plugin_id()
        if plugin_id is None:
            return None
        for entry in self._catalog_rows:
            if entry.plugin_id == plugin_id:
                return entry
        return None

    def _selected_catalog_plugin_id(self) -> Optional[str]:
        row = self.catalog_table.currentRow()
        if not 0 <= row < len(self._catalog_rows):
            return None
        if not self.catalog_table.selectionModel().isRowSelected(row, self.catalog_table.rootIndex()):
            return None
        item = self.catalog_table.item(row, 0)
        return item.data(Qt.UserRole) if item is not None else None

    def _update_catalog_details(self) -> None:
        entry = self._selected_catalog_entry()
        update_button = getattr(self, "btn_catalog_install", None)
        if update_button is not None:
            update_button.setEnabled(bool(entry is not None and entry.can_install))
            if entry is not None and entry.status == "update_available":
                update_button.setText(display_text("更新…"))
            else:
                update_button.setText(display_text("安装…"))
        if entry is None:
            self.catalog_details.setText(display_text("选中一个插件查看官方目录说明。"))
            return
        lines = [f"{_plugin_text(entry, 'name')} {entry.version}".strip()]
        if entry.requires_app:
            lines.append(f"应用范围：{entry.requires_app}")
        if entry.api_version:
            lines.append(f"接口版本：{entry.api_version}")
        lines.append("来源：官方目录（已签名）" if entry.signed else "来源：官方目录")
        if _plugin_text(entry, "notes"):
            lines.append(_plugin_text(entry, "notes"))
        if entry.reason:
            lines.append(entry.reason)
        if not entry.can_install:
            lines.append(entry.resolved_status())
        self.catalog_details.setText("\n".join(display_text(line) for line in lines))

    def _on_tab_changed(self, index: int) -> None:
        if index == self.catalog_tab_index:
            # 首次进入官方目录页读取一次缓存（不主动联网）；用户点「刷新目录」才联网。
            if not self.catalog_snapshot.entries and not self.catalog_snapshot.origin:
                self._refresh_catalog(force=False)

    # -- 动作 -------------------------------------------------------------

    def _report_receipt(self, title: str, receipt: CommandReceipt) -> None:
        text = str(getattr(receipt, "message", "") or "")
        ok = bool(getattr(receipt, "ok", False))
        self.message_label.setText(f"{title}：{text}" if text else title)
        show = getattr(self._shell, "show_toast", None)
        if callable(show):
            try:
                show("success" if ok else "warning", self.message_label.text())
            except Exception:
                pass

    def _report(self, title: str, text: str, *, warning: bool = False) -> None:
        message = f"{title}：{text}" if text else str(title)
        self.message_label.setText(message)
        show = getattr(self._shell, "show_toast", None)
        if callable(show):
            try:
                show("warning" if warning else "success", message)
            except Exception:
                pass

    def _open_in_file_manager(self, path: Any, *, title: str) -> bool:
        """用系统文件管理器打开本地目录；路径不存在或打开失败时给出提示。"""
        target = _receipt_path(path)
        if not target:
            self._report(title, "没有可打开的目录路径。", warning=True)
            return False
        if not Path(target).exists():
            self._report(title, f"路径不存在：{target}", warning=True)
            return False
        try:
            opened = bool(QDesktopServices.openUrl(QUrl.fromLocalFile(target)))
        except Exception as exc:  # noqa: BLE001
            self._report(title, f"无法打开文件管理器：{exc}", warning=True)
            return False
        if not opened:
            self._report(title, f"无法打开文件管理器：{target}", warning=True)
        return opened

    def _open_projects_directory(self) -> CommandReceipt:
        try:
            receipt = self._backend.open_projects_directory()
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("打开制作目录", receipt)
        if getattr(receipt, "ok", False):
            target = _receipt_path(getattr(receipt, "result", None))
            if not target:
                try:
                    target = str(self._backend.projects_directory() or "")
                except Exception:  # noqa: BLE001
                    target = ""
            self._open_in_file_manager(target, title="打开制作目录")
        return receipt

    def _open_install_location(self, plugin_id: str) -> CommandReceipt:
        try:
            receipt = self._backend.open_install_location(str(plugin_id))
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("打开安装位置", receipt)
        if getattr(receipt, "ok", False):
            self._open_in_file_manager(
                getattr(receipt, "result", None), title="打开安装位置"
            )
        return receipt

    def _on_import_folder_clicked(self) -> None:
        directory = QFileDialog.getExistingDirectory(self, "从文件夹导入插件工程")
        if directory:
            self._import_folder(directory)

    def _import_folder(self, directory: str) -> CommandReceipt:
        try:
            receipt = self._backend.import_project_folder(str(directory))
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("导入插件工程", receipt)
        self._refresh()
        return receipt

    def _on_install_clicked(self) -> None:
        path, _selected = QFileDialog.getOpenFileName(
            self,
            "安装插件包",
            "",
            "BandScope 插件包 (*.bsplugin);;所有文件 (*)",
        )
        if path:
            self._install_package(path)

    def _install_package(self, path: str) -> CommandReceipt:
        try:
            from bandscope.kernel import trust as trust_module

            source = trust_module.inspect_package_source(path, purpose=trust_module.PURPOSE_PLUGIN)
            if not source.verified and not source.rejected:
                confirmed = self._confirm(
                    "安装未验证本地插件",
                    f"「{Path(path).name}」未带有效官方签名，属于本地未验证插件。\n"
                    "启用后会在主程序进程内执行其代码；若插件导致启动崩溃，下次启动会自动停用它。\n\n"
                    "确定继续安装？",
                )
                if not confirmed:
                    return CommandReceipt(False, "declined", "已取消安装未验证插件。")
        except Exception:  # noqa: BLE001 - 来源探测异常交由后端验包给出正式错误
            pass
        try:
            receipt = self._backend.install_package(str(path))
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("安装插件", receipt)
        self._refresh()
        self._refresh_catalog(force=False)
        return receipt

    def _call_backend_with_optional_confirmed(self, fn: Callable[..., Any], *args: Any, confirmed: bool) -> Any:
        try:
            sig = inspect.signature(fn)
            if "confirmed" in sig.parameters:
                return fn(*args, confirmed=bool(confirmed))
        except Exception:
            pass
        return fn(*args)

    def _on_toggle(self, plugin_id: str, enabled: bool) -> None:
        action = "停用" if enabled else "启用"
        impact: Dict[str, Any] = {}
        if enabled:
            try:
                impact = self._backend.preview_impact(plugin_id, action="disable") or {}
            except Exception:
                impact = {}
        prompt = self.format_impact_confirmation(plugin_id, action, impact)
        if not self._confirm("停用插件" if enabled else "启用插件", prompt):
            return
        try:
            receipt = self._call_backend_with_optional_confirmed(
                self._backend.set_enabled, plugin_id, not enabled, confirmed=True
            )
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("停用插件" if enabled else "启用插件", receipt)
        self._refresh()

    def _on_uninstall(self, plugin_id: str, name: str) -> None:
        try:
            impact = self._backend.preview_impact(plugin_id, action="uninstall") or {}
        except Exception:
            impact = {}
        prompt = self.format_impact_confirmation(f"{name}（{plugin_id}）", "卸载", impact)
        if not self._confirm("卸载插件", prompt):
            return
        try:
            receipt = self._call_backend_with_optional_confirmed(
                self._backend.uninstall, plugin_id, confirmed=True
            )
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("卸载插件", receipt)
        self._refresh()

    def _open_plugin_settings(self, plugin_id: str) -> bool:
        """条目级设置入口：在设置窗口中选中该插件贡献的设置页。"""
        explicit = ""
        for info in self._installed:
            if info.plugin_id == plugin_id:
                explicit = info.settings_page_id
                break
        page_id = self._settings_page_for_plugin(plugin_id, explicit)
        if not page_id:
            self._report("插件设置", f"插件 {plugin_id} 未贡献设置页。", warning=True)
            return False
        opener = getattr(self._shell, "open_settings", None)
        if not callable(opener):
            return False
        opener(page_id)
        return True

    def _on_catalog_refresh_clicked(self) -> None:
        self._refresh_catalog(force=True)

    def _on_catalog_install_clicked(self) -> None:
        entry = self._selected_catalog_entry()
        if entry is None or not entry.can_install:
            return
        current = "未安装"
        for info in self._installed:
            if info.plugin_id == entry.plugin_id:
                current = info.version or "已安装"
                break
        text = i18n.tr("「{v1}」{v3} → {v5}\n来源：{v7}", scope="builtin.shell",
                       v1=_plugin_text(entry, "name"), v3=display_text(current),
                       v5=entry.version, v7=display_text("官方目录（已签名）" if entry.signed else "官方目录"))
        if not self._confirm("从官方目录安装", text):
            return
        try:
            receipt = self._backend.install_catalog_entry(entry)
        except Exception as exc:  # noqa: BLE001
            receipt = CommandReceipt(False, "plugin_admin_failed", str(exc))
        self._report_receipt("从官方目录安装", receipt)
        self._refresh()
        self._refresh_catalog(force=False)

    def shutdown(self) -> None:
        """页面隐藏/关闭钩子：释放更新源事件订阅并作废在途目录请求。"""
        self._catalog_request_token += 1
        self._release_catalog_source_subscription()
        return None
