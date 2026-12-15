# -*- coding: utf-8 -*-
"""内核测试共用的合成插件与随附清单构造器（只写临时目录）。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.plugin import PluginOrigin
from bandscope.kernel import manifest as manifest_module


def core_decl(service_id: str, version: str = "2.0") -> Dict[str, Any]:
    return {"service_id": service_id, "version": version, "role": "core_provider"}


def ext_decl(service_id: str, version: str = "1.0") -> Dict[str, Any]:
    return {"service_id": service_id, "version": version, "role": "extension"}


def consume_decl(service_id: str, version: str = ">=2.0,<3.0", optional: bool = False) -> Dict[str, Any]:
    return {"service_id": service_id, "version": version, "role": "extension", "optional": optional}


def default_entry_source(
    provides: Sequence[str] = (),
    consumes: Sequence[str] = (),
    *,
    tag: Optional[str] = None,
    activate_extra: str = "",
    extra_methods: str = "",
    service_class: str = "",
    restore_code: str = "",
) -> str:
    """生成一个最小 2.0 插件入口源码。

    默认注册的探针服务提供 ``health_check() -> True``、``describe() -> tag``
    与 ``ping()``。
    """
    service_block = service_class or (
        "class _ProbeService:\n"
        "    def __init__(self, tag):\n"
        "        self._tag = tag\n"
        "    def health_check(self):\n"
        "        return True\n"
        "    def describe(self):\n"
        "        return self._tag\n"
        "    def ping(self):\n"
        "        return 'pong:' + self._tag\n"
        + extra_methods
    )
    provides_literal = repr(list(provides))
    consumes_literal = repr(list(consumes))
    restore_block = restore_code or (
        "    def restore_state(self, state):\n"
        "        self.restored_state = dict(state)\n"
    )
    return (
        "# -*- coding: utf-8 -*-\n"
        "from bandscope.contracts.plugin import BandScopePlugin\n\n\n"
        + service_block
        + "\n\n"
        "class Plugin(BandScopePlugin):\n"
        "    def __init__(self):\n"
        "        self.tag = " + repr(tag) + "\n"
        "        self.restored_state = None\n"
        "    def activate(self, ctx):\n"
        "        self.ctx = ctx\n"
        "        for service_id in " + provides_literal + ":\n"
        "            ctx.register_service(service_id, _ProbeService(self.tag or ctx.plugin_id), version='2.0')\n"
        + (activate_extra if activate_extra.endswith("\n") or not activate_extra else activate_extra + "\n")
        + ("        " + restore_block.replace("\n", "\n        ").rstrip() + "\n" if False else "")
        + "    def export_state(self):\n"
        "        return {'schema_version': 1, 'tag': self.tag}\n"
        + restore_block
    )


def write_plugin(
    root: str | Path,
    plugin_id: str,
    *,
    directory: Optional[str] = None,
    version: str = "1.0.0",
    provides: Sequence[Any] = (),
    consumes: Sequence[Any] = (),
    contributes: Optional[Mapping[str, Any]] = None,
    selftest: Optional[Mapping[str, Any]] = None,
    entry_source: Optional[str] = None,
    extra_files: Optional[Mapping[str, Any]] = None,
    manifest_extra: Optional[Mapping[str, Any]] = None,
    name: Optional[str] = None,
) -> Path:
    base = Path(root)
    plugin_dir = base / (directory or plugin_id.replace(".", "_"))
    plugin_dir.mkdir(parents=True, exist_ok=True)
    if entry_source is None:
        entry_source = default_entry_source(
            [item if isinstance(item, str) else item.get("service_id") for item in provides],
            [item if isinstance(item, str) else item.get("service_id") for item in consumes],
            tag=plugin_id,
        )
    (plugin_dir / "entry.py").write_text(entry_source, encoding="utf-8")
    payload: Dict[str, Any] = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": name or plugin_id,
        "version": version,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "synthetic kernel test plugin",
        "author": "tests",
        "provides_services": [
            core_decl(item) if isinstance(item, str) and item.startswith("core.") else (
                ext_decl(item) if isinstance(item, str) else dict(item)
            )
            for item in provides
        ],
        "consumes_services": [
            consume_decl(item) if isinstance(item, str) else dict(item)
            for item in consumes
        ],
        "contributes": dict(contributes or {}),
        "permissions": [],
        "selftest": dict(selftest or {}),
    }
    if manifest_extra:
        payload.update(dict(manifest_extra))
    (plugin_dir / "plugin.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for relative, content in (extra_files or {}).items():
        target = plugin_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(str(content), encoding="utf-8", newline="\n")
    return plugin_dir


def write_legacy_plugin(root: str | Path, plugin_id: str, *, api_version: int = 3) -> Path:
    plugin_dir = Path(root) / plugin_id
    plugin_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "id": plugin_id,
        "name": plugin_id,
        "version": "1.0.0",
        "api_version": api_version,
        "requires_app": ">=1.10.0,<1.11.0",
        "entry_module": "plugin",
        "entry_object": "Plugin",
        "capabilities": [],
    }
    (plugin_dir / "plugin.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    (plugin_dir / "plugin.py").write_text("# legacy plugin should never be imported\n", encoding="utf-8")
    return plugin_dir


def make_bundled_environment(
    root: str | Path,
    specs: Sequence[Mapping[str, Any]],
    core_services: Sequence[Mapping[str, Any]],
) -> Dict[str, Path]:
    """创建临时随附目录 + product_manifest.json + 插件目录。"""
    base = Path(root)
    builtin_root = base / "builtin"
    builtin_root.mkdir(parents=True, exist_ok=True)
    entries: List[Dict[str, Any]] = []
    for spec in specs:
        plugin_id = str(spec["id"])
        directory = str(spec.get("directory") or plugin_id.replace("builtin.", "").replace(".", "_"))
        provides = list(spec.get("provides") or [])
        consumes = list(spec.get("consumes") or [])
        plugin_dir = write_plugin(
            builtin_root,
            plugin_id,
            directory=directory,
            version=str(spec.get("version") or "1.0.0"),
            provides=provides,
            consumes=consumes,
            contributes=spec.get("contributes"),
            selftest=spec.get("selftest"),
            entry_source=spec.get("entry_source"),
            extra_files=spec.get("extra_files"),
            manifest_extra=spec.get("manifest_extra"),
        )
        loaded = manifest_module.load_manifest_dir(plugin_dir, origin=PluginOrigin.BUNDLED)
        assert loaded.ok and loaded.manifest is not None, loaded.message
        manifest_payload = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
        entries.append(
            {
                "id": plugin_id,
                "directory": directory,
                "title": plugin_id,
                "status": str(spec.get("status") or "implemented"),
                "required": bool(spec.get("required", False)),
                "owner": "tests",
                "provides_services": manifest_payload.get("provides_services", []),
            }
        )
    product_manifest_path = builtin_root / "product_manifest.json"
    product_manifest = {
        "manifest_version": 2,
        "product": "BandScope",
        "contracts_version": "2.0-rc1",
        "target_app_version": "2.0.0",
        "core_services": [
            {
                "service_id": str(item["service_id"]),
                "required": bool(item.get("required", True)),
                "default_provider": str(item["default_provider"]),
            }
            for item in core_services
        ],
        "bundled_plugins": entries,
    }
    product_manifest_path.write_text(
        json.dumps(product_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return {"builtin_root": builtin_root, "product_manifest_path": product_manifest_path}


def manifest_for(
    plugin_id: str,
    *,
    provides: Sequence[Dict[str, Any]] = (),
    consumes: Sequence[Dict[str, Any]] = (),
    version: str = "1.0.0",
    origin: Optional[Any] = None,
) -> Any:
    """直接构造 PluginManifestV2（供 DAG 单元测试）。"""
    from bandscope.contracts.plugin import PluginManifestV2, PluginOrigin
    from bandscope.kernel import manifest as manifest_module

    payload = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": plugin_id,
        "version": version,
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "provides_services": list(provides),
        "consumes_services": list(consumes),
    }
    return manifest_module.require_manifest_payload(
        payload, origin=(origin if origin is not None else PluginOrigin.LOCAL_UNSIGNED)
    )
