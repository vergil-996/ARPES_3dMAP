"""Task lifecycle, criteria and progress detection for multi-turn agent tasks (no Qt)."""
from __future__ import annotations

import json
import math
import time
import uuid
from dataclasses import dataclass, field

PREPARING = "preparing"
RUNNING = "running"
WAITING_ANSWER = "waiting_answer"
WAITING_PERMISSION = "waiting_permission"
WAITING_PLAN = "waiting_plan"
WAITING_BACKGROUND = "waiting_background"
PAUSED = "paused"
BLOCKED = "blocked"
DONE = "done"
STOPPED = "stopped"

STATES = (
    PREPARING, RUNNING, WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN,
    WAITING_BACKGROUND, PAUSED, BLOCKED, DONE, STOPPED,
)
STATE_LABELS = {
    PREPARING: "准备", RUNNING: "执行", WAITING_ANSWER: "等待回答",
    WAITING_PERMISSION: "等待操作许可", WAITING_PLAN: "等待计划批准",
    WAITING_BACKGROUND: "等待后台结果", PAUSED: "暂停", BLOCKED: "受阻",
    DONE: "完成", STOPPED: "停止",
}

#: Legal moves between the ten states. Staying in the same state is a no-op.
TRANSITIONS = {
    PREPARING: frozenset({RUNNING, PAUSED, BLOCKED, STOPPED}),
    RUNNING: frozenset({WAITING_ANSWER, WAITING_PERMISSION, WAITING_PLAN,
                        WAITING_BACKGROUND, PAUSED, BLOCKED, DONE, STOPPED}),
    WAITING_ANSWER: frozenset({RUNNING, PAUSED, BLOCKED, STOPPED}),
    WAITING_PERMISSION: frozenset({RUNNING, WAITING_ANSWER, PAUSED, BLOCKED, STOPPED}),
    WAITING_PLAN: frozenset({RUNNING, WAITING_ANSWER, PAUSED, BLOCKED, STOPPED}),
    WAITING_BACKGROUND: frozenset({RUNNING, WAITING_BACKGROUND, PAUSED, BLOCKED, DONE, STOPPED}),
    PAUSED: frozenset({RUNNING, WAITING_ANSWER, STOPPED}),
    BLOCKED: frozenset({RUNNING, WAITING_ANSWER, WAITING_PERMISSION, PAUSED, STOPPED}),
    DONE: frozenset(),
    STOPPED: frozenset(),
}

PENDING = "pending"
PASSED = "passed"
FAILED = "failed"
BLOCKED_CRITERION = "blocked"
CRITERION_STATES = (PENDING, PASSED, FAILED, BLOCKED_CRITERION)


def _now():
    return time.time()


@dataclass
class Criterion:
    id: str
    text: str
    state: str = PENDING
    evidence: str = ""

    def to_dict(self):
        return {"id": self.id, "text": self.text, "state": self.state, "evidence": self.evidence}

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, Criterion):
            return cls(data.id, data.text, data.state, data.evidence)
        if not isinstance(data, dict):
            return None
        cid = data.get("id")
        text = data.get("text")
        if not isinstance(cid, str) or not cid.strip():
            return None
        if not isinstance(text, str) or not text.strip():
            return None
        state = data.get("state") if data.get("state") in CRITERION_STATES else PENDING
        evidence = data.get("evidence")
        if isinstance(evidence, (list, tuple)):
            evidence = "；".join(str(item) for item in evidence)
        if not isinstance(evidence, str):
            evidence = ""
        return cls(cid.strip()[:64], text.strip()[:2000], state, evidence[:4000])


def _number(value, default=0.0):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return default
    return float(value)


def _integer(value, default=0, low=0):
    if isinstance(value, bool) or not isinstance(value, int) or value < low:
        return default
    return value


def _list(value):
    if isinstance(value, (list, tuple)):
        return [item for item in value]
    return []


def _dict(value):
    return dict(value) if isinstance(value, dict) else {}


@dataclass
class TaskRecord:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    session_id: str = ""
    work_mode: str = "analysis"
    builtin: str | None = None
    skills: list = field(default_factory=list)
    goal: str = ""
    constraints: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    criteria: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    pending: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    background: dict = field(default_factory=dict)
    state: str = PREPARING
    segments: int = 0
    no_progress: int = 0
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    reason: str = ""

    def to_dict(self):
        return {
            "id": self.id,
            "session_id": self.session_id,
            "work_mode": self.work_mode,
            "builtin": self.builtin,
            "skills": list(self.skills),
            "goal": self.goal,
            "constraints": list(self.constraints),
            "decisions": list(self.decisions),
            "criteria": [item.to_dict() if isinstance(item, Criterion) else dict(item)
                         for item in self.criteria],
            "steps": [dict(item) if isinstance(item, dict) else item for item in self.steps],
            "evidence": [dict(item) if isinstance(item, dict) else item for item in self.evidence],
            "usage": dict(self.usage),
            "pending": [dict(item) if isinstance(item, dict) else item for item in self.pending],
            "errors": [dict(item) if isinstance(item, dict) else item for item in self.errors],
            "background": {key: dict(item) if isinstance(item, dict) else item
                           for key, item in self.background.items()},
            "state": self.state,
            "segments": self.segments,
            "no_progress": self.no_progress,
            "created": self.created,
            "updated": self.updated,
            "reason": self.reason,
        }

    @classmethod
    def from_dict(cls, data):
        """Load a task record; missing fields of older records take safe defaults."""
        if isinstance(data, TaskRecord):
            return cls.from_dict(data.to_dict())
        if not isinstance(data, dict):
            raise ValueError("Invalid task record")
        task_id = data.get("id")
        if not isinstance(task_id, str) or not task_id.strip():
            task_id = uuid.uuid4().hex
        state = data.get("state") if data.get("state") in STATES else PREPARING
        work_mode = data.get("work_mode") if data.get("work_mode") in ("analysis", "authoring") else "analysis"
        builtin = data.get("builtin") if data.get("builtin") in ("plan", "goal") else None
        criteria = []
        for item in _list(data.get("criteria")):
            criterion = Criterion.from_dict(item)
            if criterion is not None:
                criteria.append(criterion)
        created = _number(data.get("created"), _now())
        updated = _number(data.get("updated"), created)
        record = cls(
            id=task_id.strip(),
            session_id=data.get("session_id") if isinstance(data.get("session_id"), str) else "",
            work_mode=work_mode,
            builtin=builtin,
            skills=list(_list(data.get("skills"))),
            goal=data.get("goal") if isinstance(data.get("goal"), str) else "",
            constraints=list(_list(data.get("constraints"))),
            decisions=list(_list(data.get("decisions"))),
            criteria=criteria,
            steps=list(_list(data.get("steps"))),
            evidence=list(_list(data.get("evidence"))),
            usage=_dict(data.get("usage")),
            pending=list(_list(data.get("pending"))),
            errors=list(_list(data.get("errors"))),
            background=_dict(data.get("background")),
            state=state,
            segments=_integer(data.get("segments"), 0),
            no_progress=_integer(data.get("no_progress"), 0),
            created=created,
            updated=updated,
            reason=data.get("reason") if isinstance(data.get("reason"), str) else "",
        )
        return record


def transition(record, state, reason=""):
    """Move a task record to another legal state; raise ValueError otherwise."""
    if not isinstance(record, TaskRecord):
        raise TypeError("TaskRecord required")
    if state not in STATES:
        raise ValueError("Unknown task state: " + str(state))
    if state != record.state and state not in TRANSITIONS[record.state]:
        raise ValueError("Illegal task transition: " + str(record.state) + " -> " + str(state))
    if state != record.state:
        record.state = state
        record.reason = str(reason or "")[:2000]
        record.updated = _now()
    elif reason:
        record.reason = str(reason)[:2000]
        record.updated = _now()
    return record


def _canonical(value):
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                          allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        return repr(value)


def _as_record(value):
    if value is None:
        return TaskRecord()
    if isinstance(value, TaskRecord):
        return value
    if isinstance(value, dict):
        return TaskRecord.from_dict(value)
    raise TypeError("TaskRecord or dict required")


def _verifiable_evidence(items):
    keys = set()
    volatile = ("request_id", "time", "updated", "checked")
    for item in items:
        if isinstance(item, str):
            if item.strip():
                keys.add(_canonical(item.strip()))
            continue
        if isinstance(item, dict):
            if str(item.get("kind", "")).lower() in ("summary", "note", "text", "repeat"):
                continue
            clean = {key: value for key, value in item.items() if key not in volatile}
            if clean:
                keys.add(_canonical(clean))
    return keys


def _error_keys(record):
    keys = set()
    for item in list(record.errors) + list(record.pending):
        if isinstance(item, str):
            if item.strip():
                keys.add(_canonical(item.strip()))
        elif isinstance(item, dict):
            if item.get("error_code") or item.get("kind") == "error" or item.get("error"):
                clean = {key: value for key, value in item.items()
                         if key not in ("request_id", "time", "updated", "checked")}
                keys.add(_canonical(clean))
    return keys


_BACKGROUND_VOLATILE = frozenset({"request_id", "checked", "updated", "time", "summary"})


def _background_progress(before, after):
    if isinstance(before, dict) and isinstance(after, dict):
        clean_before = {k: v for k, v in before.items() if k not in _BACKGROUND_VOLATILE}
        clean_after = {k: v for k, v in after.items() if k not in _BACKGROUND_VOLATILE}
        if _canonical(clean_before) == _canonical(clean_after):
            return False
        old_progress = _number(before.get("progress"), 0.0)
        new_progress = _number(after.get("progress"), 0.0)
        if new_progress > old_progress:
            return True
        ranks = {"queued": 0, "pending": 0, "waiting": 0, "running": 1, "partial": 1,
                 "done": 3, "finished": 3, "succeeded": 3, "completed": 3, "failed": 2,
                 "cancelled": 2, "canceled": 2, "stopped": 2}
        old_state = str(before.get("state", "")).lower()
        new_state = str(after.get("state", "")).lower()
        if ranks.get(new_state, 1) > ranks.get(old_state, 1):
            return True
        for key in ("completed", "done", "count", "frame"):
            if _number(after.get(key), 0.0) > _number(before.get(key), 0.0):
                return True
        for key in ("result", "result_id", "artifact", "outputs"):
            if after.get(key) and not before.get(key):
                return True
        return False
    # A new task entry is progress only when it already reports real advance.
    if before is None and isinstance(after, dict):
        if _number(after.get("progress"), 0.0) > 0:
            return True
        state = str(after.get("state", "")).lower()
        if state in ("done", "finished", "succeeded", "completed"):
            return True
        if after.get("result") or after.get("result_id") or after.get("artifact"):
            return True
        return False
    return _canonical(before) != _canonical(after)


def is_progress(before, after):
    """True only for new verifiable results, a completed check, real background
    progress or a cleared known error. Repeated summaries, new request ids and
    re-querying the same state do not count."""
    old = _as_record(before)
    new = _as_record(after)
    if _verifiable_evidence(new.evidence) - _verifiable_evidence(old.evidence):
        return True
    old_criteria = {item.id: item for item in old.criteria if isinstance(item, Criterion)}
    for item in new.criteria:
        if not isinstance(item, Criterion):
            continue
        if item.state == PASSED:
            previous = old_criteria.get(item.id)
            if previous is None or previous.state != PASSED:
                return True
    if _error_keys(old) - _error_keys(new):
        return True
    old_background = old.background if isinstance(old.background, dict) else {}
    new_background = new.background if isinstance(new.background, dict) else {}
    for task_id, value in new_background.items():
        if _background_progress(old_background.get(task_id), value):
            return True
    return False
