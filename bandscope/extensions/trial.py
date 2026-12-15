# -*- coding: utf-8 -*-
"""当前窗口的插件试用（热加载）管理，与正式安装登记表分开。

试用实例只存在于当前窗口：不写登记表、不写正式版本的健康或回滚记录，也不因为
制作目录里有源码就在重启时自动运行。每个插件 ID 同时只挂一个实例；已经安装的
插件在试用期间临时替换当前运行实例，结束试用后重新挂接原安装版本。

复用现有机制：

- `PluginSession.replace_instance` 负责封口旧入口、取消任务、按所有者释放面板与
  实例、挂载新面板并交接上下文；
- `PluginManager` 的会话记录只更新内存里的运行状态（`adopt_instance` /
  `mark_not_running`），不调用 `mark_healthy` / `report_init_failure` 等落盘路径。

加载前先静态检查工程并复核内容摘要，再把已确认的内容冻结成副本；每次成功加载
都保留一份内容副本，新版本加载失败时自动重新挂接上一版；如果恢复也失败，状态
如实报告为未运行并给出可重试标记。
"""
from __future__ import annotations

import json
import shutil
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from bandscope.app_metadata import APP_VERSION
from bandscope.extensions.api import PluginError, PluginManifest, PluginRecord, normalize_plugin_id
from bandscope.extensions.plugin_host import INSTANCE_REPLACE_TIMEOUT_MS, PluginSession
from bandscope.extensions.plugin_manager import (
    check_package_dependencies,
    forget_plugin_modules,
    instantiate_plugin,
)
from bandscope.extensions.plugin_store import PluginStore, compute_content_digest
from bandscope.extensions.projects import (
    ProjectError,
    ProjectStore,
    files_digest,
)
from bandscope.extensions.sandbox import SourceRevision

_TRIAL_STATE_IDLE = "idle"
_TRIAL_STATE_RUNNING = "running"
_TRIAL_STATE_NOT_RUNNING = "not_running"


class _PrepareError(Exception):
    """预检失败（包含可展示原因）。"""


class _LoadError(Exception):
    """实例构造 / 挂载失败。"""


class _TeardownOnly(Exception):
    """仅用于让 `replace_instance` 走完卸载旧实例的流程。"""


@dataclass(frozen=True)
class SavedCopy:
    """一次成功加载所冻结的工程内容副本。"""

    plugin_id: str
    manifest: PluginManifest
    digest: str
    files: Dict[str, bytes]
    source_dir: str
    version: str


@dataclass(frozen=True)
class _InstalledSnapshot:
    """试用前安装版本的记录（仅内存，不写回登记表）。"""

    plugin_id: str
    manifest: Optional[PluginManifest]
    version: str
    digest: str
    path: str
    was_running: bool
    source: Dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True)
class TrialStatus:
    """某个插件在本窗口的试用状态。"""

    plugin_id: str
    state: str = _TRIAL_STATE_IDLE
    message: str = ""
    version: str = ""
    digest: str = ""
    manifest: Optional[PluginManifest] = None
    active: bool = False
    retryable: bool = False
    previous_version: str = ""
    replaced_installed: bool = False
    source_dir: str = ""
    last_error: str = ""

    @property
    def running(self) -> bool:
        return self.state == _TRIAL_STATE_RUNNING and self.active


@dataclass(frozen=True)
class TrialResult:
    """一次试用操作的结果。

    `state`：

    - `loaded` / `reloaded` / `restored`：目标版本已在本窗口运行；
    - `rolled_back`：新版本加载失败，已重新挂接上一版；
    - `failed`：加载/恢复失败（`retryable` 表示可重试）；
    - `rejected`：未确认、被检查拒绝或状态冲突，未改动运行中的实例；
    - `ended`：试用已结束，安装版已恢复或试用记录已移除；
    - `timeout`：等待旧任务退出超时，尚未完成替换。
    """

    plugin_id: str
    state: str
    message: str = ""
    version: str = ""
    digest: str = ""
    manifest: Optional[PluginManifest] = None
    active_version: str = ""
    restored_previous: bool = False
    retryable: bool = False


@dataclass
class _TrialRecord:
    plugin_id: str
    source_dir: Path
    state: str = _TRIAL_STATE_NOT_RUNNING
    message: str = ""
    last_error: str = ""
    retryable: bool = False
    replaced_installed: bool = False
    installed: Optional[_InstalledSnapshot] = None
    previous: Optional[SavedCopy] = None
    active: Optional[SavedCopy] = None
    version: str = ""
    digest: str = ""
    manifest: Optional[PluginManifest] = None


class _TrialInstance:
    """包装插件实例：转发全部钩子，并在 release 时恰好清理模块与副本。"""

    def __init__(
        self,
        inner,
        *,
        prefix: str,
        temp_dir: Optional[Path],
        plugin_id: str,
        manifest: PluginManifest,
    ):
        self._inner = inner
        self._prefix = prefix
        self._temp_dir = temp_dir
        self._released = False
        self.plugin_id = str(plugin_id)
        self.manifest = manifest

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        try:
            self._inner.release()
        except Exception:
            pass
        finally:
            try:
                forget_plugin_modules(self.plugin_id, module_name=self._prefix)
            except Exception:
                pass
            if self._temp_dir is not None:
                shutil.rmtree(self._temp_dir, ignore_errors=True)


def _write_copy_tree(directory: Path, files: Dict[str, bytes]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for relative in sorted(files):
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[relative])


class TrialManager:
    """一个窗口的试用实例管理器；不自动加载磁盘上的工程。"""

    def __init__(
        self,
        session: PluginSession,
        store: Optional[ProjectStore] = None,
        *,
        app_version: Optional[str] = None,
    ):
        self.session = session
        self.manager = session.manager
        self.app_version = str(
            app_version
            or getattr(self.manager, "app_version", APP_VERSION)
            or APP_VERSION
        )
        if store is None:
            extension_root = getattr(self.manager, "root", None)
            store = ProjectStore(
                extension_root=extension_root,
                app_version=self.app_version,
            )
        self.store = store
        self._trials: Dict[str, _TrialRecord] = {}
        self._closed = False
        register = getattr(session, "register_trial_manager", None)
        if callable(register):
            try:
                register(self)
            except Exception:
                pass

    # ------------------------------------------------------------------ 查询
    def _lifecycle(self, plugin_id: str) -> Tuple[str, str]:
        lifecycle = getattr(self.session, "plugin_lifecycle", None)
        if callable(lifecycle):
            try:
                kind, reason = lifecycle(plugin_id)
                return str(kind), str(reason)
            except Exception:
                return "", ""
        record = self.manager.record(plugin_id)
        running = bool(record is not None and getattr(record, "ready", False))
        return ("running" if running else "not_running"), ""

    def _trial_running(self, record: Optional[_TrialRecord]) -> bool:
        if record is None or record.active is None:
            return False
        kind, _reason = self._lifecycle(record.plugin_id)
        return kind == "running"

    def _status_for(self, plugin_id: str) -> TrialStatus:
        record = self._trials.get(plugin_id)
        if record is None:
            return TrialStatus(plugin_id=plugin_id, state=_TRIAL_STATE_IDLE)
        kind, reason = self._lifecycle(plugin_id)
        running = record.active is not None and kind == "running"
        if running:
            active = record.active
            return TrialStatus(
                plugin_id=plugin_id,
                state=_TRIAL_STATE_RUNNING,
                message=record.message,
                version=active.version,
                digest=active.digest,
                manifest=active.manifest,
                active=True,
                retryable=bool(record.retryable),
                previous_version=record.previous.version if record.previous else "",
                replaced_installed=record.replaced_installed,
                source_dir=str(record.source_dir),
                last_error=record.last_error,
            )
        message = record.message or reason
        return TrialStatus(
            plugin_id=plugin_id,
            state=_TRIAL_STATE_NOT_RUNNING,
            message=message,
            version=record.version,
            digest=record.digest,
            manifest=record.manifest,
            active=False,
            retryable=bool(record.retryable),
            previous_version=record.previous.version if record.previous else "",
            replaced_installed=record.replaced_installed,
            source_dir=str(record.source_dir),
            last_error=record.last_error,
        )

    def status(self, plugin_id: Optional[str] = None):
        """返回某个插件的试用状态；省略 id 时返回所有已跟踪试用的列表。"""
        if plugin_id is None:
            return [self._status_for(pid) for pid in sorted(self._trials)]
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError:
            return TrialStatus(plugin_id=str(plugin_id or ""), state=_TRIAL_STATE_IDLE)
        return self._status_for(pid)

    def occupancy(self, plugin_id: Optional[str] = None):
        """运行中的试用占用查询：指定插件返回摘要，省略返回当前运行中的列表。"""
        if plugin_id is not None:
            status = self.status(plugin_id)
            return {
                "plugin_id": str(status.plugin_id or plugin_id or ""),
                "state": str(status.state),
                "running": bool(status.running),
                "active": bool(status.active),
                "version": str(status.version or ""),
                "digest": str(status.digest or ""),
            }
        items = []
        for pid in sorted(self._trials):
            status = self._status_for(pid)
            if status.running:
                items.append({
                    "plugin_id": status.plugin_id, "state": status.state,
                    "running": True, "active": True,
                    "version": str(status.version or ""),
                    "digest": str(status.digest or ""),
                })
        return items

    def is_trial_active(self, plugin_id: str) -> bool:
        """该插件当前是否有正在运行的试用实例（供宿主判定试用副作用）。

        已安装插件被临时替换试用时记录的 ``origin`` 仍是 ``installed``，宿主不能
        只看 origin；这里按试用记录与当前生命周期回答。没有试用记录或试用已
        结束、未运行时返回 False。
        """
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError:
            return False
        record = self._trials.get(pid)
        return bool(record is not None and self._trial_running(record))

    # ------------------------------------------------------------------ 预检与副本
    def _load_source_copy(self, plugin_id: str) -> SavedCopy:
        try:
            check = self.store.check(plugin_id)
        except ProjectError as exc:
            raise _PrepareError(str(exc)) from exc
        if not check.ok:
            raise _PrepareError("工程检查未通过：" + "；".join(check.errors))
        manifest = check.manifest
        if manifest is None:
            raise _PrepareError("工程缺少有效的插件清单。")
        try:
            manifest.check_compatibility(self.app_version)
        except PluginError as exc:
            raise _PrepareError(str(exc)) from exc
        if not str(manifest.entry_object).isidentifier():
            raise _PrepareError(f"入口对象不是有效标识符：{manifest.entry_object}")
        try:
            info = self.store.get(plugin_id)
            files = self.store.read_files(plugin_id)
        except ProjectError as exc:
            raise _PrepareError(str(exc)) from exc
        if "plugin.json" not in files:
            raise _PrepareError("工程缺少 plugin.json。")
        entry_rel = manifest.entry_module.replace(".", "/") + ".py"
        if entry_rel not in files:
            raise _PrepareError(f"工程缺少入口模块：{entry_rel}")
        digest = files_digest(files)
        return SavedCopy(
            plugin_id=plugin_id,
            manifest=manifest,
            digest=digest,
            files=files,
            source_dir=str(info.path),
            version=manifest.version,
        )

    def _confirm_copy(self, copy: SavedCopy, confirm) -> Tuple[bool, str]:
        if not callable(confirm):
            return False, "热加载需要用户确认可信源码，未执行插件代码。"
        revision = SourceRevision(Path(copy.source_dir), copy.manifest, copy.digest)
        try:
            approved = confirm(revision)
        except Exception as exc:
            return False, f"确认过程出错：{type(exc).__name__}: {exc}"
        if approved is not True:
            return False, "未确认信任此版本，未执行插件源码。"
        return True, ""

    def _reverify(self, copy: SavedCopy) -> None:
        try:
            current = self.store.digest(copy.plugin_id)
        except ProjectError as exc:
            raise _PrepareError(str(exc)) from exc
        if current != copy.digest:
            raise _PrepareError("确认期间源码已变化，请重新审阅并加载。")

    def _instantiate_copy(self, copy: SavedCopy) -> _TrialInstance:
        temp_dir = Path(tempfile.mkdtemp(prefix="bandscope-trial-"))
        prefix = f"_bandscope_trial_{uuid.uuid4().hex}"
        try:
            _write_copy_tree(temp_dir, copy.files)
            check_package_dependencies(temp_dir)
            instance = instantiate_plugin(copy.manifest, temp_dir, module_name=prefix)
        except BaseException as exc:
            try:
                forget_plugin_modules(copy.plugin_id, module_name=prefix)
            except Exception:
                pass
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise _LoadError(f"候选实例构造失败：{type(exc).__name__}: {exc}") from exc
        return _TrialInstance(
            instance,
            prefix=prefix,
            temp_dir=temp_dir,
            plugin_id=copy.plugin_id,
            manifest=copy.manifest,
        )

    def _instantiate_installed(self, snapshot: _InstalledSnapshot) -> _TrialInstance:
        if not snapshot.path:
            raise _LoadError("安装记录缺少内容路径，无法恢复。")
        content_dir = Path(self.manager.root) / snapshot.path
        if not content_dir.is_dir():
            raise _LoadError(f"安装内容目录不存在：{snapshot.path}")
        if snapshot.digest:
            try:
                actual = compute_content_digest(content_dir)
            except OSError as exc:
                raise _LoadError(f"无法核对安装内容：{exc}") from exc
            if actual != snapshot.digest:
                raise _LoadError("安装内容与登记表摘要不一致，已拒绝恢复。")
        if snapshot.manifest is None:
            raise _LoadError("安装版清单不可用，无法恢复。")
        manifest = snapshot.manifest
        if manifest.plugin_id != snapshot.plugin_id or (
            snapshot.version and manifest.version != snapshot.version
        ):
            raise _LoadError("安装版清单与登记记录不一致，无法恢复。")
        try:
            manifest.check_compatibility(self.app_version)
        except PluginError as exc:
            raise _LoadError(str(exc)) from exc
        prefix = f"_bandscope_trial_restore_{uuid.uuid4().hex}"
        try:
            instance = instantiate_plugin(manifest, content_dir, module_name=prefix)
        except BaseException as exc:
            try:
                forget_plugin_modules(snapshot.plugin_id, module_name=prefix)
            except Exception:
                pass
            raise _LoadError(f"安装版实例构造失败：{type(exc).__name__}: {exc}") from exc
        return _TrialInstance(
            instance,
            prefix=prefix,
            temp_dir=None,
            plugin_id=snapshot.plugin_id,
            manifest=manifest,
        )

    def _registry_installed_snapshot(
        self, plugin_id: str, record: _TrialRecord
    ) -> Optional[_InstalledSnapshot]:
        """从登记表读取当前正式安装版本；试用期间发生的安装也会反映在这里。"""
        try:
            state = PluginStore(Path(self.manager.root)).read_state()
        except Exception:
            state = None
        if state is not None and not state.error:
            entry = state.entries.get(plugin_id)
            if entry is not None and entry.valid and entry.desired is not None:
                content_dir = Path(self.manager.root) / entry.desired.path
                manifest = None
                manifest_path = content_dir / "plugin.json"
                if manifest_path.is_file():
                    try:
                        payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                        candidate = PluginManifest.from_mapping(payload)
                    except (OSError, UnicodeDecodeError, ValueError, PluginError):
                        candidate = None
                    if (
                        candidate is not None
                        and candidate.plugin_id == plugin_id
                        and candidate.version == entry.desired.version
                    ):
                        manifest = candidate
                current = self.manager.record(plugin_id)
                return _InstalledSnapshot(
                    plugin_id=plugin_id,
                    manifest=manifest,
                    version=entry.desired.version,
                    digest=entry.desired.digest,
                    path=entry.desired.path,
                    was_running=bool(current is not None and current.ready),
                    source=dict(entry.source or {}),
                )
            if record.replaced_installed and record.installed is not None:
                return record.installed
            return None
        # 登记表不可读时，只有本窗口确实替换过安装版才使用先前记录。
        return record.installed

    def _capture_installed(self, plugin_id: str, record) -> _InstalledSnapshot:
        manifest = getattr(record, "manifest", None)
        if manifest is None:
            reader = getattr(self.manager, "installed_manifest", None)
            if callable(reader):
                try:
                    manifest = reader(record)
                except Exception:
                    manifest = None
        version = str(
            getattr(record, "running_version", "")
            or getattr(record, "version", "")
            or getattr(manifest, "version", "")
            or ""
        )
        return _InstalledSnapshot(
            plugin_id=plugin_id,
            manifest=manifest,
            version=version,
            digest=str(getattr(record, "digest", "") or ""),
            path=str(getattr(record, "path", "") or ""),
            was_running=bool(getattr(record, "ready", False)),
            source=dict(getattr(record, "source", {}) or {}),
        )

    # ------------------------------------------------------------------ 替换等待
    def _wait_for_replacement(self, replacement, timeout_ms: int):
        if replacement.state != "pending":
            return replacement
        deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0 + 0.1
        poll = getattr(self.session, "poll_replacements", None)
        while replacement.state == "pending" and time.monotonic() <= deadline:
            if callable(poll):
                poll()
            if replacement.state == "pending":
                time.sleep(0.005)
        if replacement.state == "pending" and callable(poll):
            poll()
        return replacement

    def _replace(self, plugin_id: str, wrapper: _TrialInstance, timeout_ms: int):
        replacement = self.session.replace_instance(
            plugin_id, wrapper, timeout_ms=timeout_ms
        )
        self._wait_for_replacement(replacement, timeout_ms)
        if replacement.state in ("rejected", "timeout"):
            wrapper.release()
        return replacement

    def _ensure_sandbox_record(self, copy: SavedCopy) -> PluginRecord:
        record = self.manager.record(copy.plugin_id)
        if record is not None:
            return record
        record = PluginRecord(
            plugin_id=copy.plugin_id,
            version=copy.version,
            manifest=copy.manifest,
            origin="sandbox",
            source_dir=copy.source_dir,
            running=False,
        )
        self.manager.records[copy.plugin_id] = record
        return record

    # ------------------------------------------------------------------ 结果辅助
    def _result(
        self,
        plugin_id: str,
        record: Optional[_TrialRecord],
        state: str,
        message: str = "",
        *,
        version: str = "",
        digest: str = "",
        manifest: Optional[PluginManifest] = None,
        restored_previous: bool = False,
        retryable: bool = False,
    ) -> TrialResult:
        active = self._status_for(plugin_id) if record is not None else None
        active_version = active.version if active is not None and active.active else ""
        return TrialResult(
            plugin_id=plugin_id,
            state=state,
            message=message,
            version=version,
            digest=digest,
            manifest=manifest,
            active_version=active_version,
            restored_previous=restored_previous,
            retryable=retryable,
        )

    def _mark_failure(
        self,
        record: Optional[_TrialRecord],
        plugin_id: str,
        message: str,
    ) -> _TrialRecord:
        if record is None:
            record = _TrialRecord(plugin_id=plugin_id, source_dir=self.store.root / plugin_id)
            self._trials[plugin_id] = record
        record.last_error = message
        record.message = message
        record.retryable = True
        if record.active is None:
            record.state = _TRIAL_STATE_NOT_RUNNING
        return record

    # ------------------------------------------------------------------ 加载 / 重载
    def load(
        self,
        plugin_id: str,
        *,
        confirm=None,
        timeout_ms: int = INSTANCE_REPLACE_TIMEOUT_MS,
    ) -> TrialResult:
        """首次试用：预检、复核摘要、确认后热加载到当前窗口。"""
        if self._closed:
            return TrialResult(str(plugin_id), "rejected", "试用管理器已关闭。")
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError as exc:
            return TrialResult(str(plugin_id), "rejected", str(exc))
        existing = self._trials.get(pid)
        if existing is not None and self._trial_running(existing):
            return TrialResult(
                pid,
                "rejected",
                "该插件已在本窗口试用；请使用重载或结束试用。",
                version=existing.active.version if existing.active else "",
                digest=existing.active.digest if existing.active else "",
                manifest=existing.active.manifest if existing.active else None,
                active_version=existing.active.version if existing.active else "",
            )
        manager_record = self.manager.record(pid)
        if (
            existing is None
            and manager_record is not None
            and getattr(manager_record, "origin", "") == "sandbox"
        ):
            return TrialResult(
                pid, "rejected", "同 ID 的开发插件正在运行，不能同时试用。"
            )
        if (
            manager_record is not None
            and getattr(manager_record, "origin", "installed") == "installed"
            and getattr(manager_record, "unconfirmed_reason", "")
        ):
            return TrialResult(pid, "rejected", "已安装记录无法确认，不能临时替换。")
        return self._start_trial(
            pid,
            existing,
            confirm=confirm,
            timeout_ms=timeout_ms,
            success_state="loaded",
            require_trial=False,
        )

    def reload(
        self,
        plugin_id: str,
        *,
        confirm=None,
        timeout_ms: int = INSTANCE_REPLACE_TIMEOUT_MS,
    ) -> TrialResult:
        """重新加载当前工程内容；失败时自动恢复上一版成功内容。"""
        if self._closed:
            return TrialResult(str(plugin_id), "rejected", "试用管理器已关闭。")
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError as exc:
            return TrialResult(str(plugin_id), "rejected", str(exc))
        record = self._trials.get(pid)
        if record is None:
            return TrialResult(pid, "rejected", "该插件没有进行中的试用，请先加载。")
        kind, reason = self._lifecycle(pid)
        if kind in ("replacing", "exiting"):
            return TrialResult(pid, "rejected", reason or "上一次替换尚未完成。", retryable=True)
        return self._start_trial(
            pid,
            record,
            confirm=confirm,
            timeout_ms=timeout_ms,
            success_state="reloaded",
            require_trial=True,
        )

    def _start_trial(
        self,
        plugin_id: str,
        record: Optional[_TrialRecord],
        *,
        confirm,
        timeout_ms: int,
        success_state: str,
        require_trial: bool,
    ) -> TrialResult:
        # 1) 预检工程并冻结副本；此时不触碰正在运行的实例。
        try:
            copy = self._load_source_copy(plugin_id)
        except _PrepareError as exc:
            message = str(exc)
            if record is not None and self._trial_running(record):
                record.last_error = message
                record.message = message
                record.retryable = True
                return self._result(
                    plugin_id,
                    record,
                    "failed",
                    message,
                    version=record.active.version if record.active else "",
                    digest=record.active.digest if record.active else "",
                    manifest=record.active.manifest if record.active else None,
                    retryable=True,
                )
            failed = self._mark_failure(record, plugin_id, message)
            return self._result(plugin_id, failed, "failed", message, retryable=True)

        # 2) 用户确认与摘要复核。
        approved, confirm_message = self._confirm_copy(copy, confirm)
        if not approved:
            return self._result(
                plugin_id,
                record,
                "rejected",
                confirm_message,
                version=copy.version,
                digest=copy.digest,
                manifest=copy.manifest,
            )
        try:
            self._reverify(copy)
        except _PrepareError as exc:
            message = str(exc)
            if record is not None and self._trial_running(record):
                record.last_error = message
                record.message = message
                record.retryable = True
                return self._result(
                    plugin_id,
                    record,
                    "failed",
                    message,
                    version=record.active.version if record.active else "",
                    digest=record.active.digest if record.active else "",
                    manifest=record.active.manifest if record.active else None,
                    retryable=True,
                )
            failed = self._mark_failure(record, plugin_id, message)
            return self._result(plugin_id, failed, "failed", message, retryable=True)

        # 3) 确定会话记录与安装版快照（非安装插件创建独立的 sandbox 记录）。
        manager_record = self.manager.record(plugin_id)
        replacing_installed = bool(
            manager_record is not None
            and getattr(manager_record, "origin", "installed") == "installed"
        )
        if manager_record is not None and not replacing_installed:
            if record is None:
                return self._result(
                    plugin_id, record, "rejected", "同 ID 的开发插件正在运行，不能同时试用。"
                )
        if record is None:
            record = _TrialRecord(
                plugin_id=plugin_id,
                source_dir=Path(copy.source_dir),
                replaced_installed=replacing_installed,
            )
            if replacing_installed and manager_record is not None:
                record.installed = self._capture_installed(plugin_id, manager_record)
            self._trials[plugin_id] = record
        else:
            record.source_dir = Path(copy.source_dir)
            if replacing_installed:
                record.replaced_installed = True
                if record.installed is None and manager_record is not None:
                    record.installed = self._capture_installed(plugin_id, manager_record)

        # 4) 先在旧实例之外构造好新实例；构造失败不触碰旧实例。
        try:
            wrapper = self._instantiate_copy(copy)
        except _LoadError as exc:
            message = str(exc)
            if record.active is not None and self._trial_running(record):
                record.last_error = message
                record.message = message
                record.retryable = True
                return self._result(
                    plugin_id,
                    record,
                    "failed",
                    f"新版本加载失败，上一版继续运行：{message}",
                    version=record.active.version,
                    digest=record.active.digest,
                    manifest=record.active.manifest,
                    restored_previous=True,
                    retryable=True,
                )
            self._mark_failure(record, plugin_id, message)
            return self._result(
                plugin_id, record, "failed", message, retryable=True
            )

        # 5) 非安装插件先准备好会话记录，再走实例替换（封口、取消任务、释放面板）。
        if not replacing_installed:
            self._ensure_sandbox_record(copy)

        try:
            replacement = self._replace(plugin_id, wrapper, timeout_ms)
        except Exception as exc:
            wrapper.release()
            message = f"替换实例失败：{type(exc).__name__}: {exc}"
            self._mark_failure(record, plugin_id, message)
            return self._result(plugin_id, record, "failed", message, retryable=True)

        if replacement.state == "completed":
            record.active = copy
            record.previous = copy
            record.state = _TRIAL_STATE_RUNNING
            record.version = copy.version
            record.digest = copy.digest
            record.manifest = copy.manifest
            record.message = ""
            record.last_error = ""
            record.retryable = False
            record.replaced_installed = replacing_installed or record.replaced_installed
            return self._result(
                plugin_id,
                record,
                success_state,
                f"已热加载「{copy.manifest.name}」{copy.version}（仅当前窗口有效）。",
                version=copy.version,
                digest=copy.digest,
                manifest=copy.manifest,
            )
        if replacement.state in ("rejected",):
            return self._result(
                plugin_id,
                record,
                "rejected",
                replacement.message or "实例替换被拒绝。",
                version=copy.version,
                digest=copy.digest,
                manifest=copy.manifest,
            )
        if replacement.state == "timeout":
            message = replacement.message or "等待旧任务退出超时，暂未替换实例。"
            record.last_error = message
            record.message = message
            record.retryable = True
            if record.active is not None and self._trial_running(record):
                return self._result(plugin_id, record, "timeout", message, retryable=True)
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            return self._result(plugin_id, record, "timeout", message, retryable=True)

        # 6) 替换失败：旧实例已退出，按「上一版试用内容 → 原安装版」顺序恢复。
        failure = replacement.message or "新版本加载失败。"
        return self._rollback(record, plugin_id, failure, timeout_ms)

    def _rollback(
        self,
        record: _TrialRecord,
        plugin_id: str,
        failure: str,
        timeout_ms: int,
    ) -> TrialResult:
        target_copy = record.previous
        target_installed = None if target_copy is not None else (
            record.installed if record.replaced_installed else None
        )
        if target_copy is None and target_installed is None:
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            record.message = failure
            record.last_error = failure
            record.retryable = True
            lifecycle = getattr(self.manager, "mark_not_running", None)
            if callable(lifecycle):
                try:
                    lifecycle(plugin_id, failure)
                except Exception:
                    pass
            return self._result(plugin_id, record, "failed", failure, retryable=True)

        # 先尝试构造上一版，再替换（上一版实例构造也可能失败）。
        try:
            if target_copy is not None:
                wrapper = self._instantiate_copy(target_copy)
            else:
                wrapper = self._instantiate_installed(target_installed)
        except _LoadError as exc:
            return self._rollback_failed(record, plugin_id, failure, str(exc))

        try:
            replacement = self._replace(plugin_id, wrapper, timeout_ms)
        except Exception as exc:
            wrapper.release()
            return self._rollback_failed(
                record, plugin_id, failure, f"{type(exc).__name__}: {exc}"
            )
        if replacement.state != "completed":
            reason = replacement.message or f"恢复替换状态：{replacement.state}"
            return self._rollback_failed(record, plugin_id, failure, reason)

        if target_copy is not None:
            record.active = target_copy
            record.previous = target_copy
            record.state = _TRIAL_STATE_RUNNING
            record.version = target_copy.version
            record.digest = target_copy.digest
            record.manifest = target_copy.manifest
            record.message = f"新版本加载失败，已恢复上一版 v{target_copy.version}：{failure}"
            record.last_error = failure
            record.retryable = True
            return self._result(
                plugin_id,
                record,
                "rolled_back",
                record.message,
                version=target_copy.version,
                digest=target_copy.digest,
                manifest=target_copy.manifest,
                restored_previous=True,
                retryable=True,
            )
        # 恢复的是原安装版：试用本身不在运行，但安装版已恢复。
        record.active = None
        record.state = _TRIAL_STATE_NOT_RUNNING
        record.version = target_installed.version
        record.digest = target_installed.digest
        record.manifest = target_installed.manifest
        message = f"试用加载失败，已恢复安装版 v{target_installed.version}：{failure}"
        record.message = message
        record.last_error = failure
        record.retryable = True
        return self._result(
            plugin_id,
            record,
            "failed",
            message,
            version=target_installed.version,
            digest=target_installed.digest,
            manifest=target_installed.manifest,
            restored_previous=True,
            retryable=True,
        )

    def _rollback_failed(
        self,
        record: _TrialRecord,
        plugin_id: str,
        failure: str,
        rollback_reason: str,
    ) -> TrialResult:
        message = (
            f"新版本加载失败：{failure}；恢复上一版也失败：{rollback_reason}。"
            "插件当前未运行，可修复后重试。"
        )
        record.active = None
        record.state = _TRIAL_STATE_NOT_RUNNING
        record.message = message
        record.last_error = message
        record.retryable = True
        mark = getattr(self.manager, "mark_not_running", None)
        if callable(mark):
            try:
                mark(plugin_id, message)
            except Exception:
                pass
        return self._result(
            plugin_id, record, "failed", message, retryable=True
        )

    # ------------------------------------------------------------------ 恢复上一版
    def restore_previous(
        self,
        plugin_id: str,
        *,
        timeout_ms: int = INSTANCE_REPLACE_TIMEOUT_MS,
    ) -> TrialResult:
        """重新挂接上一次成功加载的内容副本。"""
        if self._closed:
            return TrialResult(str(plugin_id), "rejected", "试用管理器已关闭。")
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError as exc:
            return TrialResult(str(plugin_id), "rejected", str(exc))
        record = self._trials.get(pid)
        if record is None:
            return TrialResult(pid, "rejected", "该插件没有进行中的试用。")
        target = record.previous
        if target is None:
            return TrialResult(pid, "rejected", "没有可恢复的上一版试用内容。", retryable=True)
        if self._trial_running(record) and record.active is not None and (
            record.active.digest == target.digest
        ):
            return self._result(
                pid,
                record,
                "restored",
                f"当前已运行上一版 v{target.version}。",
                version=target.version,
                digest=target.digest,
                manifest=target.manifest,
            )
        kind, reason = self._lifecycle(pid)
        if kind in ("replacing", "exiting"):
            return TrialResult(pid, "rejected", reason or "上一次替换尚未完成。", retryable=True)
        try:
            wrapper = self._instantiate_copy(target)
        except _LoadError as exc:
            message = f"恢复上一版失败：{exc}"
            if self._trial_running(record):
                record.last_error = message
                record.message = message
                record.retryable = True
                return self._result(pid, record, "failed", message, retryable=True)
            self._mark_failure(record, pid, message)
            return self._result(pid, record, "failed", message, retryable=True)
        try:
            replacement = self._replace(pid, wrapper, timeout_ms)
        except Exception as exc:
            wrapper.release()
            message = f"恢复上一版失败：{type(exc).__name__}: {exc}"
            self._mark_failure(record, pid, message)
            return self._result(pid, record, "failed", message, retryable=True)
        if replacement.state == "completed":
            record.active = target
            record.previous = target
            record.state = _TRIAL_STATE_RUNNING
            record.version = target.version
            record.digest = target.digest
            record.manifest = target.manifest
            record.message = ""
            record.last_error = ""
            record.retryable = False
            return self._result(
                pid,
                record,
                "restored",
                f"已恢复上一版 v{target.version}。",
                version=target.version,
                digest=target.digest,
                manifest=target.manifest,
                restored_previous=True,
            )
        message = replacement.message or f"恢复上一版未完成（{replacement.state}）。"
        record.active = None
        record.state = _TRIAL_STATE_NOT_RUNNING
        record.message = message
        record.last_error = message
        record.retryable = True
        mark = getattr(self.manager, "mark_not_running", None)
        if callable(mark):
            try:
                mark(pid, message)
            except Exception:
                pass
        return self._result(
            pid,
            record,
            "timeout" if replacement.state == "timeout" else "failed",
            message,
            retryable=True,
        )

    # ------------------------------------------------------------------ 结束试用
    def end(
        self,
        plugin_id: str,
        *,
        timeout_ms: int = INSTANCE_REPLACE_TIMEOUT_MS,
    ) -> TrialResult:
        """结束试用：恢复登记表里的安装版，或移除独立的试用记录；不删除源码。

        只要登记表里当前有该插件的有效安装版本（包括试用期间才点击安装或更新
        安装的情况），结束试用都会在当前窗口恢复该版本；恢复不了时如实报告未
        运行并保留重试入口。
        """
        try:
            pid = normalize_plugin_id(str(plugin_id))
        except PluginError:
            return TrialResult(str(plugin_id), "ended", "没有进行中的试用。")
        record = self._trials.get(pid)
        if record is None:
            return TrialResult(pid, "ended", "没有进行中的试用。")
        manager_record = self.manager.record(pid)
        installed = self._registry_installed_snapshot(pid, record)
        if installed is not None:
            return self._end_installed(pid, record, timeout_ms, installed)
        if record.replaced_installed or (
            manager_record is not None
            and getattr(manager_record, "origin", "") == "installed"
        ):
            return self._end_installed(pid, record, timeout_ms, None)
        return self._end_sandbox(pid, record, timeout_ms)

    def _teardown_only(self, plugin_id: str, timeout_ms: int, reason: str):
        """无法恢复安装版时仍释放正在运行的试用实例，不留下假运行状态。"""
        def refuse():
            raise _TeardownOnly(reason)

        try:
            replacement = self.session.replace_instance(
                plugin_id, refuse, timeout_ms=timeout_ms
            )
        except Exception:
            return None
        self._wait_for_replacement(replacement, timeout_ms)
        try:
            errors = getattr(self.session, "_failed", None)
            if isinstance(errors, dict):
                errors.pop(plugin_id, None)
        except Exception:
            pass
        return replacement

    def _end_sandbox(
        self, plugin_id: str, record: _TrialRecord, timeout_ms: int
    ) -> TrialResult:
        manager_record = self.manager.record(plugin_id)
        if manager_record is None or getattr(manager_record, "origin", "") != "sandbox":
            record.active = None
            record.previous = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            self._trials.pop(plugin_id, None)
            return TrialResult(
                plugin_id,
                "ended",
                "试用已结束；制作目录中的源码保持不变。",
            )
        try:
            replacement = self.session.unload_plugin(plugin_id, timeout_ms=timeout_ms)
        except PluginError as exc:
            message = str(exc)
            record.last_error = message
            record.message = message
            record.retryable = True
            return self._result(plugin_id, record, "failed", message, retryable=True)
        self._wait_for_replacement(replacement, timeout_ms)
        if replacement.state == "completed":
            record.active = None
            record.previous = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            self._trials.pop(plugin_id, None)
            return TrialResult(
                plugin_id,
                "ended",
                "试用已结束；制作目录中的源码与已安装插件保持不变。",
            )
        message = replacement.message or f"结束试用未完成（{replacement.state}）。"
        record.active = None
        record.state = _TRIAL_STATE_NOT_RUNNING
        record.message = message
        record.last_error = message
        record.retryable = True
        return self._result(
            plugin_id,
            record,
            "timeout" if replacement.state in ("pending", "timeout") else "failed",
            message,
            retryable=True,
        )

    def _end_installed(
        self,
        plugin_id: str,
        record: _TrialRecord,
        timeout_ms: int,
        installed: Optional[_InstalledSnapshot],
    ) -> TrialResult:
        if installed is not None:
            record.installed = installed
        manager_record = self.manager.record(plugin_id)
        if (
            manager_record is None
            and installed is not None
            and installed.manifest is not None
        ):
            manager_record = PluginRecord(
                plugin_id=plugin_id,
                version=installed.version,
                path=installed.path,
                digest=installed.digest,
                manifest=installed.manifest,
                enabled=True,
                running=False,
                origin="installed",
                source=dict(installed.source),
            )
            self.manager.records[plugin_id] = manager_record
        running_version = ""
        if manager_record is not None:
            running_version = str(
                getattr(manager_record, "running_version", "")
                or getattr(getattr(manager_record, "manifest", None), "version", "")
                or ""
            )
        # 当前没有试用实例且登记表里的安装版已经在运行（例如首次加载失败后已
        # 恢复安装版）：直接收尾。
        if (
            record.active is None
            and manager_record is not None
            and manager_record.ready
            and (
                installed is None
                or not installed.version
                or running_version == installed.version
            )
        ):
            manager_record.origin = "installed"
            if installed is not None:
                if installed.version:
                    manager_record.version = installed.version
                if installed.path:
                    manager_record.path = installed.path
                if installed.digest:
                    manager_record.digest = installed.digest
                if installed.source:
                    manager_record.source = dict(installed.source)
            manifest = getattr(manager_record, "manifest", None)
            version = running_version or (installed.version if installed else "")
            record.state = _TRIAL_STATE_NOT_RUNNING
            self._trials.pop(plugin_id, None)
            return TrialResult(
                plugin_id,
                "ended",
                f"试用已结束，安装版 v{version} 保持运行。",
                version=version,
                manifest=manifest,
            )
        if installed is None:
            message = "缺少原安装版记录，无法恢复安装版。"
            replacement = None
            if record.active is not None or (
                manager_record is not None and manager_record.ready
            ):
                replacement = self._teardown_only(plugin_id, timeout_ms, message)
                if replacement is not None and replacement.state in ("pending", "timeout"):
                    message = replacement.message or message
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            record.message = message
            record.last_error = message
            record.retryable = True
            mark = getattr(self.manager, "mark_not_running", None)
            if callable(mark):
                try:
                    mark(plugin_id, message)
                except Exception:
                    pass
            return self._result(
                plugin_id,
                record,
                "timeout" if replacement is not None and replacement.state in ("pending", "timeout") else "failed",
                message,
                retryable=True,
            )
        try:
            wrapper = self._instantiate_installed(installed)
        except _LoadError as exc:
            message = f"恢复安装版失败：{exc}"
            replacement = None
            if record.active is not None or (
                manager_record is not None and manager_record.ready
            ):
                replacement = self._teardown_only(plugin_id, timeout_ms, message)
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            record.message = message
            record.last_error = message
            record.retryable = True
            mark = getattr(self.manager, "mark_not_running", None)
            if callable(mark):
                try:
                    mark(plugin_id, message)
                except Exception:
                    pass
            return self._result(
                plugin_id,
                record,
                "timeout" if replacement is not None and replacement.state in ("pending", "timeout") else "failed",
                message,
                retryable=True,
            )
        try:
            replacement = self._replace(plugin_id, wrapper, timeout_ms)
        except Exception as exc:
            wrapper.release()
            message = f"恢复安装版失败：{type(exc).__name__}: {exc}"
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            record.message = message
            record.last_error = message
            record.retryable = True
            mark = getattr(self.manager, "mark_not_running", None)
            if callable(mark):
                try:
                    mark(plugin_id, message)
                except Exception:
                    pass
            return self._result(plugin_id, record, "failed", message, retryable=True)
        if replacement.state == "completed":
            version = installed.version or (
                installed.manifest.version if installed.manifest else ""
            )
            current = self.manager.record(plugin_id)
            if current is not None:
                current.origin = "installed"
                if installed.version:
                    current.version = installed.version
                if installed.path:
                    current.path = installed.path
                if installed.digest:
                    current.digest = installed.digest
                if installed.source:
                    current.source = dict(installed.source)
            record.active = None
            record.state = _TRIAL_STATE_NOT_RUNNING
            self._trials.pop(plugin_id, None)
            return TrialResult(
                plugin_id,
                "ended",
                f"试用已结束，已恢复安装版 v{version}。",
                version=version,
                digest=installed.digest,
                manifest=installed.manifest,
            )
        if replacement.state == "rejected":
            message = replacement.message or "恢复安装版被拒绝。"
            record.last_error = message
            record.message = message
            record.retryable = True
            return self._result(plugin_id, record, "failed", message, retryable=True)
        message = replacement.message or f"恢复安装版未完成（{replacement.state}）。"
        record.active = None
        record.state = _TRIAL_STATE_NOT_RUNNING
        record.message = message
        record.last_error = message
        record.retryable = True
        mark = getattr(self.manager, "mark_not_running", None)
        if callable(mark):
            try:
                mark(plugin_id, message)
            except Exception:
                pass
        return self._result(
            plugin_id,
            record,
            "timeout" if replacement.state in ("pending", "timeout") else "failed",
            message,
            retryable=True,
        )

    # ------------------------------------------------------------------ 生命周期
    def shutdown(self) -> None:
        """主窗口关闭时结束全部试用状态（实例由 `PluginSession.shutdown` 统一释放）。"""
        self._closed = True
        self._trials.clear()
        unregister = getattr(self.session, "unregister_trial_manager", None)
        if callable(unregister):
            try:
                unregister(self)
            except Exception:
                pass

    close = shutdown

    def __del__(self):  # pragma: no cover - 仅防御性清理
        try:
            self._trials.clear()
        except Exception:
            pass
