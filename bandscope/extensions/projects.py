# -*- coding: utf-8 -*-
"""插件制作工程存储：每个作品一份可编辑源码树。

根目录默认为 `%LOCALAPPDATA%\\BandScope\\plugin-projects`，每个作品占一个
`<plugin_id>` 目录，里面是标准 `plugin.json`、Python 源码、界面资源与说明。
本模块只读清单、文件与本地索引，**不导入任何插件代码**，也不依赖 Qt / VTK。

约定：

- 工程目录始终是当前可编辑的工作树；每次成功创建、导入、写入、删除与恢复都会在
  `.revisions/<plugin_id>/<编号>/` 留下完整快照，便于比较差异与恢复上一版。
- 写入前核对基线摘要：调用方给出文件摘要或工程摘要，匹配才算通过；文件被外部
  改写或另一个窗口同时编辑时抛出 `ProjectError("conflict")` 并附上差异。
- 本地索引 `.index.json` 记录修订、导出/安装历史与已知源码关联；索引损坏时仍可
  按目录与清单发现工程。
- 导入外部文件夹先复制到临时副本，检查清单、入口、路径、链接、大小与依赖，再
  原子提交到制作目录；原目录保持不变，目标已存在时不覆盖也不改动插件 ID。
- 删除工程只删除制作目录中的源码与修订，绝不触碰已安装的扩展副本。
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from bandscope.app_metadata import APP_NAME, APP_VERSION
from bandscope.extensions.api import (
    API_VERSION,
    PluginError,
    PluginManifest,
    normalize_plugin_id,
)
from bandscope.extensions.plugin_manager import (
    FORBIDDEN_LIBRARIES,
    MAX_ARCHIVE_BYTES,
    MAX_ENTRY_COUNT,
)
from bandscope.extensions.plugin_store import RootLock, extension_root as default_extension_root
from bandscope.extensions.trust import SOURCE_LOCAL

#: 本地索引文件名（位于制作根目录，不属于任何作品源码树）。
INDEX_FILENAME = ".index.json"
#: 修订快照目录名。
REVISIONS_DIRNAME = ".revisions"
#: 导出/安装历史侧车文件名（仅在未纳入 ProjectStore 的外部目录里使用）。
BUILD_STATE_FILENAME = ".bandscope-builds.json"
#: 每个工程保留的修订快照上限；最新与最近一次成功修订始终在保留范围内。
MAX_REVISIONS = 50
#: 探索工程与导入时忽略的开发期目录/后缀。
IGNORED_DIR_NAMES = frozenset({"__pycache__", ".git", ".pytest_cache", ".mypy_cache"})
IGNORED_SUFFIXES = (".pyc", ".pyo")

_INVALID_PATH_CHARS = set('<>:"|?*')


def project_root() -> Path:
    """用户级插件制作根目录。"""
    override = os.environ.get("BANDSCOPE_PROJECT_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "plugin-projects"


class ProjectError(PluginError):
    """工程存储的可展示错误；`code` 是稳定错误码。

    错误码：`conflict`（基线冲突 / 导入目标已存在，`kind` 区分）、`not_found`、
    `invalid`、`escape`（路径越界）、`symlink`、`size`、`self_copy`、
    `binary`。
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        kind: str = "",
        differences: Sequence["FileChange"] = (),
        plugin_id: str = "",
        existing: Optional["ProjectInfo"] = None,
    ):
        super().__init__(message or code)
        self.code = str(code)
        self.message = str(message or code)
        self.kind = str(kind)
        self.differences: Tuple["FileChange", ...] = tuple(differences)
        self.plugin_id = str(plugin_id or "")
        self.existing = existing

    @property
    def diff(self) -> str:
        """冲突差异的统一文本（逐文件 unified diff 拼接）。"""
        return "\n".join(change.diff for change in self.differences if change.diff)


@dataclass(frozen=True)
class ProjectInfo:
    """一个作品的摘要；`path` 始终是当前制作目录里的工作树位置。"""

    plugin_id: str
    name: str
    description: str
    version: str
    path: Path
    modified_at: float
    digest: str
    complete: bool
    installed_version: str = ""
    error: str = ""
    manifest: Optional[PluginManifest] = None

    @property
    def modified_time(self) -> float:
        return self.modified_at


@dataclass(frozen=True)
class ProjectCheck:
    """静态检查结论（不导入插件代码）。"""

    ok: bool
    errors: Tuple[str, ...] = ()
    warnings: Tuple[str, ...] = ()
    manifest: Optional[PluginManifest] = None
    digest: str = ""
    complete: bool = False

    def __bool__(self) -> bool:
        return self.ok

    @property
    def reason(self) -> str:
        return "；".join(self.errors)


@dataclass(frozen=True)
class RevisionInfo:
    plugin_id: str
    revision: int
    digest: str
    created_at: float
    summary: str = ""
    ok: bool = True


@dataclass(frozen=True)
class WriteResult:
    plugin_id: str
    path: str
    file_digest: str
    project_digest: str
    revision: int
    info: ProjectInfo


@dataclass(frozen=True)
class FileChange:
    """一次差异里的单个文件变化。"""

    path: str
    kind: str
    base_digest: str = ""
    digest: str = ""
    diff: str = ""


@dataclass(frozen=True)
class ProjectDiff:
    plugin_id: str
    base: str
    target: str
    base_digest: str
    target_digest: str
    changes: Tuple[FileChange, ...] = ()

    @property
    def identical(self) -> bool:
        return not self.changes

    @property
    def unified(self) -> str:
        return "\n".join(change.diff for change in self.changes if change.diff)


# ---------------------------------------------------------------------------
# 路径、文件树与摘要工具
# ---------------------------------------------------------------------------


def _project_id(value) -> str:
    try:
        return normalize_plugin_id(str(value))
    except PluginError as exc:
        raise ProjectError("invalid", str(exc)) from exc


def validate_relative_path(relative_path) -> str:
    """校验并规整工程内的相对路径；拒绝绝对路径、盘符与 `..` 越界。"""
    text = str(relative_path or "").replace("\\", "/").strip()
    if not text:
        raise ProjectError("escape", "文件路径不能为空。")
    if text.startswith("/") or (len(text) >= 2 and text[1] == ":"):
        raise ProjectError("escape", f"不允许绝对路径：{relative_path}")
    parts = text.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ProjectError("escape", f"路径不能包含空段、. 或 ..：{relative_path}")
    for part in parts:
        if any(char in _INVALID_PATH_CHARS or ord(char) < 32 for char in part):
            raise ProjectError("escape", f"路径含有非法字符：{relative_path}")
        if part.endswith((" ", ".")):
            raise ProjectError("escape", f"路径不能以空格或点结尾：{relative_path}")
        if part in IGNORED_DIR_NAMES or part.lower().endswith(IGNORED_SUFFIXES):
            raise ProjectError("invalid", f"不能操作缓存或版本库路径：{relative_path}")
        if part == BUILD_STATE_FILENAME:
            raise ProjectError("invalid", "不能操作保留的构建记录文件。")
    return "/".join(parts)


def files_digest(files: Mapping[str, bytes]) -> str:
    """按规范相对路径、长度与字节计算内容摘要（与安装内容摘要同一算法）。"""
    digest = hashlib.sha256()
    for name in sorted(files):
        data = files[name]
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(data)).encode("ascii"))
        digest.update(b"\0")
        digest.update(data)
        digest.update(b"\0")
    return digest.hexdigest()


def file_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _ignored_name(name: str) -> bool:
    return (
        name in IGNORED_DIR_NAMES
        or name.lower().endswith(IGNORED_SUFFIXES)
        or name == BUILD_STATE_FILENAME
    )


def _is_symlink_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
        return bool(getattr(path, "is_junction", lambda: False)())
    except OSError:
        return False


def _read_tree(root: Path, *, enforce_limits: bool = True) -> Dict[str, bytes]:
    """读取工程工作树为 `相对路径 -> 字节`；拒绝链接、联接点与非常规文件。"""
    root = Path(root)
    files: Dict[str, bytes] = {}
    total = 0
    pending = [root]
    while pending:
        directory = pending.pop()
        try:
            entries = list(directory.iterdir())
        except OSError as exc:
            raise ProjectError("invalid", f"无法读取目录 {directory.name}：{exc}") from exc
        for path in entries:
            if _ignored_name(path.name):
                continue
            if _is_symlink_or_junction(path):
                raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{path.name}")
            if path.is_dir():
                pending.append(path)
                continue
            if not path.is_file():
                raise ProjectError("invalid", f"无法读取非常规文件：{path.name}")
            relative = path.relative_to(root).as_posix()
            try:
                size = path.stat().st_size
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件信息：{relative}") from exc
            if enforce_limits and (
                len(files) >= MAX_ENTRY_COUNT or total + size > MAX_ARCHIVE_BYTES
            ):
                raise ProjectError("size", "工程超过插件包的文件数或大小限制。")
            try:
                data = path.read_bytes()
            except OSError as exc:
                raise ProjectError("invalid", f"无法读取文件 {relative}：{exc}") from exc
            files[relative] = data
            total += len(data)
            if enforce_limits and total > MAX_ARCHIVE_BYTES:
                raise ProjectError("size", "工程超过插件包的大小限制。")
    return files


def _write_tree(directory: Path, files: Mapping[str, bytes]) -> None:
    directory = Path(directory)
    if directory.exists():
        shutil.rmtree(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for relative in sorted(files):
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(files[relative])


def _write_file_atomic(path: Path, data: bytes) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _latest_mtime(root: Path) -> float:
    latest = 0.0
    for current, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if not _ignored_name(name)]
        for name in filenames:
            if _ignored_name(name):
                continue
            try:
                latest = max(latest, (Path(current) / name).stat().st_mtime)
            except OSError:
                continue
    return latest


def _text_diff(path: str, base: bytes, current: bytes, *, base_label="a", target_label="b") -> str:
    if base == current:
        return ""
    try:
        base_text = base.decode("utf-8")
        current_text = current.decode("utf-8")
    except UnicodeDecodeError:
        return f"二进制文件不同：{path}\n"
    lines = difflib.unified_diff(
        base_text.splitlines(),
        current_text.splitlines(),
        fromfile=f"{base_label}/{path}",
        tofile=f"{target_label}/{path}",
        lineterm="",
    )
    return "\n".join(lines) + ("\n" if lines else "")


def _diff_maps(
    base_files: Mapping[str, bytes],
    target_files: Mapping[str, bytes],
    *,
    base_label="a",
    target_label="b",
) -> Tuple[FileChange, ...]:
    changes: List[FileChange] = []
    for path in sorted(set(base_files) | set(target_files)):
        before = base_files.get(path)
        after = target_files.get(path)
        if before == after:
            continue
        if before is None:
            changes.append(
                FileChange(
                    path=path,
                    kind="added",
                    digest=file_sha256(after or b""),
                    diff=_text_diff(path, b"", after or b"", base_label=base_label, target_label=target_label),
                )
            )
        elif after is None:
            changes.append(
                FileChange(
                    path=path,
                    kind="removed",
                    base_digest=file_sha256(before or b""),
                    diff=_text_diff(path, before or b"", b"", base_label=base_label, target_label=target_label),
                )
            )
        else:
            changes.append(
                FileChange(
                    path=path,
                    kind="modified",
                    base_digest=file_sha256(before),
                    digest=file_sha256(after),
                    diff=_text_diff(path, before, after, base_label=base_label, target_label=target_label),
                )
            )
    return tuple(changes)


def _default_manifest(
    plugin_id: str,
    *,
    name: Optional[str] = None,
    description: Optional[str] = None,
    version: Optional[str] = None,
    app_version: str = APP_VERSION,
) -> dict:
    return {
        "id": plugin_id,
        "name": str(name or plugin_id),
        "description": str(description or ""),
        "version": str(version or "1.0.0"),
        "api_version": API_VERSION,
        "requires_app": app_version,
        "entry_point": "entry:Plugin",
        "capabilities": ["opacity_multiplier"],
    }


def _manifest_text(payload: Mapping) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _skeleton_entry(entry_object: str) -> str:
    name = entry_object if str(entry_object).isidentifier() else "Plugin"
    return (
        "from bandscope.extensions.api import Plugin\n"
        "\n"
        "\n"
        f"class {name}(Plugin):\n"
        "    def create_panel(self, host):\n"
        "        return None\n"
    )


class ProjectStore:
    """插件制作工程仓库。所有公开方法都不导入插件 Python 代码。"""

    def __init__(self, root=None, *, extension_root=None, app_version=None):
        self.root = Path(root) if root is not None else project_root()
        self.extension_root = (
            Path(extension_root) if extension_root is not None else default_extension_root()
        )
        self.app_version = str(app_version or APP_VERSION)

    # ------------------------------------------------------------------ 索引
    @property
    def index_path(self) -> Path:
        return self.root / INDEX_FILENAME

    def _read_index(self) -> dict:
        path = self.index_path
        if not path.is_file():
            return {"version": 1, "projects": {}}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"version": 1, "projects": {}}
        if not isinstance(payload, dict) or not isinstance(payload.get("projects"), dict):
            return {"version": 1, "projects": {}}
        payload.setdefault("version", 1)
        return payload

    def _write_index(self, payload: dict) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        data = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        _write_file_atomic(self.index_path, data)

    def _entry(self, payload: dict, plugin_id: str, *, create: bool = False) -> Optional[dict]:
        projects = payload.setdefault("projects", {})
        entry = projects.get(plugin_id)
        if not isinstance(entry, dict):
            if not create:
                return None
            entry = {"created_at": time.time(), "modified_at": 0.0, "revisions": []}
            projects[plugin_id] = entry
        entry.setdefault("revisions", [])
        entry.setdefault("exports", {})
        entry.setdefault("installs", {})
        entry.setdefault("installed", None)
        return entry

    def _revision_dir(self, plugin_id: str, revision: int) -> Path:
        return self.root / REVISIONS_DIRNAME / plugin_id / f"{int(revision):06d}"

    def _load_snapshot(self, plugin_id: str, revision: int) -> Dict[str, bytes]:
        directory = self._revision_dir(plugin_id, revision)
        if not directory.is_dir():
            raise ProjectError("not_found", f"找不到修订 {revision} 的快照。")
        return _read_tree(directory, enforce_limits=False)

    def _snapshot_locked(
        self, plugin_id: str, root: Path, *, summary: str, ok: bool
    ) -> dict:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id, create=True)
        revisions = entry.setdefault("revisions", [])
        revisions = [item for item in revisions if isinstance(item, dict)]
        next_revision = max([int(item.get("revision") or 0) for item in revisions] or [0]) + 1
        files = _read_tree(root, enforce_limits=False)
        digest = files_digest(files)
        revision_dir = self._revision_dir(plugin_id, next_revision)
        if revision_dir.exists():
            shutil.rmtree(revision_dir)
        _write_tree(revision_dir, files)
        stamp = time.time()
        record = {
            "revision": next_revision,
            "digest": digest,
            "created_at": stamp,
            "summary": str(summary or ""),
            "ok": bool(ok),
        }
        revisions.append(record)
        while len(revisions) > MAX_REVISIONS:
            removed = revisions.pop(0)
            try:
                shutil.rmtree(
                    self._revision_dir(plugin_id, int(removed.get("revision") or 0)),
                    ignore_errors=True,
                )
            except (TypeError, ValueError):
                pass
        entry["revisions"] = revisions
        entry["modified_at"] = stamp
        if ok:
            entry["last_good_revision"] = next_revision
        self._write_index(payload)
        return record

    def _ensure_indexed_locked(self, plugin_id: str, root: Path) -> dict:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id)
        if entry is not None:
            revisions = [item for item in entry.get("revisions", []) if isinstance(item, dict)]
            if revisions:
                latest = revisions[-1]
                if self._revision_dir(plugin_id, int(latest.get("revision") or 0)).is_dir():
                    return entry
        check = self._check_dir(plugin_id, root)
        self._snapshot_locked(plugin_id, root, summary="initial", ok=check.ok)
        return self._entry(self._read_index(), plugin_id) or {}

    # ------------------------------------------------------------------ 注册表只读查询
    def _installed_versions(self) -> Dict[str, str]:
        try:
            from bandscope.extensions.plugin_store import PluginStore

            state = PluginStore(self.extension_root).read_state()
        except Exception:
            return {}
        if state.error:
            return {}
        versions: Dict[str, str] = {}
        for plugin_id, entry in state.entries.items():
            if entry.valid and entry.desired is not None and entry.desired.version:
                versions[plugin_id] = entry.desired.version
        return versions

    # ------------------------------------------------------------------ 发现与读取
    def _manifest_for(self, root: Path, plugin_id: str) -> Tuple[Optional[PluginManifest], str]:
        manifest_path = root / "plugin.json"
        if not manifest_path.is_file():
            return None, "缺少 plugin.json"
        try:
            payload = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return None, f"plugin.json 无法解析：{exc}"
        if not isinstance(payload, dict):
            return None, "plugin.json 顶层必须是对象。"
        try:
            manifest = PluginManifest.from_mapping(payload)
        except PluginError as exc:
            return None, f"plugin.json 无效：{exc}"
        if manifest.plugin_id != plugin_id:
            return manifest, f"清单 id「{manifest.plugin_id}」与工程目录「{plugin_id}」不一致。"
        entry_rel = manifest.entry_module.replace(".", "/") + ".py"
        if not (root / entry_rel).is_file():
            return manifest, f"缺少入口模块：{entry_rel}"
        return manifest, ""

    def _info_for(
        self,
        plugin_id: str,
        root: Path,
        index_entry: Optional[dict],
        installed_versions: Mapping[str, str],
    ) -> ProjectInfo:
        manifest, error = self._manifest_for(root, plugin_id)
        complete = manifest is not None and not error
        digest = ""
        try:
            digest = files_digest(_read_tree(root, enforce_limits=False))
        except ProjectError as exc:
            if not error:
                error = str(exc)
            complete = False
        modified = _latest_mtime(root)
        if index_entry is not None:
            try:
                modified = max(modified, float(index_entry.get("modified_at") or 0.0))
            except (TypeError, ValueError):
                pass
        return ProjectInfo(
            plugin_id=plugin_id,
            name=manifest.name if manifest is not None else plugin_id,
            description=manifest.description if manifest is not None else "",
            version=manifest.version if manifest is not None else "",
            path=root,
            modified_at=modified,
            digest=digest,
            complete=complete,
            installed_version=str(installed_versions.get(plugin_id, "")),
            error=error,
            manifest=manifest,
        )

    def _discover_ids(self) -> List[str]:
        if not self.root.is_dir():
            return []
        payload = self._read_index()
        indexed = payload.get("projects") or {}
        ids: List[str] = []
        try:
            children = sorted(self.root.iterdir(), key=lambda item: item.name)
        except OSError:
            return []
        for child in children:
            if child.name.startswith(".") or not child.is_dir():
                continue
            try:
                plugin_id = normalize_plugin_id(child.name)
            except PluginError:
                continue
            if plugin_id not in ids:
                ids.append(plugin_id)
        # 索引里有记录但目录被外部删除的工程不再列出；不自动清理索引，避免与读取竞争。
        return [pid for pid in ids if (self.root / pid).is_dir()]

    def list(self) -> List[ProjectInfo]:
        """列出全部工程（含不完整、可恢复编辑的工程），按最近修改倒序。"""
        payload = self._read_index()
        indexed = payload.get("projects") or {}
        installed = self._installed_versions()
        infos: List[ProjectInfo] = []
        for plugin_id in self._discover_ids():
            root = self.root / plugin_id
            entry = indexed.get(plugin_id) if isinstance(indexed, dict) else None
            infos.append(
                self._info_for(plugin_id, root, entry if isinstance(entry, dict) else None, installed)
            )
        infos.sort(key=lambda info: (-info.modified_at, info.plugin_id))
        return infos

    def find(self, query: str) -> List[ProjectInfo]:
        """按名称或插件 ID 查找工程；返回所有匹配项（0/1/多项交给调用方处理）。"""
        text = str(query or "").strip().casefold()
        if not text:
            return []
        matches = []
        for info in self.list():
            haystacks = (info.plugin_id.casefold(), info.name.casefold())
            if not any(text in value for value in haystacks):
                continue
            if text in haystacks:
                rank = 0
            elif any(value.startswith(text) for value in haystacks):
                rank = 1
            else:
                rank = 2
            matches.append((rank, -info.modified_at, info))
        matches.sort(key=lambda item: (item[0], item[1], item[2].plugin_id))
        return [info for _rank, _modified, info in matches]

    def get(self, plugin_id: str) -> ProjectInfo:
        pid = _project_id(plugin_id)
        root = self.root / pid
        if not root.is_dir():
            raise ProjectError("not_found", f"找不到插件工程「{pid}」。")
        entry = self._entry(self._read_index(), pid)
        installed = self._installed_versions()
        return self._info_for(pid, root, entry, installed)

    def _resolve_existing_file(self, root: Path, relative: str) -> Path:
        current = root
        for part in relative.split("/"):
            current = current / part
            if _is_symlink_or_junction(current):
                raise ProjectError("symlink", f"工程不能包含符号链接或联接点：{relative}")
        target = root / relative
        try:
            inside = target.resolve().is_relative_to(root.resolve())
        except OSError as exc:
            raise ProjectError("invalid", f"无法解析路径：{relative}") from exc
        if not inside:
            raise ProjectError("escape", f"路径越出工程目录：{relative}")
        return target

    def read_bytes(self, plugin_id: str, relative_path: str) -> bytes:
        pid = _project_id(plugin_id)
        relative = validate_relative_path(relative_path)
        info = self.get(pid)
        target = self._resolve_existing_file(info.path, relative)
        if not target.is_file():
            raise ProjectError("not_found", f"找不到文件：{relative}")
        try:
            return target.read_bytes()
        except OSError as exc:
            raise ProjectError("invalid", f"无法读取文件 {relative}：{exc}") from exc

    def read(self, plugin_id: str, relative_path: str) -> str:
        data = self.read_bytes(plugin_id, relative_path)
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ProjectError("binary", f"文件不是 UTF-8 文本：{relative_path}") from exc

    def read_files(self, plugin_id: str) -> Dict[str, bytes]:
        """读取当前工作树的全部文件（不含缓存与构建记录）。"""
        info = self.get(plugin_id)
        return _read_tree(info.path, enforce_limits=False)

    def digest(self, plugin_id: str, relative_path: Optional[str] = None) -> str:
        """文件 SHA-256（给出相对路径）或整个工程的内容摘要。"""
        pid = _project_id(plugin_id)
        if relative_path is None:
            return files_digest(self.read_files(pid))
        relative = validate_relative_path(relative_path)
        data = self.read_bytes(pid, relative)
        return file_sha256(data)

    # ------------------------------------------------------------------ 创建
    def create(
        self,
        plugin_id: str,
        *,
        manifest: Optional[Mapping] = None,
        files: Optional[Mapping[str, object]] = None,
        name: Optional[str] = None,
        description: Optional[str] = None,
        version: Optional[str] = None,
    ) -> ProjectInfo:
        """新建标准插件工程；自动写入清单、入口与 README 并保存首个修订。"""
        pid = _project_id(plugin_id)
        raw_files: Dict[str, object] = {}
        for key, value in dict(files or {}).items():
            relative = validate_relative_path(key)
            raw_files[relative] = value
        payload: Optional[dict] = None
        if manifest is not None:
            if not isinstance(manifest, Mapping):
                raise ProjectError("invalid", "manifest 必须是映射。")
            payload = dict(manifest)
            if "id" in payload and payload.get("id"):
                declared = str(payload["id"]).strip().lower()
                if declared != pid:
                    raise ProjectError(
                        "invalid",
                        f"清单 id「{payload['id']}」与新建工程 id「{pid}」不一致；不会改写插件 ID。",
                    )
            else:
                payload["id"] = pid
            if name is not None:
                payload["name"] = str(name)
            if description is not None:
                payload["description"] = str(description)
            if version is not None:
                payload["version"] = str(version)
        elif "plugin.json" in raw_files:
            raw = raw_files["plugin.json"]
            text = raw.decode("utf-8-sig") if isinstance(raw, (bytes, bytearray)) else str(raw)
            try:
                loaded = json.loads(text)
            except ValueError as exc:
                raise ProjectError("invalid", f"plugin.json 不是有效的 JSON：{exc}") from exc
            if not isinstance(loaded, dict):
                raise ProjectError("invalid", "plugin.json 顶层必须是对象。")
            payload = loaded
            if str(payload.get("id") or "").strip().lower() != pid:
                raise ProjectError(
                    "invalid",
                    f"plugin.json 的 id「{payload.get('id')}」必须等于工程 id「{pid}」。",
                )
        else:
            payload = _default_manifest(
                pid,
                name=name,
                description=description,
                version=version,
                app_version=self.app_version,
            )

        try:
            parsed = PluginManifest.from_mapping(payload)
        except PluginError as exc:
            raise ProjectError("invalid", f"插件清单无效：{exc}") from exc
        if parsed.plugin_id != pid:
            raise ProjectError(
                "invalid",
                f"清单 id「{parsed.plugin_id}」与新建工程 id「{pid}」不一致；不会改写插件 ID。",
            )
        entry_rel = parsed.entry_module.replace(".", "/") + ".py"
        encoded: Dict[str, bytes] = {}
        for relative, value in raw_files.items():
            if relative == "plugin.json":
                continue
            if isinstance(value, (bytes, bytearray)):
                encoded[relative] = bytes(value)
            else:
                encoded[relative] = str(value).encode("utf-8")
        encoded["plugin.json"] = _manifest_text(payload)
        if entry_rel not in encoded:
            encoded[entry_rel] = _skeleton_entry(parsed.entry_object).encode("utf-8")
        if "README.md" not in encoded:
            readme = f"# {parsed.name}\n\n"
            if parsed.description:
                readme += f"{parsed.description}\n"
            encoded["README.md"] = readme.encode("utf-8")
        total = sum(len(item) for item in encoded.values())
        if len(encoded) > MAX_ENTRY_COUNT or total > MAX_ARCHIVE_BYTES:
            raise ProjectError("size", "工程超过插件包的文件数或大小限制。")

        with RootLock(self.root):
            target = self.root / pid
            if target.exists():
                existing = None
                try:
                    existing = self.get(pid)
                except ProjectError:
                    pass
                raise ProjectError(
                    "conflict",
                    f"工程「{pid}」已存在；不会覆盖已有内容。",
                    kind="exists",
                    plugin_id=pid,
                    existing=existing,
                )
            temporary = self.root / f".tmp-create-{uuid.uuid4().hex}"
            try:
                _write_tree(temporary, encoded)
                temporary_check = self._check_dir(pid, temporary)
                os.replace(temporary, target)
            except BaseException:
                shutil.rmtree(temporary, ignore_errors=True)
                raise
            self._snapshot_locked(pid, target, summary="create", ok=temporary_check.ok)
            return self.get(pid)

    # ------------------------------------------------------------------ 写入 / 删除
    def _conflict_differences(
        self,
        plugin_id: str,
        relative: str,
        baseline,
        current_bytes: Optional[bytes],
        current_digest: str,
    ) -> Tuple[FileChange, ...]:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id)
        revisions = [item for item in (entry or {}).get("revisions", []) if isinstance(item, dict)]
        base_bytes: Optional[bytes] = None
        base_found = False
        base_digest = str(baseline or "")
        if baseline == "":
            base_found = True
            base_bytes = None
        elif revisions:
            # 先按工程摘要找修订，再按文件摘要找内容。
            for revision in reversed(revisions):
                if str(revision.get("digest") or "") == base_digest:
                    try:
                        snapshot = self._load_snapshot(plugin_id, int(revision.get("revision") or 0))
                    except ProjectError:
                        break
                    base_bytes = snapshot.get(relative)
                    base_found = True
                    break
            if not base_found:
                for revision in reversed(revisions):
                    try:
                        snapshot = self._load_snapshot(plugin_id, int(revision.get("revision") or 0))
                    except ProjectError:
                        continue
                    candidate = snapshot.get(relative)
                    if candidate is not None and file_sha256(candidate) == base_digest:
                        base_bytes = candidate
                        base_found = True
                        break
        before = base_bytes if base_found and base_bytes is not None else b""
        after = current_bytes if current_bytes is not None else b""
        if not base_found and current_bytes is not None:
            header = (
                f"基线摘要 {base_digest or '（空）'} 与当前文件不一致"
                f"（当前 {current_digest}）。\n"
            )
            diff = header + _text_diff(relative, b"", after)
        else:
            diff = _text_diff(relative, before, after)
        if current_bytes is None:
            kind = "removed"
        elif base_found and base_bytes is None:
            kind = "added"
        else:
            kind = "modified"
        return (
            FileChange(
                path=relative,
                kind=kind,
                base_digest=base_digest,
                digest=current_digest,
                diff=diff,
            ),
        )

    def _latest_snapshot_file(self, plugin_id: str, relative: str) -> Optional[bytes]:
        payload = self._read_index()
        entry = self._entry(payload, plugin_id)
        revisions = [item for item in (entry or {}).get("revisions", []) if isinstance(item, dict)]
        if not revisions:
            return None
        latest = revisions[-1]
        try:
            directory = self._revision_dir(plugin_id, int(latest.get("revision") or 0))
        except (TypeError, ValueError):
            return None
        target = directory / relative
        if target.is_file():
            try:
                return target.read_bytes()
            except OSError:
                return None
        return None

    def _baseline_conflict(
        self,
        plugin_id: str,
        relative: str,
        root: Path,
        target: Path,
        baseline,
    ) -> Tuple[bool, Optional[bytes], str]:
        current_exists = target.is_file()
        current_bytes = target.read_bytes() if current_exists else None
        current_file_digest = file_sha256(current_bytes) if current_bytes is not None else ""
        if baseline is None:
            expected = self._latest_snapshot_file(plugin_id, relative)
            expected_digest = file_sha256(expected) if expected is not None else ""
            conflict = current_file_digest != expected_digest
            return conflict, current_bytes, current_file_digest
        if baseline == "":
            conflict = current_exists
            return conflict, current_bytes, current_file_digest
        try:
            current_project_digest = files_digest(_read_tree(root, enforce_limits=False))
        except ProjectError:
            current_project_digest = ""
        text = str(baseline).strip().lower()
        conflict = text not in (current_file_digest, current_project_digest)
        return conflict, current_bytes, current_file_digest

    def write(
        self,
        plugin_id: str,
        relative_path: str,
        content,
        *,
        baseline: Optional[str] = None,
    ) -> WriteResult:
        """写入工程内文件；基线摘要不匹配时抛出 `ProjectError("conflict")` 并附差异。

        `baseline` 可以是文件摘要（`digest(id, path)`）或整个工程摘要
        （`digest(id)` / `ProjectInfo.digest`）；空串表示目标文件原本不存在；
        `None` 表示以最近一次修订快照中的该文件为基线（仍能发现外部改动）。
        """
        pid = _project_id(plugin_id)
        relative = validate_relative_path(relative_path)
        if isinstance(content, (bytes, bytearray)):
            data = bytes(content)
        else:
            data = str(content).encode("utf-8")
        with RootLock(self.root):
            info = self.get(pid)
            self._ensure_indexed_locked(pid, info.path)
            target = self._resolve_existing_file(info.path, relative)
            if target.is_dir():
                raise ProjectError("invalid", f"目标是目录，不能作为文件写入：{relative}")
            conflict, current_bytes, current_digest = self._baseline_conflict(
                pid,
                relative,
                info.path,
                target,
                baseline,
            )
            if conflict:
                differences = self._conflict_differences(
                    pid, relative, baseline, current_bytes, current_digest
                )
                raise ProjectError(
                    "conflict",
                    f"文件已在外部被修改，基线摘要不匹配：{relative}",
                    kind="baseline",
                    differences=differences,
                    plugin_id=pid,
                )
            try:
                _write_file_atomic(target, data)
            except OSError as exc:
                raise ProjectError("invalid", f"无法写入文件 {relative}：{exc}") from exc
            check = self._check_dir(pid, info.path)
            record = self._snapshot_locked(pid, info.path, summary=f"write {relative}", ok=check.ok)
            return WriteResult(
                plugin_id=pid,
                path=relative,
                file_digest=file_sha256(data),
                project_digest=record["digest"],
                revision=int(record["revision"]),
                info=self.get(pid),
            )

    def delete_file(
        self,
        plugin_id: str,
        relative_path: str,
        *,
        baseline: Optional[str] = None,
    ) -> WriteResult:
        """删除工程内一个文件；同样核对基线摘要并保留上一修订。"""
        pid = _project_id(plugin_id)
        relative = validate_relative_path(relative_path)
        with RootLock(self.root):
            info = self.get(pid)
            self._ensure_indexed_locked(pid, info.path)
            target = self._resolve_existing_file(info.path, relative)
            if not target.is_file():
                raise ProjectError("not_found", f"找不到文件：{relative}")
            conflict, current_bytes, current_digest = self._baseline_conflict(
                pid,
                relative,
                info.path,
                target,
                baseline,
            )
            if conflict:
                differences = self._conflict_differences(
                    pid, relative, baseline, current_bytes, current_digest
                )
                raise ProjectError(
                    "conflict",
                    f"文件已在外部被修改，基线摘要不匹配：{relative}",
                    kind="baseline",
                    differences=differences,
                    plugin_id=pid,
                )
            try:
                target.unlink()
                parent = target.parent
                while parent != info.path and parent.is_dir() and not any(parent.iterdir()):
                    parent.rmdir()
                    parent = parent.parent
            except OSError as exc:
                raise ProjectError("invalid", f"无法删除文件 {relative}：{exc}") from exc
            check = self._check_dir(pid, info.path)
            record = self._snapshot_locked(pid, info.path, summary=f"delete {relative}", ok=check.ok)
            return WriteResult(
                plugin_id=pid,
                path=relative,
                file_digest="",
                project_digest=record["digest"],
                revision=int(record["revision"]),
                info=self.get(pid),
            )

    # ------------------------------------------------------------------ 检查
    def _check_dir(self, plugin_id: str, root: Path) -> ProjectCheck:
        errors: List[str] = []
        warnings: List[str] = []
        files: Dict[str, bytes] = {}
        try:
            files = _read_tree(root, enforce_limits=False)
        except ProjectError as exc:
            errors.append(str(exc))
        total = sum(len(item) for item in files.values())
        if len(files) > MAX_ENTRY_COUNT:
            errors.append(f"工程文件过多（最多 {MAX_ENTRY_COUNT} 个）。")
        if total > MAX_ARCHIVE_BYTES:
            errors.append("工程超过插件包的大小限制。")
        manifest: Optional[PluginManifest] = None
        raw_manifest = files.get("plugin.json")
        if raw_manifest is None:
            if not any("plugin.json" in item for item in errors):
                errors.append("缺少 plugin.json。")
        else:
            try:
                payload = json.loads(raw_manifest.decode("utf-8-sig"))
            except (UnicodeDecodeError, ValueError) as exc:
                errors.append(f"plugin.json 无法解析：{exc}")
                payload = None
            if payload is not None:
                if not isinstance(payload, dict):
                    errors.append("plugin.json 顶层必须是对象。")
                else:
                    try:
                        manifest = PluginManifest.from_mapping(payload)
                    except PluginError as exc:
                        errors.append(f"plugin.json 无效：{exc}")
        if manifest is not None:
            if manifest.plugin_id != plugin_id:
                errors.append(
                    f"清单 id「{manifest.plugin_id}」与工程目录「{plugin_id}」不一致。"
                )
            if not str(manifest.entry_object).isidentifier():
                errors.append(f"入口对象不是有效标识符：{manifest.entry_object}")
            entry_rel = manifest.entry_module.replace(".", "/") + ".py"
            if entry_rel not in files:
                errors.append(f"找不到有效的插件入口文件：{entry_rel}")
            for relative in sorted(files):
                if not relative.endswith(".py"):
                    continue
                try:
                    compile(files[relative], relative, "exec", dont_inherit=True)
                except (SyntaxError, ValueError) as exc:
                    line = getattr(exc, "lineno", "") or ""
                    errors.append(
                        f"{relative} 语法检查失败：第 {line} 行 {getattr(exc, 'msg', str(exc))}"
                    )
            try:
                manifest.check_compatibility(self.app_version)
            except PluginError as exc:
                errors.append(str(exc))
            top_level_names = {name.split("/")[0] for name in files}
            for owner in top_level_names:
                stem = owner.split(".")[0]
                if stem in FORBIDDEN_LIBRARIES:
                    errors.append(f"工程不应自带主程序已提供的依赖：{owner}")
        digest = files_digest(files) if files else ""
        complete = bool(manifest is not None and not any(
            "plugin.json" in item or "入口" in item or "不一致" in item for item in errors
        ))
        return ProjectCheck(
            ok=not errors,
            errors=tuple(errors),
            warnings=tuple(warnings),
            manifest=manifest,
            digest=digest,
            complete=complete,
        )

    def check(self, plugin_id: str) -> ProjectCheck:
        """静态检查清单、入口、路径、链接、大小、依赖与兼容性；不导入 Python。"""
        pid = _project_id(plugin_id)
        info = self.get(pid)
        return self._check_dir(pid, info.path)

    # ------------------------------------------------------------------ 修订、差异、恢复
    def revisions(self, plugin_id: str) -> List[RevisionInfo]:
        pid = _project_id(plugin_id)
        self.get(pid)
        payload = self._read_index()
        entry = self._entry(payload, pid)
        if entry is None:
            return []
        result = []
        for item in entry.get("revisions", []):
            if not isinstance(item, dict):
                continue
            try:
                revision = int(item.get("revision") or 0)
            except (TypeError, ValueError):
                continue
            result.append(
                RevisionInfo(
                    plugin_id=pid,
                    revision=revision,
                    digest=str(item.get("digest") or ""),
                    created_at=float(item.get("created_at") or 0.0),
                    summary=str(item.get("summary") or ""),
                    ok=bool(item.get("ok", True)),
                )
            )
        result.sort(key=lambda info: info.revision)
        return result

    def _lookup_revision(self, plugin_id: str, revision) -> RevisionInfo:
        revisions = self.revisions(plugin_id)
        if not revisions:
            raise ProjectError("not_found", "该工程还没有修订记录。")
        if isinstance(revision, int) or (
            isinstance(revision, str) and revision.strip().isdigit()
        ):
            number = int(revision)
            for item in revisions:
                if item.revision == number:
                    return item
            raise ProjectError("not_found", f"找不到修订 {number}。")
        text = str(revision or "").strip()
        for item in revisions:
            if item.digest == text or item.summary == text:
                return item
        raise ProjectError("not_found", f"找不到修订：{revision}")

    def _diff_side(
        self, plugin_id: str, spec, revisions: Sequence[RevisionInfo]
    ) -> Tuple[str, Dict[str, bytes]]:
        info = self.get(plugin_id)
        if spec is None or spec == "working":
            files = _read_tree(info.path, enforce_limits=False)
            return "working", files
        if spec == "latest":
            if not revisions:
                return "empty", {}
            item = revisions[-1]
            return f"revision {item.revision}", self._load_snapshot(plugin_id, item.revision)
        if spec == "previous":
            if len(revisions) >= 2:
                item = revisions[-2]
                return f"revision {item.revision}", self._load_snapshot(plugin_id, item.revision)
            return "empty", {}
        item = self._lookup_revision(plugin_id, spec)
        return f"revision {item.revision}", self._load_snapshot(plugin_id, item.revision)

    def diff(self, plugin_id: str, base="previous", target="working") -> ProjectDiff:
        """比较两个修订/工作树；默认比较上一修订与当前工作树。"""
        pid = _project_id(plugin_id)
        revisions = self.revisions(pid)
        base_label, base_files = self._diff_side(pid, base, revisions)
        target_label, target_files = self._diff_side(pid, target, revisions)
        changes = _diff_maps(base_files, target_files, base_label=base_label, target_label=target_label)
        return ProjectDiff(
            plugin_id=pid,
            base=base_label,
            target=target_label,
            base_digest=files_digest(base_files),
            target_digest=files_digest(target_files),
            changes=changes,
        )

    def restore(self, plugin_id: str, revision=None) -> ProjectInfo:
        """把工作树恢复到一个历史修订；恢复本身也会留下新的修订以便再次撤销。"""
        pid = _project_id(plugin_id)
        with RootLock(self.root):
            info = self.get(pid)
            payload = self._read_index()
            entry = self._entry(payload, pid)
            revisions = [item for item in (entry or {}).get("revisions", []) if isinstance(item, dict)]
            if not revisions:
                raise ProjectError("not_found", "没有可恢复的修订。")
            if revision is None:
                current_digest = files_digest(_read_tree(info.path, enforce_limits=False))
                ordered = sorted(
                    (
                        RevisionInfo(
                            plugin_id=pid,
                            revision=int(item.get("revision") or 0),
                            digest=str(item.get("digest") or ""),
                            created_at=float(item.get("created_at") or 0.0),
                            summary=str(item.get("summary") or ""),
                            ok=bool(item.get("ok", True)),
                        )
                        for item in revisions
                    ),
                    key=lambda item: item.revision,
                )
                candidates = [item for item in ordered if item.ok and item.digest != current_digest]
                if not candidates:
                    candidates = [item for item in ordered if item.ok] or ordered
                target = candidates[-1]
            else:
                target = self._lookup_revision(pid, revision)
            snapshot_files = self._load_snapshot(pid, target.revision)
            current_files = _read_tree(info.path, enforce_limits=False)
            current_digest = files_digest(current_files)
            if current_digest != str(revisions[-1].get("digest") or ""):
                self._snapshot_locked(
                    pid,
                    info.path,
                    summary="before restore",
                    ok=self._check_dir(pid, info.path).ok,
                )
            temporary = self.root / f".tmp-restore-{uuid.uuid4().hex}"
            backup = self.root / f".tmp-backup-{uuid.uuid4().hex}"
            _write_tree(temporary, snapshot_files)
            try:
                os.replace(info.path, backup)
            except OSError as exc:
                shutil.rmtree(temporary, ignore_errors=True)
                raise ProjectError("invalid", f"无法准备恢复：{exc}") from exc
            try:
                os.replace(temporary, info.path)
            except OSError as exc:
                os.replace(backup, info.path)
                shutil.rmtree(temporary, ignore_errors=True)
                raise ProjectError("invalid", f"无法写入恢复内容：{exc}") from exc
            shutil.rmtree(backup, ignore_errors=True)
            check = self._check_dir(pid, info.path)
            self._snapshot_locked(pid, info.path, summary=f"restore {target.revision}", ok=check.ok)
            return self.get(pid)

    # ------------------------------------------------------------------ 导入 / 删除工程
    def import_folder(self, source_dir) -> ProjectInfo:
        """把一个外部源码文件夹导入为制作工程；原目录保持不变。"""
        source = Path(source_dir)
        if not source.exists() or not source.is_dir():
            raise ProjectError("not_found", f"找不到要导入的文件夹：{source}")
        try:
            source_resolved = source.resolve(strict=True)
            root_resolved = self.root.resolve()
        except OSError as exc:
            raise ProjectError("invalid", f"无法解析文件夹路径：{exc}") from exc
        if (
            source_resolved == root_resolved
            or source_resolved.is_relative_to(root_resolved)
            or root_resolved.is_relative_to(source_resolved)
        ):
            raise ProjectError(
                "self_copy",
                "不能导入制作目录自身、它的子目录或包含制作目录的上级目录。",
            )
        if not (source / "plugin.json").is_file():
            raise ProjectError("invalid", "请选择直接包含 plugin.json 的插件源码目录。")
        temporary = self.root / f".tmp-import-{uuid.uuid4().hex}"
        try:
            files = _read_tree(source, enforce_limits=True)
            if "plugin.json" not in files:
                raise ProjectError("invalid", "缺少 plugin.json。")
            _write_tree(temporary, files)
            try:
                from bandscope.extensions.plugin_manager import check_package_dependencies

                check_package_dependencies(temporary)
            except PluginError as exc:
                raise ProjectError("invalid", str(exc)) from exc
            try:
                payload = json.loads(files["plugin.json"].decode("utf-8-sig"))
                if not isinstance(payload, dict):
                    raise ProjectError("invalid", "plugin.json 顶层必须是对象。")
                manifest = PluginManifest.from_mapping(payload)
            except ProjectError:
                raise
            except (UnicodeDecodeError, ValueError) as exc:
                raise ProjectError("invalid", f"plugin.json 无法解析：{exc}") from exc
            except PluginError as exc:
                raise ProjectError("invalid", f"plugin.json 无效：{exc}") from exc
            pid = _project_id(manifest.plugin_id)
            entry_rel = manifest.entry_module.replace(".", "/") + ".py"
            if entry_rel not in files:
                raise ProjectError("invalid", f"找不到有效的插件入口文件：{entry_rel}")
            if not str(manifest.entry_object).isidentifier():
                raise ProjectError("invalid", f"入口对象不是有效标识符：{manifest.entry_object}")
            for relative, data in files.items():
                if relative.endswith(".py"):
                    try:
                        compile(data, relative, "exec", dont_inherit=True)
                    except (SyntaxError, ValueError) as exc:
                        line = getattr(exc, "lineno", "") or ""
                        raise ProjectError(
                            "invalid",
                            f"{relative} 语法检查失败：第 {line} 行 {getattr(exc, 'msg', str(exc))}",
                        ) from exc
            check = self._check_dir(pid, temporary)
            if not check.ok:
                raise ProjectError("invalid", "导入检查未通过：" + "；".join(check.errors))
            with RootLock(self.root):
                target = self.root / pid
                if target.exists():
                    existing = None
                    try:
                        existing = self.get(pid)
                    except ProjectError:
                        pass
                    raise ProjectError(
                        "conflict",
                        f"制作目录中已存在工程「{pid}」；不会覆盖，也不会改动插件 ID。",
                        kind="exists",
                        plugin_id=pid,
                        existing=existing,
                    )
                payload_index = self._read_index()
                entry = self._entry(payload_index, pid, create=True)
                revisions = entry.setdefault("revisions", [])
                stamp = time.time()
                revision_dir = self._revision_dir(pid, 1)
                if revision_dir.exists():
                    shutil.rmtree(revision_dir)
                _write_tree(revision_dir, files)
                revisions.append(
                    {
                        "revision": 1,
                        "digest": check.digest,
                        "created_at": stamp,
                        "summary": "import",
                        "ok": True,
                    }
                )
                entry["created_at"] = stamp
                entry["modified_at"] = stamp
                entry["last_good_revision"] = 1
                try:
                    os.replace(temporary, target)
                except OSError as exc:
                    shutil.rmtree(revision_dir, ignore_errors=True)
                    entry["revisions"] = []
                    self._write_index(payload_index)
                    if (self.root / pid).exists():
                        raise ProjectError(
                            "conflict",
                            f"制作目录中已存在工程「{pid}」；不会覆盖，也不会改动插件 ID。",
                            kind="exists",
                            plugin_id=pid,
                        ) from exc
                    raise ProjectError("invalid", f"无法提交导入工程：{exc}") from exc
                self._write_index(payload_index)
                return self.get(pid)
        finally:
            shutil.rmtree(temporary, ignore_errors=True)

    def remove(self, plugin_id: str) -> None:
        """删除制作目录中的源码与修订；已安装副本不受影响。"""
        pid = _project_id(plugin_id)
        with RootLock(self.root):
            target = self.root / pid
            payload = self._read_index()
            projects = payload.get("projects") or {}
            had_entry = pid in projects
            if not target.exists() and not had_entry:
                raise ProjectError("not_found", f"找不到插件工程「{pid}」。")
            trash = None
            if target.exists():
                trash = self.root / f".tmp-remove-{uuid.uuid4().hex}"
                os.replace(target, trash)
            revision_root = self.root / REVISIONS_DIRNAME / pid
            if revision_root.exists():
                shutil.rmtree(revision_root, ignore_errors=True)
            if had_entry:
                projects.pop(pid, None)
                payload["projects"] = projects
                self._write_index(payload)
            if trash is not None:
                shutil.rmtree(trash, ignore_errors=True)

    # ------------------------------------------------------------------ 构建历史 / 源码关联
    def build_history(self, plugin_id: str) -> dict:
        pid = _project_id(plugin_id)
        payload = self._read_index()
        entry = self._entry(payload, pid) or {}
        installs = {}
        for version, record in (entry.get("installs") or {}).items():
            if isinstance(record, dict):
                installs[str(version)] = dict(record)
        exports = {
            str(version): str(fingerprint)
            for version, fingerprint in (entry.get("exports") or {}).items()
        }
        installed = entry.get("installed")
        return {
            "exports": exports,
            "installs": installs,
            "installed": dict(installed) if isinstance(installed, dict) else None,
        }

    def record_export(self, plugin_id: str, *, version: str, fingerprint: str) -> None:
        pid = _project_id(plugin_id)
        with RootLock(self.root):
            if not (self.root / pid).is_dir():
                raise ProjectError("not_found", f"找不到插件工程「{pid}」。")
            payload = self._read_index()
            entry = self._entry(payload, pid, create=True)
            exports = entry.setdefault("exports", {})
            exports[str(version)] = str(fingerprint)
            self._write_index(payload)

    def record_install(
        self,
        plugin_id: str,
        *,
        version: str,
        digest: str,
        package_sha256: str,
        fingerprint: str,
    ) -> None:
        pid = _project_id(plugin_id)
        with RootLock(self.root):
            if not (self.root / pid).is_dir():
                raise ProjectError("not_found", f"找不到插件工程「{pid}」。")
            payload = self._read_index()
            entry = self._entry(payload, pid, create=True)
            record = {
                "version": str(version),
                "digest": str(digest),
                "package_sha256": str(package_sha256),
                "fingerprint": str(fingerprint),
                "at": time.time(),
            }
            entry.setdefault("installs", {})[str(version)] = record
            entry["installed"] = dict(record)
            self._write_index(payload)

    def installed_build_record(self, plugin_id: str) -> Optional[dict]:
        pid = _project_id(plugin_id)
        record = self.build_history(pid).get("installed")
        return dict(record) if isinstance(record, dict) else None

    def local_source_for(self, plugin_id: str, record=None) -> Optional[Path]:
        """确认已安装插件是否关联到本机制作源码。

        关联必须同时满足：本机索引里有安装记录、安装来源是本地未验证（不是官方
        或外部来源）、登记表/记录里的版本与内容摘要仍与该安装记录一致，并且源码
        目录存在。只凭同 ID 不会建立关联。
        """
        try:
            pid = _project_id(plugin_id)
        except ProjectError:
            return None
        installed = self.installed_build_record(pid)
        if installed is None:
            return None
        root = self.root / pid
        if not (root / "plugin.json").is_file():
            return None
        try:
            from bandscope.extensions.plugin_store import PluginStore

            state = PluginStore(self.extension_root).read_state()
        except Exception:
            state = None
        registry_entry = None
        if state is not None and not state.error:
            registry_entry = state.entries.get(pid)
        if registry_entry is not None:
            if not registry_entry.valid or registry_entry.desired is None:
                return None
            source = dict(registry_entry.source or {})
            if source.get("kind") != SOURCE_LOCAL or source.get("verified"):
                return None
            if registry_entry.desired.digest != installed.get("digest"):
                return None
            if registry_entry.desired.version != installed.get("version"):
                return None
            return root
        if (
            state is not None
            and not state.error
            and (self.extension_root / "registry.json").is_file()
        ):
            # 登记表可读且没有该插件：不凭同 ID 或过期记录建立关联。
            return None
        if record is None:
            return None
        if getattr(record, "origin", "installed") != "installed":
            return None
        source = dict(getattr(record, "source", {}) or {})
        if source.get("kind") != SOURCE_LOCAL or source.get("verified"):
            return None
        if str(getattr(record, "digest", "") or "") != str(installed.get("digest") or ""):
            return None
        if str(getattr(record, "version", "") or "") != str(installed.get("version") or ""):
            return None
        return root
