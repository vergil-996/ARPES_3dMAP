"""Per-user directory selection. Only an installed, interactive launch enters this flow."""
from __future__ import annotations

import uuid
from pathlib import Path

from bandscope.kernel.storage_fs import (
    Lease, check_tree, identity, private_root, probe_write, read_record, write_record,
)
from bandscope.kernel.storage_paths import StoragePaths, binding, old_root, verify_binding


def _intersects(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


def _existing(path: Path) -> bool:
    try:
        identity(path)
        return True
    except FileNotFoundError:
        return False


def _legacy_content(root: Path) -> bool:
    """A cache, boot flag or empty registry alone is not a user profile."""
    if not _existing(root):
        return False
    from bandscope.kernel.storage_history import category, walk
    for name, _, safe in walk(root):
        if not safe or category(name) != "data":
            continue
        if name.startswith("plugins/plugins-index") or name == "kernel/boot_sentinel.json":
            continue
        if name == "plugins/registry.json" and not read_record(root / name).get("entries"):
            continue
        if name == "settings/builtin.updates.json":
            if not any(key != "updates/last_check_utc" for key in read_record(root / name)):
                continue
        return True
    return False


class Locations:
    """One stable location record per Windows account, outside the installation and data roots."""

    def __init__(self, install: Path, *, legacy: Path | None = None, state: Path | None = None):
        self.install = Path(install).absolute()
        self.legacy = (legacy or old_root()).absolute()
        self.state = (state or self.legacy.with_name("BandScopeStorage")).absolute()
        self.file = self.state / "locations.json"
        check_tree(self.state)
        self.state.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.config = self._read()
        self.cache_error = ""
        self._lease = None
        self._lease_path = self.state / "running" / (uuid.uuid4().hex + ".lock")

    def _read(self):
        if not _existing(self.file):
            return {"schema": 1}
        cfg = read_record(self.file)
        if cfg.get("schema") != 1:
            raise ValueError("未知的存储位置记录格式，已保留原文件。")
        for kind in ("data", "cache"):
            if kind in cfg and (not isinstance(cfg[kind], dict) or
                                not isinstance(cfg[kind].get("path"), str) or
                                not isinstance(cfg[kind].get("identity"), list)):
                raise ValueError("存储位置记录已损坏，已保留原文件。")
        return cfg

    def _save(self, **updates):
        updated = dict(self.config, **updates)
        write_record(self.file, updated)
        self.config = updated

    def exclusive(self):
        return Lease(self.state / "location.lock")

    def enter(self):
        """Must be called while holding the startup lock."""
        self.config = self._read()
        if self._lease is None:
            self._lease = Lease(self._lease_path)

    def require_single(self):
        for mark in self._lease_path.parent.glob("*.lock"):
            if mark == self._lease_path:
                continue
            try:
                with Lease(mark, create=False):
                    pass
                mark.unlink(missing_ok=True)
            except FileNotFoundError:
                continue
            except OSError as e:
                raise ValueError("另一个 BandScope 进程正在运行。请先关闭其他窗口再切换位置。") from e

    def close(self):
        if self._lease is not None:
            self._lease.close()
            self._lease = None
            try:
                self._lease_path.unlink(missing_ok=True)
            except OSError:
                pass

    def default(self, kind):
        return self.install / ("UserData" if kind == "data" else "Cache")

    def candidates(self) -> list[Path]:
        roots = []
        if _legacy_content(check_tree(self.legacy)):
            roots.append(self.legacy)
        target = self.default("data")
        try:
            if _existing(check_tree(target) / ".bandscope-root.json"):
                private_root(target, "data")
                roots.append(target)
        except (OSError, ValueError):
            if not roots:
                raise
        return roots

    def check_active(self, kind="data") -> Path:
        if kind == "cache" and self.cache_error:
            raise OSError(self.cache_error)
        return verify_binding(self.config[kind], kind)

    def verify(self, kind="data"):
        try:
            path = verify_binding(self.config[kind], kind)
            if self.config[kind].get("key"):
                private_root(path, kind)
            probe_write(path)
        except (OSError, ValueError) as exc:
            if kind == "cache":
                self.cache_error = str(exc)
            raise
        if kind == "cache":
            self.cache_error = ""
        return path

    def previous(self, kind):
        for saved in self.config.get("previous_" + kind, []):
            try:
                path = verify_binding(saved, kind)
                if saved.get("key"):
                    private_root(path, kind)
                yield path
            except (OSError, ValueError, KeyError, TypeError):
                continue

    def validate(self, path: Path, kind: str, *, reuse=False) -> Path:
        if kind not in ("data", "cache"):
            raise ValueError("无法识别位置类型。")
        path = check_tree(Path(path))
        if path.parent == path or _intersects(path, self.state):
            raise ValueError("请选择专用子目录，不能使用磁盘根目录或位置记录目录。")
        if self.install == path or path in self.install.parents or (
                self.install in path.parents and path != self.default(kind)):
            raise ValueError("安装目录内仅允许使用对应的 UserData 或 Cache 子目录。")
        for name in ("data", "cache"):
            if name in self.config and not (reuse and kind == name):
                if _intersects(path, Path(self.config[name]["path"])):
                    raise ValueError("新旧目录或数据与缓存目录不能相同或相互包含。")
        if not reuse and _existing(path) and any(path.iterdir()):
            raise ValueError("目标目录已有内容，请另选空目录。")
        return path

    def _selected(self, kind, path, *, reuse=False):
        path = self.validate(path, kind, reuse=reuse)
        if reuse and kind == "data" and path == self.legacy and not _existing(path / ".bandscope-root.json"):
            if not _legacy_content(path):
                raise ValueError("未在原位置找到可识别的用户数据。")
            key = ""
        else:
            if reuse and not _existing(path / ".bandscope-root.json"):
                raise ValueError("未找到 BandScope 目录标识，请重新定位原目录或另选空目录。")
            key = private_root(path, kind)
        probe_write(path)
        return binding(path, key)

    def select(self, kind, path, *, reuse=False, later=False):
        self.require_single()
        selected = self._selected(kind, path, reuse=reuse)
        prev = self.config.get(kind)
        history = self.config.get("previous_" + kind, [])
        if prev and prev != selected:
            history = [prev] + [item for item in history if item != prev]
        changes = {kind: selected, "previous_" + kind: history}
        if (self.config.get("pending") or {}).get("kind") == kind:
            changes["pending"] = None
        if kind == "data":
            changes.update(later=later, verifying=None)
        self._save(**changes)

    def relocate(self, path):
        self.require_single()
        old = self.config["data"]
        path = self.validate(path, "data", reuse=True)
        test = dict(old, path=str(path))
        verify_binding(test, "data")
        if old["key"]:
            private_root(path, "data")
        probe_write(path)
        from bandscope.kernel.storage_migration import StorageMigration
        StorageMigration(self.state).relocate_target(path)
        self._save(data=test)

    def schedule(self, kind, target):
        """Queue the operation for the next launch. Never hot-switch a running plugin."""
        with self.exclusive():
            if self._read() != self.config:
                raise ValueError("其他窗口已更改存储位置，请重启后再试。")
            if self.config.get("pending") or self.config.get("verifying"):
                raise ValueError("已有待完成的存储操作，请先重启验证。")
            self.queue(kind, target)

    def queue(self, kind, target):
        self.validate(Path(target), kind)
        self._save(pending={"kind": kind, "target": str(target), "marker": uuid.uuid4().hex})

    def cancel(self):
        self._save(pending=None)

    def apply_pending(self, progress=None):
        """Called under the startup lock, before loading any plug-in."""
        pending = self.config.get("pending")
        if not pending:
            return
        self.require_single()
        kind = pending["kind"]
        target = Path(pending["target"])
        source = self.check_active("data")
        if "binding" not in pending:
            self.validate(target, kind, reuse=True)
            if kind in self.config and _intersects(target, Path(self.config[kind]["path"])):
                raise ValueError("迁移目标不能与原目录重叠。")
            # If the process stopped just after creating the marker, only resume
            # the exact target reserved by this operation.
            key = private_root(target, kind, marker_id=pending["marker"])
            dest = binding(target, key)
            pending = dict(pending, binding=dest)
            self._save(pending=pending)
        dest = pending["binding"]
        if verify_binding(dest, kind) != target:
            raise ValueError("迁移目标身份已变更。")
        private_root(target, kind)
        probe_write(target)
        prior = self.config.get(kind)
        history = list(self.config.get("previous_" + kind, ()))
        if prior:
            history.insert(0, prior)
        if kind == "cache":
            self._save(cache=dest, pending=None, previous_cache=history)
            self.cache_error = ""
            return
        from bandscope.kernel.storage_migration import StorageMigration
        result = StorageMigration(self.state).migrate(source, target, progress=progress)
        self._save(data=dest, pending=None, previous_data=history, later=False, verifying=result["id"])

    def begin_verification(self) -> bool:
        """Under the startup lease, flag a boot attempt before any plugin can run.

        Return True if this exact migration already attempted an unconfirmed boot.
        The number is unique, so a completed migration never prompts on later boots.
        """
        number = self.config.get("verifying")
        if not number:
            return False
        self.require_single()
        if self.config.get("verification_attempt") == number:
            return True
        self._save(verification_attempt=number)
        return False

    def review_previous(self) -> dict:
        """Only the profile immediately preceding this switch can be restored."""
        from bandscope.kernel.storage_migration import StorageMigration

        number = self.config.get("verifying")
        history = self.config.get("previous_data")
        if not number or not history or self._read() != self.config:
            raise ValueError("迁移状态已变化，无法确认原位置。")
        self.require_single()
        original = verify_binding(history[0], "data")
        current = self.check_active()
        review = StorageMigration(self.state).inspect_rollback(number)
        if original != Path(review["source"]) or current != Path(review["target"]):
            raise ValueError("实际目录与迁移记录不符，保留两处数据。")
        return review

    def restore_previous(self, reviewed: dict) -> None:
        """Switch only the account pointer, never copy, merge or delete files."""
        if self.review_previous() != reviewed:
            raise ValueError("数据已变化，请重新核对差异再决定是否切换。")
        original, *earlier = self.config["previous_data"]
        path = verify_binding(original, "data")
        if original.get("key"):
            private_root(path, "data")
        probe_write(path)
        self._save(data=original, previous_data=[self.config["data"], *earlier],
                   pending=None, verifying=None, verification_attempt=None, later=False)

    def confirm(self):
        number = self.config.get("verifying")
        if not number:
            return None
        from bandscope.kernel.storage_migration import StorageMigration
        with self.exclusive():
            if self.config != self._read():
                raise ValueError("存储位置已变更，请重新核对。")
            self.check_active()
            result = StorageMigration(self.state).mark_verified(number)
            self._save(verifying=None)
            return result

    def paths(self):
        return StoragePaths(self.check_active(), Path(self.config["cache"]["path"]), account=self)
