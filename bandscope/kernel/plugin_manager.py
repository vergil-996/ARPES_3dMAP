# -*- coding: utf-8 -*-
"""BandScope 2.0 内核插件管理：安装事务、启停、卸载与插件管理服务。

只依赖标准库与内核模块，导入期零 Qt（不导入 ``bandscope.contracts.ui``），
不导入 ``bandscope.builtin.*`` 或 ``plugins.*``，回执一律为纯映射：

- ``install_package``：验签 → 2.0 确定性验包与宿主版本校验 → 旧包拒绝
  （``legacy_api_unsupported``）→ 依赖检查 → 原子解包与落盘 → 写状态 → 按策略激活。
- ``set_enabled`` / ``uninstall``：经 ``kernel.policy`` 的授权判定，走内核既有
  ``activate_manifest`` / ``deactivate_plugin`` 路径；卸载后删除内容、登记与
  运行数据，保证零残留。
- ``list_installed``：同时返回登记信息、运行态与错误。
- 工程目录操作走 ``kernel/projects.py``；``open_install_location`` 只返回路径，
  不替外壳打开文件管理器。
"""
from __future__ import annotations

import json
import logging
import shutil
import uuid
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.agent import AuthorizationClass
from bandscope.contracts.errors import BandScopeError, ErrorCode, NotAuthorizedError
from bandscope.contracts.plugin import (
    DependencyTargetKind,
    PLUGIN_ID_PATTERN,
    PluginManifestV2,
    PluginOrigin,
)
from bandscope.contracts.services import (
    CORE_COMPUTE,
    EVENT_KERNEL_PLUGIN_RESUMED,
    EVENT_KERNEL_PLUGIN_SUSPENDED,
    OFFICIAL_EXTENSION_POINT_OWNERS,
)
from bandscope.kernel import compat as compat_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import packaging as packaging_module
from bandscope.kernel import policy as policy_module
from bandscope.kernel import projects as projects_module
from bandscope.kernel import plugin_store as store_module
from bandscope.kernel import trust as trust_module
from bandscope.kernel.caller import current_caller_plugin_id
from bandscope.kernel.discovery import DiscoveredPlugin, DiscoveryIssue

_LOGGER = logging.getLogger("bandscope.kernel.plugin_manager")

#: 内核插件管理服务 ID（外壳插件管理页经服务代理调用）。
KERNEL_PLUGIN_ADMIN_SERVICE = "kernel.plugin_admin"

#: 允许调用 ``kernel.plugin_admin`` 的插件（内核内部路径另按无调用方放行）。
DEFAULT_PLUGIN_ADMIN_ALLOWED_PLUGINS: Tuple[str, ...] = ("builtin.shell",)

#: 验包失败时用于识别旧版（1.x / 单层子目录清单）包的兜底上限。
_MAX_LEGACY_MANIFEST_BYTES = 512 * 1024
_MAX_LEGACY_ARCHIVE_ENTRIES = 512


def ok_receipt(
    message: str = "",
    *,
    result: Any = None,
    details: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """构造成功回执（纯映射，可直接被外壳 ``_coerce_receipt`` 消费）。"""
    return {
        "ok": True,
        "code": ErrorCode.OK.value,
        "message": str(message),
        "result": result,
        "details": dict(details or {}),
    }


def failure_receipt(
    code: Any,
    message: str,
    *,
    result: Any = None,
    details: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """构造失败回执；``code`` 可为 ``ErrorCode`` 或字符串。"""
    code_text = code.value if isinstance(code, ErrorCode) else str(code or "")
    return {
        "ok": False,
        "code": code_text,
        "message": str(message),
        "result": result,
        "details": dict(details or {}),
    }


def _legacy_archive_message(path: str | Path, app_version: str) -> str:
    """在标准 2.0 验包之前识别旧版包（根目录或单层子目录下的 plugin.json）。

    只读取 JSON 文本做兼容判定，绝不导入或执行包内代码；任何读取异常都交回
    ``packaging.verify_archive`` 统一报告。
    """
    try:
        with zipfile.ZipFile(Path(path)) as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_LEGACY_ARCHIVE_ENTRIES:
                return ""
            candidate = None
            for info in infos:
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if name == "plugin.json" or (name.endswith("/plugin.json") and name.count("/") == 1):
                    if candidate is None or name.count("/") < candidate[0]:
                        candidate = (name.count("/"), info)
            if candidate is None:
                return ""
            info = candidate[1]
            if info.file_size > _MAX_LEGACY_MANIFEST_BYTES:
                return ""
            raw = archive.read(info)
        payload = json.loads(raw.decode("utf-8-sig"))
    except Exception:  # noqa: BLE001 - 兜底探测失败不影响正式验包错误
        return ""
    if not isinstance(payload, Mapping):
        return ""
    legacy = compat_module.check_legacy(payload, app_version=str(app_version))
    if legacy is None:
        return ""
    return legacy.message


def _peek_archive_plugin_id(path: str | Path) -> str:
    """尝试只读取 plugin.json 文本里的插件 ID（升级失败时用于定位原安装）。"""
    try:
        with zipfile.ZipFile(Path(path)) as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_LEGACY_ARCHIVE_ENTRIES:
                return ""
            candidate = None
            for info in infos:
                if info.is_dir():
                    continue
                name = info.filename.replace("\\", "/")
                if name == "plugin.json" or (name.endswith("/plugin.json") and name.count("/") == 1):
                    if candidate is None or name.count("/") < candidate[0]:
                        candidate = (name.count("/"), info)
            if candidate is None:
                return ""
            info = candidate[1]
            if info.file_size > _MAX_LEGACY_MANIFEST_BYTES:
                return ""
            raw = archive.read(info)
        payload = json.loads(raw.decode("utf-8-sig"))
    except Exception:  # noqa: BLE001 - 仅用于定位升级目标，失败不影响正式流程
        return ""
    if not isinstance(payload, Mapping):
        return ""
    plugin_id = payload.get("id")
    if not isinstance(plugin_id, str):
        return ""
    plugin_id = plugin_id.strip()
    return plugin_id if PLUGIN_ID_PATTERN.match(plugin_id) else ""


def _entry_field(entry: Any, *names: str) -> str:
    for name in names:
        value: Any = None
        if isinstance(entry, Mapping):
            value = entry.get(name)
        else:
            value = getattr(entry, name, None)
        if isinstance(value, (str, Path)):
            text = str(value).strip()
            if text:
                return text
    return ""


class PluginManager:
    """内核侧插件存储与运行期管理（运行期操作经 ``KernelRuntime`` 既有路径）。"""

    def __init__(
        self,
        runtime: Any,
        *,
        store: Optional[store_module.PluginStore] = None,
        trusted_keys: Optional[Mapping[str, str]] = None,
        projects_root: Optional[str | Path] = None,
    ) -> None:
        self._runtime = runtime
        if store is not None:
            self._store = store
        else:
            existing = getattr(runtime, "plugin_store", None)
            self._store = existing if isinstance(existing, store_module.PluginStore) else store_module.PluginStore.for_data_root(runtime.data_root)
        self._trusted_keys = dict(trusted_keys) if trusted_keys is not None else None
        root = Path(projects_root) if projects_root is not None else Path(runtime.data_root) / "projects"
        self._projects = projects_module.ProjectStore(root, app_version=str(getattr(runtime, "app_version", compat_module.KERNEL_APP_VERSION)))
        self._errors: Dict[str, str] = {}

    # ------------------------------------------------------------------ 基础属性
    @property
    def store(self) -> store_module.PluginStore:
        return self._store

    @property
    def projects_store(self) -> projects_module.ProjectStore:
        return self._projects

    @property
    def app_version(self) -> str:
        return str(getattr(self._runtime, "app_version", compat_module.KERNEL_APP_VERSION) or compat_module.KERNEL_APP_VERSION)

    @property
    def policy_level(self) -> str:
        return str(getattr(self._runtime, "policy_level", "ask") or "ask")

    # ------------------------------------------------------------------ 授权与错误记录
    def _authorize_mutation(
        self,
        op_class: AuthorizationClass,
        ui_confirmed: bool,
        message: str,
    ) -> Optional[Dict[str, Any]]:
        """走 ``kernel.policy`` 的统一授权判定；失败返回明确回执。"""
        policy = policy_module.AuthorizationPolicy(level=self.policy_level)
        receipt = policy.decide(op_class)
        if receipt.requires_ui_confirm:
            if not ui_confirmed:
                return failure_receipt(ErrorCode.CONFIRMATION_REQUIRED, message)
            return None
        try:
            policy.enforce(op_class, human_confirmed=bool(ui_confirmed))
        except BandScopeError as exc:
            return failure_receipt(exc.code, exc.message)
        return None

    def note_error(self, plugin_id: str, message: str) -> None:
        """记录一次运行期激活/加载错误（仅对已安装插件生效）。"""
        pid = str(plugin_id or "").strip()
        if not pid:
            return
        try:
            state = self._store.read_state()
        except Exception:  # noqa: BLE001
            return
        if pid in state.entries:
            self._errors[pid] = str(message or "")

    def clear_error(self, plugin_id: str) -> None:
        self._errors.pop(str(plugin_id or "").strip(), None)

    # ------------------------------------------------------------------ 目录与依赖
    def _register_catalog(self, manifest: PluginManifestV2, directory: Path, origin: PluginOrigin) -> None:
        register = getattr(self._runtime, "register_catalog_entry", None)
        if callable(register):
            register(DiscoveredPlugin(manifest=manifest, directory=directory, origin=origin))

    def _unregister_catalog(self, plugin_id: str) -> None:
        unregister = getattr(self._runtime, "unregister_catalog_entry", None)
        if callable(unregister):
            try:
                unregister(str(plugin_id))
            except Exception:  # noqa: BLE001 - 清理不影响主流程
                _LOGGER.exception("注销插件目录项失败（plugin_id=%s）", plugin_id)

    def _available_service_ids(self, extra_manifest: Optional[PluginManifestV2] = None) -> set:
        provided: set = set()
        services = getattr(self._runtime, "services", None)
        if services is not None and hasattr(services, "service_ids"):
            try:
                provided.update(services.service_ids())
            except Exception:  # noqa: BLE001
                pass
        catalog_getter = getattr(self._runtime, "_catalog_manifests", None)
        if callable(catalog_getter):
            try:
                for manifest in catalog_getter().values():
                    for decl in manifest.provides_services:
                        provided.add(str(decl.service_id))
            except Exception:  # noqa: BLE001
                pass
        try:
            entries = self._store.list_installed()
        except Exception:  # noqa: BLE001 - 登记表异常时由安装流程单独报告
            entries = ()
        for entry in entries:
            if not entry.enabled:
                continue
            result = manifest_module.load_manifest_dir(
                self._store.entry_path(entry),
                origin=PluginOrigin(entry.origin),
                app_version=self.app_version,
            )
            if result.ok and result.manifest is not None:
                for decl in result.manifest.provides_services:
                    provided.add(str(decl.service_id))
        if extra_manifest is not None:
            for decl in extra_manifest.provides_services:
                provided.add(str(decl.service_id))
        return provided

    def _available_manifests(
        self,
        *,
        exclude_plugin_ids: Sequence[str] = (),
        extra_manifest: Optional[PluginManifestV2] = None,
        only_active_external: bool = False,
    ) -> Dict[str, PluginManifestV2]:
        excluded = {str(pid) for pid in exclude_plugin_ids}
        result: Dict[str, PluginManifestV2] = {}
        catalog_getter = getattr(self._runtime, "_catalog_manifests", None)
        if callable(catalog_getter):
            try:
                for pid, manifest in catalog_getter().items():
                    if pid in excluded:
                        continue
                    if only_active_external and not pid.startswith("builtin."):
                        if self._runtime.active_instance(pid) is None:
                            continue
                    result[pid] = manifest
            except Exception:  # noqa: BLE001
                pass
        # 已激活但未登记到 catalog 的内存插件
        active_instances = getattr(self._runtime, "active_instances", None)
        if callable(active_instances):
            try:
                for inst in active_instances():
                    if inst.plugin_id in excluded:
                        continue
                    if inst.manifest is not None and inst.plugin_id not in result:
                        result[inst.plugin_id] = inst.manifest
            except Exception:  # noqa: BLE001
                pass
        try:
            entries = self._store.list_installed()
        except Exception:  # noqa: BLE001
            entries = ()
        for entry in entries:
            if entry.plugin_id in excluded or not entry.enabled or entry.is_suspended:
                continue
            if only_active_external and self._runtime.active_instance(entry.plugin_id) is None:
                continue
            if entry.plugin_id in result:
                continue
            loaded = manifest_module.load_manifest_dir(
                self._store.entry_path(entry),
                origin=PluginOrigin(entry.origin),
                app_version=self.app_version,
            )
            if loaded.ok and loaded.manifest is not None:
                result[entry.plugin_id] = loaded.manifest
        if extra_manifest is not None and extra_manifest.id not in excluded:
            result[extra_manifest.id] = extra_manifest
        return result

    def _missing_dependencies(
        self,
        manifest: PluginManifestV2,
        *,
        exclude_plugin_ids: Sequence[str] = (),
    ) -> Tuple[str, ...]:
        provided = self._available_service_ids(extra_manifest=manifest)
        available_manifests = self._available_manifests(
            exclude_plugin_ids=exclude_plugin_ids,
            extra_manifest=manifest,
        )
        # 汇总所有可用插件提供的服务版本与扩展点定义版本
        service_providers: Dict[str, List[Tuple[str, str]]] = {}
        point_defs: Dict[str, Tuple[str, str]] = {}
        for point_id, owner_id in OFFICIAL_EXTENSION_POINT_OWNERS.items():
            if owner_id in available_manifests:
                point_defs[point_id] = (owner_id, "1.0")
        ext_catalog = getattr(self._runtime, "extensions_catalog", None)
        if ext_catalog is not None and hasattr(ext_catalog, "list_points"):
            try:
                for pdesc in ext_catalog.list_points(available_only=True):
                    if pdesc.owner_plugin_id not in set(exclude_plugin_ids):
                        point_defs[pdesc.point_id] = (pdesc.owner_plugin_id, pdesc.version)
            except Exception:  # noqa: BLE001
                pass
        for pid, m in available_manifests.items():
            for svc in m.provides_services:
                service_providers.setdefault(str(svc.service_id), []).append((pid, str(svc.version)))
            for pdef in m.extensions.defines:
                point_defs[pdef.id] = (pid, pdef.version)

        missing: List[str] = []
        for decl in manifest.consumes_services:
            if decl.optional:
                continue
            service_id = str(decl.service_id)
            if service_id not in provided and service_id not in service_providers:
                if service_id not in missing:
                    missing.append(service_id)
        for dep in manifest.extensions.dependencies:
            if not dep.required:
                continue
            if dep.kind is DependencyTargetKind.PLUGIN:
                target_m = available_manifests.get(dep.target)
                if target_m is None:
                    missing.append(f"插件 {dep.target}")
                elif dep.version and not compat_module.version_declaration_accepts(dep.version, target_m.version):
                    missing.append(f"插件 {dep.target}({dep.version}，当前 {target_m.version})")
            elif dep.kind is DependencyTargetKind.SERVICE:
                owners = service_providers.get(dep.target, [])
                if not owners and dep.target not in provided:
                    missing.append(f"服务 {dep.target}")
                elif dep.version and owners and not any(
                    compat_module.version_declaration_accepts(dep.version, ver) for _, ver in owners
                ):
                    missing.append(f"服务 {dep.target}({dep.version})")
            elif dep.kind is DependencyTargetKind.EXTENSION_POINT:
                pinfo = point_defs.get(dep.target)
                if pinfo is None:
                    missing.append(f"扩展点 {dep.target}")
                elif dep.version:
                    ok_ver, _ = compat_module.evaluate_extension_version_compat(dep.version, pinfo[1])
                    if not ok_ver:
                        missing.append(f"扩展点 {dep.target}({dep.version}，当前 {pinfo[1]})")
        return tuple(sorted(set(missing)))

    def preview_impact(
        self,
        plugin_id: str,
        *,
        action: str = "disable",
        candidate_manifest: Optional[PluginManifestV2] = None,
    ) -> Dict[str, Any]:
        """预检停用、卸载或升级某插件对直接/间接依赖插件、可选贡献与运行中任务的影响。"""
        pid = str(plugin_id or "").strip()
        active_manifests = self._available_manifests()
        target_manifest = active_manifests.get(pid)
        # 确定操作后会消失或版本变化的能力
        removed_ids = {pid} if action in ("disable", "uninstall") else set()

        def _post_manifests(dropped: set) -> Dict[str, PluginManifestV2]:
            after = {k: v for k, v in active_manifests.items() if k not in dropped}
            if candidate_manifest is not None and action == "upgrade":
                after[candidate_manifest.id] = candidate_manifest
            return after

        def _unsatisfied_for(manifest: PluginManifestV2, pool: Dict[str, PluginManifestV2]) -> List[str]:
            reasons: List[str] = []
            svc_map: Dict[str, List[Tuple[str, str]]] = {}
            pt_map: Dict[str, Tuple[str, str]] = {}
            for opid, owner_id in OFFICIAL_EXTENSION_POINT_OWNERS.items():
                if owner_id in pool:
                    pt_map[opid] = (owner_id, "1.0")
            for m_id, m_obj in pool.items():
                for s in m_obj.provides_services:
                    svc_map.setdefault(s.service_id, []).append((m_id, s.version))
                for pd in m_obj.extensions.defines:
                    pt_map[pd.id] = (m_id, pd.version)
            for decl in manifest.consumes_services:
                if decl.optional:
                    continue
                if decl.service_id not in svc_map:
                    reasons.append(f"缺少必需服务 {decl.service_id}")
            for dep in manifest.extensions.dependencies:
                if not dep.required:
                    continue
                if dep.kind is DependencyTargetKind.PLUGIN:
                    tm = pool.get(dep.target)
                    if tm is None:
                        reasons.append(f"缺少必需插件 {dep.target}")
                    elif dep.version and not compat_module.version_declaration_accepts(dep.version, tm.version):
                        reasons.append(f"插件 {dep.target} 版本 {tm.version} 不满足 {dep.version}")
                elif dep.kind is DependencyTargetKind.SERVICE:
                    owners = svc_map.get(dep.target, [])
                    if not owners:
                        reasons.append(f"缺少必需服务 {dep.target}")
                    elif dep.version and not any(
                        compat_module.version_declaration_accepts(dep.version, ver) for _, ver in owners
                    ):
                        reasons.append(f"服务 {dep.target} 无满足 {dep.version} 的替代提供者")
                elif dep.kind is DependencyTargetKind.EXTENSION_POINT:
                    pinfo = pt_map.get(dep.target)
                    if pinfo is None:
                        reasons.append(f"缺少必需扩展点 {dep.target}")
                    elif dep.version:
                        ok_ver, _ = compat_module.evaluate_extension_version_compat(dep.version, pinfo[1])
                        if not ok_ver:
                            reasons.append(f"扩展点 {dep.target} 版本 {pinfo[1]} 不满足 {dep.version}")
            return reasons

        # 计算直接受影响与传递受影响的依赖插件（保留层级顺序，供逆序暂停）
        dropped = set(removed_ids)
        direct_dependents: List[Dict[str, Any]] = []
        indirect_dependents: List[Dict[str, Any]] = []
        cascade_order: List[str] = []  # 靠近根→叶子的波次顺序；暂停时取逆序
        wave = 0
        while True:
            pool = _post_manifests(dropped)
            newly_broken: List[Tuple[str, List[str]]] = []
            for other_id in sorted(pool):
                if other_id == pid or other_id.startswith("builtin."):
                    continue
                reasons = _unsatisfied_for(pool[other_id], pool)
                if reasons:
                    newly_broken.append((other_id, reasons))
            if not newly_broken:
                break
            for other_id, reasons in newly_broken:
                dropped.add(other_id)
                cascade_order.append(other_id)
                entry_info = {
                    "plugin_id": other_id,
                    "name": pool[other_id].name,
                    "reasons": reasons,
                }
                if wave == 0:
                    direct_dependents.append(entry_info)
                else:
                    indirect_dependents.append(entry_info)
            wave += 1

        # 可选贡献/可选依赖降级（所在插件仍继续运行，仅单项功能不可用）
        final_pool = _post_manifests(dropped)
        final_points: Dict[str, Tuple[str, str]] = {}
        for m_id, m_obj in final_pool.items():
            for pd in m_obj.extensions.defines:
                final_points[pd.id] = (m_id, pd.version)
        target_points = {
            pd.id for pd in (target_manifest.extensions.defines if target_manifest is not None else ())
        }
        affected_contributions: List[Dict[str, Any]] = []
        for other_id, other_m in sorted(final_pool.items()):
            if other_id == pid:
                continue
            for contrib in other_m.extensions.contributes:
                if contrib.point not in target_points:
                    continue
                pinfo = final_points.get(contrib.point)
                if pinfo is None:
                    affected_contributions.append(
                        {
                            "plugin_id": other_id,
                            "point_id": contrib.point,
                            "contribution_id": contrib.id,
                            "reason": f"目标扩展点 {contrib.point} 将不可用",
                        }
                    )
                else:
                    ok_ver, ver_reason = compat_module.evaluate_extension_version_compat(
                        contrib.accepts, pinfo[1]
                    )
                    if not ok_ver:
                        affected_contributions.append(
                            {
                                "plugin_id": other_id,
                                "point_id": contrib.point,
                                "contribution_id": contrib.id,
                                "reason": ver_reason,
                            }
                        )

        # 运行中的后台任务
        running_tasks: List[Dict[str, Any]] = []
        compute = self._runtime.services.lookup(CORE_COMPUTE) if getattr(self._runtime, "services", None) else None
        if compute is not None and hasattr(compute, "active_tasks_for_owner"):
            check_ids = [pid] + list(cascade_order)
            seen_tasks: set = set()
            for check_pid in check_ids:
                try:
                    for task in compute.active_tasks_for_owner(check_pid):
                        tid = str(task.get("task_id") or "")
                        if tid and tid not in seen_tasks:
                            seen_tasks.add(tid)
                            running_tasks.append(dict(task))
                except Exception:  # noqa: BLE001
                    pass

        return {
            "plugin_id": pid,
            "action": str(action),
            "direct_dependents": direct_dependents,
            "indirect_dependents": indirect_dependents,
            # 逆依赖顺序（叶子先暂停，最后停用目标）
            "suspend_order": list(reversed(cascade_order)),
            "affected_contributions": affected_contributions,
            "running_tasks": running_tasks,
            "requires_confirmation": bool(direct_dependents or indirect_dependents or running_tasks),
        }

    def reconcile_suspended_plugins(self) -> List[str]:
        """重新检查所有因依赖暂停的已启用插件，在必需依赖全部满足且未隔离时按正序恢复。"""
        state = self._store.read_state()
        if state.error:
            return []
        recovery = getattr(self._runtime, "recovery", None)
        candidates: Dict[str, Tuple[store_module.InstalledEntry, PluginManifestV2]] = {}
        for pid, entry in state.entries.items():
            if not entry.enabled or not entry.is_suspended:
                continue
            if self._runtime.active_instance(pid) is not None:
                continue
            if recovery is not None and hasattr(recovery, "quarantined_entries"):
                if any(q.plugin_id == pid for q in recovery.quarantined_entries()):
                    continue
            manifest, err = self._load_entry_manifest(entry)
            if err is None and manifest is not None:
                candidates[pid] = (entry, manifest)
        if not candidates:
            return []

        resumed: List[str] = []
        # 迭代正序恢复：每轮激活全部必需依赖已就绪的暂停插件
        while True:
            progressed = False
            for pid in sorted(list(candidates)):
                entry, manifest = candidates[pid]
                missing = self._missing_dependencies(manifest)
                if missing:
                    continue
                directory = self._store.entry_path(entry)
                origin = manifest.origin or PluginOrigin(entry.origin)
                try:
                    self._store.set_suspended(pid, "", suspended_by=())
                    self._register_catalog(manifest, directory, origin)
                    self._runtime.activate_manifest(manifest, directory, origin=origin)
                except Exception as exc:  # noqa: BLE001
                    self._errors[pid] = str(exc)
                    _LOGGER.warning("恢复暂停插件 %s 失败：%s", pid, exc)
                    candidates.pop(pid, None)
                    continue
                self._errors.pop(pid, None)
                candidates.pop(pid, None)
                resumed.append(pid)
                progressed = True
                try:
                    self._runtime.events.publish(
                        EVENT_KERNEL_PLUGIN_RESUMED,
                        {"plugin_id": pid, "version": manifest.version},
                    )
                except Exception:  # noqa: BLE001
                    pass
            if not progressed:
                break
        return resumed

    # ------------------------------------------------------------------ 安装
    def _check_duplicate_id(self, plugin_id: str) -> Optional[Dict[str, Any]]:
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        if plugin_id in state.entries or plugin_id in state.invalid:
            return failure_receipt(
                ErrorCode.FILE_EXISTS,
                f"插件 ID {plugin_id} 已安装；如需更换请先卸载。",
                details={"plugin_id": plugin_id},
            )
        active = None
        active_getter = getattr(self._runtime, "active_instance", None)
        if callable(active_getter):
            try:
                active = active_getter(plugin_id)
            except Exception:  # noqa: BLE001
                active = None
        if active is not None:
            return failure_receipt(
                ErrorCode.FILE_EXISTS,
                f"插件 ID {plugin_id} 当前已有活动实例，不能重复安装。",
                details={"plugin_id": plugin_id},
            )
        return None

    def _load_ref_manifest(
        self, plugin_id: str, ref: Mapping[str, Any]
    ) -> Tuple[Optional[PluginManifestV2], Optional[Dict[str, Any]]]:
        """校验并读取上一可用版本备份目录的清单（不导入插件代码）。"""
        path_text = str(ref.get("path") or "")
        directory = self._store.root / path_text
        if not path_text or not directory.is_dir():
            return None, failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                f"插件 {plugin_id} 的上一可用版本内容目录不存在：{directory}",
                details={"plugin_id": plugin_id},
            )
        try:
            actual = store_module.compute_content_digest(directory)
        except store_module.PluginStoreError as exc:
            return None, failure_receipt(exc.code, exc.message)
        expected = str(ref.get("digest") or "")
        if actual != expected:
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件 {plugin_id} 的上一可用版本内容摘要与登记不一致，已拒绝回滚。",
                details={"plugin_id": plugin_id, "expected": expected, "actual": actual},
            )
        try:
            origin = PluginOrigin(str(ref.get("origin") or PluginOrigin.LOCAL_UNSIGNED.value))
        except ValueError:
            origin = PluginOrigin.LOCAL_UNSIGNED
        loaded = manifest_module.load_manifest_dir(directory, origin=origin, app_version=self.app_version)
        if not loaded.ok or loaded.manifest is None:
            return None, failure_receipt(ErrorCode(loaded.code), loaded.message)
        manifest = loaded.manifest
        if manifest.id != plugin_id:
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"上一可用版本清单 id「{manifest.id}」与插件「{plugin_id}」不一致。",
            )
        if manifest.version != str(ref.get("version") or ""):
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"上一可用版本清单版本「{manifest.version}」与登记版本「{ref.get('version')}」不一致。",
            )
        return manifest, None

    def _annotate_upgrade_failure(
        self, receipt: Dict[str, Any], existing_entry: store_module.InstalledEntry
    ) -> Dict[str, Any]:
        """为升级前置阶段失败回执补充「已保持/回滚到上一可用版本」信息。"""
        updated = dict(receipt)
        details = dict(updated.get("details") or {})
        details.setdefault("rolled_back", True)
        details.setdefault("unchanged", True)
        details["restored_version"] = existing_entry.version
        details["previous_version"] = existing_entry.previous_version
        updated["details"] = details
        message = str(updated.get("message") or "")
        if "上一可用版本" not in message and "回滚" not in message:
            suffix = f"（已回滚/保持上一可用版本 {existing_entry.version}）"
            updated["message"] = f"{message}{suffix}" if message else f"已回滚/保持上一可用版本 {existing_entry.version}。"
        if updated.get("result") is None:
            old_manifest, load_error = self._load_entry_manifest(existing_entry)
            active = self._runtime.active_instance(existing_entry.plugin_id) is not None
            updated["result"] = self._entry_view(
                existing_entry,
                manifest=old_manifest if load_error is None else None,
                active=active,
                error=str(load_error.get("message")) if load_error is not None else "",
            )
        return updated

    def _activate_upgrade(
        self,
        *,
        manifest: PluginManifestV2,
        entry: store_module.InstalledEntry,
        old_entry: store_module.InstalledEntry,
        old_manifest: PluginManifestV2,
        old_was_active: bool,
        origin: PluginOrigin,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """升级已写入登记后切换运行期；失败时自动回滚登记、内容与旧实例。"""
        pid = manifest.id
        directory = self._store.entry_path(entry)
        old_directory = self._store.entry_path(old_entry)
        old_origin = old_manifest.origin or PluginOrigin(old_entry.origin)
        self._errors.pop(pid, None)

        def _rollback_store() -> store_module.InstalledEntry:
            restored = self._store.restore_entry(old_entry)
            try:
                self._store.prune_unreferenced(pid)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("升级回滚后清理未引用插件内容失败（plugin_id=%s）", pid)
            return restored

        def _ensure_old_runtime() -> bool:
            current = self._runtime.active_instance(pid)
            if old_was_active:
                if current is not None and getattr(current, "manifest", None) is not None and current.manifest.version == old_entry.version:
                    return True
                if current is not None:
                    try:
                        self._runtime.deactivate_plugin(pid)
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("回滚前停用新版本 %s 失败", pid)
                try:
                    self._register_catalog(old_manifest, old_directory, old_origin)
                    self._runtime.activate_manifest(old_manifest, old_directory, origin=old_origin)
                    return self._runtime.active_instance(pid) is not None
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("回滚后重新激活旧版本 %s 失败", pid)
                    return False
            self._unregister_catalog(pid)
            if old_entry.enabled:
                try:
                    self._register_catalog(old_manifest, old_directory, old_origin)
                except Exception:  # noqa: BLE001
                    pass
            return False

        if old_was_active:
            reload_ok = False
            reload_message = ""
            reload_code = ErrorCode.RELOAD_ROLLED_BACK.value
            try:
                reload = self._runtime.reload_plugin(
                    pid,
                    manifest=manifest,
                    directory=directory,
                    task_mode=task_mode,
                    drain_timeout=drain_timeout,
                )
            except Exception as exc:  # noqa: BLE001
                reload_message = str(exc)
            else:
                reload_ok = bool(reload.ok)
                reload_message = str(reload.message or "")
                reload_code = str(reload.code or ErrorCode.RELOAD_ROLLED_BACK.value)
                if not reload_ok:
                    reload_message = reload_message or reload.code
            if reload_ok:
                self._register_catalog(manifest, directory, origin)
                try:
                    self._store.prune_unreferenced(pid)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("升级后清理未引用插件内容失败（plugin_id=%s）", pid)
                resumed = self.reconcile_suspended_plugins()
                return ok_receipt(
                    f"已升级插件 {pid}：{old_entry.version} → {manifest.version}。",
                    result=self._entry_view(entry, manifest=manifest, active=True),
                    details={
                        "plugin_id": pid,
                        "upgraded_from": old_entry.version,
                        "previous_version": old_entry.version,
                        "rolled_back": False,
                        "resumed_plugins": resumed,
                    },
                )
            restored_entry = _rollback_store()
            active_old = _ensure_old_runtime()
            restored_manifest, _load_error = self._load_entry_manifest(restored_entry)
            self.reconcile_suspended_plugins()
            is_busy = reload_code == ErrorCode.TASK_BUSY.value
            return failure_receipt(
                ErrorCode.TASK_BUSY.value if is_busy else ErrorCode.RELOAD_ROLLED_BACK.value,
                (
                    f"升级插件 {pid} 已取消或等待超时，旧版本 {old_entry.version} 保持运行：{reload_message}"
                    if is_busy
                    else f"升级插件 {pid} 激活失败，已自动回滚到上一可用版本 {old_entry.version}：{reload_message}"
                ),
                result=self._entry_view(
                    restored_entry,
                    manifest=restored_manifest or old_manifest,
                    active=active_old,
                ),
                details={
                    "plugin_id": pid,
                    "rolled_back": True,
                    "upgrade_failed_version": manifest.version,
                    "restored_version": old_entry.version,
                    "previous_version": old_entry.previous_version,
                    "restored_active": active_old,
                },
            )

        if entry.enabled:
            try:
                self._register_catalog(manifest, directory, origin)
                self._runtime.activate_manifest(manifest, directory, origin=origin)
            except Exception as exc:  # noqa: BLE001
                restored_entry = _rollback_store()
                self._errors[pid] = str(exc)
                self._unregister_catalog(pid)
                if old_entry.enabled:
                    try:
                        self._register_catalog(old_manifest, old_directory, old_origin)
                    except Exception:  # noqa: BLE001
                        pass
                return failure_receipt(
                    ErrorCode.RELOAD_ROLLED_BACK,
                    f"升级插件 {pid} 激活失败，已自动回滚到上一可用版本 {old_entry.version}：{exc}",
                    result=self._entry_view(restored_entry, manifest=old_manifest, active=False),
                    details={
                        "plugin_id": pid,
                        "rolled_back": True,
                        "upgrade_failed_version": manifest.version,
                        "restored_version": old_entry.version,
                        "previous_version": old_entry.previous_version,
                        "restored_active": False,
                    },
                )
            try:
                self._store.prune_unreferenced(pid)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("升级后清理未引用插件内容失败（plugin_id=%s）", pid)
            return ok_receipt(
                f"已升级插件 {pid}：{old_entry.version} → {manifest.version}。",
                result=self._entry_view(entry, manifest=manifest, active=True),
                details={
                    "plugin_id": pid,
                    "upgraded_from": old_entry.version,
                    "previous_version": old_entry.version,
                    "rolled_back": False,
                },
            )

        self._unregister_catalog(pid)
        try:
            self._store.prune_unreferenced(pid)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("升级后清理未引用插件内容失败（plugin_id=%s）", pid)
        return ok_receipt(
            f"已升级插件 {pid}：{old_entry.version} → {manifest.version}（保持停用）。",
            result=self._entry_view(entry, manifest=manifest, active=False),
            details={
                "plugin_id": pid,
                "upgraded_from": old_entry.version,
                "previous_version": old_entry.version,
                "rolled_back": False,
            },
        )

    def install_package(
        self,
        path: str | Path,
        *,
        ui_confirmed: bool = False,
        expected_plugin_id: Optional[str] = None,
        expected_version: Optional[str] = None,
        replace: bool = False,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """校验并安装 2.0 `.bsplugin` 包；``replace=True`` 且同 ID 已安装时走升级。"""
        denied = self._authorize_mutation(
            AuthorizationClass.INSTALL,
            ui_confirmed,
            "永久安装或升级插件必须由用户在界面上显式确认。",
        )
        if denied is not None:
            return denied
        package_path = Path(str(path or ""))
        if not package_path.is_file():
            return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"找不到插件包：{package_path}")
        state_before = self._store.read_state()
        if state_before.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state_before.error)
        peek_entry: Optional[store_module.InstalledEntry] = None
        if replace:
            peek_id = _peek_archive_plugin_id(package_path)
            if peek_id:
                peek_entry = state_before.entries.get(peek_id)

        def _early(receipt: Dict[str, Any], entry: Optional[store_module.InstalledEntry] = None) -> Dict[str, Any]:
            target_entry = entry if entry is not None else peek_entry
            if replace and target_entry is not None:
                return self._annotate_upgrade_failure(receipt, target_entry)
            return receipt

        # 1. 验签：有签名但无效/未知密钥一律拒绝；无签名包按本地未验证处理。
        source = trust_module.inspect_package_source(
            package_path,
            purpose=trust_module.PURPOSE_PLUGIN,
            trusted_keys=self._trusted_keys,
        )
        if source.rejected:
            return _early(failure_receipt(
                ErrorCode.SIGNATURE_INVALID,
                source.reason or "插件包签名校验失败。",
                details={"path": str(package_path)},
            ))
        origin = PluginOrigin.OFFICIAL_SIGNED if source.verified else PluginOrigin.LOCAL_UNSIGNED

        # 2. 重开验包：核对 Manifest v2、宿主版本、入口、白名单与路径安全。
        try:
            verified = packaging_module.verify_archive(
                package_path,
                app_version=self.app_version,
                origin=origin,
            )
        except packaging_module.PackagingError as exc:
            if exc.code is ErrorCode.MANIFEST_INVALID:
                legacy_message = _legacy_archive_message(package_path, self.app_version)
                if legacy_message:
                    return _early(failure_receipt(
                        ErrorCode.LEGACY_API_UNSUPPORTED,
                        legacy_message,
                        details={"path": str(package_path)},
                    ))
            return _early(failure_receipt(
                exc.code,
                exc.message,
                details={"path": str(package_path), **(dict(exc.details or {}))},
            ))
        except Exception as exc:  # noqa: BLE001 - 统一转成可展示回执
            return _early(failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"读取插件包失败：{exc}"))
        manifest = verified.manifest
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        existing_entry = state.entries.get(manifest.id)
        if manifest.id in state.invalid and existing_entry is None:
            return failure_receipt(
                ErrorCode.INVALID_PARAMS,
                f"插件 {manifest.id} 的登记记录无法确认：{state.invalid[manifest.id]}",
            )
        if expected_plugin_id and manifest.id != str(expected_plugin_id):
            return _early(failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件包内的 id 是 {manifest.id}，与来源声明的 {expected_plugin_id} 不一致；已拒绝安装。",
                details={"expected": str(expected_plugin_id), "actual": manifest.id},
            ), existing_entry)
        if expected_version and manifest.version != str(expected_version):
            return _early(failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件包内的版本是 {manifest.version}，与来源声明的 {expected_version} 不一致；已拒绝安装。",
                details={"expected": str(expected_version), "actual": manifest.version},
            ), existing_entry)

        # 3. 重复 ID（replace=False 保持拒绝）与依赖检查。
        if existing_entry is not None and not replace:
            return failure_receipt(
                ErrorCode.FILE_EXISTS,
                f"插件 ID {manifest.id} 已安装；如需更换请先卸载。",
                details={"plugin_id": manifest.id},
            )
        if existing_entry is None:
            duplicate = self._check_duplicate_id(manifest.id)
            if duplicate is not None:
                return _early(duplicate)
        missing = self._missing_dependencies(manifest)
        if missing:
            receipt = failure_receipt(
                ErrorCode.MISSING_DEPENDENCY,
                f"缺少依赖服务：{'；'.join(missing)}。",
                details={"plugin_id": manifest.id, "missing": list(missing)},
            )
            if existing_entry is not None and replace:
                return self._annotate_upgrade_failure(receipt, existing_entry)
            return receipt

        upgrading = existing_entry is not None and replace
        old_manifest: Optional[PluginManifestV2] = None
        old_was_active = False
        if upgrading and existing_entry is not None:
            old_manifest, old_load_error = self._load_entry_manifest(existing_entry)
            if old_load_error is not None or old_manifest is None:
                return self._annotate_upgrade_failure(
                    old_load_error or failure_receipt(ErrorCode.MANIFEST_INVALID, f"无法保留插件 {manifest.id} 的上一可用版本。"),
                    existing_entry,
                )
            old_was_active = self._runtime.active_instance(manifest.id) is not None

        # 4. 原子解包到暂存目录，再以不可变内容目录 + 原子替换登记表落盘。
        staging = self._store.staging_dir / uuid.uuid4().hex
        try:
            staging.parent.mkdir(parents=True, exist_ok=True)
            extraction = packaging_module.extract_archive(
                package_path,
                staging,
                app_version=self.app_version,
            )
            if extraction.content_digest != verified.content_digest:
                raise packaging_module.PackagingError(
                    ErrorCode.MANIFEST_INVALID,
                    "解包内容摘要与验包结果不一致，已拒绝安装。",
                )
            source_record = {
                "kind": source.kind,
                "key_id": source.key_id,
                "verified": bool(source.verified),
                "accepted_unverified": not bool(source.verified),
                "package_sha256": verified.package_sha256,
            }
            if upgrading and existing_entry is not None:
                entry = self._store.replace(
                    manifest.id,
                    manifest.version,
                    staging,
                    enabled=existing_entry.enabled,
                    origin=origin,
                    key_id=source.key_id,
                    package_sha256=verified.package_sha256,
                    source=source_record,
                    expected_digest=verified.content_digest,
                )
            else:
                entry = self._store.add(
                    manifest.id,
                    manifest.version,
                    staging,
                    enabled=True,
                    origin=origin,
                    key_id=source.key_id,
                    package_sha256=verified.package_sha256,
                    source=source_record,
                    expected_digest=verified.content_digest,
                )
        except packaging_module.PackagingError as exc:
            receipt = failure_receipt(
                exc.code,
                exc.message,
                details={"path": str(package_path), **(dict(exc.details or {}))},
            )
            return self._annotate_upgrade_failure(receipt, existing_entry) if upgrading and existing_entry is not None else receipt
        except store_module.PluginStoreError as exc:
            receipt = failure_receipt(exc.code, exc.message, details=dict(exc.details or {}))
            return self._annotate_upgrade_failure(receipt, existing_entry) if upgrading and existing_entry is not None else receipt
        except OSError as exc:
            receipt = failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"解包或写入安装目录失败：{exc}")
            return self._annotate_upgrade_failure(receipt, existing_entry) if upgrading and existing_entry is not None else receipt
        finally:
            shutil.rmtree(staging, ignore_errors=True)

        if upgrading and existing_entry is not None and old_manifest is not None:
            return self._activate_upgrade(
                manifest=manifest,
                entry=entry,
                old_entry=existing_entry,
                old_manifest=old_manifest,
                old_was_active=old_was_active,
                origin=origin,
                task_mode=task_mode,
                drain_timeout=drain_timeout,
            )

        # 5. 全新安装按策略激活（授权已在入口通过纯 UI 确认路径判定）。
        self._errors.pop(manifest.id, None)
        directory = self._store.entry_path(entry)
        try:
            self._register_catalog(manifest, directory, origin)
            self._runtime.activate_manifest(manifest, directory, origin=origin)
        except Exception as exc:  # noqa: BLE001 - 激活失败保留已安装记录并回执
            self._errors[manifest.id] = str(exc)
            self._unregister_catalog(manifest.id)
            try:
                self._store.set_enabled(manifest.id, False)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("回写插件 %s 停用状态失败", manifest.id)
            return failure_receipt(
                ErrorCode.ACTIVATION_FAILED,
                f"插件 {manifest.id} 已安装但激活失败：{exc}",
                result=self._entry_view(entry, manifest=manifest, active=False),
                details={"plugin_id": manifest.id, "installed": True},
            )
        resumed = self.reconcile_suspended_plugins()
        return ok_receipt(
            f"已安装并激活插件 {manifest.name}（{manifest.id} {manifest.version}）。",
            result=self._entry_view(entry, manifest=manifest, active=True),
            details={"resumed_plugins": resumed} if resumed else None,
        )

    def restore_previous(self, plugin_id: str, *, ui_confirmed: bool = False) -> Dict[str, Any]:
        """显式回滚到上一可用版本；成功后清空备份与旧内容。"""
        pid = str(plugin_id or "").strip()
        denied = self._authorize_mutation(
            AuthorizationClass.INSTALL,
            ui_confirmed,
            f"回滚插件 {pid or '未知插件'} 到上一可用版本必须由用户在界面上显式确认。",
        )
        if denied is not None:
            return denied
        if not PLUGIN_ID_PATTERN.match(pid):
            return failure_receipt(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        entry = state.entries.get(pid)
        if entry is None:
            if pid in state.invalid:
                return failure_receipt(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
            return failure_receipt(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
        previous = entry.previous_good
        if not previous:
            return failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                f"插件 {pid} 没有可回滚的上一可用版本。",
                details={"plugin_id": pid},
            )
        previous_manifest, previous_error = self._load_ref_manifest(pid, previous)
        if previous_error is not None or previous_manifest is None:
            return previous_error or failure_receipt(ErrorCode.MANIFEST_INVALID, f"无法读取插件 {pid} 的上一可用版本。")
        missing = self._missing_dependencies(previous_manifest)
        if missing:
            return failure_receipt(
                ErrorCode.MISSING_DEPENDENCY,
                f"缺少依赖服务：{'；'.join(missing)}。",
                details={"plugin_id": pid, "missing": list(missing)},
            )
        old_was_active = self._runtime.active_instance(pid) is not None
        previous_directory = self._store.root / str(previous["path"])
        previous_origin = previous_manifest.origin or PluginOrigin(str(previous.get("origin") or entry.origin))
        try:
            new_entry = self._store.promote_previous(pid)
        except store_module.PluginStoreError as exc:
            return failure_receipt(exc.code, exc.message, details=dict(exc.details or {}))

        def _rollback_store() -> store_module.InstalledEntry:
            restored = self._store.restore_entry(entry)
            try:
                self._store.prune_unreferenced(pid)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("回滚失败后清理未引用插件内容出错（plugin_id=%s）", pid)
            return restored

        def _ensure_current_runtime() -> bool:
            current = self._runtime.active_instance(pid)
            if old_was_active:
                if current is not None and getattr(current, "manifest", None) is not None and current.manifest.version == entry.version:
                    return True
                if current is not None:
                    try:
                        self._runtime.deactivate_plugin(pid)
                    except Exception:  # noqa: BLE001
                        pass
                current_manifest, _load_error = self._load_entry_manifest(entry)
                if current_manifest is not None:
                    current_dir = self._store.entry_path(entry)
                    current_origin = current_manifest.origin or PluginOrigin(entry.origin)
                    try:
                        self._register_catalog(current_manifest, current_dir, current_origin)
                        self._runtime.activate_manifest(current_manifest, current_dir, origin=current_origin)
                        return self._runtime.active_instance(pid) is not None
                    except Exception:  # noqa: BLE001
                        _LOGGER.exception("回滚失败后重新激活当前版本 %s 失败", pid)
                return False
            self._unregister_catalog(pid)
            if entry.enabled:
                current_manifest, _load_error = self._load_entry_manifest(entry)
                if current_manifest is not None:
                    try:
                        self._register_catalog(current_manifest, self._store.entry_path(entry), current_manifest.origin or PluginOrigin(entry.origin))
                    except Exception:  # noqa: BLE001
                        pass
            return False

        if old_was_active:
            reload_ok = False
            reload_message = ""
            try:
                reload = self._runtime.reload_plugin(pid, manifest=previous_manifest, directory=previous_directory)
            except Exception as exc:  # noqa: BLE001
                reload_message = str(exc)
            else:
                reload_ok = bool(reload.ok)
                reload_message = str(reload.message or "")
                if not reload_ok:
                    reload_message = reload_message or reload.code
            if reload_ok:
                self._register_catalog(previous_manifest, previous_directory, previous_origin)
                try:
                    self._store.prune_unreferenced(pid)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("回滚后清理旧版本内容失败（plugin_id=%s）", pid)
                self._errors.pop(pid, None)
                return ok_receipt(
                    f"已将插件 {pid} 回滚到上一可用版本 {previous_manifest.version}。",
                    result=self._entry_view(new_entry, manifest=previous_manifest, active=True),
                    details={
                        "plugin_id": pid,
                        "rolled_back": True,
                        "restored_version": previous_manifest.version,
                        "removed_version": entry.version,
                    },
                )
            restored_entry = _rollback_store()
            active_current = _ensure_current_runtime()
            restored_manifest, _load_error = self._load_entry_manifest(restored_entry)
            return failure_receipt(
                ErrorCode.RELOAD_ROLLED_BACK,
                f"回滚插件 {pid} 到 {previous_manifest.version} 失败，已保留当前版本 {entry.version}：{reload_message}",
                result=self._entry_view(restored_entry, manifest=restored_manifest, active=active_current),
                details={
                    "plugin_id": pid,
                    "rolled_back": False,
                    "restored_version": entry.version,
                    "attempted_version": previous_manifest.version,
                },
            )

        if new_entry.enabled:
            try:
                self._register_catalog(previous_manifest, previous_directory, previous_origin)
                self._runtime.activate_manifest(previous_manifest, previous_directory, origin=previous_origin)
            except Exception as exc:  # noqa: BLE001
                restored_entry = _rollback_store()
                self._errors[pid] = str(exc)
                self._unregister_catalog(pid)
                if entry.enabled:
                    current_manifest, _load_error = self._load_entry_manifest(entry)
                    if current_manifest is not None:
                        try:
                            self._register_catalog(current_manifest, self._store.entry_path(entry), current_manifest.origin or PluginOrigin(entry.origin))
                        except Exception:  # noqa: BLE001
                            pass
                return failure_receipt(
                    ErrorCode.RELOAD_ROLLED_BACK,
                    f"回滚插件 {pid} 到 {previous_manifest.version} 失败，已保留当前版本 {entry.version}：{exc}",
                    result=self._entry_view(restored_entry, manifest=None, active=False),
                    details={
                        "plugin_id": pid,
                        "rolled_back": False,
                        "restored_version": entry.version,
                        "attempted_version": previous_manifest.version,
                    },
                )
            try:
                self._store.prune_unreferenced(pid)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("回滚后清理旧版本内容失败（plugin_id=%s）", pid)
            self._errors.pop(pid, None)
            self.reconcile_suspended_plugins()
            return ok_receipt(
                f"已将插件 {pid} 回滚到上一可用版本 {previous_manifest.version}。",
                result=self._entry_view(new_entry, manifest=previous_manifest, active=True),
                details={
                    "plugin_id": pid,
                    "rolled_back": True,
                    "restored_version": previous_manifest.version,
                    "removed_version": entry.version,
                },
            )

        self._unregister_catalog(pid)
        try:
            self._store.prune_unreferenced(pid)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("回滚后清理旧版本内容失败（plugin_id=%s）", pid)
        self._errors.pop(pid, None)
        return ok_receipt(
            f"已将插件 {pid} 回滚到上一可用版本 {previous_manifest.version}（保持停用）。",
            result=self._entry_view(new_entry, manifest=previous_manifest, active=False),
            details={
                "plugin_id": pid,
                "rolled_back": True,
                "restored_version": previous_manifest.version,
                "removed_version": entry.version,
            },
        )

    # ------------------------------------------------------------------ 启停与卸载
    def _load_entry_manifest(
        self, entry: store_module.InstalledEntry
    ) -> Tuple[Optional[PluginManifestV2], Optional[Dict[str, Any]]]:
        directory = self._store.entry_path(entry)
        if not directory.is_dir():
            return None, failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                f"插件 {entry.plugin_id} 的安装目录不存在：{directory}",
            )
        try:
            actual = store_module.compute_content_digest(directory)
        except store_module.PluginStoreError as exc:
            return None, failure_receipt(exc.code, exc.message)
        if actual != entry.digest:
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件 {entry.plugin_id} 的已安装内容摘要与登记不一致，已拒绝加载。",
                details={"plugin_id": entry.plugin_id, "expected": entry.digest, "actual": actual},
            )
        try:
            origin = PluginOrigin(entry.origin)
        except ValueError:
            origin = PluginOrigin.LOCAL_UNSIGNED
        loaded = manifest_module.load_manifest_dir(directory, origin=origin, app_version=self.app_version)
        if not loaded.ok or loaded.manifest is None:
            return None, failure_receipt(ErrorCode(loaded.code), loaded.message)
        manifest = loaded.manifest
        if manifest.id != entry.plugin_id:
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件清单 id「{manifest.id}」与登记 ID「{entry.plugin_id}」不一致。",
            )
        if manifest.version != entry.version:
            return None, failure_receipt(
                ErrorCode.MANIFEST_INVALID,
                f"插件清单版本「{manifest.version}」与登记版本「{entry.version}」不一致。",
            )
        return manifest, None

    def _suspend_dependents(self, suspend_order: Sequence[str], *, cause_plugin_id: str, action: str) -> List[str]:
        """按逆依赖顺序联动暂停依赖方插件，保留用户 enabled 意愿与配置。"""
        suspended: List[str] = []
        reason = f"必需依赖 {cause_plugin_id} 已{'卸载' if action == 'uninstall' else '停用'}"
        for dep_pid in suspend_order:
            try:
                if self._runtime.active_instance(dep_pid) is not None:
                    self._runtime.deactivate_plugin(dep_pid)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("联动暂停插件 %s 时停用实例失败", dep_pid)
            self._unregister_catalog(dep_pid)
            try:
                self._store.set_suspended(dep_pid, reason, suspended_by=(cause_plugin_id,))
            except Exception:  # noqa: BLE001
                _LOGGER.exception("写入插件 %s 暂停原因失败", dep_pid)
            suspended.append(dep_pid)
            try:
                self._runtime.events.publish(
                    EVENT_KERNEL_PLUGIN_SUSPENDED,
                    {"plugin_id": dep_pid, "reason": reason, "suspended_by": [cause_plugin_id]},
                )
            except Exception:  # noqa: BLE001
                pass
        return suspended

    def set_enabled(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        ui_confirmed: bool = False,
        cascade_confirmed: bool = False,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """启用/停用插件：持久化启用状态并立即生效；停用必需依赖时先确认再联动暂停。"""
        pid = str(plugin_id or "").strip()
        denied = self._authorize_mutation(
            AuthorizationClass.SENSITIVE,
            ui_confirmed,
            f"启用或停用插件 {pid or '未知插件'} 必须由用户在界面上显式确认。",
        )
        if denied is not None:
            return denied
        if not PLUGIN_ID_PATTERN.match(pid):
            return failure_receipt(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        entry = state.entries.get(pid)
        if entry is None:
            if pid in state.invalid:
                return failure_receipt(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
            return failure_receipt(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")

        want_enabled = bool(enabled)
        active = self._runtime.active_instance(pid)
        if want_enabled and entry.enabled and not entry.is_suspended and active is not None:
            return ok_receipt(
                f"插件 {pid} 已处于启用状态。",
                result=self._entry_view(entry, manifest=active.manifest, active=True),
            )
        if not want_enabled and not entry.enabled and active is None:
            return ok_receipt(f"插件 {pid} 已处于停用状态。", result=self._entry_view(entry, manifest=None, active=False))

        if want_enabled:
            manifest, load_error = self._load_entry_manifest(entry)
            if load_error is not None or manifest is None:
                return load_error or failure_receipt(ErrorCode.MANIFEST_INVALID, f"无法加载插件 {pid} 的清单。")
            missing = self._missing_dependencies(manifest)
            if missing:
                return failure_receipt(
                    ErrorCode.MISSING_DEPENDENCY,
                    f"缺少依赖：{'；'.join(missing)}。",
                    details={"plugin_id": pid, "missing": list(missing)},
                )
            try:
                entry = self._store.set_enabled(pid, True)
                if entry.is_suspended:
                    entry = self._store.set_suspended(pid, "", suspended_by=())
            except store_module.PluginStoreError as exc:
                return failure_receipt(exc.code, exc.message)
            self._errors.pop(pid, None)
            directory = self._store.entry_path(entry)
            origin = manifest.origin or PluginOrigin.LOCAL_UNSIGNED
            try:
                self._register_catalog(manifest, directory, origin)
                self._runtime.activate_manifest(manifest, directory, origin=origin)
            except Exception as exc:  # noqa: BLE001
                self._errors[pid] = str(exc)
                try:
                    self._store.set_enabled(pid, False)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("回退插件 %s 的停用状态失败", pid)
                self._unregister_catalog(pid)
                return failure_receipt(
                    ErrorCode.ACTIVATION_FAILED,
                    f"启用插件 {pid} 失败：{exc}",
                    details={"plugin_id": pid},
                )
            resumed = self.reconcile_suspended_plugins()
            return ok_receipt(
                f"已启用插件 {pid}。",
                result=self._entry_view(entry, manifest=manifest, active=True),
                details={"resumed_plugins": resumed} if resumed else None,
            )

        # 停用路径：先预检直接/间接依赖与在途任务影响，确认前绝不修改状态
        impact = self.preview_impact(pid, action="disable")
        if impact["suspend_order"] and not cascade_confirmed:
            affected_names = [
                item["plugin_id"]
                for item in (impact["direct_dependents"] + impact["indirect_dependents"])
            ]
            return failure_receipt(
                ErrorCode.CONFIRMATION_REQUIRED,
                f"停用插件 {pid} 将联动暂停依赖它的插件：{'、'.join(affected_names)}，请确认后再执行。",
                details={"plugin_id": pid, "impact": impact, "requires_cascade_confirm": True},
            )
        drain_targets = list(impact["suspend_order"]) + [pid]
        for target_pid in drain_targets:
            drained, reason = self._runtime.drain_plugin(
                target_pid, task_mode=task_mode, timeout=drain_timeout
            )
            if not drained:
                for already in drain_targets:
                    self._runtime.resume_drained_plugin(already)
                return failure_receipt(
                    ErrorCode.TASK_BUSY,
                    reason,
                    details={"plugin_id": pid, "busy_plugin_id": target_pid, "impact": impact},
                )
        try:
            suspended_ids = self._suspend_dependents(
                impact["suspend_order"], cause_plugin_id=pid, action="disable"
            )
            try:
                self._runtime.deactivate_plugin(pid)
            except Exception as exc:  # noqa: BLE001
                return failure_receipt(ErrorCode.ACTIVATION_FAILED, f"停用插件 {pid} 失败：{exc}")
            if self._runtime.active_instance(pid) is not None:
                return failure_receipt(ErrorCode.ACTIVATION_FAILED, f"停用插件 {pid} 失败：活动实例未能释放。")
            self._unregister_catalog(pid)
            try:
                entry = self._store.set_enabled(pid, False)
            except store_module.PluginStoreError as exc:
                return failure_receipt(exc.code, exc.message)
            self._errors.pop(pid, None)
            return ok_receipt(
                f"已停用插件 {pid}。",
                result=self._entry_view(entry, manifest=None, active=False),
                details={"suspended_plugins": suspended_ids, "impact": impact},
            )
        finally:
            for target_pid in drain_targets:
                self._runtime.resume_drained_plugin(target_pid)

    def _remove_path(self, path: Path) -> str:
        """删除运行期残留文件/目录；成功返回空串，失败返回错误说明。"""
        try:
            if path.is_dir():
                shutil.rmtree(path)
            elif path.exists():
                path.unlink()
        except OSError as exc:
            return f"{path}：{exc}"
        if path.exists():
            return f"{path}：目标仍然存在"
        return ""

    def uninstall(
        self,
        plugin_id: str,
        *,
        ui_confirmed: bool = False,
        cascade_confirmed: bool = False,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        """停用 + 删除安装内容/登记/运行数据，保证零残留；有必需依赖方时先确认再联动暂停。"""
        pid = str(plugin_id or "").strip()
        denied = self._authorize_mutation(
            AuthorizationClass.SENSITIVE,
            ui_confirmed,
            f"卸载插件 {pid or '未知插件'} 必须由用户在界面上显式确认。",
        )
        if denied is not None:
            return denied
        if not PLUGIN_ID_PATTERN.match(pid):
            return failure_receipt(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        entry = state.entries.get(pid)
        if entry is None:
            if pid in state.invalid:
                return failure_receipt(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
            return failure_receipt(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")

        impact = self.preview_impact(pid, action="uninstall")
        if impact["suspend_order"] and not cascade_confirmed:
            affected_names = [
                item["plugin_id"]
                for item in (impact["direct_dependents"] + impact["indirect_dependents"])
            ]
            return failure_receipt(
                ErrorCode.CONFIRMATION_REQUIRED,
                f"卸载插件 {pid} 将联动暂停依赖它的插件：{'、'.join(affected_names)}，请确认后再执行。",
                details={"plugin_id": pid, "impact": impact, "requires_cascade_confirm": True},
            )
        drain_targets = list(impact["suspend_order"]) + [pid]
        for target_pid in drain_targets:
            drained, reason = self._runtime.drain_plugin(
                target_pid, task_mode=task_mode, timeout=drain_timeout
            )
            if not drained:
                for already in drain_targets:
                    self._runtime.resume_drained_plugin(already)
                return failure_receipt(
                    ErrorCode.TASK_BUSY,
                    reason,
                    details={"plugin_id": pid, "busy_plugin_id": target_pid, "impact": impact},
                )
        try:
            suspended_ids = self._suspend_dependents(
                impact["suspend_order"], cause_plugin_id=pid, action="uninstall"
            )
            try:
                self._runtime.deactivate_plugin(pid)
            except Exception as exc:  # noqa: BLE001
                return failure_receipt(ErrorCode.ACTIVATION_FAILED, f"停用插件 {pid} 失败：{exc}")
            if self._runtime.active_instance(pid) is not None:
                return failure_receipt(
                    ErrorCode.ACTIVATION_FAILED,
                    f"卸载插件 {pid} 前未能停用其活动实例。",
                    details={"plugin_id": pid},
                )
            self._unregister_catalog(pid)
            try:
                removed = self._store.remove(pid)
            except store_module.PluginStoreError as exc:
                return failure_receipt(exc.code, exc.message, details=dict(exc.details or {}))
            except OSError as exc:
                return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"删除插件 {pid} 的安装目录失败：{exc}")

            forget = getattr(self._runtime, "forget_plugin_remnants", None)
            if callable(forget):
                try:
                    forget(pid)
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("清理插件 %s 的运行期缓存失败", pid)
            data_root = Path(self._runtime.data_root)
            cleanup_errors: List[str] = []
            for target in (data_root / "plugin-data" / pid, data_root / "settings" / f"{pid}.json"):
                message = self._remove_path(target)
                if message:
                    cleanup_errors.append(message)
            self._errors.pop(pid, None)
            if cleanup_errors:
                return failure_receipt(
                    ErrorCode.INPUT_UNAVAILABLE,
                    f"插件 {pid} 已卸载，但清理运行数据残留失败：{'；'.join(cleanup_errors)}",
                    details={"plugin_id": pid, "removed": True, "cleanup_errors": cleanup_errors},
                )
            return ok_receipt(
                f"已卸载插件 {removed.plugin_id}（{removed.version}）。",
                result={"plugin_id": pid, "version": removed.version},
                details={"suspended_plugins": suspended_ids, "impact": impact},
            )
        finally:
            for target_pid in drain_targets:
                self._runtime.resume_drained_plugin(target_pid)

    # ------------------------------------------------------------------ 查询与启动发现
    def _entry_view(
        self,
        entry: store_module.InstalledEntry,
        *,
        manifest: Optional[PluginManifestV2],
        active: bool,
        error: str = "",
    ) -> Dict[str, Any]:
        if error:
            status_text = ""
        elif active:
            status_text = "运行中"
        elif entry.is_suspended:
            status_text = f"已暂停（{entry.suspended_reason}）"
        elif entry.enabled:
            status_text = "已启用（未激活）"
        else:
            status_text = "已停用"
        settings_pages = manifest.contributes.settings_pages if manifest is not None else ()
        localized = {}
        if manifest is not None and not error:
            from bandscope.core.i18n import LANGUAGES, read_catalog
            for code in LANGUAGES:
                strings = read_catalog(self._store.entry_path(entry) / "i18n", code)
                if strings:
                    localized[code] = {"name": strings.get("plugin.name", ""),
                                       "notes": strings.get("plugin.description", "")}
        source_label = ""
        if entry.source:
            try:
                source_label = trust_module.describe_source(entry.source)
            except Exception:  # noqa: BLE001
                source_label = ""
        if not source_label:
            source_label = "官方已验证" if entry.origin == PluginOrigin.OFFICIAL_SIGNED.value else "本地未验证"
        return {
            "plugin_id": entry.plugin_id,
            "name": manifest.name if manifest is not None else entry.plugin_id,
            "version": entry.version,
            "enabled": bool(entry.enabled),
            "status_text": status_text,
            "origin": entry.origin,
            "description": manifest.description if manifest is not None else "",
            "localized": localized,
            "location": str(self._store.entry_path(entry)),
            "settings_page_id": settings_pages[0] if settings_pages else "",
            "error": error,
            "source_label": source_label,
            "removable": True,
            "active": bool(active),
            "previous_version": entry.previous_version,
            "suspended": bool(entry.is_suspended),
            "suspended_reason": entry.suspended_reason,
            "suspended_by": list(entry.suspended_by),
            "defines_points": [item.to_dict() for item in manifest.extensions.defines] if manifest is not None else [],
            "extension_contributes": [item.to_dict() for item in manifest.extensions.contributes] if manifest is not None else [],
            "extension_dependencies": [item.to_dict() for item in manifest.extensions.dependencies] if manifest is not None else [],
        }

    def list_installed(self) -> List[Dict[str, Any]]:
        """已安装插件列表（含清单错误、运行态与最近激活错误）。"""
        try:
            state = self._store.read_state()
        except Exception as exc:  # noqa: BLE001
            _LOGGER.warning("读取插件登记表失败：%s", exc)
            return []
        if state.error:
            _LOGGER.warning("插件登记表不可用：%s", state.error)
            return []
        result: List[Dict[str, Any]] = []
        for pid in sorted(set(state.entries) | set(state.invalid)):
            entry = state.entries.get(pid)
            if entry is None:
                result.append(
                    {
                        "plugin_id": pid,
                        "name": pid,
                        "version": "",
                        "enabled": False,
                        "status_text": "",
                        "origin": "",
                        "description": "",
                        "location": "",
                        "settings_page_id": "",
                        "error": state.invalid.get(pid, "登记记录无法确认。"),
                        "source_label": "",
                        "removable": True,
                        "active": False,
                        "previous_version": "",
                    }
                )
                continue
            manifest: Optional[PluginManifestV2] = None
            error = ""
            loaded_manifest, load_error = self._load_entry_manifest(entry)
            if load_error is not None:
                error = str(load_error.get("message") or "无法加载插件内容。")
            else:
                manifest = loaded_manifest
            if not error:
                error = self._errors.get(pid, "")
            active = self._runtime.active_instance(pid) is not None
            result.append(self._entry_view(entry, manifest=manifest, active=active, error=error))
        return result

    def discover_installed(
        self, *, enabled_only: bool = True
    ) -> Tuple[Tuple[DiscoveredPlugin, ...], Tuple[DiscoveryIssue, ...]]:
        """静态发现存储根中的外部插件（不导入任何插件源码）。"""
        try:
            state = self._store.read_state()
        except Exception as exc:  # noqa: BLE001
            return (), (
                DiscoveryIssue(
                    source="store",
                    plugin_id="",
                    code=ErrorCode.INVALID_PARAMS.value,
                    message=f"无法读取插件登记表：{exc}",
                    directory=str(self._store.root),
                ),
            )
        if state.error:
            return (), (
                DiscoveryIssue(
                    source="store",
                    plugin_id="",
                    code=ErrorCode.INVALID_PARAMS.value,
                    message=state.error,
                    directory=str(self._store.root),
                ),
            )
        plugins: List[DiscoveredPlugin] = []
        issues: List[DiscoveryIssue] = [
            DiscoveryIssue(
                source="store",
                plugin_id=pid,
                code=ErrorCode.INVALID_PARAMS.value,
                message=f"登记记录无法确认：{reason}",
                directory=str(self._store.root),
            )
            for pid, reason in sorted(state.invalid.items())
        ]
        for pid in sorted(state.entries):
            entry = state.entries[pid]
            if enabled_only and not entry.enabled:
                continue
            directory = self._store.entry_path(entry)
            manifest, load_error = self._load_entry_manifest(entry)
            if load_error is not None or manifest is None:
                issues.append(
                    DiscoveryIssue(
                        source="store",
                        plugin_id=pid,
                        code=str((load_error or {}).get("code") or ErrorCode.MANIFEST_INVALID.value),
                        message=str((load_error or {}).get("message") or "无法加载插件内容。"),
                        directory=str(directory),
                    )
                )
                continue
            plugins.append(
                DiscoveredPlugin(
                    manifest=manifest,
                    directory=directory,
                    origin=manifest.origin or PluginOrigin.LOCAL_UNSIGNED,
                )
            )
        return tuple(plugins), tuple(issues)

    # ------------------------------------------------------------------ 工程与位置
    def projects_directory(self) -> str:
        return str(self._projects.root)

    def list_projects(self) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for info in self._projects.list():
            if info.complete:
                status = "完整"
            elif info.error:
                status = f"不完整：{info.error}"
            else:
                status = "不完整"
            items.append(
                {
                    "plugin_id": info.plugin_id,
                    "name": info.name,
                    "path": str(info.path),
                    "status": status,
                    "version": info.version,
                    "digest": info.digest if info.complete else "",
                }
            )
        return items

    def import_project_folder(self, directory: str | Path) -> Dict[str, Any]:
        source = str(directory or "").strip()
        if not source:
            return failure_receipt(ErrorCode.INVALID_PARAMS, "缺少要导入的插件工程文件夹。")
        try:
            imported = self._projects.import_folder(Path(source))
        except projects_module.ProjectError as exc:
            return failure_receipt(exc.code, exc.message, details=dict(exc.details or {}))
        except OSError as exc:
            return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"导入插件工程失败：{exc}")
        return ok_receipt(
            f"已导入插件工程 {imported.plugin_id}。",
            result={
                "plugin_id": imported.plugin_id,
                "path": str(imported.path),
                "digest": imported.digest,
            },
        )

    def handoff_project(self, plugin_id: str, digest: str) -> Dict[str, Any]:
        """仅从管理器工程根复制已确认的副本，不接受外部目录。"""
        provider = self._runtime.services.owner_of("core.agent")
        agent = self._runtime.active_instance(provider) if provider == "builtin.agent" else None
        if not agent:
            return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, "内置助手未启用，工程仍在制作目录。")
        try:
            source = self._projects.get(plugin_id)
            if not source.complete or not digest or digest != source.digest:
                return failure_receipt("conflict", "工程不完整或已改变，请刷新后重新选择。")
            target = projects_module.ProjectStore(agent.data_dir / "projects", app_version=self.app_version)
            if target.exists(plugin_id):
                previous = target.get(plugin_id)
                if previous.digest != digest:
                    return failure_receipt("conflict", "助手中有另一份同名工程。已保留两份内容，未覆盖。")
                return ok_receipt("助手中已有相同的副本。", result={"plugin_id": plugin_id, "digest": digest})
            copied = target.import_folder(source.path, plugin_id=plugin_id, expected_digest=digest)
            if copied.digest != digest:
                return failure_receipt("conflict", "复制后内容已改变，请检查助手中的副本。")
        except projects_module.ProjectError as exc:
            return failure_receipt(exc.code, exc.message)
        except OSError as exc:
            return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"未能交给助手：{exc}")
        return ok_receipt(f"已复制「{source.name}」到助手。可在对话中说明想做的修改。",
                          result={"plugin_id": plugin_id, "digest": digest, "version": source.version})

    def open_projects_directory(self) -> Dict[str, Any]:
        root = self._projects.root
        try:
            root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return failure_receipt(ErrorCode.INPUT_UNAVAILABLE, f"无法创建制作工程目录：{exc}")
        return ok_receipt(f"制作工程目录：{root}", result=str(root))

    def open_install_location(self, plugin_id: str) -> Dict[str, Any]:
        pid = str(plugin_id or "").strip()
        state = self._store.read_state()
        if state.error:
            return failure_receipt(ErrorCode.INVALID_PARAMS, state.error)
        entry = state.entries.get(pid)
        if entry is None:
            return failure_receipt(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
        location = self._store.entry_path(entry)
        if not location.is_dir():
            return failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                f"插件 {pid} 的安装目录不存在：{location}",
            )
        return ok_receipt(f"插件安装位置：{location}", result=str(location))

    def install_catalog_entry(
        self, entry: Any, *, ui_confirmed: bool = False, replace: bool = False
    ) -> Dict[str, Any]:
        """官方目录条目安装：能读到本地已下载包路径才安装，否则明确回执。"""
        plugin_id = _entry_field(entry, "plugin_id", "id")
        version = _entry_field(entry, "version")
        local_path = _entry_field(
            entry,
            "package_path",
            "local_path",
            "downloaded_path",
            "file_path",
            "path",
            "package",
        )
        if not local_path:
            return failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                "官方目录安装需要外壳先经 core.updates 下载并校验插件包到本地；当前条目未提供本地插件包路径。",
                details={
                    "download_required": True,
                    "plugin_id": plugin_id,
                    "version": version,
                },
            )
        candidate = Path(local_path)
        if not candidate.is_file():
            return failure_receipt(
                ErrorCode.INPUT_UNAVAILABLE,
                f"找不到已下载的插件包：{candidate}",
                details={
                    "download_required": True,
                    "plugin_id": plugin_id,
                    "version": version,
                },
            )
        return self.install_package(
            candidate,
            ui_confirmed=bool(ui_confirmed),
            expected_plugin_id=plugin_id or None,
            expected_version=version or None,
            replace=bool(replace),
        )


class KernelPluginAdminService:
    """``kernel.plugin_admin`` 服务：仅外壳与内核内部路径可调用。

    服务代理按调用方实例鉴权；本类方法内再做一次调用方上下文复核，且
    ``ui_confirmed=True`` 只代表已通过「仅 shell/内核内部可调用」的界面路径
    授权闸门（永久安装属于任何档位都必须界面确认的类别）。
    """

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    def _allowed_plugins(self) -> Tuple[str, ...]:
        raw = getattr(self._runtime, "plugin_admin_allowed_plugins", DEFAULT_PLUGIN_ADMIN_ALLOWED_PLUGINS)
        values = tuple(str(item).strip() for item in (raw or ()) if str(item).strip())
        return values or DEFAULT_PLUGIN_ADMIN_ALLOWED_PLUGINS

    def _ensure_authorized(self) -> None:
        caller = current_caller_plugin_id()
        if caller is None or caller == "kernel" or caller in self._allowed_plugins():
            return
        raise NotAuthorizedError(f"调用方 {caller or '未知调用方'} 无权调用插件管理服务。")

    def _manager(self) -> PluginManager:
        return self._runtime.plugin_manager()

    def list_installed(self) -> List[Dict[str, Any]]:
        self._ensure_authorized()
        return self._manager().list_installed()

    def list_projects(self) -> List[Dict[str, Any]]:
        self._ensure_authorized()
        return self._manager().list_projects()

    def projects_directory(self) -> str:
        self._ensure_authorized()
        return self._manager().projects_directory()

    def install_package(
        self,
        path: str,
        *,
        replace: bool = False,
        ui_confirmed: bool = True,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().install_package(
            str(path),
            ui_confirmed=bool(ui_confirmed),
            replace=bool(replace),
            task_mode=str(task_mode or "wait"),
            drain_timeout=float(drain_timeout),
        )

    def restore_previous(self, plugin_id: str, *, ui_confirmed: bool = True) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().restore_previous(str(plugin_id), ui_confirmed=bool(ui_confirmed))

    def set_enabled(
        self,
        plugin_id: str,
        enabled: bool,
        *,
        ui_confirmed: bool = True,
        cascade_confirmed: bool = False,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().set_enabled(
            str(plugin_id),
            bool(enabled),
            ui_confirmed=bool(ui_confirmed),
            cascade_confirmed=bool(cascade_confirmed),
            task_mode=str(task_mode or "wait"),
            drain_timeout=float(drain_timeout),
        )

    def uninstall(
        self,
        plugin_id: str,
        *,
        ui_confirmed: bool = True,
        cascade_confirmed: bool = False,
        task_mode: str = "wait",
        drain_timeout: float = 5.0,
    ) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().uninstall(
            str(plugin_id),
            ui_confirmed=bool(ui_confirmed),
            cascade_confirmed=bool(cascade_confirmed),
            task_mode=str(task_mode or "wait"),
            drain_timeout=float(drain_timeout),
        )

    def preview_impact(self, plugin_id: str, *, action: str = "disable") -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().preview_impact(str(plugin_id), action=str(action or "disable"))

    def reconcile_suspended_plugins(self) -> List[str]:
        self._ensure_authorized()
        return self._manager().reconcile_suspended_plugins()

    def extension_catalog_snapshot(self) -> Dict[str, Any]:
        self._ensure_authorized()
        ext_catalog = getattr(self._runtime, "extensions_catalog", None)
        if ext_catalog is None:
            return {"points": [], "contributions": []}
        return {
            "points": [item.to_dict() for item in ext_catalog.list_points(available_only=False)],
            "contributions": [item.to_dict() for item in ext_catalog.list_contributions(None, available_only=False)],
        }

    def import_project_folder(self, directory: str) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().import_project_folder(str(directory))

    def handoff_project(self, plugin_id: str, digest: str) -> Dict[str, Any]:
        self._ensure_authorized()
        if self._runtime.action_access.channel() != "manual":
            raise NotAuthorizedError("仅允许从插件管理器手动交给助手。")
        return self._manager().handoff_project(plugin_id, digest)

    def open_projects_directory(self) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().open_projects_directory()

    def install_catalog_entry(
        self, entry: Any, *, replace: bool = False, ui_confirmed: bool = True
    ) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().install_catalog_entry(
            entry, ui_confirmed=bool(ui_confirmed), replace=bool(replace)
        )

    def open_install_location(self, plugin_id: str) -> Dict[str, Any]:
        self._ensure_authorized()
        return self._manager().open_install_location(str(plugin_id))


__all__ = [
    "DEFAULT_PLUGIN_ADMIN_ALLOWED_PLUGINS",
    "KERNEL_PLUGIN_ADMIN_SERVICE",
    "KernelPluginAdminService",
    "PluginManager",
    "failure_receipt",
    "ok_receipt",
]
