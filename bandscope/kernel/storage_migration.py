"""Copy a managed data tree across volumes, without moving the originals.

The account coordinator holds the cross-process lease. It owns the active-root
pointer, asks for migration before boot, and calls mark_verified only after the
new profile has booted. Each migration has a durable, metadata-only journal.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from bandscope.contracts.plugin import PLUGIN_ID_PATTERN
from bandscope.kernel.plugin_store import PluginStore, PluginStoreError, compute_content_digest
from bandscope.kernel.projects import ProjectError, compute_tree_digest
from bandscope.kernel.storage_history import (
    MARKER, category, check_directory, check_roots, check_separate, checked_digest,
    describe, discard_partial, file_stamp, identity, relative_name, remove_pair, root_id, stamp, walk,
)


def _inventory(source: Path) -> tuple[dict, dict]:
    files = {}
    stats = dict(files=0, bytes=0, cache_bytes=0, cache_count=0, unknown_bytes=0,
                 unknown_count=0, skipped=[])
    for name, info, safe in walk(source):
        kind = category(name) if safe else "unknown"
        if kind == "data":
            files[name] = (stamp(info), info.st_size)
            stats["files"] += 1
            stats["bytes"] += info.st_size
        elif kind == "cache":
            stats["cache_bytes"] += info.st_size
            stats["cache_count"] += 1
        else:
            stats["unknown_bytes"] += info.st_size
            stats["unknown_count"] += 1
            if len(stats["skipped"]) < 12:
                reason = "链接或特殊文件" if not safe else "旧版内容" if kind == "legacy" else "未确认归属"
                stats["skipped"].append(f"{name}（{reason}）")
    return stats, files


def _check_indices(target: Path) -> None:
    """Check content referenced by persistent indices, without importing plugins."""
    store = PluginStore.for_data_root(target)
    state = store.read_state()
    if state.error or state.invalid:
        raise ValueError(state.error or "安装登记表中有无法确认的插件。")
    for entry in state.entries.values():
        refs = [(entry.path, entry.digest)]
        if entry.previous_good:
            refs.append((entry.previous_good["path"], entry.previous_good["digest"]))
        for path, expected in refs:
            try:
                actual = compute_content_digest(store.root / relative_name(path))
            except PluginStoreError as exc:
                raise ValueError(f"无法核实安装内容：{entry.plugin_id}") from exc
            if actual != expected:
                raise ValueError(f"插件或回滚版本的内容与登记表不符：{entry.plugin_id}")
    for root in (target / "projects", target / "plugin-data" / "builtin.agent" / "projects"):
        index = root / ".index.json"
        if not index.is_file():
            continue
        payload = json.loads(index.read_text(encoding="utf-8-sig"))
        projects = payload.get("projects") if isinstance(payload, dict) else None
        if not isinstance(projects, dict):
            raise ValueError(f"制作工程索引无效：{index}")
        for pid, item in projects.items():
            if (not PLUGIN_ID_PATTERN.fullmatch(pid) or not isinstance(item, dict)
                    or not (root / pid).is_dir() or not isinstance(item.get("revisions", []), list)):
                raise ValueError(f"制作工程索引与工程目录不符：{pid}")
            for version in item.get("revisions", []):
                if not isinstance(version, dict) or not isinstance(version.get("revision"), int):
                    raise ValueError(f"制作工程修订记录无效：{pid}")
                if not version.get("digest"):
                    continue
                snapshot = root / ".revisions" / pid / f"{version['revision']:06d}"
                try:
                    valid = snapshot.is_dir() and compute_tree_digest(snapshot) == version["digest"]
                except ProjectError as exc:
                    raise ValueError(f"无法读取制作工程修订：{pid}") from exc
                if not valid:
                    raise ValueError(f"制作工程修订与索引不符：{pid}")


def _record(db: sqlite3.Connection, key: str) -> dict:
    result = db.execute("SELECT summary FROM migration").fetchone()
    record = json.loads(result[0]) if result else {}
    if (not isinstance(record, dict) or record.get("id") != key
            or record.get("status") not in ("copying", "copied", "verified")
            or not isinstance(record.get("created"), (int, float))
            or not all(isinstance(record.get(k), int) for k in ("files", "bytes"))
            or not all(isinstance(record.get(k), str) and record[k]
                       for k in ("source", "source_id", "target", "target_id"))):
        raise ValueError("迁移记录无效，请保留两处数据。")
    return record


def _save(db: sqlite3.Connection, record: dict) -> None:
    with db:
        db.execute("UPDATE migration SET summary=?", (json.dumps(record, ensure_ascii=False),))


def _items(db: sqlite3.Connection, record: dict) -> dict:
    rows = {}
    for row in db.execute("SELECT * FROM files ORDER BY relative"):
        name = relative_name(row["relative"])
        if category(name) != "data":
            raise ValueError("迁移清单中有不受管理的文件。")
        rows[name] = dict(row)
    if len(rows) != record["files"] or sum(item["size"] for item in rows.values()) != record["bytes"]:
        raise ValueError("迁移文件清单不完整，已停止。")
    return rows


def _summary(record: dict) -> dict:
    return {k: v for k, v in record.items() if k not in ("source_id", "target_id", "stage_id", "publishing")}


def _stage(record: dict) -> Path:
    return Path(record["target"]) / (".bandscope-migrate-" + record["id"])


def _stage_identity(record: dict) -> None:
    stage = _stage(record)
    check_directory(stage)
    if identity(stage.stat()) != record["stage_id"]:
        raise ValueError("暂存目录已被替换，已停止迁移。")


def _same_inventory(items: dict, files: dict) -> None:
    if files != {k: (v["original"], v["size"]) for k, v in items.items()}:
        raise ValueError("迁移期间原目录发生变化，未切换位置。请核对后重新选择目标。")


def _verify_tree(directory: Path, items: dict, *, originals=False) -> None:
    if originals:
        _same_inventory(items, _inventory(directory)[1])
    else:
        observed = {name: safe for name, _, safe in walk(directory)}
        if not all(observed.values()) or observed.keys() != items.keys():
            raise ValueError("目标目录出现遗漏、链接或额外文件。")
    key = "original" if originals else "copied"
    for name, item in items.items():
        if not item["digest"] or checked_digest(directory / name, item[key]) != item["digest"]:
            raise ValueError(f"文件校验不通过：{name}")
    if originals:
        # An older instance can still modify an already-hashed file while a
        # large later NPZ is being checked. Close that window with a final stat pass.
        _same_inventory(items, _inventory(directory)[1])


def _copy_file(source: Path, destination: Path, original: str, *, progress=None, opened=None) -> str:
    """Create a separate file with exclusive creation. Never link to the original."""
    check_directory(destination.parent, missing=True)
    destination.parent.mkdir(parents=True, exist_ok=True)
    check_directory(destination.parent)
    with destination.open("xb") as output:
        created = identity(os.fstat(output.fileno()))
        if opened:
            opened(created)
        result = checked_digest(source, original, output, progress)
        output.flush()
        os.fsync(output.fileno())
    if identity(destination.lstat()) != created:
        raise ValueError(f"新副本被替换：{destination}")
    return result


class StorageMigration:
    def __init__(self, state_dir: Path):
        self._state = Path(state_dir)
        self._records = self._state / "migrations"

    @contextmanager
    def _journal(self, key: str, *, write=False, create=False) -> Iterator[sqlite3.Connection]:
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{32}", key):
            raise ValueError("迁移编号无效。")
        directory = self._records
        check_directory(directory, missing=create)
        if create:
            directory.mkdir(parents=True, exist_ok=True)
            check_directory(directory)
        final = directory / (key + ".sqlite3")
        # Never expose a half-created schema through history() after a crash.
        path = directory / (key + ".creating") if create else final
        if create:
            path.touch(exist_ok=False)
        file_stamp(path)
        mode = "rw" if write or create else "ro"
        try:
            db = sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)
            try:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                yield db
            finally:
                db.close()
            if create:
                path.rename(final)
        except sqlite3.Error as exc:
            raise OSError(f"迁移记录无法读写，保留两处数据：{exc}") from exc

    def _begin(self, record: dict, files: dict) -> None:
        with self._journal(record["id"], create=True) as db, db:
            db.execute("BEGIN")
            db.execute("CREATE TABLE migration(summary TEXT NOT NULL)")
            db.execute("INSERT INTO migration VALUES (?)", (json.dumps(record, ensure_ascii=False),))
            db.execute("""CREATE TABLE files(
                relative TEXT PRIMARY KEY, original TEXT NOT NULL, size INTEGER NOT NULL,
                partial TEXT, copied TEXT, digest TEXT)""")
            db.executemany("INSERT INTO files(relative,original,size) VALUES (?,?,?)",
                           ((name, original, size) for name, (original, size) in files.items()))

    def _history(self, *, resume=False) -> list[dict]:
        check_directory(self._records, missing=True)
        records = []
        if self._records.is_dir():
            for path in self._records.iterdir():
                if re.fullmatch("[0-9a-f]{32}[.]sqlite3", path.name):
                    # A pending SQLite rollback journal requires write access
                    # during real recovery, never during a preview.
                    with self._journal(path.stem, write=resume) as db:
                        records.append(_record(db, path.stem))
        return sorted(records, key=lambda r: r["created"], reverse=True)

    def history(self) -> list[dict]:
        return list(map(_summary, self._history()))

    def matches_source(self, key: str) -> bool:
        with self._journal(key) as db:
            record = _record(db, key)
        try:
            return root_id(Path(record["source"])) == record["source_id"]
        except (OSError, ValueError):
            return False

    @staticmethod
    def inspect_source(source: Path) -> dict:
        """Inventory a legacy location before the user has chosen a destination."""
        source = Path(source)
        check_directory(source)
        return _inventory(source)[0]

    def inspect_rollback(self, migration_id: str) -> dict:
        """Compare both ways. A pre-boot verification can itself create new data."""
        with self._journal(migration_id) as db:
            record = _record(db, migration_id)
        if record["status"] not in ("copied", "verified"):
            raise ValueError("复制尚未完成，不能切换启动位置。")
        check_roots(record)
        old, new = Path(record["source"]), Path(record["target"])
        old_stats, old_files = _inventory(old)
        new_stats, new_files = _inventory(new)
        if record["files"] and not old_files:
            raise ValueError("原位置不再包含迁移时的用户数据，已停止切换。")
        review = dict(id=migration_id, source=str(old), target=str(new), only_old=[], only_new=[],
                      changed=[], unknown_old=old_stats["unknown_count"], unknown_new=new_stats["unknown_count"])
        fingerprint = hashlib.sha256()
        for name in sorted(old_files.keys() | new_files.keys()):
            first = checked_digest(old / name, old_files[name][0]) if name in old_files else None
            second = checked_digest(new / name, new_files[name][0]) if name in new_files else None
            fingerprint.update(json.dumps([name, first, second]).encode("ascii"))
            if first != second:
                group = "only_new" if first is None else "only_old" if second is None else "changed"
                review[group].append(name)
        check_roots(record)
        if _inventory(old)[1] != old_files or _inventory(new)[1] != new_files:
            raise ValueError("核对期间数据发生变化，请重新查看差异。")
        review["fingerprint"] = fingerprint.hexdigest()
        return review

    def relocate_target(self, path: Path) -> None:
        """Rebind a matching physical destination after the account confirms its new path."""
        path = Path(path)
        expected = root_id(path)
        for record in self._history(resume=True):
            if record["target_id"] != expected or path == Path(record["target"]):
                continue
            check_separate(path, Path(record["source"]), self._state)
            with self._journal(record["id"], write=True) as db:
                record["target"] = str(path)
                _save(db, record)

    def _plan(self, source: Path, target: Path, *, resume=False) -> tuple[dict, dict]:
        check_directory(source)
        check_directory(target, missing=True)
        check_directory(self._state, missing=True)
        check_separate(source, target, self._state)
        old_id = root_id(source)
        new_id = root_id(target) if target.exists() else ""
        if old_id == new_id:
            raise ValueError("源和目标实际指向同一个目录。")
        stats, files = _inventory(source)
        summary = dict(id="", status="ready", source=str(source), target=str(target),
                       source_id=old_id, target_id=new_id, **stats)
        occupied = 0
        allowed = {MARKER}
        for record in self._history(resume=resume):
            if (record["status"] == "verified" or Path(record["target"]) != target
                    or Path(record["source"]) != source):
                continue
            check_roots(record)
            with self._journal(record["id"]) as db:
                items = _items(db, record)
                _same_inventory(items, files)
                occupied = sum(item["size"] for item in items.values() if item["digest"])
            summary = record
            allowed.add(_stage(record).name)
            if record.get("publishing") or record["status"] == "copied":
                allowed.update(rel.split("/", 1)[0] for rel in files)
            break
        if target.exists() and any(p.name not in allowed for p in target.iterdir()):
            raise ValueError("目标目录已有其他内容，请另选空目录。")
        available = target
        while not available.exists():
            if available == available.parent:
                raise OSError("目标磁盘不可用。")
            available = available.parent
        summary.update(free_bytes=shutil.disk_usage(available).free, required_bytes=stats["bytes"] - occupied)
        return summary, files

    def prepare(self, source: Path, target: Path) -> dict:
        summary, _ = self._plan(Path(source), Path(target))
        return _summary(summary)

    def migrate(self, source: Path, target: Path, progress=None) -> dict:
        source, target = Path(source), Path(target)
        report = progress or (lambda message: None)
        record, files = self._plan(source, target, resume=True)
        if record["free_bytes"] < record["required_bytes"]:
            raise OSError("目标磁盘可用空间不足，未切换数据目录。")
        if not record["id"]:
            if not record["target_id"]:
                target.mkdir(parents=True, exist_ok=False)
                record["target_id"] = root_id(target)
            check_roots(record)
            record.update(id=uuid.uuid4().hex, created=time.time(), status="copying")
            self._begin(record, files)
        with self._journal(record["id"], write=True) as db:
            items = _items(db, record)
            check_roots(record)
            if record["status"] == "copying":
                if not record.get("publishing"):
                    self._copy(db, record, items, report)
                report("正在交付已验证的文件")
                self._publish(record, items)
            report("正在核对新位置的数据与索引")
            check_roots(record)
            _verify_tree(target, items)
            _check_indices(target)
            report("正在复核原目录")
            _verify_tree(source, items, originals=True)
            check_roots(record)
            record.update(status="copied", required_bytes=0)
            _save(db, record)
            return _summary(record)

    def _copy(self, db: sqlite3.Connection, record: dict, items: dict, report) -> None:
        stage = _stage(record)
        if not record.get("stage_id"):
            stage.mkdir(exist_ok=True)
            check_directory(stage)
            if any(stage.iterdir()):
                raise ValueError("暂存位置不为空，拒绝覆盖。")
            record["stage_id"] = identity(stage.stat())
            _save(db, record)
        _stage_identity(record)
        source = Path(record["source"])
        for index, (name, item) in enumerate(items.items(), 1):
            report(f"正在复制或校验 {index}/{len(items)}　{name}")
            check_roots(record)
            _stage_identity(record)
            target = stage / name
            if item["digest"]:
                if checked_digest(target, item["copied"]) != item["digest"]:
                    raise ValueError(f"上次复制的文件已变化：{name}")
                continue
            if item["partial"]:
                discard_partial(target, item["partial"])

            def remember_partial(key: str) -> None:
                with db:
                    db.execute("UPDATE files SET partial=? WHERE relative=?", (key, name))

            value = _copy_file(source / name, target, item["original"], progress=report, opened=remember_partial)
            item.update(copied=file_stamp(target), digest=value)
            with db:
                db.execute("UPDATE files SET partial=NULL,copied=?,digest=? WHERE relative=?",
                           (item["copied"], value, name))
        report("正在校验暂存副本")
        _stage_identity(record)
        _verify_tree(stage, items)
        _check_indices(stage)
        record["publishing"] = True
        _save(db, record)

    @staticmethod
    def _publish(record: dict, items: dict) -> None:
        # Both paths are on the target volume. The account's active pointer
        # remains untouched until *all* top-level subtrees have been verified.
        check_roots(record)
        stage, target = _stage(record), Path(record["target"])
        if not stage.exists():
            return  # Process stopped after the last rename. Full verification follows.
        _stage_identity(record)
        for top in sorted({name.split("/", 1)[0] for name in items}):
            src, dst = stage / top, target / top
            if not src.exists():
                check_directory(dst)
                continue
            check_directory(src)
            if dst.exists():
                raise ValueError(f"交付目录与其他内容冲突：{top}")
            src.rename(dst)
        stage.rmdir()

    def mark_verified(self, migration_id: str) -> dict:
        """Called only by the coordinator after a successful, matching boot."""
        with self._journal(migration_id, write=True) as db:
            record = _record(db, migration_id)
            # The old drive may be disconnected after a successful move. Only
            # cleanup and comparison require the old identity to remain available.
            if root_id(Path(record["target"])) != record["target_id"]:
                raise ValueError("新位置身份已变更，无法确认启动。")
            if record["status"] not in ("copied", "verified"):
                raise ValueError("尚未完成迁移校验。")
            record.update(status="verified")
            _save(db, record)
            return _summary(record)

    def compare(self, migration_id: str) -> list[dict]:
        with self._journal(migration_id) as db:
            record = _record(db, migration_id)
            return describe(record, _items(db, record))

    def list_orphan(self, source: Path) -> list[dict]:
        """Read-only inventory of an older account location with no migration."""
        source = Path(source)
        check_separate(source, self._state)
        expected = root_id(source)
        rows = describe(dict(source=str(source), status="orphan"), {})
        if root_id(source) != expected:
            raise ValueError("读取期间旧目录发生切换。")
        return rows

    def remove_verified(self, migration_id: str) -> dict:
        with self._journal(migration_id) as db:
            record = _record(db, migration_id)
            if record["status"] != "verified":
                raise ValueError("新位置尚未通过启动验证，禁止删除原件。")
            items = _items(db, record)
        check_roots(record)
        result = dict(count=0, bytes=0, skipped=[], files=[])
        for name, item in items.items():
            try:
                remove_pair(record, item)
            except (ValueError, OSError) as exc:
                result["skipped"].append(f"{name}：{exc}")
            else:
                result["files"].append(name)
                result["count"] += 1
                result["bytes"] += item["size"]
        return result

    def recover(self, migration_id: str, relative_paths: list[str], destination: Path) -> dict:
        with self._journal(migration_id) as db:
            record = _record(db, migration_id)
        return self._recover(Path(record["source"]), record["source_id"], relative_paths,
                             destination, Path(record["target"]))

    def recover_orphan(self, source: Path, names: list[str], destination: Path) -> dict:
        source = Path(source)
        return self._recover(source, root_id(source), names, destination)

    def _recover(self, source, source_id, relative_paths, destination, *other_roots):
        destination = Path(destination)
        check_directory(destination, missing=True)
        check_separate(destination, source, self._state, *other_roots)
        if root_id(source) != source_id:
            raise ValueError("旧位置已更换，无法确认文件归属。")
        names = list(dict.fromkeys(relative_name(name) for name in relative_paths))
        if any(category(name) not in ("data", "legacy") for name in names):
            raise ValueError("所选文件包含未知内容或缓存。")
        result = dict(count=0, bytes=0, skipped=[], files=[])
        for name in names:
            old, new = source / name, destination / name
            created = []
            try:
                if root_id(source) != source_id:
                    raise ValueError("旧位置已更换。")
                original = file_stamp(old)
                value = _copy_file(old, new, original, opened=created.append)
                if checked_digest(new, file_stamp(new)) != value:
                    raise ValueError("另存文件校验失败。")
                result["bytes"] += new.stat().st_size
                result["count"] += 1
                result["files"].append(name)
            except (OSError, ValueError) as exc:
                result["skipped"].append(f"{name}：{exc}")
                if created:
                    try:
                        discard_partial(new, created[0])
                    except (OSError, ValueError) as error:
                        result["skipped"].append(f"残留副本 {name}：{error}")
        return result
