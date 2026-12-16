# -*- coding: utf-8 -*-
"""已安装插件只读清单发现（供升级影响评估使用）。

只读取清单 JSON，不导入任何插件代码，也不修改磁盘。内置插件来自
`product_manifest.json` + 各插件目录的 `plugin.json`；外部已安装插件（若可从
插件上下文数据目录推断内核数据根）来自内核插件登记表所指目录，同样只读清单。
任何读取失败都降级返回已收集到的条目，不抛异常，不阻断更新检查。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from bandscope.builtin.updates.upgrade import InstalledPluginView

_LOADABLE_STATUSES = ("in_progress", "implemented")


def _read_manifest_view(
    manifest_path: Path,
    *,
    fallback_id: str = "",
    fallback_version: str = "",
    enabled: bool = True,
) -> Optional[InstalledPluginView]:
    try:
        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, Mapping):
        return None
    plugin_id = str(payload.get("id") or fallback_id or "").strip()
    if not plugin_id:
        return None
    name = str(payload.get("name") or plugin_id)
    version = str(payload.get("version") or fallback_version or "")
    api_version_raw = payload.get("api_version")
    api_version = "" if api_version_raw is None else str(api_version_raw)
    return InstalledPluginView(
        plugin_id=plugin_id,
        name=name,
        version=version,
        requires_app=str(payload.get("requires_app") or ""),
        api_version=api_version,
        enabled=bool(enabled),
        pending_removal=bool(payload.get("pending_removal", False)),
    )


def _bundled_views(builtin_root: Path) -> List[InstalledPluginView]:
    views: List[InstalledPluginView] = []
    product_path = builtin_root / "product_manifest.json"
    directories: List[str] = []
    try:
        product = json.loads(product_path.read_text(encoding="utf-8-sig"))
        for entry in product.get("bundled_plugins") or ():
            if not isinstance(entry, Mapping):
                continue
            if str(entry.get("status") or "") not in _LOADABLE_STATUSES:
                continue
            directory = str(entry.get("directory") or "").strip()
            if directory:
                directories.append(directory)
    except (OSError, ValueError, AttributeError):
        directories = []
    if not directories and builtin_root.is_dir():
        directories = sorted(
            item.name
            for item in builtin_root.iterdir()
            if item.is_dir() and item.name != "__pycache__"
        )
    for directory in directories:
        view = _read_manifest_view(builtin_root / directory / "plugin.json")
        if view is not None:
            views.append(view)
    return views


def _data_root_from_ctx(ctx: Any) -> Optional[Path]:
    if ctx is None:
        return None
    try:
        data_dir = Path(ctx.data_dir)
    except Exception:
        return None
    # 内核默认把插件数据放在 <data_root>/plugin-data/<plugin_id>；仅在布局吻合时推断。
    if data_dir.parent.name != "plugin-data":
        return None
    return data_dir.parent.parent


def _installed_store_views(data_root: Path) -> List[InstalledPluginView]:
    views: List[InstalledPluginView] = []
    try:
        from bandscope.kernel.plugin_store import PluginStore

        store = PluginStore.for_data_root(data_root)
        state = store.read_state()
        if str(getattr(state, "error", "") or ""):
            return views
        entries = getattr(state, "entries", None) or {}
        for plugin_id in sorted(entries):
            entry = entries[plugin_id]
            directory = store.entry_path(entry)
            view = _read_manifest_view(
                directory / "plugin.json",
                fallback_id=str(getattr(entry, "plugin_id", plugin_id) or plugin_id),
                fallback_version=str(getattr(entry, "version", "") or ""),
                enabled=bool(getattr(entry, "enabled", True)),
            )
            if view is not None:
                views.append(view)
    except Exception:
        return views
    return views


def discover_installed_plugin_views(ctx: Any = None) -> tuple[InstalledPluginView, ...]:
    """收集当前已安装插件清单视图；只读、无副作用、失败降级为空列表。"""
    builtin_root = Path(__file__).resolve().parents[1]
    collected: Dict[str, InstalledPluginView] = {}
    for view in _bundled_views(builtin_root):
        collected[view.plugin_id] = view
    data_root = _data_root_from_ctx(ctx)
    if data_root is not None:
        for view in _installed_store_views(data_root):
            collected.setdefault(view.plugin_id, view)
    return tuple(collected.values())
