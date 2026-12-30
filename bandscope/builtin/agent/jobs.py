# -*- coding: utf-8 -*-
"""Window-level background job scheduler shared by every Agent session.

Pure Python (no Qt): jobs run on daemon threads, results come back through a
thread-safe queue and are only exposed on the UI thread by :meth:`JobRunner.drain`.
Background workers must never touch Qt widgets or call ``processEvents``.

State machine:
    queued -> running -> succeeded | failed
    queued | running -> cancelled | timed_out

* `heavy=True` jobs are admitted only while fewer than `max_heavy` heavy jobs run.
* A job with `estimate_bytes > 0` waits while admitting it would push the running
  estimate sum above `max_memory_bytes`. Light jobs with no estimate are
  never blocked by the memory limit or by the heavy concurrency limit. An
  oversized estimate excludes other heavy jobs, including unestimated ones.
* `timeout` is measured from the moment a job actually starts running; `reap()`
  (called on the UI thread tick) transitions overdue running jobs to `timed_out`.
* Cancellation and timeout mark the handle terminal immediately and cancel its
  token. Any result a worker produces afterwards is discarded.
* ``handle.result`` stays ``None`` until the UI thread calls ``drain()``, which
  returns the handles whose outcome was just delivered.
"""
from __future__ import annotations

import threading
import time
import uuid
from queue import Empty, Queue
from typing import Any, Callable, List, Optional, Tuple

QUEUED = "queued"
RUNNING = "running"
SUCCEEDED = "succeeded"
FAILED = "failed"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"
TERMINAL_STATES = frozenset({SUCCEEDED, FAILED, CANCELLED, TIMED_OUT})

DEFAULT_MAX_HEAVY = 2
DEFAULT_MAX_MEMORY_BYTES = 512 * 1024 * 1024
DEFAULT_MAX_HISTORY = 256


class JobCancelled(Exception):
    """Raised by :meth:`CancelToken.raise_if_cancelled`."""

    code = CANCELLED

    def __init__(self, message: str = "job cancelled"):
        super().__init__(message)


class CancelToken:
    """Cancellation flag handed to a background worker."""

    def __init__(self):
        self._event = threading.Event()

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._event.wait(timeout)

    def cancel(self) -> None:
        self._event.set()

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise JobCancelled()

    def __call__(self) -> bool:
        return self._event.is_set()


def cancel_requested(token) -> bool:
    """Normalise cancellation inputs: None, callable, CancelToken, threading.Event."""
    if token is None:
        return False
    try:
        flag = getattr(token, "cancelled", None)
        if flag is not None:
            return bool(flag() if callable(flag) else flag)
        is_set = getattr(token, "is_set", None)
        if callable(is_set):
            return bool(is_set())
        if callable(token):
            return bool(token())
    except Exception:
        return True
    return False


class JobHandle:
    """One queued or finished background job (created by :meth:`JobRunner.submit`)."""

    def __init__(
        self,
        owner: Optional["JobRunner"],
        job_id: str,
        *,
        fn: Callable,
        kind: str,
        heavy: bool,
        estimate_bytes: int,
        timeout: Optional[float],
        session_id: str,
        task_id: str,
        batch_id: str,
        caller_id: str = "",
        created_at: float,
    ):
        self._owner = owner
        self._fn = fn
        self._token = CancelToken()
        self.id = job_id
        self.kind = str(kind or "")
        self.heavy = bool(heavy)
        self.estimate_bytes = max(0, int(estimate_bytes or 0))
        self.timeout = None if timeout is None else float(timeout)
        self.session_id = str(session_id or "")
        self.task_id = str(task_id or "")
        self.batch_id = str(batch_id or "")
        self.caller_id = str(caller_id or "")
        self.created_at = float(created_at)
        self.started_at: Optional[float] = None
        self.ended_at: Optional[float] = None
        self.state = QUEUED
        self.progress = 0.0
        self.message = ""
        self.error_code = ""
        self.error_message = ""
        self._result: Any = None
        self._delivered = False
        self._discarded = False
        self._charged = False

    # -- queries ---------------------------------------------------------
    @property
    def result(self) -> Any:
        """Delivered result; always None until the UI thread has drained it."""
        return self._result if self._delivered else None

    @property
    def delivered(self) -> bool:
        return self._delivered

    @property
    def cancel_token(self) -> CancelToken:
        return self._token

    def done(self) -> bool:
        return self.state in TERMINAL_STATES

    def take_result(self) -> Any:
        """UI-thread helper returning the delivered result (None before drain)."""
        return self.result

    def clear_payload(self) -> None:
        """Drop worker closure and large result reference after delivery or discard."""
        if self._owner is not None:
            with self._owner._lock:
                self._clear_payload_locked()
        else:
            self._clear_payload_locked()

    def _clear_payload_locked(self) -> None:
        # A session can close after its worker finishes but before the UI
        # drains the queue. No other session should be needed to retire it.
        if self.state in (SUCCEEDED, FAILED) and not self._delivered:
            self._discarded = True
        self._result = None
        self._fn = None

    def cancel(self) -> bool:
        owner = self._owner
        if owner is not None:
            return owner.cancel(self.id)
        if self.state in TERMINAL_STATES:
            return False
        self.state = CANCELLED
        self.error_code = CANCELLED
        self.ended_at = time.monotonic()
        self._token.cancel()
        self.clear_payload()
        return True

    def snapshot(self) -> dict:
        return {
            "id": self.id,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "batch_id": self.batch_id,
            "kind": self.kind,
            "heavy": self.heavy,
            "estimate_bytes": self.estimate_bytes,
            "timeout": self.timeout,
            "state": self.state,
            "progress": self.progress,
            "message": self.message,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "delivered": self._delivered,
        }


class JobRunner:
    """Window-level job scheduler shared by every session; must not import Qt."""

    def __init__(
        self,
        *,
        max_heavy: int = DEFAULT_MAX_HEAVY,
        max_memory_bytes: int = DEFAULT_MAX_MEMORY_BYTES,
        max_history: int = DEFAULT_MAX_HISTORY,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.max_heavy = max(1, int(max_heavy))
        self.max_memory_bytes = max(0, int(max_memory_bytes))
        self.max_history = max(1, int(max_history))
        self._clock = clock
        self._lock = threading.RLock()
        self._jobs = {}
        self._pending: List[str] = []
        self._completed: "Queue[str]" = Queue()
        self._running_heavy = 0
        self._running_bytes = 0
        self._last_scheduled_session: Optional[str] = None
        self._closed = False

    # -- submit ----------------------------------------------------------
    def submit(
        self,
        fn: Callable[[CancelToken, Callable[[float, str], None]], Any],
        *,
        kind: str,
        heavy: bool = False,
        estimate_bytes: int = 0,
        timeout: Optional[float] = None,
        session_id: str = "",
        task_id: str = "",
        batch_id: str = "",
        caller_id: str = "",
    ) -> JobHandle:
        if not callable(fn):
            raise TypeError("job function must be callable")
        with self._lock:
            if self._closed:
                raise RuntimeError("job runner is closed")
            self._trim_locked()
            job_id = "job-" + uuid.uuid4().hex[:12]
            handle = JobHandle(
                self,
                job_id,
                fn=fn,
                kind=kind,
                heavy=heavy,
                estimate_bytes=estimate_bytes,
                timeout=timeout,
                session_id=session_id,
                task_id=task_id,
                batch_id=batch_id,
                caller_id=caller_id,
                created_at=self._clock(),
            )
            self._jobs[job_id] = handle
            self._pending.append(job_id)
            self._schedule_locked()
            return handle

    # -- scheduling ------------------------------------------------------
    def _schedule_locked(self) -> None:
        while True:
            eligible: List[Tuple[int, JobHandle]] = []
            cleanup = False
            for index, job_id in enumerate(self._pending):
                job = self._jobs.get(job_id)
                if job is None or job.state != QUEUED:
                    self._pending.pop(index)
                    cleanup = True
                    break
                if job.heavy and self._running_heavy >= self.max_heavy:
                    continue
                # A zero estimate on an export is unknown, not a guarantee it
                # needs no memory. Keep the oversized job exclusive on either
                # admission order, even while its cancelled worker unwinds.
                if ((job.heavy and self._running_bytes > self.max_memory_bytes)
                        or (job.estimate_bytes > self.max_memory_bytes and self._running_heavy)):
                    continue
                if (job.estimate_bytes > 0 and self._running_bytes > 0
                        and self._running_bytes + job.estimate_bytes > self.max_memory_bytes):
                    continue
                eligible.append((index, job))
            if cleanup:
                continue
            if not eligible:
                return
            # Fair round-robin across sessions so one large batch cannot starve others.
            chosen = eligible[0][0]
            if self._last_scheduled_session is not None and len(eligible) > 1:
                distinct_sessions = {j.session_id for _i, j in eligible}
                if len(distinct_sessions) > 1:
                    for index, job in eligible:
                        if job.session_id != self._last_scheduled_session:
                            chosen = index
                            break
            job_id = self._pending.pop(chosen)
            job = self._jobs[job_id]
            job.state = RUNNING
            job.started_at = self._clock()
            job._charged = True
            self._last_scheduled_session = job.session_id
            if job.heavy:
                self._running_heavy += 1
            self._running_bytes += job.estimate_bytes
            thread = threading.Thread(
                target=self._run_job,
                args=(job,),
                name=f"bandscope-job-{job.kind or 'job'}-{job.id[-6:]}",
                daemon=True,
            )
            thread.start()

    def _release_locked(self, job: JobHandle) -> None:
        if not job._charged:
            return
        job._charged = False
        if job.heavy:
            self._running_heavy = max(0, self._running_heavy - 1)
        self._running_bytes = max(0, self._running_bytes - job.estimate_bytes)

    def _run_job(self, job: JobHandle) -> None:
        token = job._token
        # Pin the callable locally. A concurrent cancellation can now drop the
        # history's reference without racing the worker's call through job._fn.
        with self._lock:
            fn = job._fn
        result = None
        failed = None
        cancelled = False
        try:
            token.raise_if_cancelled()
            result = fn(
                token, lambda fraction, message="": self._report_progress(job, fraction, message)
            )
        except JobCancelled:
            cancelled = True
        except BaseException as exc:  # release the slot even on unexpected errors
            failed = exc
        finally:
            del fn
        now = self._clock()
        with self._lock:
            job._fn = None
            if job.state == RUNNING:
                if cancelled or token.cancelled:
                    job.state = CANCELLED
                    job.error_code = CANCELLED
                    job.ended_at = now
                elif failed is not None:
                    job.state = FAILED
                    job.error_code = str(getattr(failed, "code", "") or type(failed).__name__)
                    job.error_message = str(failed)[:300]
                    job.ended_at = now
                    self._completed.put(job.id)
                else:
                    job.state = SUCCEEDED
                    job.ended_at = now
                    job._result = result
                    self._completed.put(job.id)
            # A job cancelled or timed out while running keeps its terminal state;
            # the late result/failure is discarded here.
            self._release_locked(job)
            self._schedule_locked()

    def _report_progress(self, job: JobHandle, fraction, message="") -> None:
        try:
            value = float(fraction)
        except (TypeError, ValueError):
            return
        if value != value:  # NaN
            return
        value = 0.0 if value < 0.0 else (1.0 if value > 1.0 else value)
        text = str(message or "")[:200]
        with self._lock:
            if job.state not in TERMINAL_STATES:
                job.progress = value
                job.message = text

    # -- queries ---------------------------------------------------------
    def get(self, job_id) -> Optional[JobHandle]:
        with self._lock:
            return self._jobs.get(str(job_id))

    def list(
        self,
        *,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
        batch_id: Optional[str] = None,
        active_only: bool = False,
    ) -> List[JobHandle]:
        with self._lock:
            jobs = list(self._jobs.values())
        if session_id is not None:
            jobs = [job for job in jobs if job.session_id == str(session_id)]
        if task_id is not None:
            jobs = [job for job in jobs if job.task_id == str(task_id)]
        if batch_id is not None:
            jobs = [job for job in jobs if job.batch_id == str(batch_id)]
        if active_only:
            jobs = [job for job in jobs if job.state not in TERMINAL_STATES]
        return jobs

    def active_count(self) -> int:
        with self._lock:
            return sum(1 for job in self._jobs.values() if job.state not in TERMINAL_STATES)

    def pending_count(self) -> int:
        with self._lock:
            return len(self._pending)

    def running_count(self) -> int:
        with self._lock:
            return sum(1 for job in self._jobs.values() if job.state == RUNNING)

    def stats(self) -> dict:
        with self._lock:
            pending_bytes = sum(
                self._jobs[jid].estimate_bytes for jid in self._pending if jid in self._jobs
            )
            undelivered_bytes = sum(
                job.estimate_bytes for job in self._jobs.values()
                if job.state in (SUCCEEDED, FAILED) and not job._delivered and not job._discarded
            )
            return {
                "pending": len(self._pending),
                "running": sum(1 for job in self._jobs.values() if job.state == RUNNING),
                "running_heavy": self._running_heavy,
                "running_bytes": self._running_bytes,
                "pending_bytes": pending_bytes,
                "undelivered_bytes": undelivered_bytes,
                "max_heavy": self.max_heavy,
                "max_memory_bytes": self.max_memory_bytes,
            }

    # -- cancel / timeout ------------------------------------------------
    def cancel(self, job_id) -> bool:
        with self._lock:
            job = self._jobs.get(str(job_id))
            if job is None or job.state in TERMINAL_STATES:
                return False
            was_queued = job.state == QUEUED
            job.state = CANCELLED
            job.error_code = CANCELLED
            job.ended_at = self._clock()
            job._token.cancel()
            job.clear_payload()
            if was_queued:
                try:
                    self._pending.remove(job.id)
                except ValueError:
                    pass
            # A running worker keeps its heavy/memory charge until the thread exits.
            return True

    def cancel_session(self, session_id) -> List[JobHandle]:
        key = str(session_id)
        with self._lock:
            ids = [
                job.id for job in self._jobs.values()
                if job.session_id == key and job.state not in TERMINAL_STATES
            ]
        cancelled = []
        for job_id in ids:
            if self.cancel(job_id):
                handle = self.get(job_id)
                if handle is not None:
                    cancelled.append(handle)
        return cancelled

    def cancel_all(self) -> List[JobHandle]:
        with self._lock:
            ids = [job.id for job in self._jobs.values() if job.state not in TERMINAL_STATES]
        cancelled = []
        for job_id in ids:
            if self.cancel(job_id):
                handle = self.get(job_id)
                if handle is not None:
                    cancelled.append(handle)
        return cancelled

    def reap(self) -> List[JobHandle]:
        """UI-thread tick: mark running jobs past their timeout as timed_out."""
        now = self._clock()
        timed_out = []
        with self._lock:
            for job in self._jobs.values():
                if job.state != RUNNING or job.timeout is None or job.started_at is None:
                    continue
                if now - job.started_at >= job.timeout:
                    job.state = TIMED_OUT
                    job.error_code = TIMED_OUT
                    job.ended_at = now
                    job._token.cancel()
                    job.clear_payload()
                    timed_out.append(job)
        return timed_out

    def drain(self) -> List[JobHandle]:
        """UI thread: deliver finished outcomes; cancelled/timed-out results are gone."""
        delivered = []
        while True:
            try:
                job_id = self._completed.get_nowait()
            except Empty:
                break
            with self._lock:
                job = self._jobs.get(job_id)
                if job is None or job._delivered or job._discarded:
                    continue
                if job.state not in (SUCCEEDED, FAILED):
                    continue
                job._delivered = True
                delivered.append(job)
        return delivered

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.cancel_all()
        with self._lock:
            for job in self._jobs.values():
                job.clear_payload()

    def _trim_locked(self) -> None:
        while len(self._jobs) > self.max_history:
            victim = None
            for job_id, job in self._jobs.items():
                if job.state in TERMINAL_STATES and (
                        job._delivered or job._discarded or job.state in (CANCELLED, TIMED_OUT)):
                    victim = job_id
                    break
            if victim is None:
                return
            self._jobs.pop(victim, None)
