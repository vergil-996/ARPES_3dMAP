"""Conservative disk accounting and single-use previews. No caller-supplied deletion paths."""
from __future__ import annotations

import os
import re
import stat
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

from bandscope.kernel.storage_fs import Lease, check_tree, identity, read_record
from bandscope.kernel.storage_paths import TEMP_KINDS

_SETUP = re.compile(r"BandScope-\d+\.\d+\.\d+-Windows-x64-(?:CPU|NVIDIA)-Setup\.exe", re.I)
_LOG = re.compile(r"blender-(?:export|update)-\d{8}-\d{6}-[0-9a-f]{8}\.log", re.I)
_GROUPS = {
    "settings": "设置与内核状态", "kernel": "设置与内核状态",
    "plugins": "插件与官方目录", "projects": "制作工程", "agent": "Agent 数据",
    "plugin-data": "插件数据", "derived": "派生实验数据", "trials": "试用副本",
}
LEGACY = "旧版安装包"
TEMP = "失效的临时文件"
LOGS = "诊断日志"


def _stamp(path):
    dev, ino = identity(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not ino:
        raise ValueError("文件类型或链接数不安全")
    return dev, ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _delete_file(path, stamp):
    check_tree(path)
    if _stamp(path) != stamp:
        raise ValueError("文件已变化")
    if os.name != "nt":
        path.unlink()
        return
    # Open for exclusive deletion; the handle pins the exact object through the final check.
    import ctypes as ct
    from ctypes import wintypes as wt

    api = ct.WinDLL("kernel32", use_last_error=True)
    api.CreateFileW.restype = wt.HANDLE
    handle = api.CreateFileW(str(path), 0x10000 | 0x80, 0, None, 3, 0x00200000, None)
    if handle == wt.HANDLE(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        if _stamp(path) != stamp:
            raise ValueError("文件已变化")
        disposition = wt.BOOL(True)
        if not api.SetFileInformationByHandle(wt.HANDLE(handle), 4, ct.byref(disposition),
                                               ct.sizeof(disposition)):
            raise ct.WinError(ct.get_last_error())
    finally:
        api.CloseHandle(wt.HANDLE(handle))


def _files(folder, cancelled=None):
    stack = [folder]
    while stack:
        node = stack.pop()
        if cancelled and cancelled():
            raise InterruptedError("已取消扫描")
        identity(node)
        if node.is_dir():
            stack.extend(node.iterdir())
        else:
            yield node, _stamp(node)


def _check_temp(folder):
    record = read_record(folder.with_name(folder.name + ".json"))
    kind = record.get("kind")
    if (record.get("schema") != 1 or kind not in TEMP_KINDS or
            record.get("name") != folder.name or not folder.is_dir() or
            not re.fullmatch(r"bandscope-" + kind + r"-[0-9a-f]{32}", folder.name) or
            list(identity(folder)) != record.get("identity")):
        raise ValueError("临时目录归属不明")
    # A directory lease proves ownership of the folder, not arbitrary files added to it.
    # A staged interpreter tree cannot be proven disposable after a crash.
    allowed = {
        "catalog": {"plugins-index.json", "plugins-index.json.sig"},
        "export": {"merged.bsview.json"},
        "oneshot": {"work/code.py", "work/request.json", "work/input.npz", "work/result.npz",
                    "work/error.json", "work/contract.json"},
    }
    children = list(folder.iterdir())
    if kind == "mat" and len(children) <= 1 and all(
            child.suffix.lower() == ".npz" and child.is_file() for child in children):
        return
    for child in children:
        identity(child)
        if kind == "oneshot" and child.name == "work" and child.is_dir():
            for item in child.iterdir():
                if "work/" + item.name not in allowed[kind] or not item.is_file():
                    raise ValueError("有额外文件，保留工作目录")
        elif not child.is_file() or child.name not in allowed.get(kind, set()):
            raise ValueError("有额外文件，保留工作目录")


class Cleanup:
    def __init__(self, paths):
        self.paths = paths
        self._previews = {}
        self._lock = threading.Lock()

    def scan(self, cancelled=None):
        account = self.paths.account
        if account:
            account.check_active()
        stats = defaultdict(int)
        skipped = []
        entries = {}
        rows = []
        seen = set()
        locations = defaultdict(set)

        def count(path, stamp, group):
            if stamp[:2] not in seen:
                stats[group] += stamp[2]
                if len(locations[group]) < 6:
                    locations[group].add(str(path.parent))
                seen.add(stamp[:2])

        def candidate(path, files, group):
            key = uuid.uuid4().hex
            entries[key] = path, files, group, identity(path.parent)
            rows.append({"id": key, "path": str(path), "group": group,
                         "size": sum(s[2] for s in files.values()), "selected": group == TEMP})

        def scan_entry(path, group):
            try:
                check_tree(path)
                if group == TEMP and path.is_dir():
                    try:
                        _check_temp(path)
                        with Lease(path.with_name(path.name + ".lock"), create=False):
                            files = dict(_files(path, cancelled))
                            for child, stamp in files.items():
                                count(child, stamp, TEMP)
                            candidate(path, files, TEMP)
                            return
                    except (ValueError, OSError, TypeError):
                        group = "在用或未核实的临时文件"
                for child, stamp in _files(path, cancelled):
                    category = group
                    if child.parent == path and group == "更新下载" and _SETUP.fullmatch(child.name):
                        category = LEGACY
                    elif child.parent == path and group == LOGS and _LOG.fullmatch(child.name):
                        category = LOGS
                    elif group == LOGS:
                        category = "其他日志"
                    elif group == "插件数据" and "builtin.agent" in child.parts:
                        category = "Agent 数据"
                    elif group == TEMP:
                        category = "暂存记录"
                    if category in (LEGACY, LOGS) and stamp[:2] not in seen:
                        candidate(child, {child: stamp}, category)
                    count(child, stamp, category)
            except InterruptedError:
                raise
            except (ValueError, OSError) as exc:
                skipped.append(f"{path.name} · {exc}")

        roots = [(self.paths.data, False)]
        if account:
            if account.legacy != self.paths.data:
                roots.append((account.legacy, True))
            roots += [(path, True) for path in account.previous("data")]
        caches = [Path(p) for p in self.paths.previous_caches()]
        try:
            if account:
                account.check_active("cache")
            caches.insert(0, self.paths.cache)
        except (OSError, ValueError) as exc:
            skipped.append(f"缓存目录不可用 · {exc}")
        for root, old in roots:
            try:
                check_tree(root)
                if not root.exists():
                    continue
                for node in root.iterdir():
                    if node in caches:
                        continue
                    if node.name == "updates":
                        scan_entry(node, "更新下载")
                    elif node.name == "logs":
                        scan_entry(node, LOGS)
                    elif not old:
                        scan_entry(node, _GROUPS.get(node.name, "其他用户文件"))
            except InterruptedError:
                raise
            except (OSError, ValueError) as exc:
                skipped.append(str(exc))
        for root in dict.fromkeys(caches):
            try:
                check_tree(root)
                if not root.exists():
                    continue
                for node in root.iterdir():
                    if node.name == "tmp":
                        identity(node)
                        for child in node.iterdir():
                            scan_entry(child, TEMP)
                    else:
                        scan_entry(node, {"updates": "更新下载", "downloads": "插件下载",
                                          "logs": LOGS}.get(node.name, "其他缓存文件"))
            except InterruptedError:
                raise
            except (OSError, ValueError) as exc:
                skipped.append(str(exc))

        token = uuid.uuid4().hex
        with self._lock:
            self._previews = {token: (time.monotonic(), entries)}
        return {"preview": token, "groups": dict(stats), "items": rows, "skipped": skipped,
                "locations": {k: sorted(v) for k, v in locations.items()}}

    def execute(self, token, selected, cancelled=None):
        with self._lock:
            preview = self._previews.pop(token, None)
        if not preview or time.monotonic() - preview[0] > 600:
            raise ValueError("清理预览已过期，请重新扫描。")
        entries = preview[1]
        if not selected or not set(selected) <= entries.keys():
            raise ValueError("请重新选择预览中的文件。")
        account = self.paths.account
        if account:
            account.check_active()
            if (account.config != account._read() or account.config.get("verifying")
                    or account.config.get("pending")):
                raise ValueError("存储位置正在更改，请完成迁移再清理。")
        skipped = []
        freed = count = 0
        for key in dict.fromkeys(selected):
            if cancelled and cancelled():
                skipped.append("已取消，未继续执行后续删除。")
                break
            path, files, group, parent_id = entries[key]
            try:
                check_tree(path)
                if account and path.is_relative_to(self.paths.cache):
                    account.verify("cache")
                if identity(path.parent) != parent_id:
                    raise ValueError("文件所在目录已变更")
                if group == TEMP:
                    lock = path.with_name(path.name + ".lock")
                    with Lease(lock, create=False):
                        _check_temp(path)
                        if dict(_files(path)) != files:
                            raise ValueError("临时目录已变化")
                        for child, stamp in files.items():
                            _delete_file(child, stamp)
                            freed += stamp[2]
                        for folder, _, _ in os.walk(path, topdown=False):
                            check_tree(Path(folder)).rmdir()
                        path.with_name(path.name + ".json").unlink()
                    lock.unlink(missing_ok=True)
                else:
                    _delete_file(path, files[path])
                    freed += files[path][2]
                count += 1
            except (ValueError, OSError, TypeError) as exc:
                skipped.append(f"{path.name} · {exc}")
        return {"count": count, "bytes": freed, "skipped": skipped}
