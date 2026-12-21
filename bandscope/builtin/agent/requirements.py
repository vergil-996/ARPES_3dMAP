# -*- coding: utf-8 -*-
"""Mandatory requirement-check gate for built-in Agent chat turns (no Qt).

Internal check records stay strictly inside the built-in chat controller and are
never registered in public ``TOOLS``, external MCP catalogs, or authorization
matrices.  They are marked non-replayable in ``sessions.py``.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .task_state import TaskRecord
from .tools import AuthorizationClass, Tool, failure

INTERNAL_CHECK_TOOL_NAME = "check_requirements"

#: Authorized low-cost read-only discovery tools allowed before a requirement check.
READ_ONLY_EXPLORE_TOOLS = frozenset({
    "get_workspace",
    "describe_page",
    "inspect_controls",
    "list_page_types",
    "list_plugin_actions",
    "describe_plugin_action",
    "query_plugin_api",
    "inspect_plugin_contracts",
    "list_projects",
    "find_project",
    "search_project_files",
    "read_project_file",
    "diff_project",
    "check_project",
    "task_status",
    "task_stop",
    "observe_plot",
})

#: Interactive tools that gather user input or approvals without mutating results.
INTERACTION_ONLY_TOOLS = frozenset({
    "ask_user",
    "present_plan",
    "update_goal",
    "propose_skill",
})

#: Tools whose execution determines deliverables, side effects, exports, or analysis conclusions.
IMPACT_TOOLS = frozenset({
    "commit_result",
    "manage_view",
    "create_result",
    "operate_control",
    "run_selection_edc",
    "export_1d",
    "export_map",
    "run_plugin_action",
    "run_oneshot_code",
    "write_project_file",
    "edit_project_file",
    "delete_project_file",
    "load_project",
    "reload_project",
    "rollback_project",
    "request_install_project",
})

#: Read/analysis tools that shape conclusions when paired with an open question in the same batch.
CONCLUSION_SHAPING_TOOLS = frozenset({
    "measure",
    "preview",
    "test_project",
    "test_plugin_interaction",
})

_VALID_CHOICE_STATUS = ("resolved", "delegated", "open")
_VALID_CHOICE_SOURCE = ("user", "verified_readonly", "delegated", "assumption")

_CHOICE_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "minLength": 1, "maxLength": 64},
        "question": {"type": "string", "minLength": 1, "maxLength": 300},
        "status": {"type": "string", "enum": list(_VALID_CHOICE_STATUS)},
        "source": {"type": "string", "enum": list(_VALID_CHOICE_SOURCE)},
        "basis": {"type": "string", "maxLength": 500},
        "affects_execution": {"type": "boolean"},
    },
    "required": ["id", "question", "status", "source", "basis", "affects_execution"],
}

_DELIVERABLE_ITEM_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "id": {"type": "string", "minLength": 1, "maxLength": 64},
        "text": {"type": "string", "minLength": 1, "maxLength": 300},
        "kind": {"type": "string", "maxLength": 64},
        "required": {"type": "boolean"},
        "target": {"type": "string", "maxLength": 300},
        "effects": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 8},
        "evidence_refs": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 16},
        "verification": {"type": "string", "maxLength": 300},
        "cancelled": {"type": "boolean"},
    },
    "required": ["id", "text"],
}

#: Tools that produce persistent external file-export side effects.
EXPORT_EFFECT_TOOLS = frozenset({"export_1d", "export_map"})

#: Deliverable kinds that explicitly authorize persistent file export effects.
EXPORT_DELIVERABLE_KINDS = frozenset({"export", "file", "download", "save", "artifact_file"})

_EXPORT_FILE_EXTENSIONS = (
    ".csv", ".tsv", ".txt", ".json", ".pdf", ".png", ".svg",
    ".eps", ".ai", ".npz", ".h5", ".hdf5", ".dat", ".xlsx", ".blend",
)


def build_internal_check_tool() -> Tool:
    """Build the private built-in-chat requirement-check Tool schema (not in public TOOLS)."""
    return Tool(
        "内置聊天专用需求检查记录（不对外暴露）。在首次执行会改变结果、范围、成品行为或分析结论的操作前，"
        "以及用户修改目标或回答后提交当前范围的核对记录，列出目标、作用对象、约束、交付项、完成依据与关键选择。"
        "允许与已明确的操作同批提交；若存在 affects_execution=true 且 status=open 的事项，必须同时或先调用 ask_user。",
        {
            "task_id": {"type": "string", "maxLength": 128},
            "scope_version": {"type": "integer", "minimum": 1},
            "goal": {"type": "string", "minLength": 1, "maxLength": 1000},
            "target": {"type": "string", "maxLength": 500},
            "constraints": {"type": "array", "items": {"type": "string", "maxLength": 300}, "maxItems": 20},
            "deliverables": {"type": "array", "items": _DELIVERABLE_ITEM_SCHEMA, "maxItems": 20},
            "completion_basis": {"type": "string", "minLength": 1, "maxLength": 1000},
            "key_choices": {"type": "array", "items": _CHOICE_ITEM_SCHEMA, "maxItems": 20},
            "ready": {"type": "boolean"},
        },
        ("scope_version", "goal", "completion_basis", "key_choices", "ready"),
        interaction=True,
        op_class=AuthorizationClass.CHOICE,
    )


INTERNAL_CHECK_TOOL = build_internal_check_tool()


@dataclass
class RequirementDecision:
    """Result of evaluating one model tool-call batch against task requirements."""

    outcome: str  # "allow_explore" | "need_check" | "wait_user" | "allow_execute"
    reason: str = ""
    message: str = ""
    next_action: str = ""
    blocked_call_ids: Set[str] = field(default_factory=set)
    open_choices: List[Dict[str, Any]] = field(default_factory=list)
    missing_fields: List[str] = field(default_factory=list)
    checked_record: Optional[Dict[str, Any]] = None
    check_call_errors: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    @property
    def allowed(self) -> bool:
        return self.outcome in ("allow_explore", "allow_execute")


def _task_scope_version(task: Optional[TaskRecord]) -> int:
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


def _has_open_blocking_questions(task: Optional[TaskRecord]) -> List[Dict[str, Any]]:
    if task is None:
        return []
    found: List[Dict[str, Any]] = []
    for item in list(getattr(task, "open_questions", None) or ()):
        if isinstance(item, Mapping):
            if item.get("status", "open") == "open" and item.get("affects_execution", True):
                found.append(dict(item))
        elif isinstance(item, str) and item.strip():
            found.append({"id": item.strip()[:64], "question": item.strip()[:300],
                          "status": "open", "affects_execution": True})
    return found


def _current_valid_check(task: Optional[TaskRecord], scope_version: int) -> Optional[Dict[str, Any]]:
    if task is None or not isinstance(getattr(task, "usage", None), Mapping):
        return None
    record = task.usage.get("requirement_check")
    if not isinstance(record, Mapping):
        return None
    if int(record.get("scope_version") or 0) != int(scope_version):
        return None
    if not record.get("ready"):
        return None
    if record.get("task_id") and task.id and str(record.get("task_id")) != str(task.id):
        return None
    return dict(record)


def validate_check_payload(
    task: Optional[TaskRecord],
    args: Mapping[str, Any],
    *,
    verified_facts: Optional[Mapping[str, Any]] = None,
    user_decisions: Optional[Sequence[Any]] = None,
) -> Tuple[bool, Optional[Dict[str, Any]], Dict[str, Any]]:
    """Validate one ``check_requirements`` call payload against task identity and facts."""
    expected_scope = _task_scope_version(task)
    expected_task_id = str(getattr(task, "id", "") or "")
    given_task_id = str(args.get("task_id") or "").strip()
    if given_task_id and expected_task_id and given_task_id != expected_task_id:
        return False, None, failure(
            "invalid_arguments",
            field="task_id",
            reason="task_id_mismatch",
            message=f"需求检查记录的 task_id 与当前任务不匹配（期望 {expected_task_id}）。",
            executed=False,
        )
    given_scope = args.get("scope_version")
    if isinstance(given_scope, bool) or not isinstance(given_scope, int) or given_scope != expected_scope:
        return False, None, failure(
            "invalid_arguments",
            field="scope_version",
            reason="scope_version_mismatch",
            message=f"需求检查记录的 scope_version 已过期（当前为 {expected_scope}），请按最新任务范围重新核对。",
            executed=False,
        )
    goal = str(args.get("goal") or "").strip()
    completion_basis = str(args.get("completion_basis") or "").strip()
    if not goal:
        return False, None, failure(
            "invalid_arguments", field="goal", reason="missing_goal",
            message="需求检查记录必须填写明确的目标 goal。", executed=False,
        )
    if not completion_basis:
        return False, None, failure(
            "invalid_arguments", field="completion_basis", reason="missing_completion_basis",
            message="需求检查记录必须说明完成依据 completion_basis。", executed=False,
        )
    raw_choices = args.get("key_choices")
    if not isinstance(raw_choices, list):
        return False, None, failure(
            "invalid_arguments", field="key_choices", reason="invalid_choices",
            message="key_choices 必须是数组（无未决选择时可为空数组）。", executed=False,
        )
    clean_choices: List[Dict[str, Any]] = []
    open_blocking: List[Dict[str, Any]] = []
    invalid_assumptions: List[str] = []
    has_user_decisions = bool(user_decisions) or bool(task is not None and getattr(task, "decisions", None))
    has_verified_facts = bool(verified_facts) or bool(task is not None and getattr(task, "evidence", None))
    for item in raw_choices:
        if not isinstance(item, Mapping):
            continue
        cid = str(item.get("id") or "").strip()[:64]
        question = str(item.get("question") or "").strip()[:300]
        status = str(item.get("status") or "").strip()
        source = str(item.get("source") or "").strip()
        basis = str(item.get("basis") or "").strip()[:500]
        affects = bool(item.get("affects_execution"))
        if not cid or not question or status not in _VALID_CHOICE_STATUS or source not in _VALID_CHOICE_SOURCE:
            return False, None, failure(
                "invalid_arguments", field="key_choices", reason="invalid_choice_item",
                message="key_choices 项缺少必要字段或状态/来源值非法。", executed=False,
            )
        if status == "open" and affects:
            open_blocking.append({
                "id": cid, "question": question, "status": status,
                "source": source, "basis": basis, "affects_execution": True,
            })
        elif status == "resolved" and affects and source == "assumption":
            invalid_assumptions.append(cid)
        elif status == "resolved" and source == "user" and not basis and not has_user_decisions:
            invalid_assumptions.append(cid)
        elif status == "resolved" and source == "verified_readonly" and not basis and not has_verified_facts:
            invalid_assumptions.append(cid)
        clean_choices.append({
            "id": cid, "question": question, "status": status,
            "source": source, "basis": basis, "affects_execution": affects,
        })
    if invalid_assumptions:
        return False, None, failure(
            "invalid_arguments",
            field="key_choices",
            reason="ungrounded_assumption",
            message=(
                "以下影响执行的关键选择不能仅凭假设或无依据自报为已确定："
                + "、".join(invalid_assumptions)
                + "。请先通过只读工具核实，或向用户提问确认。"
            ),
            executed=False,
        )
    deliverables: List[Dict[str, Any]] = []
    for item in (args.get("deliverables") or ()):
        if isinstance(item, Mapping):
            did = str(item.get("id") or "").strip()[:64]
            text = str(item.get("text") or "").strip()[:300]
            if did and text:
                row: Dict[str, Any] = {"id": did, "text": text}
                if isinstance(item.get("kind"), str) and item["kind"].strip():
                    row["kind"] = item["kind"].strip()[:64]
                if isinstance(item.get("required"), bool):
                    row["required"] = item["required"]
                if isinstance(item.get("target"), str) and item["target"].strip():
                    row["target"] = item["target"].strip()[:300]
                if isinstance(item.get("verification"), str) and item["verification"].strip():
                    row["verification"] = item["verification"].strip()[:300]
                if isinstance(item.get("effects"), list):
                    effects = [str(e).strip().lower()[:64] for e in item["effects"][:8] if isinstance(e, str) and e.strip()]
                    if effects:
                        row["effects"] = effects
                if isinstance(item.get("evidence_refs"), list):
                    refs = [str(r).strip()[:200] for r in item["evidence_refs"][:16] if isinstance(r, str) and r.strip()]
                    if refs:
                        row["evidence_refs"] = refs
                if item.get("cancelled") is True:
                    row["cancelled"] = True
                deliverables.append(row)
    constraints = [
        str(c).strip()[:300]
        for c in (args.get("constraints") or ())
        if isinstance(c, str) and c.strip()
    ]
    ready = bool(args.get("ready")) and not open_blocking
    record = {
        "task_id": expected_task_id,
        "scope_version": expected_scope,
        "goal": goal,
        "target": str(args.get("target") or "").strip()[:500],
        "constraints": constraints,
        "deliverables": deliverables,
        "completion_basis": completion_basis,
        "key_choices": clean_choices,
        "open_choices": open_blocking,
        "ready": ready,
    }
    return True, record, {"ok": True, "ready": ready, "scope_version": expected_scope,
                          "open_choices": open_blocking,
                          "message": "已记录需求检查。" if ready else "仍存在影响执行的未决事项，请先向用户提问。"}


def apply_check_record(task: Optional[TaskRecord], record: Mapping[str, Any]) -> None:
    """Persist a validated requirement check onto ``task`` without conflating assumptions."""
    if task is None or not isinstance(record, Mapping):
        return
    if not isinstance(task.usage, dict):
        task.usage = {}
    rec_scope = int(record.get("scope_version") or _task_scope_version(task))
    prev_check = task.usage.get("requirement_check")
    already_confirmed_same_scope = bool(
        isinstance(prev_check, Mapping)
        and prev_check.get("ready")
        and int(prev_check.get("scope_version") or 0) == rec_scope
    )
    if already_confirmed_same_scope:
        # Prevent the model from unilaterally expanding scope with new export
        # deliverables by submitting a second check_requirements on the same scope.
        prev_delivs = [dict(d) for d in (task.deliverables or ()) if isinstance(d, Mapping)]
        merged = dict(prev_check)
        merged["open_choices"] = list(record.get("open_choices") or ())
        merged["ready"] = bool(record.get("ready")) and not merged["open_choices"]
        if prev_delivs:
            merged["deliverables"] = prev_delivs
        task.usage["requirement_check"] = merged
    else:
        task.usage["requirement_check"] = dict(record)
    task.usage["scope_version"] = rec_scope
    task.scope_version = rec_scope
    if record.get("goal") and not task.goal:
        task.goal = str(record["goal"])[:2000]
    for c in (record.get("constraints") or ()):
        if c not in task.constraints:
            task.constraints.append(c)
    if record.get("deliverables") and not already_confirmed_same_scope:
        existing_ids = {
            str(d.get("id") or "") for d in (task.deliverables or ()) if isinstance(d, Mapping)
        }
        for d in record["deliverables"]:
            if isinstance(d, Mapping) and str(d.get("id") or "") not in existing_ids:
                task.deliverables.append(dict(d))
                existing_ids.add(str(d.get("id") or ""))
    task.open_questions = list(record.get("open_choices") or ())
    # Model assumptions stay strictly separated from confirmed user decisions.
    for choice in (record.get("key_choices") or ()):
        if isinstance(choice, Mapping) and choice.get("source") == "assumption":
            entry = {
                "id": str(choice.get("id") or ""),
                "text": str(choice.get("question") or ""),
                "basis": str(choice.get("basis") or ""),
                "source": "assumption",
            }
            if entry not in task.assumptions:
                task.assumptions.append(entry)


def deliverable_authorizes_effect(
    deliverable: Mapping[str, Any],
    effect: str,
    args: Optional[Mapping[str, Any]] = None,
) -> bool:
    """Return True iff one active required deliverable authorizes ``effect``."""
    if not isinstance(deliverable, Mapping):
        return False
    if deliverable.get("cancelled") is True:
        return False
    if str(deliverable.get("status") or "").strip().lower() == "cancelled":
        return False
    if deliverable.get("required") is False:
        return False
    eff = str(effect or "").strip().lower()
    if eff == "export":
        kind = str(deliverable.get("kind") or "").strip().lower()
        if kind in EXPORT_DELIVERABLE_KINDS:
            return True
        effects = deliverable.get("effects")
        if isinstance(effects, (list, tuple, set)):
            if any(str(e).strip().lower() == "export" for e in effects):
                return True
        target = str(deliverable.get("target") or "").strip().lower()
        if target:
            if any(target.endswith(ext) for ext in _EXPORT_FILE_EXTENSIONS):
                return True
            if isinstance(args, Mapping):
                fname = str(args.get("filename") or "").strip().lower()
                if fname and (fname == target or target.endswith("/" + fname) or target.endswith("\\" + fname)):
                    return True
    return False


def check_call_necessity(
    task: Optional[TaskRecord],
    name: str,
    args: Optional[Mapping[str, Any]] = None,
    *,
    check_record: Optional[Mapping[str, Any]] = None,
) -> Optional[Dict[str, Any]]:
    """Return a non-executed skipped receipt when a persistent side effect is out of scope.

    Relies exclusively on structured host-owned task contracts (active required
    deliverables and host-recorded ``allowed_effects``) — never on model self-assertions,
    task-name heuristics, or raw user-wording regexes.
    """
    tool_name = str(name or "")
    if tool_name not in EXPORT_EFFECT_TOOLS:
        return None
    if task is None and check_record is None:
        return None
    scope = _task_scope_version(task)
    usage = getattr(task, "usage", None) if task is not None else None
    allowed_effects = usage.get("allowed_effects") if isinstance(usage, Mapping) else None
    if isinstance(allowed_effects, (list, tuple, set, frozenset)):
        if any(str(e).strip().lower() == "export" for e in allowed_effects):
            return None
    active_check = check_record if isinstance(check_record, Mapping) else _current_valid_check(task, scope)
    raw_deliverables: List[Mapping[str, Any]] = []
    if task is not None and isinstance(getattr(task, "deliverables", None), list) and task.deliverables:
        raw_deliverables = [d for d in task.deliverables if isinstance(d, Mapping)]
    elif isinstance(active_check, Mapping) and isinstance(active_check.get("deliverables"), list):
        raw_deliverables = [d for d in active_check["deliverables"] if isinstance(d, Mapping)]
    # Only enforce when a task contract (requirement check or explicit deliverables) exists.
    if active_check is None and not raw_deliverables:
        return None
    for item in raw_deliverables:
        if deliverable_authorizes_effect(item, "export", args):
            return None
    return failure(
        "skipped",
        reason="out_of_scope",
        executed=False,
        optional=True,
        effect="export",
        tool=tool_name,
        message=f"操作 {tool_name} 不属于当前已确认的必需交付范围，已跳过且未执行。",
        next_action="不要重复请求此可选导出，也不必请求用户授权目录；请继续完成已确认的必需交付项。",
    )


def evaluate_batch(
    task: Optional[TaskRecord],
    batch: Sequence[Tuple[str, str, Mapping[str, Any]]],
    *,
    verified_facts: Optional[Mapping[str, Any]] = None,
    user_decisions: Optional[Sequence[Any]] = None,
    enforced: bool = True,
) -> RequirementDecision:
    """Evaluate a full model tool-call batch before dispatch or read-batch scheduling.

    Handles both orderings when ``ask_user`` is mixed with dependent actions in the
    same batch: dependent actions are always blocked with ``executed=False``.
    """
    if not enforced or not batch:
        return RequirementDecision(outcome="allow_explore")

    scope = _task_scope_version(task)
    has_ask_user = any(name == "ask_user" for _cid, name, _args in batch)
    check_calls = [(cid, args) for cid, name, args in batch if name == INTERNAL_CHECK_TOOL_NAME]
    impact_calls = [
        (cid, name)
        for cid, name, _args in batch
        if name in IMPACT_TOOLS or (has_ask_user and name in CONCLUSION_SHAPING_TOOLS)
    ]

    checked_record: Optional[Dict[str, Any]] = None
    check_errors: Dict[str, Dict[str, Any]] = {}
    for cid, args in check_calls:
        ok, rec, receipt = validate_check_payload(
            task, args if isinstance(args, Mapping) else {},
            verified_facts=verified_facts, user_decisions=user_decisions,
        )
        if ok and rec is not None:
            checked_record = rec
        else:
            check_errors[cid] = receipt

    # Pure read-only exploration or pure interaction batches pass freely.
    if not impact_calls:
        if checked_record is not None and checked_record.get("open_choices"):
            return RequirementDecision(
                outcome="wait_user",
                reason="open_choices",
                message="仍存在影响执行的未决事项，等待用户回答。",
                next_action="用 ask_user 向用户提出 1–3 个关键问题。",
                open_choices=list(checked_record["open_choices"]),
                checked_record=checked_record,
                check_call_errors=check_errors,
            )
        return RequirementDecision(
            outcome="allow_explore",
            checked_record=checked_record,
            check_call_errors=check_errors,
        )

    # Rule 1: If ask_user is in the same batch (in ANY order), never execute dependent actions yet.
    if has_ask_user:
        return RequirementDecision(
            outcome="wait_user",
            reason="awaiting_user_answer",
            message="本批包含待用户回答的问题，依赖回答的操作已暂停执行。",
            next_action="等待用户回答提问卡，收到答案后按新范围重新生成操作。",
            blocked_call_ids={cid for cid, _name in impact_calls},
            checked_record=checked_record,
            check_call_errors=check_errors,
        )

    # Rule 2: If a check record was submitted in this batch, validate it strictly.
    if checked_record is not None:
        if checked_record.get("open_choices"):
            return RequirementDecision(
                outcome="wait_user",
                reason="open_choices",
                message="需求检查发现仍有未决关键选择，已拦截相关执行操作。",
                next_action="请先用 ask_user 向用户确认这些关键选择，收到答复后再执行。",
                blocked_call_ids={cid for cid, _name in impact_calls},
                open_choices=list(checked_record["open_choices"]),
                checked_record=checked_record,
                check_call_errors=check_errors,
            )
        if checked_record.get("ready"):
            return RequirementDecision(
                outcome="allow_execute",
                checked_record=checked_record,
                check_call_errors=check_errors,
            )
        return RequirementDecision(
            outcome="need_check",
            reason="check_not_ready",
            message="需求检查尚未就绪（ready=false），请补齐信息或向用户确认。",
            next_action="补充目标、约束、完成依据与关键选择后重新提交 check_requirements。",
            blocked_call_ids={cid for cid, _name in impact_calls},
            checked_record=checked_record,
            check_call_errors=check_errors,
        )

    # Rule 3: Invalid check payload in this batch must block dependent actions.
    if check_errors:
        return RequirementDecision(
            outcome="need_check",
            reason="invalid_check",
            message="需求检查记录未通过校验，相关操作未执行。",
            next_action="请按错误提示修正 check_requirements 参数后重试。",
            blocked_call_ids={cid for cid, _name in impact_calls},
            check_call_errors=check_errors,
        )

    # Rule 4: Block if task currently has unresolved blocking open questions.
    open_q = _has_open_blocking_questions(task)
    if open_q:
        return RequirementDecision(
            outcome="wait_user",
            reason="open_choices",
            message="当前任务仍有待用户决定的关键问题，已拦截相关操作。",
            next_action="请先通过 ask_user 获取用户答复后再执行。",
            blocked_call_ids={cid for cid, _name in impact_calls},
            open_choices=open_q,
        )

    # Rule 5: Reuse valid check for the current scope version without extra prompts.
    existing = _current_valid_check(task, scope)
    if existing is not None:
        return RequirementDecision(
            outcome="allow_execute",
            checked_record=existing,
        )

    # Rule 6: Missing check for current scope version — ask model to check (not the user!).
    return RequirementDecision(
        outcome="need_check",
        reason="requirements_check_required",
        message="首次执行关键操作或任务范围变更后，需先提交当前范围的需求检查记录。",
        next_action=(
            f"请调用 {INTERNAL_CHECK_TOOL_NAME}（scope_version={scope}），"
            "核对目标、约束、交付项、完成依据与关键选择依据来源；"
            "若发现影响结果或体验的关键未决选择，请调用 ask_user 向用户提问 1–3 题。"
        ),
        blocked_call_ids={cid for cid, _name in impact_calls},
        missing_fields=["goal", "completion_basis", "key_choices"],
    )


def build_blocked_receipt(decision: RequirementDecision, name: str) -> Dict[str, Any]:
    """Structured non-executed receipt paired with one blocked tool call_id."""
    code = "decision_required" if decision.outcome == "wait_user" else "requirements_check_required"
    return failure(
        code,
        reason=decision.reason or decision.outcome,
        message=decision.message or f"工具 {name} 已拦截，尚未执行。",
        next_action=decision.next_action,
        executed=False,
    )


__all__ = [
    "INTERNAL_CHECK_TOOL_NAME",
    "INTERNAL_CHECK_TOOL",
    "EXPORT_EFFECT_TOOLS",
    "EXPORT_DELIVERABLE_KINDS",
    "READ_ONLY_EXPLORE_TOOLS",
    "INTERACTION_ONLY_TOOLS",
    "IMPACT_TOOLS",
    "CONCLUSION_SHAPING_TOOLS",
    "RequirementDecision",
    "build_internal_check_tool",
    "validate_check_payload",
    "apply_check_record",
    "deliverable_authorizes_effect",
    "check_call_necessity",
    "evaluate_batch",
    "build_blocked_receipt",
]
