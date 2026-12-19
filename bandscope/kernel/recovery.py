# -*- coding: utf-8 -*-
"""崩溃哨兵、隔离记录与恢复通知。

- 启动前为任何非默认核心提供者写 ``boot_sentinel.json``；正常进入健康态时清除。
  若下次启动发现遗留哨兵，判定上次为该提供者原生硬崩溃，直接隔离并回退默认提供者，
  保证绝不出现二次启动死循环。
- ``quarantine.json`` 记录被隔离的提供者（服务、插件、来源、错误摘要与时间）。
- 通知列表供外壳显示非模态恢复通知条与「查看诊断」「重新启用」入口。
"""
from __future__ import annotations

import json
import os
import time
import traceback
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

BOOT_SENTINEL_FILENAME = "boot_sentinel.json"
QUARANTINE_FILENAME = "quarantine.json"

#: 记录的错误栈最大长度。
MAX_TRACEBACK_CHARS = 8000


def default_kernel_state_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else (Path.home() / "AppData" / "Local")
    return root / "BandScope" / "kernel"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, path)
    except BaseException:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None


def exception_summary(exc: Optional[BaseException]) -> str:
    if exc is None:
        return ""
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def truncate_traceback(text: str) -> str:
    value = str(text or "")
    if len(value) <= MAX_TRACEBACK_CHARS:
        return value
    return value[:MAX_TRACEBACK_CHARS] + "\n...（已截断）"


@dataclass(frozen=True)
class SentinelCheck:
    """启动时对遗留 ``boot_sentinel.json`` 的检查结果。"""

    present: bool = False
    entries: Tuple[Tuple[str, str], ...] = ()
    external_plugins: Tuple[str, ...] = ()
    error: str = ""
    raw: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QuarantineEntry:
    service_id: str
    plugin_id: str
    source: str
    reason: str
    error: str
    summary: str
    issue_ts: float
    ts: float

    def to_dict(self) -> Dict[str, Any]:
        return {
            "service_id": self.service_id,
            "plugin_id": self.plugin_id,
            "source": self.source,
            "reason": self.reason,
            "error": self.error,
            "summary": self.summary,
            "issue_ts": self.issue_ts,
            "ts": self.ts,
        }

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any], *, fallback_ts: float = 0.0) -> "QuarantineEntry":
        return cls(
            service_id=str(payload.get("service_id") or ""),
            plugin_id=str(payload.get("plugin_id") or ""),
            source=str(payload.get("source") or ""),
            reason=str(payload.get("reason") or ""),
            error=str(payload.get("error") or ""),
            summary=str(payload.get("summary") or ""),
            issue_ts=float(payload.get("issue_ts") or fallback_ts or 0.0),
            ts=float(payload.get("ts") or 0.0),
        )


@dataclass(frozen=True)
class RecoveryNotice:
    notice_id: str
    level: str
    message: str
    service_id: str = ""
    plugin_id: str = ""
    action_label: str = ""
    action_kind: str = ""
    created_at: float = 0.0
    details: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "level": self.level,
            "message": self.message,
            "service_id": self.service_id,
            "plugin_id": self.plugin_id,
            "action_label": self.action_label,
            "action_kind": self.action_kind,
            "created_at": self.created_at,
            "details": dict(self.details),
        }


class RecoveryManager:
    """启动哨兵、隔离表与恢复通知的唯一状态持有者。"""

    def __init__(
        self,
        state_dir: Optional[str | Path] = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else default_kernel_state_dir()
        self._clock = clock
        self._notices: List[RecoveryNotice] = []

    # ------------------------------------------------------------------ 路径
    @property
    def boot_sentinel_path(self) -> Path:
        return self.state_dir / BOOT_SENTINEL_FILENAME

    @property
    def quarantine_path(self) -> Path:
        return self.state_dir / QUARANTINE_FILENAME

    # ------------------------------------------------------------------ 哨兵
    def write_boot_sentinel(
        self,
        entries: Sequence[Tuple[str, str]] = (),
        *,
        external_plugins: Sequence[str] = (),
    ) -> None:
        """原子写入待验证的非默认核心提供者与外部插件列表；均为空时等价于清除。"""
        cleaned: List[Tuple[str, str]] = []
        seen = set()
        for service_id, plugin_id in entries:
            key = (str(service_id or ""), str(plugin_id or ""))
            if not key[0] or not key[1] or key in seen:
                continue
            seen.add(key)
            cleaned.append(key)
        cleaned_ext: List[str] = []
        seen_ext = set()
        for plugin_id in external_plugins:
            pid = str(plugin_id or "").strip()
            if not pid or pid in seen_ext:
                continue
            seen_ext.add(pid)
            cleaned_ext.append(pid)
        if not cleaned and not cleaned_ext:
            self.clear_boot_sentinel()
            return
        payload: Dict[str, Any] = {
            "attempt_ts": float(self._clock()),
            "pending": [{"service_id": sid, "plugin_id": pid} for sid, pid in cleaned],
        }
        if cleaned:
            payload["service_id"] = cleaned[0][0]
            payload["plugin_id"] = cleaned[0][1]
        if cleaned_ext:
            payload["external_plugins"] = cleaned_ext
        _atomic_write_json(self.boot_sentinel_path, payload)

    def clear_boot_sentinel(self) -> None:
        try:
            self.boot_sentinel_path.unlink(missing_ok=True)
        except OSError:
            pass

    def check_boot_sentinel(self) -> SentinelCheck:
        """只读检查遗留哨兵；返回解析后的待隔离提供者与待停用外部插件列表。"""
        path = self.boot_sentinel_path
        if not path.exists():
            return SentinelCheck()
        raw = _read_json(path)
        if not isinstance(raw, Mapping):
            return SentinelCheck(present=True, error="boot_sentinel.json 损坏，已忽略。")
        entries: List[Tuple[str, str]] = []
        pending = raw.get("pending")
        if isinstance(pending, list):
            for item in pending:
                if isinstance(item, Mapping):
                    sid = str(item.get("service_id") or "").strip()
                    pid = str(item.get("plugin_id") or "").strip()
                    if sid and pid:
                        entries.append((sid, pid))
        if not entries:
            sid = str(raw.get("service_id") or "").strip()
            pid = str(raw.get("plugin_id") or "").strip()
            if sid and pid:
                entries.append((sid, pid))
        external_plugins: List[str] = []
        raw_ext = raw.get("external_plugins")
        if isinstance(raw_ext, list):
            for item in raw_ext:
                pid = str(item or "").strip()
                if pid and pid not in external_plugins:
                    external_plugins.append(pid)
        if not entries and not external_plugins:
            return SentinelCheck(present=True, error="boot_sentinel.json 缺少有效的 service_id/plugin_id，已忽略。", raw=dict(raw))
        return SentinelCheck(
            present=True,
            entries=tuple(entries),
            external_plugins=tuple(external_plugins),
            raw=dict(raw),
        )

    def consume_boot_sentinel(self) -> SentinelCheck:
        check = self.check_boot_sentinel()
        if check.present:
            self.clear_boot_sentinel()
        return check

    # ------------------------------------------------------------------ 隔离表
    def _load_quarantine(self) -> List[QuarantineEntry]:
        payload = _read_json(self.quarantine_path)
        entries: List[QuarantineEntry] = []
        if isinstance(payload, Mapping):
            raw_entries = payload.get("entries")
        elif isinstance(payload, list):
            raw_entries = payload
        else:
            raw_entries = []
        if isinstance(raw_entries, list):
            for item in raw_entries:
                if isinstance(item, Mapping):
                    entry = QuarantineEntry.from_mapping(item)
                    if entry.service_id and entry.plugin_id:
                        entries.append(entry)
        return entries

    def _save_quarantine(self, entries: Sequence[QuarantineEntry]) -> None:
        payload = {"version": 1, "entries": [entry.to_dict() for entry in entries]}
        _atomic_write_json(self.quarantine_path, payload)

    def quarantined_entries(self) -> Tuple[QuarantineEntry, ...]:
        return tuple(self._load_quarantine())

    def quarantine_entry(self, service_id: str, plugin_id: str) -> Optional[QuarantineEntry]:
        for entry in self._load_quarantine():
            if entry.service_id == service_id and entry.plugin_id == plugin_id:
                return entry
        return None

    def is_quarantined(self, service_id: str, plugin_id: str) -> bool:
        return self.quarantine_entry(service_id, plugin_id) is not None

    def quarantine_provider(
        self,
        service_id: str,
        plugin_id: str,
        *,
        source: str = "",
        reason: str = "",
        error: Optional[BaseException] = None,
        error_message: str = "",
        traceback_text: str = "",
        details: Optional[Mapping[str, Any]] = None,
    ) -> QuarantineEntry:
        """把一个故障核心提供者写入 ``quarantine.json``（同键覆盖为最新记录）。"""
        stamp = float(self._clock())
        summary = exception_summary(error) if error is not None else str(error_message or "")
        trace = traceback_text
        if not trace and error is not None and error.__traceback__ is not None:
            trace = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        entry = QuarantineEntry(
            service_id=str(service_id),
            plugin_id=str(plugin_id),
            source=str(source or ""),
            reason=str(reason or summary or source),
            error=summary,
            summary=truncate_traceback(trace or summary),
            issue_ts=stamp,
            ts=stamp,
        )
        entries = [item for item in self._load_quarantine() if not (item.service_id == service_id and item.plugin_id == plugin_id)]
        entries.append(entry)
        self._save_quarantine(entries)
        return entry

    def clear_quarantine(self, *, service_id: Optional[str] = None, plugin_id: Optional[str] = None) -> int:
        entries = self._load_quarantine()
        kept: List[QuarantineEntry] = []
        removed = 0
        for entry in entries:
            matches_service = service_id is None or entry.service_id == service_id
            matches_plugin = plugin_id is None or entry.plugin_id == plugin_id
            if matches_service and matches_plugin:
                removed += 1
            else:
                kept.append(entry)
        if removed:
            self._save_quarantine(kept)
        return removed

    # ------------------------------------------------------------------ 通知
    def add_notice(
        self,
        level: str,
        message: str,
        *,
        service_id: str = "",
        plugin_id: str = "",
        action_label: str = "",
        action_kind: str = "",
        details: Optional[Mapping[str, Any]] = None,
    ) -> RecoveryNotice:
        notice = RecoveryNotice(
            notice_id=uuid.uuid4().hex,
            level=str(level or "info"),
            message=str(message or ""),
            service_id=str(service_id or ""),
            plugin_id=str(plugin_id or ""),
            action_label=str(action_label or ""),
            action_kind=str(action_kind or ""),
            created_at=float(self._clock()),
            details=dict(details or {}),
        )
        self._notices.append(notice)
        return notice

    def notices(self) -> Tuple[RecoveryNotice, ...]:
        return tuple(self._notices)

    def consume_notices(self) -> Tuple[RecoveryNotice, ...]:
        items = tuple(self._notices)
        self._notices.clear()
        return items

    def clear_notices(self) -> None:
        self._notices.clear()

    def reset_state_files(self) -> None:
        """重置按钮使用：清除启动哨兵与隔离表（不删除通知）。"""
        self.clear_boot_sentinel()
        try:
            self.quarantine_path.unlink(missing_ok=True)
        except OSError:
            pass
