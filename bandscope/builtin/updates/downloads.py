"""受管下载的归属与收尾。回执只作比对，绝不把回执里的路径作为删除目标。"""
from __future__ import annotations

import configparser
import hashlib
import json
import os
import re
import stat
import uuid
from pathlib import Path

from bandscope.app_metadata import installer_asset_name
from bandscope.builtin.updates import net
from bandscope.builtin.updates.update_service import SemanticVersion


_ID = re.compile(r"[0-9a-f]{32}")
_INSTALLER = re.compile(r"BandScope-(.+)-Windows-x64-(CPU|NVIDIA)-Setup\.exe")
_EXES = {"CPU": "BandScope.exe", "NVIDIA": "BandScope_NVIDIA.exe"}
_MARKER = "download.json"


def _directory_id(path: Path) -> list[int]:
    net.check_directory(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not info.st_ino:
        raise OSError(f"无法确认目录身份：{path}")
    return [info.st_dev, info.st_ino]


def _sha256(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def new_task(root: Path, *, plugin: bool = False) -> Path:
    net.check_directory(root)
    root.mkdir(parents=True, exist_ok=True)
    _directory_id(root)
    folder = root / (("official-" if plugin else "") + uuid.uuid4().hex)
    folder.mkdir()
    return folder


def _snapshot(path: Path, digest: str) -> dict:
    info = path.lstat()
    return {"name": path.name, "size": info.st_size, "identity": list(net.file_identity(path, single_link=True)),
            "sha256": digest, "mtime_ns": info.st_mtime_ns}


def record(folder: Path, files: dict[Path, str], *, flavor: str = "") -> dict:
    """files 的值来自通过流式校验的摘要；受管目录由 new_task 独占创建。"""
    uid = folder.name if flavor else folder.name.removeprefix("official-")
    if not _ID.fullmatch(uid) or not files or any(p.parent != folder for p in files):
        raise ValueError("下载路径与本次目录不符。")
    marker = {
        "schema": 1, "kind": "installer" if flavor else "plugin", "id": uid,
        "state": "downloaded", "root_id": _directory_id(folder.parent),
        "folder_id": _directory_id(folder),
        "files": [_snapshot(path, digest) for path, digest in files.items()],
    }
    if flavor:
        match = _INSTALLER.fullmatch(next(iter(files)).name)
        if not match or match[2] != flavor:
            raise ValueError("下载的安装器构型与本次更新不符。")
        marker.update(version=str(SemanticVersion.parse(match[1])), flavor=flavor)
    with (folder / _MARKER).open("x", encoding="utf-8") as output:
        json.dump(marker, output)
    return marker


def _read_marker(folder: Path) -> dict:
    folder_id = _directory_id(folder)
    path = folder / _MARKER
    net.file_identity(path, single_link=True)
    if path.stat().st_size > 16384:
        raise ValueError("下载记录无效。")
    marker = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(marker, dict) or marker.get("schema") != 1
            or marker.get("folder_id") != folder_id
            or marker.get("root_id") != _directory_id(folder.parent)):
        raise ValueError("下载目录已改变。")
    return marker


def _matches(path: Path, item: dict, *, hash_file: bool) -> bool:
    digest = net.normalize_sha256(item.get("sha256"))
    return bool(digest and item == _snapshot(path, digest)
                and (not hash_file or (_sha256(path) == digest and item == _snapshot(path, digest))))


def prepare_launch(path: Path, marker: dict) -> str:
    """只为本进程已下载、经二次校验且仍与原件相符的包交接编号。"""
    folder = path.parent
    if _read_marker(folder) != marker or not _matches(path, marker["files"][0], hash_file=False):
        raise ValueError("安装包或下载目录已改变，请重新下载。")
    if marker["state"] != "launching":
        staged = folder / ".launching"
        with staged.open("x", encoding="utf-8") as output:
            json.dump(dict(marker, state="launching"), output)
        os.replace(staged, folder / _MARKER)
        marker["state"] = "launching"
    return marker["id"]


def _remove_marker(folder: Path, marker: dict) -> None:
    if _read_marker(folder) == marker:
        (folder / _MARKER).unlink()
        try:
            folder.rmdir()  # 只移除空目录，保留任何额外内容。
        except OSError:
            pass


def plugin_proof(marker: dict) -> str:
    """安装成功时绑定内存中的原始清单，后续不能仅凭缓存文件自证。"""
    return hashlib.sha256(json.dumps(marker, sort_keys=True).encode()).hexdigest()


def finish_plugin(roots: tuple[Path, ...], uid: str, proof: str, checked: bool, on_checked) -> None:
    """任务首次核验全部通过后才开始删除；断点重试只处理仍匹配的剩余文件。"""
    if not _ID.fullmatch(uid):
        raise ValueError("插件下载编号无效。")
    for root in roots:
        folder = root / ("official-" + uid)
        try:
            marker = _read_marker(folder)
        except FileNotFoundError:
            continue
        if (plugin_proof(marker) != proof or marker.get("kind") != "plugin"
                or marker.get("id") != uid or marker.get("state") != "downloaded"):
            raise ValueError("插件下载清单与已安装内容不符。")
        files = marker["files"]
        package = files[0]["name"]
        if (not net.valid_filename(package) or not package.lower().endswith(".bsplugin")
                or [item["name"] for item in files] not in ([package], [package, package + ".sig"])):
            raise ValueError("插件下载文件名无效。")
        remaining = []
        for item in files:
            path = folder / item["name"]
            try:
                if not _matches(path, item, hash_file=True):
                    raise ValueError("插件下载文件已变化。")
            except FileNotFoundError:
                if checked:
                    continue
                raise ValueError("插件下载文件不完整，未开始清理。") from None
            remaining.append((path, item))
        if not checked:
            on_checked()
        for path, item in remaining:
            if _read_marker(folder) != marker or not _matches(path, item, hash_file=False):
                raise ValueError("插件下载文件已变化。")
            path.unlink()
        _remove_marker(folder, marker)
        return
    raise FileNotFoundError("暂时无法定位本次插件下载。")


def _receipt_matches(receipt: Path, path: Path, marker: dict, exe: Path) -> bool:
    _directory_id(receipt.parent)
    net.file_identity(receipt, single_link=True)
    net.file_identity(exe, single_link=True)
    _directory_id(exe.parent)
    if receipt.stat().st_size > 65536:
        return False
    config = configparser.ConfigParser(interpolation=None)
    config.read_string(receipt.read_text(encoding="utf-8-sig"))
    section = config["installed"]
    return (
        section["id"] == marker["id"]
        and section["version"] == marker["version"]
        and section["flavor"] == marker["flavor"]
        and Path(section["directory"]) == exe.parent
        and section["executable"] == exe.name
        and Path(section["source"]) == path
        and section["sha256"].lower() == marker["files"][0]["sha256"]
        and section["executable_sha256"].lower() == _sha256(exe)
    )


def _finish_one(folder: Path, receipts: Path, exe: Path, version: str, flavor: str) -> bool:
    """返回是否需要延时复查。安装器的 ssDone 可能晚于新程序首次启动。"""
    marker = _read_marker(folder)
    if (marker.get("kind") != "installer" or marker.get("id") != folder.name
            or marker.get("state") != "launching" or marker.get("version") != version
            or marker.get("flavor") != flavor or len(marker["files"]) != 1):
        return False
    item = marker["files"][0]
    if not isinstance(item, dict) or item.get("name") != installer_asset_name(version, flavor):
        return False
    path = folder / item["name"]
    receipt = receipts / (folder.name + ".ini")
    if not _receipt_matches(receipt, path, marker, exe):
        return False
    if (_matches(path, item, hash_file=True) and _read_marker(folder) == marker
            and _matches(path, item, hash_file=False)):
        path.unlink()
        _remove_marker(folder, marker)
    return False


def finish_installers(roots: tuple[Path, ...], receipts: Path, exe: Path,
                      version: str, flavor: str) -> bool:
    """只在真实安装版正常启动、迁移已提交后调用。每个任务独立失败，缺证据保留。"""
    if not exe.is_absolute() or exe.name != _EXES.get(flavor):
        return False
    retry = False
    for root in roots:
        try:
            _directory_id(root)
            folders = tuple(root.iterdir())
        except (OSError, ValueError):
            continue
        for folder in folders:
            if not _ID.fullmatch(folder.name):
                continue
            try:
                if _finish_one(folder, receipts, exe, version, flavor):
                    retry = True
            except OSError:
                retry = True
            except (ValueError, KeyError, TypeError, IndexError, configparser.Error):
                continue
    return retry
