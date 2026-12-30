# -*- coding: utf-8 -*-
"""BandScope Blender 工程本机全局索引与嵌套多归属分组存储。

- 只读扫描工程目录中的 ``*.assets/scene.json`` 标记（须含
  ``project.format == "bandscope-blender-project"`` 与非空 ``project.project_id``）。
- 所有分组与索引元数据保存在本机全局 JSON 文件中，绝不修改或删除磁盘上的
  ``.blend``、``.assets/`` 或 ``.bsview.json``。
- 支持任意层级嵌套子分组（防环）、单个工程同时分属多个分组。
- 删除分组时，其直接子分组释放到根目录；工程仅移除该分组归属（若无其他
  分组归属，则自动回到根目录「未分组」）。
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime
import json
import os
from pathlib import Path
import sys
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
import uuid

from bandscope.exporting.blender_project import BLENDER_PROJECT_FORMAT

INDEX_VERSION = 1
INDEX_FILENAME = "blender_project_index.json"
MAX_GROUP_NAME = 48
MAX_GROUPS = 500


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).astimezone().isoformat(timespec="seconds")


def _norm_path(path: Any) -> str:
    if not path:
        return ""
    raw = str(path)
    try:
        resolved = str(Path(raw).expanduser().resolve())
    except (OSError, ValueError):
        resolved = raw
    return os.path.normcase(os.path.normpath(resolved))


def _storage(ctx: Any):
    getter = getattr(ctx, "get_service", None)
    return getter("kernel.storage_paths", required=False) if callable(getter) else None


def blender_log_path(ctx: Any, operation: str) -> Path:
    storage = _storage(ctx)
    if storage is not None:
        root = Path(storage.path("logs"))
    elif getattr(sys, "_MEIPASS", None):
        from PyQt5.QtCore import QStandardPaths
        root = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / "logs"
    else:
        root = Path.cwd() / ".local" / "logs"
    return root / f"blender-{operation}-{datetime.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.log"


def default_blender_index_path(ctx: Any = None) -> Path:
    """索引保存在数据根，工程与资产始终留在用户选定的位置。"""
    override = os.environ.get("BANDSCOPE_BLENDER_INDEX_PATH", "").strip()
    if override:
        return Path(override)
    storage = _storage(ctx)
    if storage is not None:
        return Path(storage.path("blender_index"))
    if ctx is not None:
        try:
            data_dir = getattr(ctx, "data_dir", None)
        except Exception:
            data_dir = None
        if data_dir:
            return Path(data_dir) / INDEX_FILENAME
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "BandScope" / "plugin-data" / "builtin.export" / INDEX_FILENAME
    return Path.home() / ".bandscope" / "plugin-data" / "builtin.export" / INDEX_FILENAME


def _assets_path_for(blend_path: Path) -> Path:
    return blend_path.parent / f"{blend_path.stem}.assets"


def read_blender_project_marker(blend_path: Any, metadata: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """读取带 ``project_id`` 标记的 BandScope Blender 工程摘要；无标记或旧工程返回 ``None``。"""
    blend = Path(blend_path)
    try:
        blend = blend.expanduser().resolve()
    except (OSError, ValueError):
        return None
    assets = _assets_path_for(blend)
    raw = metadata
    if raw is None:
        scene_file = assets / "scene.json"
        if not scene_file.is_file():
            return None
        try:
            raw = json.loads(scene_file.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return None
    if not isinstance(raw, Mapping):
        return None
    project = raw.get("project")
    if not isinstance(project, Mapping):
        return None
    if project.get("format") != BLENDER_PROJECT_FORMAT:
        return None
    project_id = str(project.get("project_id") or "").strip()
    if not project_id:
        # 旧工程不含 project_id 标记，按约定不纳入标记索引。
        return None
    entries = raw.get("entries")
    titles: List[str] = []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            source = entry.get("source") if isinstance(entry.get("source"), Mapping) else {}
            title = str(
                source.get("page_title")
                or source.get("description")
                or entry.get("entry_id")
                or ""
            ).strip()
            if title:
                titles.append(title)
    try:
        schema_version = int(raw.get("schema_version") or 0)
    except (TypeError, ValueError):
        schema_version = 0
    return {
        "project_id": project_id,
        "name": blend.stem,
        "blend_path": str(blend),
        "assets_path": str(assets),
        "exported_at": str(project.get("exported_at") or "").strip(),
        "entry_count": len(entries) if isinstance(entries, list) else 0,
        "entry_titles": titles,
        "schema_version": schema_version,
    }


def blender_project_exists(record: Mapping[str, Any]) -> bool:
    """检查索引条目对应的 ``.blend`` 与同名 ``.assets/scene.json`` 是否仍存在。"""
    blend_raw = str(record.get("blend_path") or "").strip()
    if not blend_raw:
        return False
    blend = Path(blend_raw)
    if not blend.is_file():
        return False
    assets_raw = str(record.get("assets_path") or "").strip()
    assets = Path(assets_raw) if assets_raw else _assets_path_for(blend)
    return (assets / "scene.json").is_file()


@dataclass(frozen=True)
class ScanResult:
    added: int = 0
    updated: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class DeleteGroupResult:
    deleted: bool = False
    released_subgroups: int = 0
    detached_projects: int = 0
    orphaned_projects: int = 0


class BlenderProjectIndexStore:
    """持久化于本机全局 JSON 的 Blender 工程索引与嵌套分组存储。"""

    def __init__(self, path: Optional[Path] = None, ctx: Any = None) -> None:
        self.path = Path(path) if path is not None else default_blender_index_path(ctx)
        managed = path is None and not os.environ.get("BANDSCOPE_BLENDER_INDEX_PATH", "").strip()
        self._check_data = getattr(_storage(ctx), "check_data", None) if managed else None
        self._loaded = False
        self._groups: List[Dict[str, str]] = []
        self._expanded: Dict[str, bool] = {}
        self._projects: Dict[str, Dict[str, Any]] = {}

    # ------------------------------------------------------------------
    # 持久化
    # ------------------------------------------------------------------

    def reload(self) -> None:
        self._loaded = False
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._groups = []
        self._expanded = {}
        self._projects = {}
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, Mapping):
            return
        seen_ids = set()
        raw_groups = data.get("groups")
        if isinstance(raw_groups, list):
            for entry in raw_groups:
                if not isinstance(entry, Mapping):
                    continue
                gid = str(entry.get("id") or "").strip()
                name = str(entry.get("name") or "").strip()[:MAX_GROUP_NAME]
                parent_id = str(entry.get("parent_id") or "").strip()
                if not gid or not name or gid in seen_ids:
                    continue
                seen_ids.add(gid)
                self._groups.append({"id": gid, "name": name, "parent_id": parent_id})
                if len(self._groups) >= MAX_GROUPS:
                    break
        # 清洗非法父引用和环路，避免损坏文件导致 UI 死循环。
        for group in self._groups:
            if group["parent_id"] == group["id"] or group["parent_id"] not in seen_ids:
                group["parent_id"] = ""
        self._break_group_cycles()
        valid_ids = {g["id"] for g in self._groups}
        raw_expanded = data.get("expanded")
        if isinstance(raw_expanded, Mapping):
            for gid, flag in raw_expanded.items():
                key = str(gid or "").strip()
                if key in valid_ids:
                    self._expanded[key] = bool(flag)
        raw_projects = data.get("projects")
        if isinstance(raw_projects, Mapping):
            for pid, entry in raw_projects.items():
                if not isinstance(entry, Mapping):
                    continue
                project_id = str(entry.get("project_id") or pid or "").strip()
                blend_path = str(entry.get("blend_path") or "").strip()
                if not project_id or not blend_path:
                    continue
                raw_gids = entry.get("group_ids")
                group_ids: List[str] = []
                if isinstance(raw_gids, (list, tuple)):
                    for gid in raw_gids:
                        val = str(gid or "").strip()
                        if val in valid_ids and val not in group_ids:
                            group_ids.append(val)
                raw_titles = entry.get("entry_titles")
                titles = (
                    [str(t) for t in raw_titles if str(t).strip()]
                    if isinstance(raw_titles, (list, tuple)) else []
                )
                try:
                    entry_count = int(entry.get("entry_count") or 0)
                except (TypeError, ValueError):
                    entry_count = 0
                try:
                    schema_version = int(entry.get("schema_version") or 0)
                except (TypeError, ValueError):
                    schema_version = 0
                self._projects[project_id] = {
                    "project_id": project_id,
                    "name": str(entry.get("name") or Path(blend_path).stem),
                    "blend_path": blend_path,
                    "assets_path": str(entry.get("assets_path") or _assets_path_for(Path(blend_path))),
                    "exported_at": str(entry.get("exported_at") or ""),
                    "entry_count": entry_count,
                    "entry_titles": titles,
                    "schema_version": schema_version,
                    "group_ids": group_ids,
                    "last_opened_at": str(entry.get("last_opened_at") or ""),
                }

    def _break_group_cycles(self) -> None:
        by_id = {g["id"]: g for g in self._groups}
        for group in self._groups:
            visited = {group["id"]}
            current = group["parent_id"]
            while current:
                if current in visited or current not in by_id:
                    group["parent_id"] = ""
                    break
                visited.add(current)
                current = by_id[current]["parent_id"]

    def _save(self) -> None:
        if self._check_data:
            try:
                self._check_data()
            except (OSError, ValueError) as exc:
                self._loaded = False
                raise OSError("Blender 索引所在的用户数据目录不可用，请重新定位。") from exc
        payload = {
            "version": INDEX_VERSION,
            "groups": [dict(g) for g in self._groups],
            "expanded": dict(self._expanded),
            "projects": {
                pid: {**record, "group_ids": list(record["group_ids"]), "entry_titles": list(record["entry_titles"])}
                for pid, record in self._projects.items()
            },
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f".{self.path.name}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    # ------------------------------------------------------------------
    # 分组操作（支持嵌套子分组）
    # ------------------------------------------------------------------

    def groups(self) -> List[Dict[str, str]]:
        self._ensure_loaded()
        return [dict(g) for g in self._groups]

    def get_group(self, group_id: str) -> Optional[Dict[str, str]]:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        for g in self._groups:
            if g["id"] == gid:
                return dict(g)
        return None

    def child_groups(self, parent_id: str = "") -> List[Dict[str, str]]:
        self._ensure_loaded()
        pid = str(parent_id or "").strip()
        return [dict(g) for g in self._groups if g["parent_id"] == pid]

    def group_path(self, group_id: str) -> str:
        """返回 ``父分组 / 子分组`` 形式的可读路径。"""
        self._ensure_loaded()
        by_id = {g["id"]: g for g in self._groups}
        parts: List[str] = []
        current = str(group_id or "").strip()
        seen = set()
        while current and current in by_id and current not in seen:
            seen.add(current)
            parts.append(by_id[current]["name"])
            current = by_id[current]["parent_id"]
        parts.reverse()
        return " / ".join(parts)

    def iter_groups_tree(self, parent_id: str = "", depth: int = 0) -> List[Tuple[Dict[str, str], int]]:
        """深度优先返回 ``(group_dict, depth)`` 列表。"""
        self._ensure_loaded()
        result: List[Tuple[Dict[str, str], int]] = []
        for child in self.child_groups(parent_id):
            result.append((child, depth))
            result.extend(self.iter_groups_tree(child["id"], depth + 1))
        return result

    def is_descendant(self, group_id: str, possible_ancestor_id: str) -> bool:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        anc = str(possible_ancestor_id or "").strip()
        if not gid or not anc:
            return False
        by_id = {g["id"]: g for g in self._groups}
        current = gid
        seen = set()
        while current and current in by_id and current not in seen:
            seen.add(current)
            parent = by_id[current]["parent_id"]
            if parent == anc:
                return True
            current = parent
        return False

    def create_group(self, name: str, parent_id: str = "") -> Optional[Dict[str, str]]:
        self._ensure_loaded()
        clean = str(name or "").strip()[:MAX_GROUP_NAME]
        if not clean or len(self._groups) >= MAX_GROUPS:
            return None
        pid = str(parent_id or "").strip()
        if pid and not any(g["id"] == pid for g in self._groups):
            return None
        gid = "grp_" + uuid.uuid4().hex[:12]
        group = {"id": gid, "name": clean, "parent_id": pid}
        self._groups.append(group)
        self._expanded[gid] = True
        if pid:
            self._expanded[pid] = True
        self._save()
        return dict(group)

    def rename_group(self, group_id: str, name: str) -> bool:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        clean = str(name or "").strip()[:MAX_GROUP_NAME]
        if not gid or not clean:
            return False
        for g in self._groups:
            if g["id"] == gid:
                if g["name"] == clean:
                    return True
                g["name"] = clean
                self._save()
                return True
        return False

    def move_group(self, group_id: str, new_parent_id: str = "") -> bool:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        target = str(new_parent_id or "").strip()
        group = next((g for g in self._groups if g["id"] == gid), None)
        if group is None:
            return False
        if target:
            if target == gid or not any(g["id"] == target for g in self._groups):
                return False
            if self.is_descendant(target, gid):
                return False
        if group["parent_id"] == target:
            return True
        group["parent_id"] = target
        if target:
            self._expanded[target] = True
        self._save()
        return True

    def delete_group(self, group_id: str) -> DeleteGroupResult:
        """删除分组：直接子分组释放至根目录；内部工程移除该分组归属。"""
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid or not any(g["id"] == gid for g in self._groups):
            return DeleteGroupResult(deleted=False)
        self._groups = [g for g in self._groups if g["id"] != gid]
        released_subgroups = 0
        for g in self._groups:
            if g["parent_id"] == gid:
                g["parent_id"] = ""
                released_subgroups += 1
        detached_projects = 0
        orphaned_projects = 0
        for record in self._projects.values():
            if gid in record["group_ids"]:
                record["group_ids"] = [item for item in record["group_ids"] if item != gid]
                detached_projects += 1
                if not record["group_ids"]:
                    orphaned_projects += 1
        self._expanded.pop(gid, None)
        self._save()
        return DeleteGroupResult(
            deleted=True,
            released_subgroups=released_subgroups,
            detached_projects=detached_projects,
            orphaned_projects=orphaned_projects,
        )

    def is_expanded(self, group_id: str, *, default: bool = True) -> bool:
        self._ensure_loaded()
        return self._expanded.get(str(group_id or "").strip(), default)

    def set_expanded(self, group_id: str, expanded: bool) -> None:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid or not any(g["id"] == gid for g in self._groups):
            return
        flag = bool(expanded)
        if self._expanded.get(gid) is not flag:
            self._expanded[gid] = flag
            self._save()

    # ------------------------------------------------------------------
    # 工程索引操作（支持多归属与批量操作）
    # ------------------------------------------------------------------

    def projects(self) -> List[Dict[str, Any]]:
        self._ensure_loaded()
        return [
            {**r, "group_ids": list(r["group_ids"]), "entry_titles": list(r["entry_titles"])}
            for r in self._projects.values()
        ]

    def get_project(self, project_id: str) -> Optional[Dict[str, Any]]:
        self._ensure_loaded()
        record = self._projects.get(str(project_id or "").strip())
        if record is None:
            return None
        return {**record, "group_ids": list(record["group_ids"]), "entry_titles": list(record["entry_titles"])}

    def projects_in_group(self, group_id: str) -> List[Dict[str, Any]]:
        """返回直接归属 ``group_id`` 的工程；``group_id == ''`` 返回未分组工程。"""
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        items = []
        for record in self._projects.values():
            if (not gid and not record["group_ids"]) or (gid and gid in record["group_ids"]):
                items.append({**record, "group_ids": list(record["group_ids"]), "entry_titles": list(record["entry_titles"])})
        items.sort(key=lambda item: (item.get("exported_at") or "", item.get("name") or ""), reverse=True)
        return items

    def _valid_group_ids(self, group_ids: Optional[Iterable[str]]) -> List[str]:
        valid = {g["id"] for g in self._groups}
        result: List[str] = []
        if not group_ids:
            return result
        for gid in group_ids:
            val = str(gid or "").strip()
            if val in valid and val not in result:
                result.append(val)
        return result

    def register_project(
        self,
        blend_path: Any,
        *,
        group_ids: Optional[Sequence[str]] = None,
        metadata: Optional[Mapping[str, Any]] = None,
        preserve_groups_if_existing: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """登记或更新带标记的 Blender 工程。

        - 若同路径曾登记了不同的 ``project_id``（例如覆盖导出生成了新 ID），
          先移除同路径旧条目，避免出现两条指向同一文件的重复记录；
        - 当 ``group_ids`` 显式传入时，使用传入分组列表（支持多归属或空列表=根目录）；
        - 未传 ``group_ids`` 且该 ``project_id`` 已存在时保留原归属。
        """
        self._ensure_loaded()
        marker = read_blender_project_marker(blend_path, metadata=metadata)
        if marker is None:
            return None
        pid = marker["project_id"]
        norm = _norm_path(marker["blend_path"])
        # 清理同路径的旧 ID 条目（覆盖导出生成新 ID 时避免同路径幽灵记录）
        stale_ids = [
            old_id for old_id, rec in self._projects.items()
            if old_id != pid and _norm_path(rec.get("blend_path")) == norm
        ]
        for old_id in stale_ids:
            self._projects.pop(old_id, None)
        existing = self._projects.get(pid)
        if group_ids is not None:
            assigned = self._valid_group_ids(group_ids)
        elif preserve_groups_if_existing and existing is not None:
            assigned = self._valid_group_ids(existing.get("group_ids"))
        else:
            assigned = []
        record = {
            **marker,
            "group_ids": assigned,
            "last_opened_at": str(existing.get("last_opened_at") or "") if existing else "",
        }
        self._projects[pid] = record
        self._save()
        return self.get_project(pid)

    def mark_opened(self, project_id: str) -> bool:
        self._ensure_loaded()
        record = self._projects.get(str(project_id or "").strip())
        if record is None:
            return False
        record["last_opened_at"] = _now_iso()
        self._save()
        return True

    def set_project_groups(self, project_id: str, group_ids: Iterable[str]) -> bool:
        self._ensure_loaded()
        record = self._projects.get(str(project_id or "").strip())
        if record is None:
            return False
        cleaned = self._valid_group_ids(group_ids)
        if record["group_ids"] != cleaned:
            record["group_ids"] = cleaned
            self._save()
        return True

    def add_projects_to_group(self, project_ids: Iterable[str], group_id: str) -> int:
        """批量把工程添加到目标分组（保留已有其他分组归属）。"""
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid or not any(g["id"] == gid for g in self._groups):
            return 0
        changed = 0
        for pid in {str(x or "").strip() for x in project_ids}:
            record = self._projects.get(pid)
            if record is None:
                continue
            if gid not in record["group_ids"]:
                record["group_ids"].append(gid)
                changed += 1
        if changed:
            self._save()
        return changed

    def remove_projects_from_group(self, project_ids: Iterable[str], group_id: str) -> int:
        """批量把工程从指定分组移除（不删除索引本身或磁盘文件）。"""
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid:
            return 0
        changed = 0
        for pid in {str(x or "").strip() for x in project_ids}:
            record = self._projects.get(pid)
            if record is None:
                continue
            if gid in record["group_ids"]:
                record["group_ids"] = [item for item in record["group_ids"] if item != gid]
                changed += 1
        if changed:
            self._save()
        return changed

    def move_projects_to_group(
        self,
        items: Sequence[Tuple[str, str]],
        target_group_id: str,
    ) -> int:
        """批量移动工程：``items`` 为 ``(project_id, source_group_id)``。

        - 从 ``source_group_id`` 移除（若非空），保留工程在其他非源分组的归属；
        - 若 ``target_group_id`` 非空则加入目标分组（若已存在则去重）。
        """
        self._ensure_loaded()
        target = str(target_group_id or "").strip()
        if target and not any(g["id"] == target for g in self._groups):
            return 0
        changed = 0
        for pid_raw, src_raw in items:
            pid = str(pid_raw or "").strip()
            src = str(src_raw or "").strip()
            record = self._projects.get(pid)
            if record is None:
                continue
            if src == target:
                continue
            before = list(record["group_ids"])
            updated = [gid for gid in before if gid != src] if src else list(before)
            if target and target not in updated:
                updated.append(target)
            if updated != before:
                record["group_ids"] = updated
                changed += 1
        if changed:
            self._save()
        return changed

    def remove_projects(self, project_ids: Iterable[str]) -> int:
        """从本机索引批量移除条目；绝不删除磁盘上的 Blender 工程文件。"""
        self._ensure_loaded()
        removed = 0
        for pid in {str(x or "").strip() for x in project_ids}:
            if pid in self._projects:
                self._projects.pop(pid, None)
                removed += 1
        if removed:
            self._save()
        return removed

    def relocate_project(self, project_id: str, new_blend_path: Any) -> Optional[Dict[str, Any]]:
        """重新定位已移动的工程并更新索引路径（保留原分组归属）。"""
        self._ensure_loaded()
        pid = str(project_id or "").strip()
        existing = self._projects.get(pid)
        if existing is None:
            return None
        blend = Path(new_blend_path)
        if not blend.is_file():
            return None
        marker = read_blender_project_marker(blend)
        if marker is None:
            return None
        groups = list(existing["group_ids"])
        last_opened = str(existing.get("last_opened_at") or "")
        new_pid = marker["project_id"]
        norm = _norm_path(marker["blend_path"])
        stale_ids = [
            old_id for old_id, rec in self._projects.items()
            if old_id not in (pid, new_pid) and _norm_path(rec.get("blend_path")) == norm
        ]
        for old_id in stale_ids:
            self._projects.pop(old_id, None)
        if new_pid != pid:
            self._projects.pop(pid, None)
        record = {
            **marker,
            "group_ids": self._valid_group_ids(groups),
            "last_opened_at": last_opened,
        }
        self._projects[new_pid] = record
        self._save()
        return self.get_project(new_pid)

    def scan_directory(self, root_dir: Any) -> ScanResult:
        """递归扫描目录内带标记的 ``*.assets/scene.json`` 并登记到索引。"""
        self._ensure_loaded()
        root = Path(root_dir)
        if not root.is_dir():
            return ScanResult()
        added = 0
        updated = 0
        skipped = 0
        dirty = False
        for current, dirs, files in os.walk(str(root)):
            # 跳过隐藏临时目录，避免扫进暂存区
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            current_path = Path(current)
            if current_path.name.endswith(".assets") and "scene.json" in files:
                stem = current_path.name[:-len(".assets")]
                blend_path = current_path.parent / f"{stem}.blend"
                if not blend_path.is_file():
                    skipped += 1
                    continue
                marker = read_blender_project_marker(blend_path)
                if marker is None:
                    skipped += 1
                    continue
                pid = marker["project_id"]
                norm = _norm_path(marker["blend_path"])
                stale_ids = [
                    old_id for old_id, rec in self._projects.items()
                    if old_id != pid and _norm_path(rec.get("blend_path")) == norm
                ]
                for old_id in stale_ids:
                    self._projects.pop(old_id, None)
                    dirty = True
                existing = self._projects.get(pid)
                if existing is None:
                    self._projects[pid] = {
                        **marker,
                        "group_ids": [],
                        "last_opened_at": "",
                    }
                    added += 1
                    dirty = True
                else:
                    changed = any(
                        existing.get(key) != marker.get(key)
                        for key in ("name", "blend_path", "assets_path", "exported_at",
                                    "entry_count", "entry_titles", "schema_version")
                    )
                    if changed:
                        existing.update(marker)
                        updated += 1
                        dirty = True
                # 不再深入已经识别的 .assets 子目录
                dirs[:] = []
        if dirty:
            self._save()
        return ScanResult(added=added, updated=updated, skipped=skipped)


__all__ = [
    "BlenderProjectIndexStore",
    "DeleteGroupResult",
    "INDEX_FILENAME",
    "INDEX_VERSION",
    "MAX_GROUPS",
    "MAX_GROUP_NAME",
    "ScanResult",
    "blender_project_exists",
    "default_blender_index_path",
    "read_blender_project_marker",
]
