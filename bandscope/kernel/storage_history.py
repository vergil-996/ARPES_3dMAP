"""Filesystem boundaries for storage migration and read-only history inspection.

User-visible paths are never taken as deletion requests. The migration journal
supplies relative names and both copies must still be the files we observed.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from typing import BinaryIO, Iterator

from bandscope.contracts.plugin import PLUGIN_ID_PATTERN
from bandscope.kernel.storage_fs import check_tree


MARKER = ".bandscope-root.json"
CHUNK = 2 * 1024 * 1024


def _linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _part(name: str) -> bool:
    return bool(
        name and name not in (".", "..") and name == name.rstrip(" .")
        and not any(char in name for char in '/\\:*?"<>|\x00')
        and not PureWindowsPath(name).is_reserved()
    )


def relative_name(value: str) -> str:
    if not isinstance(value, str) or not all(_part(part) for part in value.split("/")):
        raise ValueError("文件名不是安全的相对路径。")
    return value


def check_directory(path: Path, *, missing: bool = False) -> None:
    """Check every component, including the parent of a not-yet-created leaf."""
    if not path.is_absolute() or path == path.parent or not all(map(_part, path.parts[1:])):
        raise ValueError(f"需要完整的专用目录路径：{path}")
    if any(part.casefold() == "_internal" for part in path.parts):
        raise ValueError("不能使用程序依赖目录。")
    check_tree(path)
    try:
        if not stat.S_ISDIR(path.lstat().st_mode):
            raise ValueError(f"路径不是目录：{path}")
    except FileNotFoundError:
        if not missing:
            raise


def check_separate(*paths: Path) -> None:
    resolved = [p.resolve(strict=False) for p in paths]
    for i, path in enumerate(resolved):
        for other in resolved[:i]:
            if path.is_relative_to(other) or other.is_relative_to(path):
                raise ValueError("原目录、新目录和迁移记录目录不能相同或互相包含。")


def identity(info: os.stat_result) -> str:
    if not info.st_ino:
        raise ValueError("所在卷不能提供稳定的文件标识。")
    birth = getattr(info, "st_birthtime_ns", 0)
    return f"{info.st_dev}:{info.st_ino}:{birth}"


def stamp(info: os.stat_result) -> str:
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("发现链接、多个硬链接或特殊文件。")
    return f"{identity(info)}:{info.st_size}:{info.st_mtime_ns}"


def root_id(path: Path) -> str:
    check_directory(path)
    physical = identity(path.stat())
    marker = path / MARKER
    try:
        info = marker.lstat()
    except FileNotFoundError:
        return physical  # Old, unmarked AppData directory.
    stamp(info)
    if info.st_size > 4096:
        raise ValueError(f"数据目录标识无效：{path}")
    data = json.loads(marker.read_text(encoding="utf-8-sig"))
    if (not isinstance(data, dict) or data.get("kind") != "data" or not isinstance(data.get("id"), str)
            or not re.fullmatch("[a-f0-9]{32}", data["id"])):
        raise ValueError(f"数据目录标识无效：{path}")
    return physical + ":" + data["id"]


def check_roots(record: dict) -> None:
    for key in ("source", "target"):
        root = Path(record[key])
        if root_id(root) != record[key + "_id"]:
            raise ValueError(f"目录身份变化，请重新核对位置：{root}")


def walk(root: Path) -> Iterator[tuple[str, os.stat_result, bool]]:
    """List leaves without following symbolic links, junctions or reparse points."""
    def visit(directory: Path):
        check_directory(directory)
        for path in sorted(directory.iterdir()):
            if path.parent == root and path.name == MARKER:
                continue
            rel = path.relative_to(root).as_posix()
            info = path.lstat()
            if _linked(info) or not _part(path.name) or path.name.lower() == "_internal":
                yield rel, info, False
            elif stat.S_ISDIR(info.st_mode):
                yield from visit(path)
            else:
                yield rel, info, stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    yield from visit(root)


def _project_entry(parts: list[str]) -> bool:
    if parts == [".index.json"]:
        return True
    if len(parts) < 2:
        return False
    if parts[0] == ".drafts":
        return len(parts) == 2 and parts[1].endswith(".json")
    if parts[0] == ".revisions":
        return len(parts) >= 4 and parts[2].isdigit() and bool(PLUGIN_ID_PATTERN.fullmatch(parts[1]))
    return bool(PLUGIN_ID_PATTERN.fullmatch(parts[0]))


def category(relative: str) -> str:
    """The current on-disk layouts, independent of any running plugin."""
    parts = relative.split("/")
    top, tail = parts[0], parts[1:]
    name = parts[-1]
    if top in ("updates", "logs", "trials", "cache", "Cache") or relative.startswith((
        "plugin-data/builtin.updates/downloads/", "plugins/staging/",
    )) or relative == "plugins/lock":
        return "cache"
    if top in ("plugin-projects", "extensions") or relative.startswith("agent/sessions/"):
        return "legacy"
    if "__pycache__" in parts or name.endswith((".pyc", ".pyo")):
        return "cache"
    if (not tail or name.endswith((".tmp", ".part")) or name.startswith(".bandscope-")
            or any(p in (".git", ".venv", ".local", "node_modules") for p in parts)):
        return "unknown"
    if top == "kernel" and len(tail) == 1 and name in (
        "action-access.json", "config.json", "boot_sentinel.json", "quarantine.json",
    ):
        return "data"
    if top == "settings" and len(tail) == 1 and name.endswith(".json") and PLUGIN_ID_PATTERN.fullmatch(name[:-5]):
        return "data"
    if top == "plugins":
        if len(tail) == 1 and name in (
            "registry.json", "plugins-index.json", "plugins-index.json.sig", "plugins-index.json.meta",
        ):
            return "data"
        if (len(tail) >= 5 and tail[0] == "installed" and PLUGIN_ID_PATTERN.fullmatch(tail[1])
                and re.fullmatch("[0-9a-f]{64}", tail[3])):
            return "data"
    if top == "derived" and len(tail) == 1 and name.lower().endswith(".npz") and not name.startswith("."):
        return "data"
    if top == "agent" and len(tail) == 3 and tail[0] == "skills" and name == "SKILL.md":
        return "data"
    if top == "projects" and _project_entry(tail):
        return "data"
    if top == "plugin-data" and len(tail) >= 2 and PLUGIN_ID_PATTERN.fullmatch(tail[0]):
        if tail[0] == "builtin.agent":
            if (tail[1:] == ["project_groups.json"]
                    or (tail[1] == "projects" and _project_entry(tail[2:]))
                    or (len(tail) == 3 and tail[1] in ("sessions", "sessions-recovery")
                        and name.endswith(".json") and not name.startswith("."))):
                return "data"
        elif tail[0] == "builtin.export":
            return "data" if tail[1:] == ["blender_project_index.json"] else "unknown"
        elif tail[0] != "builtin.updates":
            return "data"  # PluginContext.data_dir is the plugin's durable store.
    return "unknown"


def file_stamp(path: Path) -> str:
    check_directory(path.parent)
    return stamp(path.lstat())


def digest(stream: BinaryIO, output: BinaryIO | None = None, progress=None) -> str:
    value = hashlib.sha256()
    done = 0
    while chunk := stream.read(CHUNK):
        if output is not None:
            output.write(chunk)
        value.update(chunk)
        done += len(chunk)
        if progress and done % (CHUNK * 32) == 0:
            progress(f"已复制当前文件 {done // (1024 * 1024)} MiB")
    return value.hexdigest()


def checked_digest(path: Path, expected: str, output: BinaryIO | None = None, progress=None) -> str:
    if file_stamp(path) != expected:
        raise ValueError(f"文件已更改或被替换：{path}")
    with path.open("rb") as stream:
        if stamp(os.fstat(stream.fileno())) != expected:
            raise ValueError(f"打开时文件已更改：{path}")
        result = digest(stream, output, progress)
    if file_stamp(path) != expected:
        raise ValueError(f"读取时文件已更改：{path}")
    return result


@contextmanager
def _exclusive(path: Path, *, deleting=False):
    """Pin the file while verifying it. On Windows reject *any* open reader."""
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt

        win = ctypes.WinDLL("kernel32", use_last_error=True)
        create = win.CreateFileW
        create.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                           wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        create.restype = wintypes.HANDLE
        # GENERIC_READ, DELETE, share mode 0, OPEN_EXISTING, OPEN_REPARSE_POINT
        handle = create(str(path), 0x80000000 | (0x10000 if deleting else 0), 0, None, 3, 0x200000, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            win.CloseHandle(wintypes.HANDLE(handle))
            raise
        with os.fdopen(fd, "rb") as stream:
            yield stream
            if deleting:
                flag = wintypes.BOOL(True)
                # FileDispositionInfo marks this handle's exact file, never a path replacement.
                if not win.SetFileInformationByHandle(wintypes.HANDLE(handle), 4,
                                                      ctypes.byref(flag), ctypes.sizeof(flag)):
                    raise ctypes.WinError(ctypes.get_last_error())
    else:
        import fcntl
        with path.open("rb") as stream:
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield stream
            if deleting:
                if file_stamp(path) != stamp(os.fstat(stream.fileno())):
                    raise ValueError("文件已被替换。")
                path.unlink()


def remove_pair(record: dict, item: dict) -> None:
    """Remove a source file only while its verified destination is pinned."""
    check_roots(record)
    rel = relative_name(item["relative"])
    if category(rel) != "data":
        raise ValueError("无法确认文件归属。")
    old = Path(record["source"]) / rel
    new = Path(record["target"]) / rel
    if file_stamp(old) != item["original"] or file_stamp(new) != item["copied"]:
        raise ValueError("文件已变更。")
    with _exclusive(new) as current, _exclusive(old, deleting=True) as previous:
        for stream, key in ((current, "copied"), (previous, "original")):
            if stamp(os.fstat(stream.fileno())) != item[key] or digest(stream) != item["digest"]:
                raise ValueError("文件身份或摘要已变化。")
        check_roots(record)
        check_directory(new.parent)
        check_directory(old.parent)


def discard_partial(path: Path, expected: str) -> None:
    """Only discard the incomplete file we created, including on retry."""
    check_directory(path.parent, missing=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    stamp(info)
    if identity(info) != expected:
        raise ValueError(f"未完成的副本已被替换：{path}")
    with _exclusive(path, deleting=True) as handle:
        current = os.fstat(handle.fileno())
        if stamp(current) != stamp(info):
            raise ValueError(f"未完成的副本正在变化：{path}")


def describe(record: dict, items: dict) -> list[dict]:
    verified = record["status"] == "verified"
    source = Path(record["source"])
    target = Path(record["target"]) if record.get("target") else None
    reason_without_target = "历史目录，未迁移到当前配置。"
    if target is not None:
        if root_id(source) != record["source_id"]:
            raise ValueError("旧位置已更换，无法确认原目录。")
        try:
            if root_id(target) != record["target_id"]:
                raise ValueError("数据目录身份已变更。")
        except (ValueError, OSError) as exc:
            # An older target can go offline after a later successful migration.
            # A verified source can still be copied out, never marked removable.
            target = None
            reason_without_target = f"无法核对迁移目标，仅允许另存：{exc}"
    rows = []
    seen = set()
    for rel, info, safe in walk(source):
        seen.add(rel)
        kind = category(rel)
        item = items.get(rel)
        status, reason = "unknown", "未确认归属或存在链接。"
        recoverable = safe and kind in ("data", "legacy")
        if recoverable and target is None:
            status, reason = "old_only", reason_without_target
        elif recoverable and item is None:
            status, reason = "old_only", "原目录中另有文件，未参与本次迁移。"
            try:
                check_directory((target / rel).parent, missing=True)
                (target / rel).lstat()
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                status, reason = "unknown", str(exc)
            else:
                status, reason = "changed", "两处均有文件，但没有对应的迁移记录。"
        elif recoverable and item and item["digest"]:
            try:
                old_digest = checked_digest(source / rel, item["original"])
                new_digest = checked_digest(target / rel, item["copied"])
                if old_digest == new_digest == item["digest"]:
                    status = "identical"
                    reason = "两端与迁移记录相符。" if verified else "尚未通过新位置启动验证。"
                else:
                    status, reason = "changed", "文件摘要不同。"
            except FileNotFoundError:
                status, reason = "old_only", "缺少一端文件。"
            except ValueError as exc:
                status, reason = "changed", str(exc)
            except OSError as exc:
                reason = str(exc)
        rows.append(dict(relative=rel, status=status, size=info.st_size, reason=reason,
                         removable=verified and status == "identical", recoverable=recoverable))
    for rel in sorted(items.keys() - seen):
        rows.append(dict(relative=rel, status="removed", size=0, reason="原目录中已不存在。",
                         removable=False, recoverable=False))
    return rows
