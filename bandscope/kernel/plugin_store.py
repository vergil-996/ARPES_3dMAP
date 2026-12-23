# -*- coding: utf-8 -*-
"""BandScope 2.0 插件存储层：安装根、registry.json、内容摘要与根锁。

本模块只负责磁盘布局与登记表事务，不导入 Qt、不导入任何插件源码：

- 安装根默认由内核按 ``data_root / "plugins"`` 提供；首次写入时惰性创建。
- 每个插件的内容按 ``installed/<plugin_id>/<version>/<内容摘要>/`` 不可变保存；
  同一 id/version 出现不同摘要视为发布错误，拒绝覆盖。
- 内容摘要由规范相对路径、长度与字节按路径排序计算，跳过字节码缓存。
- ``registry.json`` 通过根锁串行化读改写，写入使用同目录唯一临时文件 + 原子替换；
  登记表损坏或 schema 未知时保留原文件并报告诊断，绝不以空表覆盖。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple

from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.plugin import (
    PLUGIN_ID_PATTERN,
    PluginOrigin,
    RESERVED_ID_PREFIX,
    validate_plugin_id,
)

REGISTRY_FILENAME = "registry.json"
REGISTRY_VERSION = 1
INSTALLED_DIRNAME = "installed"
STAGING_DIRNAME = "staging"
LOCK_FILENAME = "lock"
LOCK_TIMEOUT_SECONDS = 30.0

_VERSION_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}$")
_HEX_DIGITS = set("0123456789abcdef")


class PluginStoreError(BandScopeError):
    """插件存储层错误（带稳定错误码）。"""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        details: Optional[Mapping[str, Any]] = None,
    ) -> None:
        super().__init__(code, message, details=details)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- 跨进程根锁


def _ensure_lockable(handle: Any) -> None:
    """锁文件至少保留一个字节，字节区间锁才能覆盖到真实数据。"""
    handle.seek(0, os.SEEK_END)
    if handle.tell() == 0:
        handle.write(b"\0")
        handle.flush()
    handle.seek(0)


if os.name == "nt":  # pragma: no cover - 平台分支
    import msvcrt

    def _try_lock(handle: Any) -> bool:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False

    def _unlock(handle: Any) -> None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass

else:  # pragma: no cover - 平台分支
    import fcntl

    def _try_lock(handle: Any) -> bool:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    def _unlock(handle: Any) -> None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass


def _lock_blocking(handle: Any, *, timeout: float = LOCK_TIMEOUT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if _try_lock(handle):
            return
        if time.monotonic() >= deadline:
            raise PluginStoreError(
                ErrorCode.TIMEOUT,
                "另一个 BandScope 实例正在修改插件配置，请稍后重试。",
            )
        time.sleep(0.05)


_lock_entries: Dict[str, Dict[str, Any]] = {}
_lock_entries_guard = threading.Lock()


class RootLock:
    """安装根的跨进程互斥锁。

    同一线程允许嵌套获取（内层仅递增深度）；进程内用 ``threading.RLock`` 串行化，
    进程间用文件字节区间锁。首次进入时才惰性创建安装根目录。
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._key = os.path.normcase(os.path.abspath(str(self.root)))

    def __enter__(self) -> "RootLock":
        with _lock_entries_guard:
            entry = _lock_entries.setdefault(
                self._key, {"rlock": threading.RLock(), "depth": 0, "handle": None}
            )
        entry["rlock"].acquire()
        entry["depth"] += 1
        if entry["depth"] == 1:
            handle = None
            try:
                self.root.mkdir(parents=True, exist_ok=True)
                handle = open(self.root / LOCK_FILENAME, "a+b")
                _ensure_lockable(handle)
                _lock_blocking(handle)
            except BaseException:
                if handle is not None:
                    try:
                        handle.close()
                    except OSError:
                        pass
                entry["depth"] = 0
                entry["rlock"].release()
                raise
            entry["handle"] = handle
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        with _lock_entries_guard:
            entry = _lock_entries[self._key]
        entry["depth"] -= 1
        if entry["depth"] == 0:
            handle = entry.pop("handle", None)
            if handle is not None:
                _unlock(handle)
                try:
                    handle.close()
                except OSError:
                    pass
        entry["rlock"].release()


# --------------------------------------------------------------------------- 登记表模型


def _safe_version_segment(version: Any) -> str:
    text = str(version or "").strip()
    if not _VERSION_SEGMENT_PATTERN.match(text):
        raise PluginStoreError(
            ErrorCode.MANIFEST_INVALID,
            f"插件版本号不能作为安全的安装目录名：{version!r}",
        )
    return text


def _valid_digest(value: Any) -> Optional[str]:
    text = str(value or "").strip().lower()
    if len(text) != 64 or any(char not in _HEX_DIGITS for char in text):
        return None
    return text


def _origin_text(origin: Any) -> str:
    if isinstance(origin, PluginOrigin):
        return origin.value
    text = str(origin or "").strip()
    if text in (PluginOrigin.OFFICIAL_SIGNED.value, PluginOrigin.LOCAL_UNSIGNED.value):
        return text
    return PluginOrigin.LOCAL_UNSIGNED.value


def _origin_enum(origin: Any) -> PluginOrigin:
    text = _origin_text(origin)
    try:
        return PluginOrigin(text)
    except ValueError:
        return PluginOrigin.LOCAL_UNSIGNED


@dataclass(frozen=True)
class InstalledEntry:
    """registry.json 中一条已安装插件记录。"""

    plugin_id: str
    version: str
    digest: str
    path: str
    enabled: bool = True
    origin: str = PluginOrigin.LOCAL_UNSIGNED.value
    key_id: str = ""
    package_sha256: str = ""
    source: Mapping[str, Any] = field(default_factory=dict)
    installed_at: str = ""
    previous_good: Optional[Mapping[str, Any]] = None
    suspended_reason: str = ""
    suspended_by: Tuple[str, ...] = ()

    @property
    def is_suspended(self) -> bool:
        return bool(self.suspended_reason)

    @property
    def previous_version(self) -> str:
        if not self.previous_good:
            return ""
        return str(self.previous_good.get("version") or "")

    def to_dict(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "plugin_id": self.plugin_id,
            "version": self.version,
            "digest": self.digest,
            "path": self.path,
            "enabled": bool(self.enabled),
            "origin": self.origin,
            "key_id": self.key_id,
            "package_sha256": self.package_sha256,
            "source": dict(self.source),
            "installed_at": self.installed_at,
            "previous_good": dict(self.previous_good) if self.previous_good else None,
        }
        if self.suspended_reason or self.suspended_by:
            data["suspended_reason"] = str(self.suspended_reason or "")
            data["suspended_by"] = list(self.suspended_by)
        return data


def _current_ref(entry: InstalledEntry) -> Dict[str, Any]:
    return {
        "version": entry.version,
        "digest": entry.digest,
        "path": entry.path,
        "origin": entry.origin,
        "key_id": entry.key_id,
        "package_sha256": entry.package_sha256,
        "source": dict(entry.source),
        "installed_at": entry.installed_at,
    }


def _normalize_good_ref(plugin_id: str, raw: Any) -> Optional[Dict[str, Any]]:
    if raw is None or raw == {}:
        return None
    if not isinstance(raw, Mapping):
        raise ValueError("previous_good 必须是对象或 null")
    version = _safe_version_segment(raw.get("version"))
    digest = _valid_digest(raw.get("digest"))
    if digest is None:
        raise ValueError("previous_good 的内容摘要不是有效的 SHA-256")
    expected = f"{INSTALLED_DIRNAME}/{plugin_id}/{version}/{digest}"
    path = str(raw.get("path") or expected).replace("\\", "/")
    if path != expected:
        raise ValueError(f"previous_good 内容路径与摘要不一致：{path!r}")
    source_raw = raw.get("source")
    return {
        "version": version,
        "digest": digest,
        "path": expected,
        "origin": _origin_text(raw.get("origin")),
        "key_id": str(raw.get("key_id") or ""),
        "package_sha256": str(raw.get("package_sha256") or ""),
        "source": dict(source_raw) if isinstance(source_raw, Mapping) else {},
        "installed_at": str(raw.get("installed_at") or ""),
    }


@dataclass(frozen=True)
class RegistryState:
    """登记表只读解析结果（损坏时 ``error`` 非空且保留原文件）。"""

    revision: int = 0
    entries: Mapping[str, InstalledEntry] = field(default_factory=dict)
    invalid: Mapping[str, str] = field(default_factory=dict)
    error: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


def _parse_entry(plugin_id: str, raw: Any) -> InstalledEntry:
    if not isinstance(raw, Mapping):
        raise ValueError("记录不是 JSON 对象")
    if not PLUGIN_ID_PATTERN.match(str(plugin_id or "")):
        raise ValueError(f"非法插件 ID：{plugin_id!r}")
    version = _safe_version_segment(raw.get("version"))
    digest = _valid_digest(raw.get("digest"))
    if digest is None:
        raise ValueError("内容摘要不是有效的 SHA-256")
    expected_path = f"{INSTALLED_DIRNAME}/{plugin_id}/{version}/{digest}"
    path = str(raw.get("path") or expected_path).replace("\\", "/")
    if path != expected_path:
        raise ValueError(f"内容路径与摘要不一致：{path!r}")
    enabled_raw = raw.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise ValueError("enabled 必须是布尔值")
    origin = _origin_text(raw.get("origin"))
    source_raw = raw.get("source")
    source = dict(source_raw) if isinstance(source_raw, Mapping) else {}
    previous_raw = raw.get("previous_good", raw.get("previous"))
    previous_good = _normalize_good_ref(str(plugin_id), previous_raw)
    suspended_reason = str(raw.get("suspended_reason") or "")
    raw_susp_by = raw.get("suspended_by", ())
    suspended_by = (
        tuple(str(item).strip() for item in raw_susp_by if str(item).strip())
        if isinstance(raw_susp_by, (list, tuple))
        else ()
    )
    return InstalledEntry(
        plugin_id=str(plugin_id),
        version=version,
        digest=digest,
        path=expected_path,
        enabled=bool(enabled_raw),
        origin=origin,
        key_id=str(raw.get("key_id") or ""),
        package_sha256=str(raw.get("package_sha256") or ""),
        source=source,
        installed_at=str(raw.get("installed_at") or ""),
        previous_good=previous_good,
        suspended_reason=suspended_reason,
        suspended_by=suspended_by,
    )


def compute_content_digest(directory: str | Path) -> str:
    """计算内容目录摘要（相对路径、长度与字节按路径排序；跳过字节码缓存）。"""
    root = Path(directory)
    if not root.is_dir():
        raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"找不到插件内容目录：{root}")
    files: List[Tuple[str, Path]] = []
    for current, dirnames, filenames in os.walk(root):
        current_path = Path(current)
        dirnames[:] = sorted(
            name for name in dirnames if name != "__pycache__" and not name.startswith(".")
        )
        for name in sorted(filenames):
            if name.startswith(".") or name.endswith((".pyc", ".pyo")):
                continue
            full = current_path / name
            if not full.is_file():
                continue
            relative = full.relative_to(root).as_posix()
            files.append((relative, full))
    files.sort(key=lambda item: item[0])
    digest = hashlib.sha256()
    for relative, path in files:
        try:
            data = path.read_bytes()
        except OSError as exc:
            raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"无法读取插件文件 {relative}：{exc}") from exc
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


class PluginStore:
    """插件安装根的唯一读写入口。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)

    @classmethod
    def for_data_root(cls, data_root: str | Path) -> "PluginStore":
        return cls(Path(data_root) / "plugins")

    # -- 路径 -----------------------------------------------------------
    @property
    def registry_path(self) -> Path:
        return self.root / REGISTRY_FILENAME

    @property
    def installed_dir(self) -> Path:
        return self.root / INSTALLED_DIRNAME

    @property
    def staging_dir(self) -> Path:
        return self.root / STAGING_DIRNAME

    @property
    def lock_path(self) -> Path:
        return self.root / LOCK_FILENAME

    def content_dir(self, plugin_id: str, version: str, digest: str) -> Path:
        return self.installed_dir / plugin_id / version / digest

    def entry_path(self, entry: InstalledEntry) -> Path:
        return self.root / entry.path

    def lock(self) -> RootLock:
        return RootLock(self.root)

    # -- 读取 -----------------------------------------------------------
    def read_state(self) -> RegistryState:
        """读取登记表；缺失返回空表，损坏或未知 schema 返回带错误的诊断状态。"""
        path = self.registry_path
        if not path.is_file():
            return RegistryState(raw={"version": REGISTRY_VERSION, "revision": 0, "plugins": {}})
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
        except OSError as exc:
            return RegistryState(error=f"登记表无法读取（{exc}）；原文件已保留。")
        except ValueError as exc:
            return RegistryState(error=f"登记表无法解析（{exc}）；原文件已保留。")
        if not isinstance(payload, dict):
            return RegistryState(error="登记表顶层不是 JSON 对象；原文件已保留。")
        version = payload.get("version")
        if version != REGISTRY_VERSION or isinstance(version, bool):
            return RegistryState(
                error=f"登记表 schema 版本 {version!r} 不受支持（需要 {REGISTRY_VERSION}）；原文件已保留。"
            )
        plugins = payload.get("plugins")
        if not isinstance(plugins, dict):
            return RegistryState(error="登记表的 plugins 字段不是对象；原文件已保留。")
        try:
            revision = int(payload.get("revision") or 0)
        except (TypeError, ValueError):
            return RegistryState(error="登记表的 revision 字段不是整数；原文件已保留。")
        entries: Dict[str, InstalledEntry] = {}
        invalid: Dict[str, str] = {}
        for plugin_id, raw in plugins.items():
            key = str(plugin_id)
            try:
                entries[key] = _parse_entry(key, raw)
            except (ValueError, PluginStoreError) as exc:
                invalid[key] = str(exc)
        return RegistryState(
            revision=revision,
            entries=entries,
            invalid=invalid,
            raw=dict(payload),
        )

    def list_installed(self) -> Tuple[InstalledEntry, ...]:
        state = self.read_state()
        if state.error:
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, state.error)
        return tuple(state.entries[key] for key in sorted(state.entries))

    def get(self, plugin_id: str) -> Optional[InstalledEntry]:
        pid = str(plugin_id or "").strip()
        state = self.read_state()
        if state.error:
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, state.error)
        return state.entries.get(pid)

    # -- 写入 -----------------------------------------------------------
    def _read_for_update(self) -> Tuple[Dict[str, Any], RegistryState]:
        state = self.read_state()
        if state.error:
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, state.error)
        payload = json.loads(json.dumps(state.raw)) if state.raw else {
            "version": REGISTRY_VERSION,
            "revision": 0,
            "plugins": {},
        }
        payload["version"] = REGISTRY_VERSION
        payload.setdefault("plugins", {})
        if not isinstance(payload.get("plugins"), dict):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, "登记表的 plugins 字段不是对象。")
        return payload, state

    def _write_registry(self, payload: Mapping[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(dict(payload), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        temporary = self.root / f".{REGISTRY_FILENAME}.{uuid.uuid4().hex}.tmp"
        try:
            with open(temporary, "wb") as handle:
                handle.write(data)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass
            os.replace(temporary, self.registry_path)
        except BaseException:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def add(
        self,
        plugin_id: str,
        version: str,
        staging_dir: str | Path,
        *,
        enabled: bool = True,
        origin: Any = PluginOrigin.LOCAL_UNSIGNED,
        key_id: str = "",
        package_sha256: str = "",
        source: Optional[Mapping[str, Any]] = None,
        expected_digest: Optional[str] = None,
    ) -> InstalledEntry:
        """把一个已解包的暂存目录原子落盘为不可变内容并登记。

        重复的插件 ID 返回 ``file_exists``；同一 id/version 已有不同摘要的内容
        视为发布错误并拒绝覆盖。成功后 ``staging_dir`` 已被移动。
        """
        pid = str(plugin_id or "").strip()
        origin_value = _origin_text(origin)
        problems = validate_plugin_id(pid, origin=_origin_enum(origin_value))
        if problems:
            code = ErrorCode.RESERVED_PLUGIN_ID if pid.startswith(RESERVED_ID_PREFIX) else ErrorCode.MANIFEST_INVALID
            raise PluginStoreError(code, "；".join(problems))
        ver = _safe_version_segment(version)
        staging = Path(staging_dir)
        if not staging.is_dir():
            raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"找不到待安装的暂存目录：{staging}")
        if not (staging / "plugin.json").is_file():
            raise PluginStoreError(ErrorCode.MANIFEST_INVALID, "待安装内容缺少 plugin.json。")
        digest = compute_content_digest(staging)
        expected = _valid_digest(expected_digest) if expected_digest else None
        if expected_digest and (expected is None or expected != digest):
            raise PluginStoreError(
                ErrorCode.MANIFEST_INVALID,
                "解包内容摘要与插件包声明不一致，已拒绝安装。",
                details={"expected": str(expected_digest), "actual": digest},
            )
        source_map = dict(source or {})
        with self.lock():
            payload, state = self._read_for_update()
            if pid in state.entries or pid in state.invalid or pid in payload["plugins"]:
                raise PluginStoreError(ErrorCode.FILE_EXISTS, f"插件 {pid} 已安装；如需更换请先卸载。")
            version_dir = self.installed_dir / pid / ver
            if version_dir.is_dir():
                others = [
                    child.name
                    for child in version_dir.iterdir()
                    if child.is_dir() and _valid_digest(child.name) and child.name != digest
                ]
                if others:
                    raise PluginStoreError(
                        ErrorCode.FILE_EXISTS,
                        f"同一插件版本 {ver} 已有不同内容，请提升插件版本后再发布。",
                    )
            target = version_dir / digest
            moved = False
            reused = False
            try:
                if target.exists():
                    reused = True
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staging, target)
                    moved = True
                entry = InstalledEntry(
                    plugin_id=pid,
                    version=ver,
                    digest=digest,
                    path=f"{INSTALLED_DIRNAME}/{pid}/{ver}/{digest}",
                    enabled=bool(enabled),
                    origin=origin_value,
                    key_id=str(key_id or ""),
                    package_sha256=str(package_sha256 or ""),
                    source=source_map,
                    installed_at=_now(),
                )
                payload["plugins"][pid] = entry.to_dict()
                payload["revision"] = int(state.revision or 0) + 1
                self._write_registry(payload)
            except BaseException:
                if moved:
                    shutil.rmtree(target, ignore_errors=True)
                    try:
                        version_dir.rmdir()
                    except OSError:
                        pass
                raise
            finally:
                if reused:
                    shutil.rmtree(staging, ignore_errors=True)
            return entry

    def replace(
        self,
        plugin_id: str,
        version: str,
        staging_dir: str | Path,
        *,
        enabled: Optional[bool] = None,
        origin: Any = PluginOrigin.LOCAL_UNSIGNED,
        key_id: str = "",
        package_sha256: str = "",
        source: Optional[Mapping[str, Any]] = None,
        expected_digest: Optional[str] = None,
    ) -> InstalledEntry:
        """升级已安装插件：保留当前版本为 previous_good，落盘新版本并原子写登记。"""
        pid = str(plugin_id or "").strip()
        origin_value = _origin_text(origin)
        problems = validate_plugin_id(pid, origin=_origin_enum(origin_value))
        if problems:
            code = ErrorCode.RESERVED_PLUGIN_ID if pid.startswith(RESERVED_ID_PREFIX) else ErrorCode.MANIFEST_INVALID
            raise PluginStoreError(code, "；".join(problems))
        ver = _safe_version_segment(version)
        staging = Path(staging_dir)
        if not staging.is_dir():
            raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"找不到待升级的暂存目录：{staging}")
        if not (staging / "plugin.json").is_file():
            raise PluginStoreError(ErrorCode.MANIFEST_INVALID, "待升级内容缺少 plugin.json。")
        digest = compute_content_digest(staging)
        expected = _valid_digest(expected_digest) if expected_digest else None
        if expected_digest and (expected is None or expected != digest):
            raise PluginStoreError(
                ErrorCode.MANIFEST_INVALID,
                "解包内容摘要与插件包声明不一致，已拒绝升级。",
                details={"expected": str(expected_digest), "actual": digest},
            )
        source_map = dict(source or {})
        with self.lock():
            payload, state = self._read_for_update()
            existing = state.entries.get(pid)
            if existing is None:
                if pid in state.invalid:
                    raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            if existing.version == ver:
                if existing.digest != digest:
                    raise PluginStoreError(
                        ErrorCode.FILE_EXISTS,
                        f"同一插件版本 {ver} 已有不同内容，请提升插件版本后再发布。",
                    )
                previous_good = existing.previous_good
                installed_at = existing.installed_at or _now()
            else:
                version_dir = self.installed_dir / pid / ver
                if version_dir.is_dir():
                    others = [
                        child.name
                        for child in version_dir.iterdir()
                        if child.is_dir() and _valid_digest(child.name) and child.name != digest
                    ]
                    if others:
                        raise PluginStoreError(
                            ErrorCode.FILE_EXISTS,
                            f"同一插件版本 {ver} 已有不同内容，请提升插件版本后再发布。",
                        )
                previous_good = _current_ref(existing)
                installed_at = _now()
            target = self.content_dir(pid, ver, digest)
            moved = False
            reused = False
            try:
                if target.exists():
                    reused = True
                else:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staging, target)
                    moved = True
                entry = InstalledEntry(
                    plugin_id=pid,
                    version=ver,
                    digest=digest,
                    path=f"{INSTALLED_DIRNAME}/{pid}/{ver}/{digest}",
                    enabled=(existing.enabled if enabled is None else bool(enabled)),
                    origin=origin_value,
                    key_id=str(key_id or ""),
                    package_sha256=str(package_sha256 or ""),
                    source=source_map,
                    installed_at=installed_at,
                    previous_good=previous_good,
                )
                payload["plugins"][pid] = entry.to_dict()
                payload["revision"] = int(state.revision or 0) + 1
                self._write_registry(payload)
            except BaseException:
                if moved:
                    shutil.rmtree(target, ignore_errors=True)
                    try:
                        target.parent.rmdir()
                    except OSError:
                        pass
                raise
            finally:
                if reused:
                    shutil.rmtree(staging, ignore_errors=True)
            return entry

    def restore_entry(self, entry: InstalledEntry) -> InstalledEntry:
        """把登记记录原子恢复为给定快照（升级/回滚失败时事务性还原用）。"""
        if not isinstance(entry, InstalledEntry):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, "restore_entry 需要 InstalledEntry 快照。")
        pid = entry.plugin_id
        with self.lock():
            payload, state = self._read_for_update()
            if pid not in payload.get("plugins", {}):
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            parsed = _parse_entry(pid, entry.to_dict())
            payload["plugins"][pid] = parsed.to_dict()
            payload["revision"] = int(state.revision or 0) + 1
            self._write_registry(payload)
            return parsed

    def promote_previous(self, plugin_id: str) -> InstalledEntry:
        """把上一可用版本晋升为当前版本并清空备份字段（显式回滚用）。"""
        pid = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(pid):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        with self.lock():
            payload, state = self._read_for_update()
            entry = state.entries.get(pid)
            if entry is None:
                if pid in state.invalid:
                    raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            previous = entry.previous_good
            if not previous:
                raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"插件 {pid} 没有可回滚的上一可用版本。")
            directory = self.root / str(previous["path"])
            if not directory.is_dir():
                raise PluginStoreError(
                    ErrorCode.INPUT_UNAVAILABLE,
                    f"插件 {pid} 的上一可用版本内容目录不存在：{directory}",
                )
            actual = compute_content_digest(directory)
            if actual != str(previous["digest"]):
                raise PluginStoreError(
                    ErrorCode.MANIFEST_INVALID,
                    f"插件 {pid} 的上一可用版本内容摘要与登记不一致，已拒绝回滚。",
                    details={"expected": str(previous["digest"]), "actual": actual},
                )
            restored = InstalledEntry(
                plugin_id=pid,
                version=str(previous["version"]),
                digest=str(previous["digest"]),
                path=str(previous["path"]),
                enabled=entry.enabled,
                origin=str(previous.get("origin") or entry.origin),
                key_id=str(previous.get("key_id") or ""),
                package_sha256=str(previous.get("package_sha256") or ""),
                source=dict(previous.get("source") or {}),
                installed_at=str(previous.get("installed_at") or "") or _now(),
                previous_good=None,
            )
            payload["plugins"][pid] = restored.to_dict()
            payload["revision"] = int(state.revision or 0) + 1
            self._write_registry(payload)
            return restored

    def prune_unreferenced(self, plugin_id: str) -> Tuple[str, ...]:
        """删除某插件不再被当前版本或上一可用版本引用的内容目录。"""
        pid = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(pid):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        removed: List[str] = []
        with self.lock():
            state = self.read_state()
            if state.error:
                raise PluginStoreError(ErrorCode.INVALID_PARAMS, state.error)
            entry = state.entries.get(pid)
            if entry is None:
                return ()
            keep = {entry.path}
            if entry.previous_good:
                keep.add(str(entry.previous_good["path"]))
            plugin_dir = self.installed_dir / pid
            if not plugin_dir.is_dir():
                return ()
            for version_dir in sorted((p for p in plugin_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                for digest_dir in sorted((p for p in version_dir.iterdir() if p.is_dir()), key=lambda p: p.name):
                    relative = digest_dir.relative_to(self.root).as_posix()
                    if relative in keep:
                        continue
                    shutil.rmtree(digest_dir)
                    removed.append(relative)
                try:
                    if version_dir.is_dir() and not any(version_dir.iterdir()):
                        version_dir.rmdir()
                except OSError:
                    pass
            try:
                if plugin_dir.is_dir() and not any(plugin_dir.iterdir()):
                    plugin_dir.rmdir()
            except OSError:
                pass
        return tuple(removed)

    def remove(self, plugin_id: str) -> InstalledEntry:
        """删除已安装插件的内容目录与登记记录（失败时保留登记以便重试）。"""
        pid = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(pid):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        with self.lock():
            payload, state = self._read_for_update()
            entry = state.entries.get(pid)
            if entry is None:
                if pid in state.invalid:
                    raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            directory = self.installed_dir / pid
            if directory.exists():
                shutil.rmtree(directory)
            if directory.exists():
                raise PluginStoreError(ErrorCode.INPUT_UNAVAILABLE, f"插件目录未能完全移除：{directory}")
            payload["plugins"].pop(pid, None)
            payload["revision"] = int(state.revision or 0) + 1
            self._write_registry(payload)
            return entry

    def set_enabled(self, plugin_id: str, enabled: bool) -> InstalledEntry:
        """持久化插件启用意愿；不加载、不卸载任何运行期实例。"""
        pid = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(pid):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        with self.lock():
            payload, state = self._read_for_update()
            entry = state.entries.get(pid)
            if entry is None:
                if pid in state.invalid:
                    raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            raw = payload["plugins"].get(pid)
            if not isinstance(raw, dict):
                raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认。")
            raw["enabled"] = bool(enabled)
            if not enabled:
                # 用户手动停用时清除临时暂停标记，确保依赖恢复时不会擅自重新启用
                raw.pop("suspended_reason", None)
                raw.pop("suspended_by", None)
            payload["revision"] = int(state.revision or 0) + 1
            self._write_registry(payload)
            return _parse_entry(pid, raw)

    def set_suspended(
        self,
        plugin_id: str,
        reason: str,
        *,
        suspended_by: Iterable[str] = (),
    ) -> InstalledEntry:
        """记录或清除依赖联动暂停原因（绝不改写用户的 enabled 启用意愿）。"""
        pid = str(plugin_id or "").strip()
        if not PLUGIN_ID_PATTERN.match(pid):
            raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"非法插件 ID：{plugin_id!r}")
        with self.lock():
            payload, state = self._read_for_update()
            entry = state.entries.get(pid)
            if entry is None:
                if pid in state.invalid:
                    raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认：{state.invalid[pid]}")
                raise PluginStoreError(ErrorCode.PLUGIN_NOT_LOADED, f"未安装插件：{pid}")
            raw = payload["plugins"].get(pid)
            if not isinstance(raw, dict):
                raise PluginStoreError(ErrorCode.INVALID_PARAMS, f"插件 {pid} 的登记记录无法确认。")
            clean_reason = str(reason or "").strip()
            clean_by = sorted({str(item).strip() for item in suspended_by if str(item).strip()})
            if clean_reason:
                raw["suspended_reason"] = clean_reason
                raw["suspended_by"] = clean_by
            else:
                raw.pop("suspended_reason", None)
                raw.pop("suspended_by", None)
            payload["revision"] = int(state.revision or 0) + 1
            self._write_registry(payload)
            return _parse_entry(pid, raw)


__all__ = [
    "INSTALLED_DIRNAME",
    "LOCK_FILENAME",
    "LOCK_TIMEOUT_SECONDS",
    "PluginStore",
    "PluginStoreError",
    "REGISTRY_FILENAME",
    "REGISTRY_VERSION",
    "RootLock",
    "STAGING_DIRNAME",
    "InstalledEntry",
    "RegistryState",
    "compute_content_digest",
]
