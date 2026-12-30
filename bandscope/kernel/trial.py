# -*- coding: utf-8 -*-
"""窗口内试用管理：隔离临时副本、版本替换、一键/崩溃回退。

试用只在当前窗口有效，不写正式安装登记表；每个插件 ID 同时只挂一个实例。
每次成功加载保留上一份已确认内容副本，新版本加载失败时重新挂接上一版。
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import PluginManifestV2, PluginOrigin
from bandscope.kernel import discovery as discovery_module
from bandscope.kernel import manifest as manifest_module
from bandscope.kernel import projects as projects_module
from bandscope.kernel import registry as registry_module
from bandscope.kernel.lifecycle import KernelRuntime, LifecycleError, PluginInstance


@dataclass(frozen=True)
class TrialStatus:
    plugin_id: str
    active: bool
    version: str = ""
    content_sha256: str = ""
    project_dir: Optional[Path] = None
    working_copy: Optional[Path] = None
    failure: str = ""
    rollback_available: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "plugin_id": self.plugin_id,
            "active": self.active,
            "version": self.version,
            "content_sha256": self.content_sha256,
            "project_dir": str(self.project_dir) if self.project_dir is not None else None,
            "working_copy": str(self.working_copy) if self.working_copy is not None else None,
            "failure": self.failure,
            "rollback_available": self.rollback_available,
        }


@dataclass(frozen=True)
class TrialResult:
    ok: bool
    code: str
    message: str
    plugin_id: str
    status: Optional[TrialStatus] = None
    reloaded: bool = False
    restored_previous: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "plugin_id": self.plugin_id,
            "status": self.status.to_dict() if self.status is not None else None,
            "reloaded": self.reloaded,
            "restored_previous": self.restored_previous,
        }


@dataclass
class _TrialRecord:
    plugin_id: str
    project_dir: Path
    working_copy: Path
    content_sha256: str
    manifest: PluginManifestV2
    version: str = ""
    previous_copy: Optional[Path] = None
    previous_manifest: Optional[PluginManifestV2] = None
    previous_sha256: str = ""
    installed_source: Optional[Any] = None
    active: bool = False
    last_error: str = ""
    created_at: float = 0.0


class TrialManager:
    """当前窗口试用实例管理器（与内核运行时协作，不触碰安装登记表）。"""

    def __init__(
        self,
        kernel: KernelRuntime,
        *,
        trial_root: Optional[str | Path] = None,
        app_version: Optional[str] = None,
    ) -> None:
        self.kernel = kernel
        self.root = Path(trial_root) if trial_root is not None else kernel.data_root / "trials"
        self.app_version = str(app_version or kernel.app_version)
        self._records: Dict[str, _TrialRecord] = {}
        self._last_errors: Dict[str, str] = {}

    # ------------------------------------------------------------------ 内部
    def _copy_tree(self, source: Path, target: Path) -> str:
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        files = projects_module._read_tree(source, enforce_limits=True, reject_symlinks=True)
        projects_module._write_tree(target, files)
        return projects_module.files_digest(files)

    def _static_check(self, directory: Path) -> Optional[TrialResult]:
        check = projects_module.check_project_directory(directory, app_version=self.app_version)
        if not check.ok or check.manifest is None:
            problems = "；".join(check.problems[:3])
            code = ErrorCode.ACTIVATION_FAILED.value
            if "legacy_api_unsupported" in problems:
                code = ErrorCode.LEGACY_API_UNSUPPORTED.value
            elif "reserved_plugin_id" in problems:
                code = ErrorCode.RESERVED_PLUGIN_ID.value
            elif "manifest_invalid" in problems:
                code = ErrorCode.MANIFEST_INVALID.value
            return TrialResult(
                ok=False,
                code=code,
                message=f"试用工程未通过静态检查：{problems}",
                plugin_id=directory.name,
            )
        return None

    def _cleanup_copy(self, path: Optional[Path]) -> None:
        if path is None:
            return
        self.kernel.action_access._forget_trial(path)
        try:
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass

    def _status_for(self, record: Optional[_TrialRecord], plugin_id: str) -> TrialStatus:
        if record is None:
            return TrialStatus(plugin_id=plugin_id, active=False, failure=self._last_errors.get(plugin_id, ""))
        running = self.kernel.active_instance(record.plugin_id)
        active = bool(
            record.active and running is not None and running.is_trial
            and running.directory == record.working_copy and running.version == record.version
        )
        return TrialStatus(
            plugin_id=record.plugin_id,
            active=active,
            version=running.version if active else "",
            content_sha256=record.content_sha256 if active else "",
            project_dir=record.project_dir,
            working_copy=record.working_copy,
            failure=record.last_error or self._last_errors.get(plugin_id, ""),
            rollback_available=record.previous_copy is not None and record.previous_copy.exists(),
        )

    # ------------------------------------------------------------------ 公开接口
    def load(
        self,
        project_dir: str | Path,
        *,
        confirmed_content_sha256: Optional[str] = None,
        plugin_id: Optional[str] = None,
        reloaded: bool = False,
    ) -> TrialResult:
        """从制作工程目录加载/热重载试用实例（隔离临时副本 + 摘要核对）。"""
        source_dir = Path(project_dir)
        pid_hint = str(plugin_id or source_dir.name)
        problem = self._static_check(source_dir)
        if problem is not None:
            self._last_errors[pid_hint] = problem.message
            return TrialResult(False, problem.code, problem.message, pid_hint,
                               status=self.status(pid_hint), reloaded=reloaded)
        check = projects_module.check_project_directory(source_dir, app_version=self.app_version)
        if not check.ok or check.manifest is None:
            return TrialResult(False, "content_changed", "检查期间工程已改变。", pid_hint,
                               status=self.status(pid_hint), reloaded=reloaded)
        manifest = check.manifest
        pid = str(plugin_id or manifest.id)
        if manifest.id != pid:
            return TrialResult(False, "conflict", "确认的插件与工程清单不符。", pid,
                               status=self.status(pid), reloaded=reloaded)
        digest = check.digest
        if confirmed_content_sha256 is not None and str(confirmed_content_sha256) != digest:
            message = "工程内容在确认之后发生变化，试用加载已取消，旧实例保持运行。"
            self._last_errors[pid] = message
            return TrialResult(
                ok=False,
                code="content_changed",
                message=message,
                plugin_id=pid,
                status=self._status_for(self._records.get(pid), pid),
            )
        copy_dir = self.root / pid / uuid.uuid4().hex
        try:
            copied_digest = self._copy_tree(source_dir, copy_dir)
        except projects_module.ProjectError as exc:
            self._cleanup_copy(copy_dir)
            return TrialResult(False, exc.code, exc.message, pid)
        if copied_digest != digest:
            self._cleanup_copy(copy_dir)
            return TrialResult(False, "conflict", "隔离副本与工程内容摘要不一致，已中止加载。", pid)

        record = self._records.get(pid)
        old_copy = record.working_copy if record is not None else None
        old_manifest = record.manifest if record is not None else None
        old_sha = record.content_sha256 if record is not None else ""
        installed_source = record.installed_source if record is not None else self.kernel._sources.get(pid)

        existing = self.kernel.active_instance(pid)
        if existing is not None and record is None:
            # 试用替换当前窗口已运行的安装版实例：记住来源用于结束试用时恢复。
            installed_source = self.kernel._sources.get(pid)

        if existing is not None:
            # reload_plugin 负责迁移状态，失败时已重建本次被替换的实例。
            # previous_copy 仅用于用户主动撤回上一轮成功的修改。
            reload_receipt = self.kernel.reload_plugin(pid, manifest=manifest, directory=copy_dir, is_trial=True)
            if not reload_receipt.ok:
                self._cleanup_copy(copy_dir)
                message = reload_receipt.message
                self._last_errors[pid] = message
                if record is not None:
                    record.last_error = message
                status = self._status_for(record, pid)
                return TrialResult(
                    ok=False,
                    code=reload_receipt.code,
                    message=message,
                    plugin_id=pid,
                    status=status,
                    reloaded=reloaded,
                    restored_previous=bool(status.active and reload_receipt.rolled_back
                                           and reload_receipt.new_instance_token != existing.instance_token),
                )
        else:
            try:
                self.kernel.activate_manifest(
                    manifest, copy_dir, origin=PluginOrigin.TRIAL, is_trial=True
                )
            except Exception as exc:  # noqa: BLE001
                self._cleanup_copy(copy_dir)
                message = f"试用实例激活失败：{exc}"
                self._last_errors[pid] = message
                if record is not None:
                    record.last_error = message
                return TrialResult(
                    ok=False,
                    code=ErrorCode.ACTIVATION_FAILED.value,
                    message=message,
                    plugin_id=pid,
                    status=self._status_for(record, pid),
                )
        # 隔离副本登记为 trial 来源。
        previous_copy = record.previous_copy if record is not None else None
        previous_manifest = record.previous_manifest if record is not None else None
        previous_sha = record.previous_sha256 if record is not None else ""
        if old_copy is not None and old_manifest is not None and old_copy.exists():
            # 保留上一份成功副本用于失败回退；释放更早的副本。
            if previous_copy is not None and previous_copy != old_copy and previous_copy.exists():
                self._cleanup_copy(previous_copy)
            previous_copy, previous_manifest, previous_sha = old_copy, old_manifest, old_sha
        new_record = _TrialRecord(
            plugin_id=pid,
            project_dir=source_dir,
            working_copy=copy_dir,
            content_sha256=digest,
            manifest=manifest,
            version=manifest.version,
            previous_copy=previous_copy,
            previous_manifest=previous_manifest,
            previous_sha256=previous_sha,
            installed_source=(None if reloaded and record is not None else installed_source),
            active=True,
            last_error="",
            created_at=time.time(),
        )
        if record is not None:
            new_record.installed_source = record.installed_source
        self._records[pid] = new_record
        self._last_errors.pop(pid, None)
        # 试用实例登记到目录，便于核心回退与状态查询。
        self.kernel.register_catalog_entry(
            discovery_module.DiscoveredPlugin(
                manifest=manifest, directory=copy_dir, origin=PluginOrigin.TRIAL
            )
        )
        return TrialResult(
            ok=True,
            code=ErrorCode.OK.value,
            message="试用已加载。" if not reloaded else "试用已重载。",
            plugin_id=pid,
            status=self._status_for(new_record, pid),
            reloaded=reloaded,
        )

    def reload(self, plugin_id: str, *, confirmed_content_sha256: Optional[str] = None) -> TrialResult:
        record = self._records.get(plugin_id)
        if record is None:
            return TrialResult(False, ErrorCode.PLUGIN_NOT_LOADED.value, f"插件 {plugin_id} 当前没有试用记录。", plugin_id)
        return self.load(
            record.project_dir,
            confirmed_content_sha256=confirmed_content_sha256,
            plugin_id=plugin_id,
            reloaded=True,
        )

    def restore_previous(self, plugin_id: str) -> TrialResult:
        record = self._records.get(plugin_id)
        if record is None:
            return TrialResult(False, ErrorCode.PLUGIN_NOT_LOADED.value, f"插件 {plugin_id} 当前没有试用记录。", plugin_id)
        if record.previous_copy is None or not record.previous_copy.is_dir() or record.previous_manifest is None:
            return TrialResult(
                False,
                ErrorCode.RELOAD_ROLLED_BACK.value,
                "没有可恢复的上一份成功副本。",
                plugin_id,
                status=self._status_for(record, plugin_id),
            )
        restore_source = record.previous_copy
        restore_manifest = record.previous_manifest
        copy_dir = self.root / plugin_id / uuid.uuid4().hex
        try:
            restore_sha = self._copy_tree(restore_source, copy_dir)
        except projects_module.ProjectError as exc:
            self._cleanup_copy(copy_dir)
            return TrialResult(False, exc.code, exc.message, plugin_id)
        if restore_sha != record.previous_sha256:
            self._cleanup_copy(copy_dir)
            return TrialResult(False, "content_changed", "上一份试用副本已改变，未恢复。", plugin_id,
                               status=self.status(plugin_id))
        self.kernel.action_access._prepare_restore(plugin_id, restore_source, copy_dir, restore_manifest)
        existing = self.kernel.active_instance(plugin_id)
        if existing is not None:
            receipt = self.kernel.reload_plugin(plugin_id, manifest=restore_manifest, directory=copy_dir, is_trial=True)
            if not receipt.ok:
                self._cleanup_copy(copy_dir)
                record.last_error = receipt.message
                return TrialResult(
                    False,
                    receipt.code,
                    receipt.message,
                    plugin_id,
                    status=self._status_for(record, plugin_id),
                )
        else:
            try:
                self.kernel.activate_manifest(
                    restore_manifest, copy_dir, origin=PluginOrigin.TRIAL, is_trial=True
                )
            except Exception as exc:  # noqa: BLE001
                self._cleanup_copy(copy_dir)
                record.last_error = str(exc)
                return TrialResult(
                    False,
                    ErrorCode.RELOAD_ROLLED_BACK.value,
                    f"恢复上一份副本失败：{exc}",
                    plugin_id,
                    status=self._status_for(record, plugin_id),
                )
        old_copy = record.working_copy
        self._cleanup_copy(old_copy)
        self._cleanup_copy(restore_source)
        self._last_errors.pop(plugin_id, None)
        record.previous_copy = None
        record.previous_manifest = None
        record.previous_sha256 = ""
        record.working_copy = copy_dir
        record.manifest = restore_manifest
        record.version = restore_manifest.version
        record.content_sha256 = restore_sha
        record.active = True
        record.last_error = ""
        self.kernel.register_catalog_entry(
            discovery_module.DiscoveredPlugin(
                manifest=restore_manifest, directory=copy_dir, origin=PluginOrigin.TRIAL
            )
        )
        return TrialResult(
            True,
            ErrorCode.OK.value,
            "已恢复到上一份成功副本。",
            plugin_id,
            status=self._status_for(record, plugin_id),
            restored_previous=True,
        )

    def end(self, plugin_id: str) -> TrialResult:
        record = self._records.pop(plugin_id, None)
        if record is None:
            return TrialResult(False, ErrorCode.PLUGIN_NOT_LOADED.value, f"插件 {plugin_id} 当前没有试用记录。", plugin_id)
        if self.kernel.active_instance(plugin_id) is not None:
            self.kernel.deactivate_plugin(plugin_id)
        self.kernel._catalog.pop(plugin_id, None)
        restored = False
        installed = record.installed_source
        if installed is not None:
            try:
                instance = self.kernel.activate_manifest(
                    installed.manifest,
                    installed.directory,
                    origin=installed.origin,
                    is_trial=installed.is_trial,
                )
                restored = True
            except Exception as exc:  # noqa: BLE001
                record.last_error = f"结束试用后恢复已安装版本失败：{exc}"
        self._cleanup_copy(record.working_copy)
        self._cleanup_copy(record.previous_copy)
        return TrialResult(
            True,
            ErrorCode.OK.value,
            "已结束试用。" + ("已恢复原安装版本。" if restored else ""),
            plugin_id,
            status=TrialStatus(plugin_id=plugin_id, active=restored, failure=record.last_error),
        )

    def status(self, plugin_id: Optional[str] = None) -> Any:
        if plugin_id is not None:
            return self._status_for(self._records.get(plugin_id), plugin_id)
        return [self._status_for(record, pid) for pid, record in self._records.items()]

    def load_many(
        self,
        project_dirs: Sequence[str | Path],
        *,
        allow_unresolved_optional: bool = True,
    ) -> Dict[str, Any]:
        """隔离装入显式指定的多个协作工程（如双工程相互扩展），按依赖拓扑激活，各包可独立卸载。"""
        dirs = [Path(d) for d in project_dirs]
        if not dirs:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "未提供任何工程目录。", "results": {}}
        manifests = []
        by_pid: Dict[str, Path] = {}
        for directory in dirs:
            check = projects_module.check_project_directory(directory, app_version=self.app_version)
            if not check.ok or check.manifest is None:
                return {
                    "ok": False,
                    "code": ErrorCode.MANIFEST_INVALID.value,
                    "message": f"工程 {directory.name} 未通过静态检查：{'；'.join(check.problems[:3])}",
                    "results": {},
                }
            manifests.append(check.manifest)
            by_pid[check.manifest.id] = directory

        static_report = manifest_module.inspect_manifest_extensions(manifests)
        static_errors = [
            str(item.get("message") or item) if isinstance(item, Mapping) else str(item)
            for item in (getattr(static_report, "errors", ()) or getattr(static_report, "problems", ()) or ())
        ]
        if not getattr(static_report, "ok", True) and static_errors:
            return {
                "ok": False,
                "code": ErrorCode.DEPENDENCY_MISSING.value,
                "message": "；".join(static_errors[:3]),
                "static_report": static_report.to_dict() if hasattr(static_report, "to_dict") else static_report,
                "results": {},
            }

        # 按必需依赖顺序排序（支持任意传入顺序）
        from bandscope.kernel.lifecycle import resolve_activation_order

        active_manifests = [inst.manifest for inst in self.kernel.instances() if inst.manifest is not None]
        order = resolve_activation_order(active_manifests + manifests)
        if not order.ok:
            return {
                "ok": False,
                "code": ErrorCode.DEPENDENCY_MISSING.value,
                "message": str(order.message or "多工程依赖排序失败。"),
                "results": {},
            }

        results: Dict[str, TrialResult] = {}
        loaded_pids: List[str] = []
        for pid in order.order:
            if pid not in by_pid:
                continue
            res = self.load(by_pid[pid])
            results[pid] = res
            if not res.ok:
                for prev in reversed(loaded_pids):
                    self.end(prev)
                return {
                    "ok": False,
                    "code": res.code,
                    "message": f"多工程试用加载 {pid} 失败：{res.message}",
                    "results": {k: v.to_dict() for k, v in results.items()},
                }
            loaded_pids.append(pid)
        return {
            "ok": True,
            "code": ErrorCode.OK.value,
            "message": f"已隔离加载 {len(loaded_pids)} 个工程。",
            "order": loaded_pids,
            "static_report": static_report,
            "results": {k: v.to_dict() for k, v in results.items()},
        }

    def end_all(self) -> None:
        for plugin_id in list(self._records):
            self.end(plugin_id)
