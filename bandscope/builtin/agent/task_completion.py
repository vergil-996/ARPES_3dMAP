# -*- coding: utf-8 -*-
"""Unified task completion assessment for normal and goal turns (no Qt).

Derives a single authoritative completion verdict from the current ``TaskRecord``,
attributed evidence, live verification report, operation history, pending waits,
and proposed reply text.  Deliverable displays, goal cards, continuation checks,
and final state transitions all read from the same :class:`CompletionAssessment`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from . import goal_verification
from .task_state import (
    BLOCKED,
    BLOCKED_CRITERION,
    DONE,
    FAILED,
    PASSED,
    PAUSED,
    PENDING,
    RUNNING,
    STOPPED,
    WAITING_ANSWER,
    WAITING_BACKGROUND,
    WAITING_PERMISSION,
    WAITING_PLAN,
    Criterion,
    TaskRecord,
)

# Generic deliverable kinds that can be satisfied by delivered reply text alone
# (no tool write receipt required), as opposed to objective/action deliverables.
TEXT_DELIVERABLE_KINDS = frozenset({
    "text", "explanation", "summary", "answer", "analysis", "report", "comparison", "note",
})

# Deliverable kinds representing creation/registration of an artifact/page/result.
CREATE_DELIVERABLE_KINDS = frozenset({
    "result", "page", "create", "created", "registered", "artifact",
})

# Deliverable kinds requiring a view to be opened or focused.
OPEN_DELIVERABLE_KINDS = frozenset({"open", "view", "opened", "display"})
FOCUS_DELIVERABLE_KINDS = frozenset({"focus", "focused", "activate", "activated"})

# Final/non-resumable task states.
FINAL_STATES = frozenset({DONE, STOPPED})


@dataclass
class DeliverableStatus:
    """Evaluated status of one registered deliverable."""

    id: str
    text: str
    kind: str = ""
    required: bool = True
    status: str = "pending"  # "satisfied" | "pending" | "blocked" | "unverified" | "cancelled"
    reason: str = ""
    evidence_refs: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "text": self.text,
            "kind": self.kind,
            "required": self.required,
            "status": self.status,
            "reason": self.reason,
            "evidence_refs": list(self.evidence_refs),
        }


@dataclass
class CompletionAssessment:
    """Single authoritative completion judgment shared across cards, loop, and state."""

    satisfied: bool
    target_state: str
    reason: str = ""
    next_action: str = ""
    deliverables: List[DeliverableStatus] = field(default_factory=list)
    criteria_states: List[Dict[str, Any]] = field(default_factory=list)
    executable_gaps: List[str] = field(default_factory=list)
    pending_waits: List[str] = field(default_factory=list)
    blocked_items: List[str] = field(default_factory=list)
    unverified_items: List[str] = field(default_factory=list)
    has_disputes: bool = False
    has_mismatches: bool = False
    has_reply: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "satisfied": self.satisfied,
            "target_state": self.target_state,
            "reason": self.reason,
            "next_action": self.next_action,
            "deliverables": [d.to_dict() for d in self.deliverables],
            "criteria_states": [dict(c) for c in self.criteria_states],
            "executable_gaps": list(self.executable_gaps),
            "pending_waits": list(self.pending_waits),
            "blocked_items": list(self.blocked_items),
            "unverified_items": list(self.unverified_items),
            "has_disputes": self.has_disputes,
            "has_mismatches": self.has_mismatches,
            "has_reply": self.has_reply,
        }


def _scope_of(task: Optional[TaskRecord]) -> int:
    if task is None:
        return 1
    raw = getattr(task, "scope_version", 1)
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 1:
        return raw
    usage = getattr(task, "usage", None)
    if isinstance(usage, Mapping):
        u_raw = usage.get("scope_version")
        if isinstance(u_raw, int) and not isinstance(u_raw, bool) and u_raw >= 1:
            return u_raw
    return 1


def _collect_evidence_refs_and_effects(
    items: Sequence[Mapping[str, Any]],
) -> Tuple[Set[str], Dict[str, bool], Set[str]]:
    """Gather all attributed refs, partial effect flags, and tool names from evidence."""
    refs: Set[str] = set()
    effects: Dict[str, bool] = {
        "page_registered": False,
        "view_opened": False,
        "focused": False,
    }
    tools_seen: Set[str] = set()
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        tool = str(item.get("tool") or "").strip()
        if tool:
            tools_seen.add(tool)
        if item.get("ref"):
            refs.add(str(item["ref"]))
        for r in item.get("refs") or ():
            if r:
                refs.add(str(r))
        facts = item.get("facts")
        if isinstance(facts, Mapping):
            for key in ("page_registered", "view_opened", "focused"):
                if facts.get(key) is True:
                    effects[key] = True
            for key in ("result_page_id", "page_id", "result_id", "review_id", "image_id", "filename", "project_id"):
                val = facts.get(key)
                if isinstance(val, str) and val.strip():
                    refs.add(val.strip())
    return refs, effects, tools_seen


def _criterion_tuple(crit: Any) -> Tuple[str, str, str, str, List[str], str]:
    if isinstance(crit, Criterion):
        return (
            crit.id,
            crit.text,
            crit.state,
            crit.evidence,
            list(getattr(crit, "deliverable_ids", None) or ()),
            str(getattr(crit, "kind", "") or ""),
        )
    if isinstance(crit, Mapping):
        d_ids = crit.get("deliverable_ids")
        return (
            str(crit.get("id") or ""),
            str(crit.get("text") or ""),
            str(crit.get("state") or PENDING),
            str(crit.get("evidence") or ""),
            [str(x) for x in d_ids if x] if isinstance(d_ids, (list, tuple)) else [],
            str(crit.get("kind") or ""),
        )
    return ("", "", PENDING, "", [], "")


def _evaluate_deliverable(
    item: Mapping[str, Any],
    *,
    scope_evidence: Sequence[Mapping[str, Any]],
    all_refs: Set[str],
    effects: Mapping[str, bool],
    linked_criteria: Sequence[Tuple[str, str, str, str, List[str], str]],
    reply_text: str,
    pending_ops: Sequence[Mapping[str, Any]],
    has_dispute: bool,
    has_mismatch: bool,
    blocked_ids: Set[str],
) -> DeliverableStatus:
    did = str(item.get("id") or "").strip()
    text = str(item.get("text") or "").strip()
    kind = str(item.get("kind") or "").strip().lower()
    required = bool(item.get("required", True))
    explicit_status = str(item.get("status") or "").strip().lower()
    declared_refs = [str(r) for r in (item.get("evidence_refs") or ()) if r]
    raw_ev = item.get("evidence")
    target = str(item.get("target") or "").strip()

    if explicit_status == "cancelled" or item.get("cancelled") is True:
        return DeliverableStatus(did, text, kind, required=False, status="cancelled", reason="已取消")

    if did in blocked_ids:
        return DeliverableStatus(did, text, kind, required=required, status="blocked", reason="相关步骤受阻或待用户决定")

    # Check if an unknown/unverified operation targets this deliverable.
    for op in pending_ops:
        if not isinstance(op, Mapping):
            continue
        op_deliv = str(op.get("deliverable_id") or "")
        op_delivs = op.get("deliverable_ids") or ()
        if did and (op_deliv == did or did in op_delivs):
            return DeliverableStatus(did, text, kind, required=required, status="unverified",
                                     reason="关联写入结果尚未核实")
        if target and (str(op.get("target") or "") == target or str(op.get("page_id") or "") == target):
            return DeliverableStatus(did, text, kind, required=required, status="unverified",
                                     reason="关联目标存在未核实写入")

    # Linked criteria status (explicit deliverable_ids binding only — never name guessing).
    if linked_criteria:
        if any(st == BLOCKED_CRITERION for _cid, _t, st, _ev, _dids, _k in linked_criteria):
            return DeliverableStatus(did, text, kind, required=required, status="blocked", reason="关联验收条件受阻")
        if any(st == FAILED for _cid, _t, st, _ev, _dids, _k in linked_criteria):
            return DeliverableStatus(did, text, kind, required=required, status="pending", reason="关联验收条件未通过")
        if all(st == PASSED for _cid, _t, st, _ev, _dids, _k in linked_criteria):
            if not has_mismatch and not has_dispute:
                refs_used = sorted({ev for _c, _t, _s, ev, _d, _k in linked_criteria if ev})
                return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                         reason="关联验收条件已通过", evidence_refs=refs_used)
            return DeliverableStatus(did, text, kind, required=required, status="unverified",
                                     reason="存在产物核对差异或未解决争议")

    # Explicit host-confirmed status on the deliverable record.
    if explicit_status in ("done", "passed", "completed", "satisfied"):
        if not has_mismatch and not has_dispute:
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="已有确认记录", evidence_refs=declared_refs)
        return DeliverableStatus(did, text, kind, required=required, status="unverified",
                                 reason="存在产物核对差异或未解决争议")

    # Explicit evidence_refs linked to this deliverable.
    if declared_refs and all(r in all_refs for r in declared_refs):
        if not has_mismatch and not has_dispute:
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="已具备关联证据引用", evidence_refs=declared_refs)
        return DeliverableStatus(did, text, kind, required=required, status="unverified",
                                 reason="存在产物核对差异或未解决争议")

    # Inline evidence string backed by real evidence items.
    if raw_ev and isinstance(raw_ev, (str, list)):
        ev_list = [str(raw_ev)] if isinstance(raw_ev, str) else [str(x) for x in raw_ev if x]
        if ev_list and all(r in all_refs for r in ev_list):
            if not has_mismatch and not has_dispute:
                return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                         reason="已有证据引用", evidence_refs=ev_list)

    # Qualitative/text deliverable satisfied by delivered non-empty reply text.
    if kind in TEXT_DELIVERABLE_KINDS:
        if reply_text.strip():
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="已随正文交付说明", evidence_refs=["reply_text"])
        return DeliverableStatus(did, text, kind, required=required, status="pending",
                                 reason="尚缺正文说明")

    # Partial-effect satisfaction for WorkspaceReceipt-style deliverables.
    # Each effect kind MUST match its exact effect flag — never fall through to
    # generic target existence when view_opened/focused/page_registered is missing.
    if kind in CREATE_DELIVERABLE_KINDS:
        if effects.get("page_registered") and (not target or target in all_refs):
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="宿主已确认页面/结果登记", evidence_refs=sorted(r for r in all_refs if r))
        return DeliverableStatus(did, text, kind, required=required, status="pending",
                                 reason="尚缺宿主登记回执")
    if kind in OPEN_DELIVERABLE_KINDS:
        if effects.get("view_opened") and (not target or target in all_refs):
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="宿主已确认视图已打开", evidence_refs=sorted(r for r in all_refs if r))
        return DeliverableStatus(did, text, kind, required=required, status="pending",
                                 reason="尚缺视图已打开回执")
    if kind in FOCUS_DELIVERABLE_KINDS:
        if effects.get("focused") and (not target or target in all_refs):
            return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                     reason="宿主已确认视图已聚焦", evidence_refs=sorted(r for r in all_refs if r))
        return DeliverableStatus(did, text, kind, required=required, status="pending",
                                 reason="尚缺视图已聚焦回执")

    # If a specific target ref was declared and verified in scope evidence,
    # count it only when no objective effect mismatch exists and evidence exists.
    if target and target in all_refs and not has_mismatch and not has_dispute:
        return DeliverableStatus(did, text, kind, required=required, status="satisfied",
                                 reason="目标已具有可信回执", evidence_refs=[target])

    return DeliverableStatus(did, text, kind, required=required, status="pending",
                             reason="缺少可核验依据")


def assess_completion(
    task: Optional[TaskRecord],
    *,
    evidence: Optional[Sequence[Mapping[str, Any]]] = None,
    reply_text: str = "",
    verification: Optional[Mapping[str, Any]] = None,
    waiting_question: bool = False,
    waiting_permission: bool = False,
    waiting_plan: bool = False,
    waiting_background: bool = False,
    cancelled: bool = False,
    paused: bool = False,
    error_code: str = "",
    auth_revoked: bool = False,
    blocked_deliverable_ids: Optional[Sequence[str]] = None,
    session_id: str = "",
    measure_store: Optional[Mapping[str, Any]] = None,
    review_store: Optional[Mapping[str, Any]] = None,
    conflicts: Optional[Mapping[Any, Any]] = None,
    page_revision: Optional[Callable[[str], Any]] = None,
    has_executable_independent_work: bool = False,
) -> CompletionAssessment:
    """Compute one unified completion assessment for the given task snapshot."""
    reply_clean = str(reply_text or "").strip()
    has_reply = bool(reply_clean)

    if task is not None and task.state in FINAL_STATES:
        return CompletionAssessment(
            satisfied=(task.state == DONE),
            target_state=task.state,
            reason=str(task.reason or ("任务已完成" if task.state == DONE else "任务已停止")),
            has_reply=has_reply,
        )

    if cancelled:
        return CompletionAssessment(
            satisfied=False,
            target_state=STOPPED,
            reason="用户已停止任务",
            has_reply=has_reply,
        )

    if auth_revoked:
        return CompletionAssessment(
            satisfied=False,
            target_state=BLOCKED,
            reason="授权或配置已失效",
            next_action="请重新确认授权或检查配置后再继续。",
            pending_waits=["auth_revoked"],
            has_reply=has_reply,
        )

    scope = _scope_of(task)
    scope_evidence = list(
        evidence if evidence is not None else goal_verification.current_evidence(task, scope=scope)
    )
    all_refs, effects, _tools_seen = _collect_evidence_refs_and_effects(scope_evidence)

    mismatches = list((verification or {}).get("mismatches") or ()) if isinstance(verification, Mapping) else []
    disputes = list((verification or {}).get("disputes") or ()) if isinstance(verification, Mapping) else []
    has_mismatches = bool(mismatches)
    has_disputes = bool(disputes)

    pending_ops: List[Mapping[str, Any]] = []
    if task is not None:
        for item in (getattr(task, "pending", None) or ()):
            if isinstance(item, Mapping) and item.get("kind") == "intent":
                if str(item.get("status") or "") in ("started", "unverified", "unknown"):
                    pending_ops.append(item)
        for op in (getattr(task, "operations", None) or ()):
            if isinstance(op, Mapping) and str(op.get("state") or "") in ("unknown", "in_progress"):
                pending_ops.append(op)

    blocked_ids: Set[str] = {str(x) for x in (blocked_deliverable_ids or ()) if x}

    # Evaluate criteria.
    criteria_rows: List[Tuple[str, str, str, str, List[str], str]] = []
    criteria_states: List[Dict[str, Any]] = []
    criteria_by_deliv: Dict[str, List[Tuple[str, str, str, str, List[str], str]]] = {}
    executable_gaps: List[str] = []
    blocked_items: List[str] = []
    unverified_items: List[str] = []

    if task is not None:
        for crit in (getattr(task, "criteria", None) or ()):
            row = _criterion_tuple(crit)
            cid, ctext, cstate, cev, dids, ckind = row
            if not cid:
                continue
            criteria_rows.append(row)
            for did in dids:
                criteria_by_deliv.setdefault(did, []).append(row)
            if cstate == PASSED and ckind.lower() not in TEXT_DELIVERABLE_KINDS:
                # Re-verify attributed support when evidence verification is requested.
                if not goal_verification.evidence_supported(
                    cev,
                    scope_evidence,
                    session_id=session_id,
                    measure_store=measure_store,
                    review_store=review_store,
                    conflicts=conflicts,
                    page_revision=page_revision,
                ):
                    cstate = PENDING
                    executable_gaps.append(f"验收条件缺少可核验依据：{cid} {ctext}")
            elif cstate == BLOCKED_CRITERION:
                blocked_items.append(f"验收条件受阻：{cid} {ctext}")
            elif cstate in (PENDING, FAILED):
                if ckind.lower() in TEXT_DELIVERABLE_KINDS and has_reply:
                    cstate = PASSED
                else:
                    executable_gaps.append(f"验收条件未通过：{cid} {ctext}")
            criteria_states.append({
                "id": cid,
                "text": ctext,
                "state": cstate,
                "evidence": cev,
                "deliverable_ids": list(dids),
                "kind": ckind,
            })

    # Evaluate deliverables.
    deliv_statuses: List[DeliverableStatus] = []
    if task is not None:
        for raw_d in (getattr(task, "deliverables", None) or ()):
            if not isinstance(raw_d, Mapping):
                continue
            did = str(raw_d.get("id") or "").strip()
            if not did or not str(raw_d.get("text") or "").strip():
                continue
            status = _evaluate_deliverable(
                raw_d,
                scope_evidence=scope_evidence,
                all_refs=all_refs,
                effects=effects,
                linked_criteria=criteria_by_deliv.get(did, ()),
                reply_text=reply_clean,
                pending_ops=pending_ops,
                has_dispute=has_disputes,
                has_mismatch=has_mismatches,
                blocked_ids=blocked_ids,
            )
            deliv_statuses.append(status)
            if status.status == "cancelled" or not status.required:
                continue
            if status.status == "blocked":
                blocked_items.append(f"交付项受阻：{status.id} {status.text}")
            elif status.status == "unverified":
                unverified_items.append(f"交付项待核验：{status.id} {status.text}")
            elif status.status == "pending":
                executable_gaps.append(f"交付项未完成：{status.id} {status.text}")

    for mismatch in mismatches:
        executable_gaps.append(f"产物核对不一致：{mismatch}")
    if has_disputes:
        unverified_items.append(f"存在未解决复核分歧（{len(disputes)} 项）")
    for op in pending_ops:
        if str(op.get("status") or op.get("state") or "") in ("unverified", "unknown"):
            label = op.get("filename") or op.get("path") or op.get("page_id") or op.get("tool") or "操作"
            unverified_items.append(f"写入结果待核对：{label}")

    pending_waits: List[str] = []
    has_open_questions = bool(task is not None and getattr(task, "open_questions", None))
    if waiting_question or has_open_questions:
        pending_waits.append("waiting_answer")
    if waiting_permission:
        pending_waits.append("waiting_permission")
    if waiting_plan:
        pending_waits.append("waiting_plan")
    if waiting_background:
        pending_waits.append("waiting_background")

    # Apply the canonical state-transition precedence order:
    # 1. Explicit waits keep their exact waiting_* state (even if all criteria passed).
    if waiting_permission:
        return CompletionAssessment(
            satisfied=False, target_state=WAITING_PERMISSION,
            reason="等待用户确认操作许可", next_action="请在许可卡上批准或拒绝。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )
    if waiting_plan:
        return CompletionAssessment(
            satisfied=False, target_state=WAITING_PLAN,
            reason="等待用户批准计划", next_action="请在计划卡上批准、修改或取消。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )
    if waiting_question or has_open_questions:
        return CompletionAssessment(
            satisfied=False, target_state=WAITING_ANSWER,
            reason="等待用户回答问题", next_action="请回答提问卡后继续。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )
    if waiting_background:
        return CompletionAssessment(
            satisfied=False, target_state=WAITING_BACKGROUND,
            reason="等待后台任务完成", next_action="后台任务完成后将自动继续。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )

    # 2. If independent authorized work is still executable, task remains RUNNING.
    if has_executable_independent_work:
        return CompletionAssessment(
            satisfied=False, target_state=RUNNING,
            reason="仍有可执行的独立步骤", next_action="继续执行独立且已获授权的步骤。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )

    # 3. Hard errors, unknown writes, or blocked items.
    hard_block_codes = frozenset({"not_authorized", "revoked", "write_unknown", "request_conflict"})
    if error_code in hard_block_codes or (
        not executable_gaps and (blocked_items or unverified_items)
    ):
        if unverified_items or error_code in hard_block_codes or blocked_items:
            reason_parts = (blocked_items + unverified_items)[:3]
            return CompletionAssessment(
                satisfied=False, target_state=BLOCKED,
                reason="；".join(reason_parts) or "存在受阻或待核实操作",
                next_action="请核对受阻或未决操作后再继续。",
                deliverables=deliv_statuses, criteria_states=criteria_states,
                executable_gaps=executable_gaps, pending_waits=pending_waits,
                blocked_items=blocked_items, unverified_items=unverified_items,
                has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
            )

    if paused or error_code:
        return CompletionAssessment(
            satisfied=False, target_state=PAUSED,
            reason="任务已暂停，保留已完成部分",
            next_action="请检查剩余事项后继续或调整目标。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )

    # 4. If executable gaps remain, task is NOT complete.
    if executable_gaps:
        return CompletionAssessment(
            satisfied=False, target_state=RUNNING,
            reason="仍有未完成要求或缺少核验依据",
            next_action="仅补齐缺失的交付项或证据，不要重复已完成操作。",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            executable_gaps=executable_gaps, pending_waits=pending_waits,
            blocked_items=blocked_items, unverified_items=unverified_items,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=has_reply,
        )

    # 5. All required items satisfied, no waits/disputes/unverified writes.
    # Require a delivered reply text to transition to DONE (UI idle alone is never DONE).
    if has_reply:
        return CompletionAssessment(
            satisfied=True, target_state=DONE,
            reason="全部必要要求已满足且答复已交付",
            deliverables=deliv_statuses, criteria_states=criteria_states,
            has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=True,
        )

    return CompletionAssessment(
        satisfied=False, target_state=PAUSED,
        reason="尚未交付最终答复",
        next_action="请向用户交付最终结果说明。",
        deliverables=deliv_statuses, criteria_states=criteria_states,
        has_disputes=has_disputes, has_mismatches=has_mismatches, has_reply=False,
    )


def apply_scope_change(
    task: Optional[TaskRecord],
    *,
    cancelled_ids: Sequence[str] = (),
    new_deliverables: Sequence[Mapping[str, Any]] = (),
) -> List[str]:
    """Re-evaluate deliverables on scope change without dropping still-valid evidence."""
    if task is None:
        return []
    cancel_set = {str(x) for x in (cancelled_ids or ()) if x}
    affected: List[str] = []
    existing_by_id: Dict[str, Dict[str, Any]] = {}
    for item in (task.deliverables or ()):
        if isinstance(item, dict) and item.get("id"):
            did = str(item["id"])
            existing_by_id[did] = item
            if did in cancel_set and not item.get("cancelled"):
                item["cancelled"] = True
                item["status"] = "cancelled"
                item["required"] = False
                affected.append(did)
    for raw in (new_deliverables or ()):
        if not isinstance(raw, Mapping):
            continue
        did = str(raw.get("id") or "").strip()
        text = str(raw.get("text") or "").strip()
        if not did or not text:
            continue
        if did not in existing_by_id:
            entry = dict(raw)
            entry["id"] = did
            entry["text"] = text
            task.deliverables.append(entry)
            existing_by_id[did] = entry
            affected.append(did)
    return affected


__all__ = [
    "CREATE_DELIVERABLE_KINDS",
    "CompletionAssessment",
    "DeliverableStatus",
    "FINAL_STATES",
    "FOCUS_DELIVERABLE_KINDS",
    "OPEN_DELIVERABLE_KINDS",
    "TEXT_DELIVERABLE_KINDS",
    "apply_scope_change",
    "assess_completion",
]
