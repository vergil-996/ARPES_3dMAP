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

#: Active sub-phases inside running/waiting tasks (kept outside STATES for backward compatibility).
PHASE_NONE = ""
PHASE_RECOVERING = "recovering"
PHASE_CONTINUING = "continuing"
PHASE_VERIFYING = "verifying"
PHASES = (PHASE_NONE, PHASE_RECOVERING, PHASE_CONTINUING, PHASE_VERIFYING)

#: Canonical attention categories ordered from highest to lowest buoy/focus priority.
ATTENTION_ERROR = "error"
ATTENTION_WAITING_CONFIRM = "waiting_confirm"
ATTENTION_WAITING_ANSWER = "waiting_answer"
ATTENTION_PAUSED = "paused"
ATTENTION_RECOVERING = "recovering"
ATTENTION_WORKING = "working"
ATTENTION_UNREAD = "unread"
ATTENTION_IDLE = "idle"
ATTENTION_PRIORITY = {
    ATTENTION_ERROR: 0,
    ATTENTION_WAITING_CONFIRM: 1,
    ATTENTION_WAITING_ANSWER: 2,
    ATTENTION_PAUSED: 3,
    ATTENTION_RECOVERING: 4,
    ATTENTION_WORKING: 5,
    ATTENTION_UNREAD: 6,
    ATTENTION_IDLE: 7,
}
ATTENTION_LABELS = {
    ATTENTION_ERROR: "Agent 需要检查",
    ATTENTION_WAITING_CONFIRM: "Agent 等待确认",
    ATTENTION_WAITING_ANSWER: "Agent 等待回答",
    ATTENTION_PAUSED: "Agent 待恢复",
    ATTENTION_RECOVERING: "Agent 正在恢复",
    ATTENTION_WORKING: "Agent 工作中",
    ATTENTION_UNREAD: "Agent 有新消息",
    ATTENTION_IDLE: "Agent 空闲",
}
ATTENTION_PET_STATE = {
    ATTENTION_ERROR: "error",
    ATTENTION_WAITING_CONFIRM: "waiting",
    ATTENTION_WAITING_ANSWER: "waiting",
    ATTENTION_PAUSED: "waiting",
    ATTENTION_RECOVERING: "recovering",
    ATTENTION_WORKING: "working",
    ATTENTION_UNREAD: "unread",
    ATTENTION_IDLE: "idle",
}


def _now():
    return time.time()


@dataclass
class Criterion:
    id: str
    text: str
    state: str = PENDING
    evidence: str = ""
    deliverable_ids: list = field(default_factory=list)
    kind: str = ""

    def to_dict(self):
        out = {"id": self.id, "text": self.text, "state": self.state, "evidence": self.evidence}
        if self.deliverable_ids:
            out["deliverable_ids"] = [str(x) for x in self.deliverable_ids if x][:16]
        if self.kind:
            out["kind"] = str(self.kind)[:64]
        return out

    @classmethod
    def from_dict(cls, data):
        if isinstance(data, Criterion):
            return cls(
                data.id, data.text, data.state, data.evidence,
                list(data.deliverable_ids), str(data.kind or ""),
            )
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
        raw_dids = data.get("deliverable_ids")
        dids = (
            [str(item).strip()[:64] for item in raw_dids[:16] if isinstance(item, str) and item.strip()]
            if isinstance(raw_dids, (list, tuple))
            else []
        )
        kind = data.get("kind")
        kind = kind.strip()[:64] if isinstance(kind, str) else ""
        return cls(cid.strip()[:64], text.strip()[:2000], state, evidence[:4000], dids, kind)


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
    scope_version: int = 1
    constraints: list = field(default_factory=list)
    decisions: list = field(default_factory=list)
    assumptions: list = field(default_factory=list)
    open_questions: list = field(default_factory=list)
    deliverables: list = field(default_factory=list)
    criteria: list = field(default_factory=list)
    steps: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    pending: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    background: dict = field(default_factory=dict)
    state: str = PREPARING
    phase: str = PHASE_NONE
    stop_code: str = ""
    next_action: str = ""
    segments: int = 0
    no_progress: int = 0
    created: float = field(default_factory=_now)
    updated: float = field(default_factory=_now)
    reason: str = ""
    record_version: int = 2
    operations: list = field(default_factory=list)
    retry_state: dict = field(default_factory=dict)
    # Host-side cancellation decisions survive model changes to step labels.
    skipped_steps: list = field(default_factory=list)
    reply_locale: str = ""

    def to_dict(self):
        out = {
            "id": self.id,
            "session_id": self.session_id,
            "work_mode": self.work_mode,
            "builtin": self.builtin,
            "skills": list(self.skills),
            "goal": self.goal,
            "scope_version": int(self.scope_version) if isinstance(self.scope_version, int) and self.scope_version >= 1 else 1,
            "constraints": list(self.constraints),
            "decisions": list(self.decisions),
            "assumptions": list(self.assumptions),
            "open_questions": [dict(item) if isinstance(item, dict) else item for item in self.open_questions],
            "deliverables": [dict(item) if isinstance(item, dict) else item for item in self.deliverables],
            "criteria": [item.to_dict() if isinstance(item, Criterion) else dict(item)
                         for item in self.criteria],
            "steps": [dict(item) if isinstance(item, dict) else item for item in self.steps],
            "skipped_steps": [dict(item) for item in self.skipped_steps if isinstance(item, dict)],
            "reply_locale": self.reply_locale,
            "evidence": [dict(item) if isinstance(item, dict) else item for item in self.evidence],
            "usage": dict(self.usage),
            "pending": [dict(item) if isinstance(item, dict) else item for item in self.pending],
            "errors": [dict(item) if isinstance(item, dict) else item for item in self.errors],
            "background": {key: dict(item) if isinstance(item, dict) else item
                           for key, item in self.background.items()},
            "state": self.state,
            "phase": self.phase if self.phase in PHASES else PHASE_NONE,
            "stop_code": str(self.stop_code or "")[:64],
            "next_action": str(self.next_action or "")[:1000],
            "segments": self.segments,
            "no_progress": self.no_progress,
            "created": self.created,
            "updated": self.updated,
            "reason": self.reason,
        }
        if isinstance(self.record_version, int) and not isinstance(self.record_version, bool) and self.record_version >= 2:
            out["record_version"] = self.record_version
        if self.operations:
            out["operations"] = [dict(item) if isinstance(item, dict) else item for item in self.operations]
        if self.retry_state:
            out["retry_state"] = dict(self.retry_state)
        return out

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
        raw_phase = data.get("phase")
        phase = raw_phase if raw_phase in PHASES else PHASE_NONE
        criteria = []
        for item in _list(data.get("criteria")):
            criterion = Criterion.from_dict(item)
            if criterion is not None:
                criteria.append(criterion)
        created = _number(data.get("created"), _now())
        updated = _number(data.get("updated"), created)
        usage = _dict(data.get("usage"))
        raw_scope = data.get("scope_version")
        if isinstance(raw_scope, bool) or not isinstance(raw_scope, int) or raw_scope < 1:
            usage_scope = usage.get("scope_version")
            raw_scope = usage_scope if isinstance(usage_scope, int) and not isinstance(usage_scope, bool) and usage_scope >= 1 else 1
        record = cls(
            id=task_id.strip(),
            session_id=data.get("session_id") if isinstance(data.get("session_id"), str) else "",
            work_mode=work_mode,
            builtin=builtin,
            skills=list(_list(data.get("skills"))),
            goal=data.get("goal") if isinstance(data.get("goal"), str) else "",
            scope_version=raw_scope,
            constraints=list(_list(data.get("constraints"))),
            decisions=list(_list(data.get("decisions"))),
            assumptions=list(_list(data.get("assumptions"))),
            open_questions=list(_list(data.get("open_questions"))),
            deliverables=list(_list(data.get("deliverables"))),
            criteria=criteria,
            steps=list(_list(data.get("steps"))),
            skipped_steps=[dict(item) for item in _list(data.get("skipped_steps"))
                           if isinstance(item, dict) and isinstance(item.get("action"), str)],
            reply_locale=data.get("reply_locale") if data.get("reply_locale") in ("zh", "en", "de") else "",
            evidence=list(_list(data.get("evidence"))),
            usage=usage,
            pending=list(_list(data.get("pending"))),
            errors=list(_list(data.get("errors"))),
            background=_dict(data.get("background")),
            state=state,
            phase=phase,
            stop_code=str(data.get("stop_code") or "")[:64] if isinstance(data.get("stop_code"), str) else "",
            next_action=str(data.get("next_action") or "")[:1000] if isinstance(data.get("next_action"), str) else "",
            segments=_integer(data.get("segments"), 0),
            no_progress=_integer(data.get("no_progress"), 0),
            created=created,
            updated=updated,
            reason=data.get("reason") if isinstance(data.get("reason"), str) else "",
            record_version=_integer(data.get("record_version"), 1, low=1),
            operations=list(_list(data.get("operations"))),
            retry_state=_dict(data.get("retry_state")),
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


def bump_scope_version(record):
    """Increment the task scope version whenever confirmed requirements change."""
    if not isinstance(record, TaskRecord):
        raise TypeError("TaskRecord required")
    current = record.scope_version if isinstance(record.scope_version, int) and record.scope_version >= 1 else 1
    record.scope_version = current + 1
    if isinstance(record.usage, dict):
        record.usage["scope_version"] = record.scope_version
    record.updated = _now()
    return record.scope_version


def set_phase(record, phase):
    """Update the active sub-phase on a task record."""
    if not isinstance(record, TaskRecord):
        raise TypeError("TaskRecord required")
    normalized = phase if phase in PHASES else PHASE_NONE
    if record.phase != normalized:
        record.phase = normalized
        record.updated = _now()
    return record


def classify_attention(
    ui_state="",
    *,
    task=None,
    phase="",
    unread=False,
    has_active_jobs=False,
    session_id="",
    title="",
    pending_since=0.0,
    reason="",
    next_action="",
    stop_code="",
    card_id="",
    message_id="",
):
    """Derive a single normalized attention descriptor from task/controller state."""
    record = task if isinstance(task, TaskRecord) else (
        TaskRecord.from_dict(task) if isinstance(task, dict) else None
    )
    raw_state = str(ui_state or (record.state if record is not None else "") or "idle").strip().lower()
    raw_phase = str(phase or (record.phase if record is not None else "") or "").strip().lower()
    raw_reason = str(reason or (record.reason if record is not None else "") or "")[:400]
    raw_next = str(next_action or (record.next_action if record is not None else "") or "")[:400]
    raw_code = str(stop_code or (record.stop_code if record is not None else "") or "")[:64]

    if raw_state in ("error", BLOCKED):
        kind = ATTENTION_ERROR
    elif raw_state in ("waiting_permission", "waiting_plan", "waiting_confirm"):
        kind = ATTENTION_WAITING_CONFIRM
    elif raw_state in ("waiting_question", WAITING_ANSWER):
        kind = ATTENTION_WAITING_ANSWER
    elif raw_state == PAUSED:
        kind = ATTENTION_PAUSED
    elif raw_state in ("recovering",) or (
        raw_state in ("running", "waiting_background") and raw_phase == PHASE_RECOVERING
    ):
        kind = ATTENTION_RECOVERING
    elif raw_state in ("running", "waiting_background", "preparing") or has_active_jobs:
        kind = ATTENTION_WORKING
    elif unread:
        kind = ATTENTION_UNREAD
    else:
        kind = ATTENTION_IDLE

    return {
        "session_id": str(session_id or (record.session_id if record is not None else "") or ""),
        "title": str(title or "")[:80],
        "kind": kind,
        "priority": ATTENTION_PRIORITY[kind],
        "pet_state": ATTENTION_PET_STATE[kind],
        "label": ATTENTION_LABELS[kind],
        "state": raw_state,
        "phase": raw_phase,
        "stop_code": raw_code,
        "reason": raw_reason,
        "next_action": raw_next,
        "pending_since": _number(pending_since, 0.0),
        "card_id": str(card_id or ""),
        "message_id": str(message_id or ""),
        "actionable": kind in (
            ATTENTION_ERROR, ATTENTION_WAITING_CONFIRM, ATTENTION_WAITING_ANSWER, ATTENTION_PAUSED
        ),
    }


def pick_primary_attention(items):
    """Pick the highest-priority attention item; oldest wait wins ties."""
    candidates = [item for item in (items or ()) if isinstance(item, dict)]
    if not candidates:
        return classify_attention("idle")
    return min(
        candidates,
        key=lambda item: (
            int(item.get("priority", ATTENTION_PRIORITY[ATTENTION_IDLE])),
            float(item.get("pending_since", 0.0) or 0.0) or float("inf"),
            str(item.get("session_id", "")),
        ),
    )
