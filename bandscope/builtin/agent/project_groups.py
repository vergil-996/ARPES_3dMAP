# -*- coding: utf-8 -*-
"""制作中插件的轻量分组存储：只记录分组名、归属与折叠状态，不修改插件工程目录。"""
from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from typing import Dict, List, Optional

VERSION = 1
MAX_GROUP_NAME = 40
MAX_GROUPS = 200


class ProjectGroupStore:
    """持久化于 Agent 数据目录下的 ``project_groups.json``。"""

    def __init__(self, path: Path, *, check_data=None) -> None:
        self.path = Path(path)
        self._check_data = check_data
        self._loaded = False
        self._groups: List[Dict[str, str]] = []
        self._assignments: Dict[str, str] = {}
        self._expanded: Dict[str, bool] = {}

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        self._groups = []
        self._assignments = {}
        self._expanded = {}
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        seen_ids = set()
        raw_groups = data.get("groups")
        if isinstance(raw_groups, list):
            for entry in raw_groups:
                if not isinstance(entry, dict):
                    continue
                gid = str(entry.get("id") or "").strip()
                name = str(entry.get("name") or "").strip()[:MAX_GROUP_NAME]
                if not gid or not name or gid in seen_ids:
                    continue
                seen_ids.add(gid)
                self._groups.append({"id": gid, "name": name})
                if len(self._groups) >= MAX_GROUPS:
                    break
        raw_assignments = data.get("assignments")
        if isinstance(raw_assignments, dict):
            for pid, gid in raw_assignments.items():
                key = str(pid or "").strip()
                val = str(gid or "").strip()
                if key and val in seen_ids:
                    self._assignments[key] = val
        raw_expanded = data.get("expanded")
        if isinstance(raw_expanded, dict):
            for gid, flag in raw_expanded.items():
                key = str(gid or "").strip()
                if key in seen_ids:
                    self._expanded[key] = bool(flag)

    def _save(self) -> bool:
        payload = {
            "version": VERSION,
            "groups": list(self._groups),
            "assignments": dict(self._assignments),
            "expanded": dict(self._expanded),
        }
        try:
            if self._check_data:
                self._check_data()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self.path)
        except (OSError, ValueError):
            self._loaded = False
            return False
        return True

    def reload(self) -> None:
        self._loaded = False
        self._ensure_loaded()

    def groups(self) -> List[Dict[str, str]]:
        self._ensure_loaded()
        return [dict(item) for item in self._groups]

    def assignments(self) -> Dict[str, str]:
        self._ensure_loaded()
        return dict(self._assignments)

    def group_of(self, project_id: str) -> str:
        self._ensure_loaded()
        pid = str(project_id or "").strip()
        gid = self._assignments.get(pid, "")
        if gid and any(item["id"] == gid for item in self._groups):
            return gid
        return ""

    def create_group(self, name: str) -> Optional[Dict[str, str]]:
        self._ensure_loaded()
        clean = str(name or "").strip()[:MAX_GROUP_NAME]
        if not clean or len(self._groups) >= MAX_GROUPS:
            return None
        gid = "grp_" + uuid.uuid4().hex[:12]
        group = {"id": gid, "name": clean}
        self._groups.append(group)
        self._expanded[gid] = True
        return dict(group) if self._save() else None

    def rename_group(self, group_id: str, name: str) -> bool:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        clean = str(name or "").strip()[:MAX_GROUP_NAME]
        if not gid or not clean:
            return False
        for item in self._groups:
            if item["id"] == gid:
                if item["name"] == clean:
                    return True
                item["name"] = clean
                return self._save()
        return False

    def delete_group(self, group_id: str) -> bool:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid:
            return False
        before = len(self._groups)
        self._groups = [item for item in self._groups if item["id"] != gid]
        if len(self._groups) == before:
            return False
        self._assignments = {
            pid: assigned for pid, assigned in self._assignments.items()
            if assigned != gid
        }
        self._expanded.pop(gid, None)
        return self._save()

    def assign_project(self, project_id: str, group_id: Optional[str]) -> bool:
        self._ensure_loaded()
        pid = str(project_id or "").strip()
        if not pid:
            return False
        gid = str(group_id or "").strip()
        if not gid:
            if pid in self._assignments:
                self._assignments.pop(pid, None)
                return self._save()
            return True
        if not any(item["id"] == gid for item in self._groups):
            return False
        if self._assignments.get(pid) != gid:
            self._assignments[pid] = gid
            return self._save()
        return True

    def is_expanded(self, group_id: str, *, default: bool = True) -> bool:
        self._ensure_loaded()
        return self._expanded.get(str(group_id or "").strip(), default)

    def set_expanded(self, group_id: str, expanded: bool) -> None:
        self._ensure_loaded()
        gid = str(group_id or "").strip()
        if not gid or not any(item["id"] == gid for item in self._groups):
            return
        flag = bool(expanded)
        if self._expanded.get(gid) is not flag:
            self._expanded[gid] = flag
            self._save()

    def signature(self) -> tuple:
        self._ensure_loaded()
        return (
            tuple((item["id"], item["name"]) for item in self._groups),
            tuple(sorted(self._assignments.items())),
        )
