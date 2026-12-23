# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 的具名色带扩展点目录（``ext.colormaps``）。"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Mapping, Optional, Tuple

from bandscope.contracts.services import EXT_COLORMAPS
from bandscope.rendering.color_mapping import (
    COLORMAP_OPTIONS,
    ColormapSpec,
    list_colormap_options,
    register_custom_colormap,
    register_frozen_colormap,
    snapshot_colormap,
    unregister_custom_colormap,
)

_LOGGER = logging.getLogger("bandscope.display_controls.colormaps")

COLORMAP_POINT_VERSION = "1.0"


class ColormapCatalog:
    """发现并同步 ``ext.colormaps`` 外部具名色带贡献与配方冻结快照。"""

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._lock = threading.RLock()
        self._registered = False
        self._active_names: Dict[str, str] = {}  # colormap_name -> contribution_id
        self._specs: Dict[str, ColormapSpec] = {}

    def register_with_kernel(self, ctx: Any = None) -> None:
        if ctx is not None:
            self._ctx = ctx
        if self._ctx is None or self._registered:
            return
        ext = getattr(self._ctx, "extensions", None)
        if ext is None:
            return
        ext.define_point(
            EXT_COLORMAPS,
            version=COLORMAP_POINT_VERSION,
            description="具名色带（含 LUT 采样值与 under/over/bad 特殊值规则）",
        )
        self._registered = True
        self.refresh()

    def refresh(self) -> Tuple[str, ...]:
        """从内核目录重新同步外部色带贡献到纯渲染色带注册表。"""
        ext = getattr(self._ctx, "extensions", None) if self._ctx is not None else None
        new_specs: Dict[str, ColormapSpec] = {}
        new_owners: Dict[str, str] = {}
        if ext is not None:
            try:
                descs = ext.list(EXT_COLORMAPS, available_only=True)
            except Exception:
                descs = ()
            for desc in descs:
                cid = str(getattr(desc, "contribution_id", "") or "")
                if not cid:
                    continue
                try:
                    handle = ext.resolve(EXT_COLORMAPS, cid)
                    raw = handle.invoke({"action": "describe"})
                except Exception as exc:
                    _LOGGER.warning("加载外部色带贡献 %s 失败，已跳过：%s", cid, exc)
                    continue
                spec = self._coerce_spec(raw, desc)
                if spec is None:
                    continue
                if spec.name in COLORMAP_OPTIONS:
                    _LOGGER.warning("外部色带 %s 试图覆盖内置色带 %s，已跳过。", cid, spec.name)
                    continue
                new_specs[spec.name] = spec
                new_owners[spec.name] = cid

        with self._lock:
            old_names = set(self._active_names.keys())
            next_names = set(new_specs.keys())
            for removed in old_names - next_names:
                unregister_custom_colormap(removed)
            for name, spec in new_specs.items():
                register_custom_colormap(spec)
            self._active_names = new_owners
            self._specs = new_specs
        return tuple(sorted(new_specs.keys()))

    @staticmethod
    def _coerce_spec(raw: Any, desc: Any) -> Optional[ColormapSpec]:
        if isinstance(raw, ColormapSpec):
            return raw
        if isinstance(raw, Mapping):
            payload = dict(raw)
            if not payload.get("name"):
                payload["name"] = str(getattr(desc, "contribution_id", "") or "")
            if not payload.get("display_name"):
                payload["display_name"] = str(getattr(desc, "display_name", "") or payload["name"])
            if not payload.get("provider_plugin_id"):
                payload["provider_plugin_id"] = str(getattr(desc, "owner_plugin_id", "") or "")
            if not payload.get("version"):
                payload["version"] = str(getattr(desc, "version", "1.0") or "1.0")
            try:
                return ColormapSpec.from_dict(payload)
            except Exception as exc:
                _LOGGER.warning("外部色带定义无效：%s", exc)
                return None
        return None

    def register_frozen_snapshot(self, snapshot: Mapping[str, Any]) -> Optional[ColormapSpec]:
        """登记配方保存的色带快照，在提供者缺失时仍能准确呈现颜色。"""
        if not isinstance(snapshot, Mapping) or not snapshot.get("name") or not snapshot.get("lut"):
            return None
        try:
            spec = ColormapSpec.from_dict(snapshot, frozen_snapshot=True)
        except Exception:
            return None
        return register_frozen_colormap(spec)

    def list_entries(self) -> Tuple[Dict[str, Any], ...]:
        """返回全部可用色带目录条目（内置 + 外部）。"""
        entries: List[Dict[str, Any]] = [
            {
                "name": name,
                "display_name": name,
                "provider_plugin_id": "builtin.display_controls",
                "is_builtin": True,
                "available": True,
            }
            for name in COLORMAP_OPTIONS
        ]
        with self._lock:
            for name, spec in self._specs.items():
                entries.append(
                    {
                        "name": name,
                        "display_name": spec.display_name or name,
                        "provider_plugin_id": spec.provider_plugin_id,
                        "contribution_id": self._active_names.get(name, ""),
                        "version": spec.version,
                        "is_builtin": False,
                        "available": True,
                    }
                )
        return tuple(entries)

    def options(self) -> List[str]:
        return list_colormap_options()

    def snapshot(self, name: str) -> Optional[Dict[str, Any]]:
        return snapshot_colormap(name)

    def dispose(self) -> None:
        with self._lock:
            for name in list(self._active_names.keys()):
                unregister_custom_colormap(name)
            self._active_names.clear()
            self._specs.clear()
            self._ctx = None
            self._registered = False
