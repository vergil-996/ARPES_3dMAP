"""Filesystem guards shared by the installer bootstrap and storage services."""
from __future__ import annotations

import json
import os
import re
import stat
import sys
import uuid
from pathlib import Path


def identity(path: Path) -> tuple[int, int]:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError(f"不允许使用链接或重解析点：{path}")
    return info.st_dev, info.st_ino


def check_tree(path: Path) -> Path:
    """Reject links in existing ancestors before creating or inspecting anything."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("请使用完整路径，不能包含上级目录。")
    for node in (*reversed(path.parents), path):
        try:
            identity(node)
        except FileNotFoundError:
            break
    return path


def read_record(path: Path) -> dict:
    identity(path)
    if not path.is_file() or path.stat().st_size > 1024 * 1024:
        raise ValueError(f"无法识别存储记录：{path.name}")
    value = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(value, dict):
        raise ValueError(f"存储记录格式错误：{path.name}")
    return value


def write_record(path: Path, record: dict) -> None:
    check_tree(path.parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("x", encoding="utf-8") as f:
            json.dump(record, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _windows_acl(path: Path, create: bool) -> None:
    """Use a protected DACL on empty application-owned roots, never on a populated user folder."""
    import ctypes as ct
    from ctypes import wintypes as wt

    adv = ct.WinDLL("advapi32", use_last_error=True)
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    token = wt.HANDLE()
    size = wt.DWORD()
    sid = wt.LPWSTR()
    sd = ct.c_void_p()
    string = wt.LPWSTR()
    expected = wt.LPWSTR()

    def require(value):
        if not value:
            raise ct.WinError(ct.get_last_error())

    require(adv.OpenProcessToken(wt.HANDLE(-1), 8, ct.byref(token)))
    try:
        adv.GetTokenInformation(token, 1, None, 0, ct.byref(size))
        user = ct.create_string_buffer(size.value)
        require(adv.GetTokenInformation(token, 1, user, size, ct.byref(size)))
        require(adv.ConvertSidToStringSidW(ct.c_void_p.from_buffer(user), ct.byref(sid)))
        owner = sid.value
        # Let Windows canonicalize SID aliases (e.g. the local administrator).
        spec = f"D:P(A;OICI;FA;;;SY)(A;OICI;FA;;;BA)(A;OICI;FA;;;{owner})"
        require(adv.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            spec, 1, ct.byref(sd), None))
        require(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            sd, 1, 4, ct.byref(expected), None))
        if create:
            require(adv.SetFileSecurityW(str(path), wt.DWORD(0x80000004), sd))
        adv.GetFileSecurityW(str(path), 4, None, 0, ct.byref(size))
        buf = ct.create_string_buffer(size.value)
        require(adv.GetFileSecurityW(str(path), 4, buf, size, ct.byref(size)))
        require(adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(
            buf, 1, 4, ct.byref(string), None))
        if string.value != expected.value:
            raise PermissionError(f"无法确认账户隔离，请另选空目录：{path}")
    finally:
        for ptr in (sid, sd, string, expected):
            if ptr:
                kernel.LocalFree(ptr)
        kernel.CloseHandle(token)


def private_root(path: Path, kind: str, *, marker_id: str = "") -> str:
    check_tree(path)
    marker = path / ".bandscope-root.json"
    path.mkdir(parents=True, exist_ok=True)
    if marker.exists():
        record = read_record(marker)
        if (record.get("kind") != kind or not re.fullmatch("[a-f0-9]{32}", str(record.get("id", "")))
                or (marker_id and record["id"] != marker_id)):
            raise ValueError("该位置已用作其他类型的目录。")
        if sys.platform == "win32":
            _windows_acl(path, False)
        return record["id"]
    if any(path.iterdir()):
        raise ValueError(f"目录已有内容，请另选空目录：{path}")
    if os.name == "nt":
        _windows_acl(path, True)
    else:
        path.chmod(0o700)
        if path.stat().st_mode & 0o077:
            raise PermissionError("所选目录未按账户隔离。")
    key = marker_id or uuid.uuid4().hex
    write_record(marker, {"kind": kind, "id": key})
    return key


def probe_write(path: Path) -> None:
    check_tree(path)
    tmp = path / (".bandscope-check-" + uuid.uuid4().hex)
    try:
        write_record(tmp, {"verify": tmp.name})
        if read_record(tmp).get("verify") != tmp.name:
            raise OSError("无法验证目录写入。")
    finally:
        tmp.unlink(missing_ok=True)


class Lease:
    """One-byte OS lock. Closing the descriptor (including a crash) releases it."""

    def __init__(self, path: Path, *, create: bool = True):
        check_tree(path)
        if create:
            path.parent.mkdir(parents=True, exist_ok=True)
        self._stream = path.open("a+b" if create else "r+b")
        try:
            self._stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self._stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self._stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.close()
            raise

    def close(self):
        self._stream.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
