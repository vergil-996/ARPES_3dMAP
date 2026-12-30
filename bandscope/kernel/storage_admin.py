"""Narrow UI surface for storage. Destructive calls use an existing preview or journal ID."""
from __future__ import annotations

import uuid
from pathlib import Path

from bandscope.kernel.storage_cleanup import Cleanup
from bandscope.kernel.storage_location import _intersects


class StorageAdmin:
    def __init__(self, paths):
        self._paths = paths
        self._account = paths.account
        self._cleanup = Cleanup(paths)
        self._orphans = {}

    def locations(self):
        account = self._account
        return {
            "data": str(self._paths.data), "cache": str(self._paths.cache),
            "install": str(account.install) if account else "",
            "managed": bool(account), "pending": dict(account.config.get("pending") or {}) if account else {},
            "later": bool(account and account.config.get("later")),
            "default": str(account.default("data")) if account else "",
            "verifying": bool(account and account.config.get("verifying")),
        }

    def scan(self, cancelled=None):
        return self._cleanup.scan(cancelled)

    def clean(self, token, keys, cancelled=None):
        return self._cleanup.execute(token, keys, cancelled)

    def _migration(self):
        if not self._account:
            raise ValueError("隔离运行期间不能更改安装版的存储位置。")
        from bandscope.kernel.storage_migration import StorageMigration
        return StorageMigration(self._account.state)

    def prepare(self, kind, folder):
        migration = self._migration()
        target = self._account.validate(Path(folder), kind)
        if kind == "data":
            summary = migration.prepare(self._paths.data, target)
            if summary["required_bytes"] > summary["free_bytes"]:
                raise ValueError("目标位置空间不足，原位置保持不变。")
            return summary
        return {"source": str(self._paths.cache), "target": str(target)}

    def schedule(self, kind, folder):
        self.prepare(kind, folder)
        self._account.schedule(kind, Path(folder))

    def history(self):
        if not self._account:
            return []
        from bandscope.kernel.storage_history import root_id
        records = self._migration().history()
        recorded = {self._paths.data}
        for record in records:
            path = Path(record["source"])
            if self._migration().matches_source(record["id"]):
                recorded.add(path)
            else:
                record["offline"] = True
        self._orphans.clear()
        for folder in (*self._account.previous("data"), self._account.legacy):
            if folder in recorded or not folder.is_dir():
                continue
            if not any(child.name != "installation-receipts" for child in folder.iterdir()):
                continue
            key = uuid.uuid4().hex
            self._orphans[key] = (folder, root_id(folder))
            records.append(dict(id=key, source=str(folder), status="orphan"))
            recorded.add(folder)
        return records

    def _orphan(self, key):
        from bandscope.kernel.storage_history import root_id
        path, expected = self._orphans[key]
        if root_id(path) != expected:
            raise ValueError("历史位置已变化，请重新核对。")
        return path

    def compare(self, key):
        if key in self._orphans:
            return self._migration().list_orphan(self._orphan(key))
        return self._migration().compare(key)

    def recover(self, key, names, destination):
        target = Path(destination)
        if any(_intersects(target, p) for p in (self._paths.data, self._paths.cache,
                                               self._account.install)):
            raise ValueError("请将找回的文件另存到独立目录。")
        if key in self._orphans:
            return self._migration().recover_orphan(self._orphan(key), names, target)
        return self._migration().recover(key, names, target)

    def remove_verified(self, key):
        migration = self._migration()
        account = self._account
        with account.exclusive():
            account.require_single()
            if account._read() != account.config or account.config.get("verifying") or account.config.get("pending"):
                raise ValueError("有未完成的位置更改，请先完成重启验证。")
            rec = next((r for r in migration.history() if r["id"] == key), None)
            if not rec or Path(rec["target"]) != account.check_active():
                raise ValueError("仅能移除当前数据目录对应的已验证旧副本。")
            if any(_intersects(Path(rec["source"]), p) for p in (self._paths.data, self._paths.cache)):
                raise ValueError("该位置目前正在使用。")
            return migration.remove_verified(key)
