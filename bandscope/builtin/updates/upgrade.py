# -*- coding: utf-8 -*-
"""主程序升级前的插件影响评估（2.0 协议，迁入 builtin.updates）。

升级提示要能回答“升级之后我的插件会怎样”。评估**只读清单**、不导入插件代码，并且
用**目录声明的目标宿主版本与接口集合**判断，不能把当前接口当成未来宿主的接口。

四类结论：`IMPACT_OK` / `IMPACT_PAUSED` / `IMPACT_UPDATE` / `IMPACT_UNKNOWN`。
存在暂停或无法确认时，升级提示默认选择“稍后”，由用户明确继续。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.builtin.updates.catalog import (
    STATUS_INCOMPATIBLE,
    STATUS_INSTALLABLE,
    STATUS_UPDATE_AVAILABLE,
    Catalog,
    evaluate_compatibility,
    match_catalog_entry,
)

IMPACT_OK = "ok"
IMPACT_PAUSED = "paused"
IMPACT_UPDATE = "update"
IMPACT_UNKNOWN = "unknown"


@dataclass(frozen=True)
class InstalledPluginView:
    """已安装插件在升级评估里的最小输入（只读清单，不导入插件代码）。"""

    plugin_id: str
    name: str = ""
    version: str = ""
    requires_app: str = ""
    api_version: str = ""
    enabled: bool = True
    pending_removal: bool = False


@dataclass(frozen=True)
class PluginImpactItem:
    """单个插件在升级后的状态。"""

    plugin_id: str
    name: str
    installed_version: str
    category: str
    reason: str = ""
    target_version: str = ""


@dataclass(frozen=True)
class PluginImpactReport:
    """一次升级评估的完整结果。"""

    items: Tuple[PluginImpactItem, ...] = ()
    catalog_available: bool = False
    target_version: str = ""
    notes: Tuple[str, ...] = field(default_factory=tuple)

    def by_category(self, category: str) -> List[PluginImpactItem]:
        return [item for item in self.items if item.category == category]

    @property
    def has_blocking(self) -> bool:
        """是否存在“升级后不能用”或“无法确认”的插件。"""
        return bool(self.by_category(IMPACT_PAUSED) or self.by_category(IMPACT_UNKNOWN))

    def summary_lines(self) -> List[str]:
        """给升级提示用的中文清单；没有插件时返回空列表。"""
        if not self.items:
            return []
        lines = []
        for category, label in (
            (IMPACT_PAUSED, "升级后暂停加载"),
            (IMPACT_UPDATE, "存在匹配更新"),
            (IMPACT_UNKNOWN, "兼容性无法确认"),
            (IMPACT_OK, "可继续使用"),
        ):
            entries = self.by_category(category)
            if not entries:
                continue
            names = "、".join(
                f"{item.name} {item.installed_version}".strip() for item in entries
            )
            lines.append(f"{label}（{len(entries)}）：{names}")
        return lines


def _coerce_view(item: Any) -> Optional[InstalledPluginView]:
    if isinstance(item, InstalledPluginView):
        return item
    if isinstance(item, Mapping):
        plugin_id = str(item.get("plugin_id") or item.get("id") or "")
        if not plugin_id:
            return None
        return InstalledPluginView(
            plugin_id=plugin_id,
            name=str(item.get("name") or plugin_id),
            version=str(item.get("version") or ""),
            requires_app=str(item.get("requires_app") or ""),
            api_version=str(item.get("api_version") or ""),
            enabled=bool(item.get("enabled", True)),
            pending_removal=bool(item.get("pending_removal", False)),
        )
    plugin_id = str(getattr(item, "plugin_id", "") or getattr(item, "id", "") or "")
    if not plugin_id:
        return None
    manifest = getattr(item, "manifest", None)
    requires_app = getattr(item, "requires_app", None)
    api_version = getattr(item, "api_version", None)
    name = getattr(item, "name", None)
    if manifest is not None:
        if requires_app is None:
            requires_app = getattr(manifest, "requires_app", "")
        if api_version is None:
            api_version = getattr(manifest, "api_version", "")
        if not name:
            name = getattr(manifest, "name", "")
    return InstalledPluginView(
        plugin_id=plugin_id,
        name=str(name or plugin_id),
        version=str(getattr(item, "version", "") or ""),
        requires_app=str(requires_app or ""),
        api_version=str(api_version or ""),
        enabled=bool(getattr(item, "enabled", True)),
        pending_removal=bool(getattr(item, "pending_removal", False)),
    )


def _iter_views(source: Any) -> Iterable[InstalledPluginView]:
    """接受 2.0 的声明序列，也兼容旧 `PluginManager` 风格的 `plugins()/installed_manifest()`。"""
    if source is None:
        return []
    plugins_method = getattr(source, "plugins", None)
    manifest_method = getattr(source, "installed_manifest", None)
    if callable(plugins_method) and callable(manifest_method):
        views: List[InstalledPluginView] = []
        for record in plugins_method() or ():
            if getattr(record, "origin", "installed") != "installed":
                continue
            manifest = manifest_method(record)
            if manifest is None:
                views.append(
                    InstalledPluginView(
                        plugin_id=str(getattr(record, "plugin_id", "") or ""),
                        name=str(getattr(record, "plugin_id", "") or ""),
                        version=str(getattr(record, "version", "") or ""),
                        enabled=bool(getattr(record, "enabled", True)),
                        pending_removal=bool(getattr(record, "pending_removal", False)),
                    )
                )
                continue
            views.append(
                InstalledPluginView(
                    plugin_id=str(getattr(record, "plugin_id", "") or ""),
                    name=str(getattr(manifest, "name", "") or getattr(record, "plugin_id", "") or ""),
                    version=str(getattr(record, "version", "") or ""),
                    requires_app=str(getattr(manifest, "requires_app", "") or ""),
                    api_version=str(getattr(manifest, "api_version", "") or ""),
                    enabled=bool(getattr(record, "enabled", True)),
                    pending_removal=bool(getattr(record, "pending_removal", False)),
                )
            )
        return views
    views = []
    for item in source:
        view = _coerce_view(item)
        if view is not None:
            views.append(view)
    return views


def evaluate_upgrade(
    installed: Any,
    catalog: Optional[Catalog],
    *,
    target_version: str,
    target_apis: Optional[Sequence[str]] = None,
) -> PluginImpactReport:
    """评估已安装插件在目标宿主上的可用性。

    `installed` 可以是 :class:`InstalledPluginView` 序列、映射序列、带清单属性的
    对象序列，或旧的 `PluginManager` 风格对象（`plugins()` + `installed_manifest()`）。
    `catalog` 为 None（离线或目录验签失败）时所有插件都归入“兼容性无法确认”。
    """
    notes: List[str] = []
    items: List[PluginImpactItem] = []
    apis = (
        tuple(target_apis)
        if target_apis is not None
        else (tuple(catalog.host_api_versions) if catalog is not None else ())
    )

    for view in _iter_views(installed):
        if not view.enabled or view.pending_removal:
            # 用户已经决定不用它，不参与升级影响评估。
            continue
        manifest_fields_present = bool(view.requires_app) and bool(str(view.api_version))
        if not manifest_fields_present or catalog is None:
            items.append(
                PluginImpactItem(
                    view.plugin_id,
                    view.name,
                    view.version,
                    IMPACT_UNKNOWN,
                    reason=(
                        "找不到插件清单字段，无法评估兼容性。"
                        if not manifest_fields_present
                        else "离线或没有可用的签名目录，无法确认升级后是否兼容。"
                    ),
                )
            )
            continue

        verdict = evaluate_compatibility(
            requires_app=view.requires_app,
            api_version=view.api_version,
            app_version=target_version,
            supported_apis=apis,
        )
        if not verdict.ok:
            items.append(
                PluginImpactItem(
                    view.plugin_id, view.name, view.version, IMPACT_PAUSED, reason=verdict.reason
                )
            )
            continue

        match = match_catalog_entry(
            catalog,
            view.plugin_id,
            installed_version=view.version,
            app_version=target_version,
            supported_apis=apis,
        )
        if match.status == STATUS_UPDATE_AVAILABLE:
            items.append(
                PluginImpactItem(
                    view.plugin_id,
                    view.name,
                    view.version,
                    IMPACT_UPDATE,
                    target_version=match.entry.version if match.entry else "",
                )
            )
        elif match.status == STATUS_INCOMPATIBLE:
            items.append(
                PluginImpactItem(
                    view.plugin_id,
                    view.name,
                    view.version,
                    IMPACT_OK,
                    reason=f"目录里没有适用于目标宿主的更新：{match.reason}",
                )
            )
        elif match.status == STATUS_INSTALLABLE and match.reason:
            items.append(
                PluginImpactItem(
                    view.plugin_id, view.name, view.version, IMPACT_OK, reason=match.reason
                )
            )
        else:
            items.append(
                PluginImpactItem(view.plugin_id, view.name, view.version, IMPACT_OK)
            )

    if catalog is None:
        notes.append("没有可用的官方插件目录，插件兼容性无法确认。")
    return PluginImpactReport(
        items=tuple(items),
        catalog_available=catalog is not None,
        target_version=str(target_version),
        notes=tuple(notes),
    )


def format_impact(report: PluginImpactReport) -> str:
    """把影响清单拼成一段可直接放进提示框的文字。"""
    lines = report.summary_lines()
    if not lines:
        return "本机没有已启用的插件，升级不会影响插件。"
    prefix = ""
    if report.has_blocking:
        prefix = "升级后部分插件会被暂停加载。\n"
    return prefix + "\n".join(lines)
