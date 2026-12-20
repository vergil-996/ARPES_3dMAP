# -*- coding: utf-8 -*-
"""Same-batch concurrent read scheduler for numeric measurements and project reads (no Qt).

Strict contract:
* Only complete batches of >= 2 homogeneous ``measure`` (stats/profile/peaks/map,
  no image_id/panel/region, same target revision and data generation) or
  ``read_project_file`` (same authoring session and bound project_id) qualify.
* Never cherry-picks sub-slices from mixed batches and never skips bad arguments.
* Max 2 in-flight jobs per batch, sharing the window-level ``JobRunner``.
* Workers receive only fixed inputs, a ``CancelToken``, and a progress callback.
* Out-of-order completion is buffered only until the contiguous prefix starting at
  ``next_delivery_index`` is ready.  Registration, ``Turn.settle()``, and session
  history updates happen strictly on the UI thread in original model order.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

from .jobs import CANCELLED, FAILED, SUCCEEDED, TIMED_OUT, JobHandle, JobRunner

ELIGIBLE_MEASURE_OPS = frozenset({"stats", "profile", "peaks", "map"})
IMAGE_POINTING_KEYS = frozenset({"image_id", "panel", "region"})
MAX_BATCH_CONCURRENCY = 2
DEFAULT_CONCURRENCY: Dict[str, int] = {
    "measure": 2,
    "read_project_file": 1,
}

# Item lifecycle states
ITEM_QUEUED = "queued"
ITEM_SUBMITTED = "submitted"
ITEM_READY = "ready"
ITEM_DELIVERED = "delivered"
ITEM_CANCELLED = "cancelled"
ITEM_FAILED = "failed"
ITEM_SKIPPED = "skipped"


def normalize_concurrency(value: Any) -> int:
    """Clamp per-tool batch concurrency strictly to {1, 2}."""
    try:
        num = int(value)
    except (TypeError, ValueError):
        return 1
    return 2 if num >= 2 else 1


def classify_homogeneous_category(
    pending_batch: Sequence[Tuple[str, str, Mapping[str, Any]]],
) -> Optional[str]:
    """Return ``'measure'``, ``'read_project_file'``, or ``None`` if ineligible."""
    if not isinstance(pending_batch, (list, tuple)) or len(pending_batch) < 2:
        return None
    names = {str(name or "") for _cid, name, _args in pending_batch}
    if names == {"measure"}:
        for _cid, _name, args in pending_batch:
            if not isinstance(args, Mapping):
                return None
            op = str(args.get("operation") or "")
            if op not in ELIGIBLE_MEASURE_OPS:
                return None
            if any(key in args and args.get(key) is not None for key in IMAGE_POINTING_KEYS):
                return None
        return "measure"
    if names == {"read_project_file"}:
        project_ids = set()
        for _cid, _name, args in pending_batch:
            if not isinstance(args, Mapping):
                return None
            pid = str(args.get("project_id") or "").strip()
            path = str(args.get("path") or "").strip()
            if not pid or not path:
                return None
            project_ids.add(pid)
        if len(project_ids) != 1:
            return None
        return "read_project_file"
    return None


@dataclass
class ReadBatchItem:
    index: int
    call_id: str
    name: str
    args: Dict[str, Any]
    state: str = ITEM_QUEUED
    handle: Optional[JobHandle] = None
    job_id: str = ""
    started_at: float = 0.0
    estimate_bytes: int = 0
    outcome: Optional[Dict[str, Any]] = None
    error_code: str = ""
    error_message: str = ""
    delivered: bool = False
    registered_result_id: str = ""
    _delivered_notified: bool = False

    def clear_refs(self) -> None:
        handle = self.handle
        if handle is not None:
            try:
                handle.clear_payload()
            except Exception:
                pass
        self.handle = None
        self.outcome = None


@dataclass
class ProjectReadBatchState:
    """Thread-safe shared state for a single project read batch."""

    project_id: str
    initial_version: str = ""
    initial_digest: str = ""
    init_error: Optional[Dict[str, Any]] = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    init_done: bool = False
    file_cache: Dict[str, Tuple[str, bytes, str]] = field(default_factory=dict)
    file_events: Dict[str, threading.Event] = field(default_factory=dict)
    file_errors: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # Re-verification cache shared across items in a single delivery wave.
    verified_wave: int = -1
    verified_status: str = ""  # "" | "ok" | "not_found" | "content_changed" | "error"
    verified_digest: str = ""
    verified_error: Optional[Dict[str, Any]] = None

    def clear(self) -> None:
        with self.lock:
            self.file_cache.clear()
            self.file_events.clear()
            self.file_errors.clear()
            self.verified_error = None


class ReadBatch:
    """Tracks one admitted homogeneous read-only tool batch."""

    def __init__(
        self,
        *,
        batch_id: str,
        category: str,
        session_id: str,
        task_id: str,
        turn_index: int,
        request_epoch: int,
        caller_id: str,
        items: List[ReadBatchItem],
        max_in_flight: int,
        binding: Mapping[str, Any],
        shared_bytes: int = 0,
        shared_payload: Any = None,
        timeout: float = 60.0,
    ) -> None:
        self.batch_id = str(batch_id)
        self.category = str(category)
        self.session_id = str(session_id)
        self.task_id = str(task_id)
        self.turn_index = int(turn_index)
        self.request_epoch = int(request_epoch)
        self.caller_id = str(caller_id or "agent")
        self.items = list(items)
        self.max_in_flight = min(MAX_BATCH_CONCURRENCY, max(1, int(max_in_flight)))
        self.binding = dict(binding)
        self.shared_bytes = max(0, int(shared_bytes))
        self.shared_payload = shared_payload
        self.timeout = float(timeout)
        self.next_delivery_index = 0
        self.invalidated = False
        self.invalidated_reason = ""
        self.delivery_wave = 0
        self.created_at = time.monotonic()
        self.max_concurrent_submitted = 0
        self.max_concurrent_running = 0
        self._handles_by_id: Dict[str, ReadBatchItem] = {}

    @property
    def in_flight_count(self) -> int:
        return sum(1 for item in self.items if item.state == ITEM_SUBMITTED)

    @property
    def unsettled_count(self) -> int:
        return sum(
            1 for item in self.items
            if item.state in (ITEM_QUEUED, ITEM_SUBMITTED, ITEM_READY)
        )

    @property
    def all_delivered(self) -> bool:
        return self.next_delivery_index >= len(self.items)

    def current_pending_bytes(self) -> int:
        """Total bytes accounted for shared input + queued/submitted/ready items."""
        active_items = sum(
            item.estimate_bytes for item in self.items
            if item.state in (ITEM_QUEUED, ITEM_SUBMITTED, ITEM_READY)
        )
        return self.shared_bytes + active_items

    def observe_concurrency(self) -> None:
        submitted = self.in_flight_count
        if submitted > self.max_concurrent_submitted:
            self.max_concurrent_submitted = submitted
        running = sum(
            1 for item in self.items
            if item.handle is not None and getattr(item.handle, "state", "") == "running"
        )
        if running > self.max_concurrent_running:
            self.max_concurrent_running = running

    def submit_available(
        self,
        jobs: JobRunner,
        make_worker: Callable[[ReadBatchItem], Callable[[Any, Any], Dict[str, Any]]],
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[ReadBatchItem]:
        """Submit queued items up to ``max_in_flight``.

        On partial submit failure, already-submitted items stay running and only
        the failed item is marked failed immediately (never re-runs the batch).
        """
        if self.invalidated:
            return []
        submitted: List[ReadBatchItem] = []
        while self.in_flight_count < self.max_in_flight:
            nxt = next((it for it in self.items if it.state == ITEM_QUEUED), None)
            if nxt is None:
                break
            worker_fn = make_worker(nxt)
            nxt.started_at = time.time()
            try:
                handle = jobs.submit(
                    worker_fn,
                    kind="agent-" + nxt.name,
                    heavy=True,
                    estimate_bytes=max(0, int(nxt.estimate_bytes)),
                    timeout=self.timeout,
                    session_id=self.session_id,
                    task_id=self.task_id,
                    batch_id=self.batch_id,
                    caller_id=self.caller_id,
                )
            except Exception as exc:
                nxt.state = ITEM_FAILED
                nxt.error_code = "submit_failed"
                nxt.error_message = str(exc)[:300]
                if callable(on_event):
                    on_event({
                        "batch_id": self.batch_id,
                        "call_id": nxt.call_id,
                        "state": "failed",
                        "tool": nxt.name,
                        "index": nxt.index,
                        "total": len(self.items),
                    })
                continue
            nxt.handle = handle
            nxt.job_id = handle.id
            nxt.state = ITEM_SUBMITTED
            self._handles_by_id[handle.id] = nxt
            submitted.append(nxt)
            if callable(on_event):
                on_event({
                    "batch_id": self.batch_id,
                    "job_id": handle.id,
                    "call_id": nxt.call_id,
                    "state": "queued",
                    "tool": nxt.name,
                    "index": nxt.index,
                    "total": len(self.items),
                })
        self.observe_concurrency()
        return submitted

    def poll(
        self,
        jobs: JobRunner,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> List[ReadBatchItem]:
        """Advance handles via ``reap()``/``drain()`` and buffer finished outcomes."""
        try:
            jobs.reap()
            delivered_handles = jobs.drain()
        except Exception:
            delivered_handles = []
        # Clear any handles that do not belong to this active batch only if we own them.
        for handle in delivered_handles:
            item = self._handles_by_id.get(handle.id)
            if item is None:
                continue
            if self.invalidated or item.delivered or item._delivered_notified:
                try:
                    handle.clear_payload()
                except Exception:
                    pass
                continue
            item._delivered_notified = True
            self._transition_finished_item(item, handle, on_event=on_event)

        # Also inspect our own handles for progress and cancel/timeout terminal states
        # (cancel/timeout are not placed in the drain queue by JobRunner).
        changed: List[ReadBatchItem] = []
        for item in self.items:
            if item.state != ITEM_SUBMITTED or item.handle is None:
                continue
            handle = item.handle
            st = str(getattr(handle, "state", "") or "")
            if st in (CANCELLED, TIMED_OUT):
                self._transition_finished_item(item, handle, on_event=on_event)
                changed.append(item)
            elif st in (SUCCEEDED, FAILED) and getattr(handle, "delivered", False) and not item._delivered_notified:
                item._delivered_notified = True
                self._transition_finished_item(item, handle, on_event=on_event)
                changed.append(item)
            elif callable(on_event):
                progress = float(getattr(handle, "progress", 0.0) or 0.0)
                note = str(getattr(handle, "message", "") or "")
                on_event({
                    "batch_id": self.batch_id,
                    "job_id": handle.id,
                    "call_id": item.call_id,
                    "state": st,
                    "progress": progress,
                    "note": note,
                    "tool": item.name,
                    "index": item.index,
                    "total": len(self.items),
                })
        self.observe_concurrency()
        return changed

    def _transition_finished_item(
        self,
        item: ReadBatchItem,
        handle: JobHandle,
        *,
        on_event: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> None:
        if self.invalidated:
            item.clear_refs()
            item.state = ITEM_CANCELLED
            return
        st = str(getattr(handle, "state", "") or "")
        if st == SUCCEEDED:
            raw = handle.result
            item.outcome = dict(raw) if isinstance(raw, Mapping) else None
            if item.outcome is None:
                item.state = ITEM_FAILED
                item.error_code = "operation_failed"
                item.error_message = "后台返回结果为空。"
            else:
                item.state = ITEM_READY
            handle.clear_payload()
        elif st == TIMED_OUT:
            item.state = ITEM_FAILED
            item.error_code = "timeout"
            item.error_message = "后台计算超时。"
            handle.clear_payload()
        elif st == CANCELLED:
            item.state = ITEM_CANCELLED
            item.error_code = "cancelled"
            item.error_message = "后台计算已取消。"
            handle.clear_payload()
        else:
            item.state = ITEM_FAILED
            item.error_code = str(getattr(handle, "error_code", "") or "operation_failed")
            item.error_message = str(getattr(handle, "error_message", "") or "")
            handle.clear_payload()
        if callable(on_event):
            on_event({
                "batch_id": self.batch_id,
                "job_id": handle.id,
                "call_id": item.call_id,
                "state": st,
                "progress": 1.0 if st == SUCCEEDED else float(getattr(handle, "progress", 0.0) or 0.0),
                "note": "完成待交付" if item.state == ITEM_READY else item.error_message,
                "tool": item.name,
                "index": item.index,
                "total": len(self.items),
            })

    def ready_prefix(self) -> List[ReadBatchItem]:
        """Return contiguous deliverable items starting at ``next_delivery_index``."""
        if self.invalidated:
            return []
        prefix: List[ReadBatchItem] = []
        idx = self.next_delivery_index
        while idx < len(self.items):
            item = self.items[idx]
            if item.state in (ITEM_READY, ITEM_FAILED, ITEM_CANCELLED, ITEM_SKIPPED):
                prefix.append(item)
                idx += 1
            else:
                break
        return prefix

    def mark_delivered(self, item: ReadBatchItem) -> None:
        item.delivered = True
        item.state = ITEM_DELIVERED
        item.clear_refs()
        if item.index == self.next_delivery_index:
            while (self.next_delivery_index < len(self.items)
                   and self.items[self.next_delivery_index].delivered):
                self.next_delivery_index += 1

    def cancel_remaining(self, jobs: JobRunner, *, reason: str = "stopped") -> List[ReadBatchItem]:
        """Cancel all queued/running items after the current delivery pointer."""
        cancelled: List[ReadBatchItem] = []
        for item in self.items[self.next_delivery_index:]:
            if item.delivered:
                continue
            if item.state == ITEM_SUBMITTED and item.handle is not None:
                try:
                    jobs.cancel(item.handle.id)
                except Exception:
                    pass
            if item.state in (ITEM_QUEUED, ITEM_SUBMITTED, ITEM_READY):
                item.clear_refs()
                item.state = ITEM_CANCELLED
                item.error_code = reason
                cancelled.append(item)
        return cancelled

    def invalidate(self, jobs: JobRunner, *, reason: str = "cancelled") -> List[ReadBatchItem]:
        """Invalidate the batch FIRST, then cancel all active jobs and drop payload refs."""
        if not self.invalidated:
            self.invalidated = True
            self.invalidated_reason = str(reason or "cancelled")
        cancelled = self.cancel_remaining(jobs, reason=reason)
        self.clear_shared_payload()
        return cancelled

    def clear_shared_payload(self) -> None:
        payload = self.shared_payload
        if isinstance(payload, ProjectReadBatchState):
            payload.clear()
        self.shared_payload = None
        self.shared_bytes = 0

    def metrics(self) -> Dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "category": self.category,
            "count": len(self.items),
            "max_in_flight": self.max_in_flight,
            "max_concurrent_submitted": self.max_concurrent_submitted,
            "max_concurrent_running": self.max_concurrent_running,
            "invalidated": self.invalidated,
        }


__all__ = [
    "DEFAULT_CONCURRENCY",
    "ELIGIBLE_MEASURE_OPS",
    "IMAGE_POINTING_KEYS",
    "ITEM_CANCELLED",
    "ITEM_DELIVERED",
    "ITEM_FAILED",
    "ITEM_QUEUED",
    "ITEM_READY",
    "ITEM_SKIPPED",
    "ITEM_SUBMITTED",
    "MAX_BATCH_CONCURRENCY",
    "ProjectReadBatchState",
    "ReadBatch",
    "ReadBatchItem",
    "classify_homogeneous_category",
    "normalize_concurrency",
]
