"""Storage roots of one running process and per-task temporary file ownership."""
from __future__ import annotations

import os
import threading
import uuid
from pathlib import Path

from bandscope.kernel.storage_fs import (
    Lease, check_tree, identity, read_record, write_record,
)

PATH_SERVICE = "kernel.storage_paths"
ADMIN_SERVICE = "kernel.storage_admin"
PATH_KEYS = {
    "builtin.data": {"derived", "tmp"},
    "builtin.agent": {"skills", "tmp"},
    "builtin.persistence": {"derived"},
    "builtin.export": {"tmp", "logs", "blender_index"},
    "builtin.updates": {"catalog", "updates", "downloads", "receipts", "tmp"},
}
TEMP_KINDS = {"mat", "oneshot", "catalog", "export", "probe"}


def old_root() -> Path:
    base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    return Path(base) / "BandScope"


class StoragePaths:
    """Explicit roots never consult production location records or follow ambient defaults."""

    def __init__(self, data: Path, cache: Path | None = None, *, account=None):
        self.data = Path(data).absolute()
        self.cache = Path(cache).absolute() if cache is not None else self.data / "cache"
        self.account = account
        self._leases: dict[str, Lease] = {}
        self._lock = threading.Lock()
        self._mapping = {
            "derived": self.data / "derived",
            "skills": self.data / "agent" / "skills",
            "catalog": self.data / "plugins",
            "blender_index": self.data / "plugin-data" / "builtin.export" / "blender_project_index.json",
            "receipts": (account.legacy if account else self.data) / "installation-receipts",
            **{key: self.cache / key for key in ("updates", "downloads", "logs", "tmp")},
        }

    def path(self, key: str) -> str:
        value = self._mapping[key]
        if self.account:
            self.account.check_active("cache" if key in ("tmp", "updates", "downloads", "logs") else "data")
        return str(check_tree(value))

    def previous_caches(self) -> tuple[str, ...]:
        if not self.account:
            return ()
        return tuple(map(str, self.account.previous("cache")))

    def check_data(self):
        if self.account:
            self.account.check_active()

    def allocate_temp(self, kind: str) -> str:
        if kind not in TEMP_KINDS:
            raise ValueError("未识别的暂存类型。")
        parent = Path(self.path("tmp"))
        parent.mkdir(parents=True, exist_ok=True)
        name = f"bandscope-{kind}-{uuid.uuid4().hex}"
        folder = parent / name
        # Outside the work directory: the one-shot worker must see only its own inputs.
        lease = Lease(parent / (name + ".lock"))
        try:
            folder.mkdir(mode=0o700)
            write_record(parent / (name + ".json"), {
                "name": name, "identity": identity(folder), "kind": kind, "schema": 1,
            })
            with self._lock:
                self._leases[str(folder)] = lease
            return str(folder)
        except BaseException:
            lease.close()
            raise

    def release_temp(self, path: str) -> None:
        with self._lock:
            lease = self._leases.pop(str(path), None)
        if not lease:
            return
        folder = Path(path)
        lease.close()
        if not folder.exists():
            try:
                check_tree(folder.parent)
                folder.with_name(folder.name + ".json").unlink(missing_ok=True)
                folder.with_name(folder.name + ".lock").unlink(missing_ok=True)
            except OSError:
                pass

    def close(self):
        for path in list(self._leases):
            self.release_temp(path)


def binding(folder: Path, key: str = "") -> dict:
    return {"path": str(folder), "identity": list(identity(folder)), "key": key}


def verify_binding(record: dict, kind: str) -> Path:
    path = check_tree(Path(record["path"]))
    if list(identity(path)) != record["identity"] or not path.is_dir():
        raise ValueError(f"目录所在磁盘或文件夹已变更：{path}")
    if record.get("key"):
        marker = read_record(path / ".bandscope-root.json")
        if marker.get("kind") != kind or marker.get("id") != record["key"]:
            raise ValueError(f"目录标识不符：{path}")
    return path
