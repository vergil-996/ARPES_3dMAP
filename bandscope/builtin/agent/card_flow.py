# -*- coding: utf-8 -*-
"""Card lifecycle and decision state machine for Agent sessions (no Qt).

Owns pure validation, card payload construction, version checks, option parsing,
and next-action decisions for question, plan, permission, choice, conflict,
plugin, skill, and restore cards.

The controller owns storage (``self.cards``, ``self._card_order``,
``self._held_call``, ``self._conflict_hold``), persistence, event emission,
tool execution, and turn settlement.  ``cards.py`` keeps Qt widget rendering.
"""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .sessions import jsonable
from .task_commands import NEGATIVE, phrase
from .tools import failure

PLUGIN_CARD_ACTIONS: Dict[str, str] = {
    "test": "test_project",
    "check": "check_project",
    "diff": "diff_project",
    "load": "load_project",
    "reload": "reload_project",
    "rollback": "rollback_project",
}

PLUGIN_CARD_TRIGGER_TOOLS = frozenset({
    "write_project_file", "edit_project_file", "delete_project_file",
    "check_project", "test_project", "test_plugin_interaction",
    "load_project", "reload_project", "rollback_project", "diff_project",
})

_WAIT_ALIASES = frozenset({
    "wait", "等待", "等待另一个会话完成", "等对方完成", "等对方", "稍后",
})
_APPLY_ALIASES = frozenset({
    "apply", "仍然应用", "继续", "继续应用", "还是应用", "仍然继续", "同意",
})
_SKIP_ALIASES = frozenset({"skip", "跳过", "跳过这一步"})
_DECLINE_ALIASES = frozenset({"decline", "不执行", "拒绝", "取消"})


def make_card_id(prefix: str) -> str:
    return prefix + "-" + uuid.uuid4().hex[:12]


def _safe_json(value: Any) -> Any:
    try:
        return jsonable(value)
    except Exception:
        return str(value)


def update_card_order(order: List[str], card_id: str, *, reanchor: bool = False,
                      is_update: bool = False) -> List[str]:
    """Maintain deterministic card ordering with optional reanchor to tail."""
    if reanchor and card_id in order:
        order.remove(card_id)
        order.append(card_id)
    elif not is_update and card_id not in order:
        order.append(card_id)
    return order


# ------------------------------------------------------------------ 提问卡
def build_question_card(call_id: str, questions: Sequence[Any]) -> Dict[str, Any]:
    return {
        "kind": "question",
        "card_id": make_card_id("question"),
        "call_id": call_id,
        "questions": _safe_json(list(questions)),
        "status": "open",
    }


def decide_answer_question(
    card: Optional[Mapping[str, Any]],
    held: Optional[Mapping[str, Any]],
    card_id: str,
    answers: Mapping[str, Any],
    *,
    supplement: str = "",
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "question" or card.get("status") != "open":
        return {"ok": False, "receipt": failure("not_found", message="提问卡不存在或已回答。")}
    if held is None or held.get("card_id") != card_id:
        return {"ok": False, "receipt": failure("not_found", message="当前没有等待回答的提问。")}
    questions = card.get("questions") or []
    submitted: Dict[str, List[str]] = {}
    for question in questions:
        qid = str(question.get("id") or "")
        raw = answers.get(qid) if isinstance(answers, Mapping) else None
        values: List[str] = []
        if isinstance(raw, (list, tuple)):
            values = [str(item) for item in raw if str(item).strip()]
        elif isinstance(raw, Mapping):
            raw_list = raw.get("values") or raw.get("selection") or raw.get("selected") or []
            values = [str(item) for item in raw_list if str(item).strip()]
            text = raw.get("text")
            if isinstance(text, str) and text.strip():
                values.append(text.strip())
        elif raw is not None and str(raw).strip():
            values = [str(raw).strip()]
        options = [
            str(option.get("id") or "")
            for option in (question.get("options") or [])
            if isinstance(option, Mapping)
        ]
        allow_text = bool(question.get("allow_text"))
        selected = [item for item in values if item in options]
        texts = [item for item in values if item not in options]
        if texts and not allow_text:
            return {"ok": False, "receipt": failure("invalid_arguments", field=qid, message="该问题不允许自由文本回答。")}
        if question.get("selection") == "single" and len(selected) > 1:
            return {"ok": False, "receipt": failure("invalid_arguments", field=qid, message="单选题只能选择一个选项。")}
        if not selected and not texts:
            return {"ok": False, "receipt": failure("invalid_arguments", field=qid, message="该问题尚未回答。")}
        submitted[qid] = selected + texts
    supp = str(supplement or "").strip()
    receipt: Dict[str, Any] = {
        "ok": True,
        "answers": submitted,
        "questions": _safe_json(questions),
        "message": "已收到用户回答。",
    }
    if supp:
        receipt["supplement"] = supp
    return {
        "ok": True,
        "action": "finish_call",
        "receipt": receipt,
        "card_updates": {"status": "answered", "answers": _safe_json(submitted), "resolved": time.time()},
        "state": "running",
        "held": dict(held),
    }


def decide_decline_question(
    card: Optional[Mapping[str, Any]],
    held: Optional[Mapping[str, Any]],
    card_id: str,
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "question" or card.get("status") != "open":
        return {"ok": False, "receipt": failure("not_found", message="提问卡不存在或已回答。")}
    if held is None or held.get("card_id") != card_id:
        return {"ok": False, "receipt": failure("not_found", message="当前没有等待回答的提问。")}
    return {
        "ok": True,
        "action": "finish_call",
        "receipt": failure("declined", message="用户取消了回答。", executed=False),
        "return_value": {"ok": True, "declined": True},
        "card_updates": {"status": "declined", "resolved": time.time()},
        "state": "running",
        "held": dict(held),
    }


# ------------------------------------------------------------------ 权限卡
def build_permission_card(
    call_id: str,
    name: str,
    args: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Dict[str, Any]:
    decision = result.get("decision") if isinstance(result.get("decision"), Mapping) else {}
    op_class = str(decision.get("op_class") or result.get("op_class") or "")
    return {
        "kind": "permission",
        "card_id": make_card_id("permission"),
        "call_id": call_id,
        "tool": name,
        "args": _safe_json(dict(args)),
        "op_class": op_class,
        "level": str(decision.get("level") or ""),
        "message": str(result.get("message") or decision.get("message") or "该操作需要你的确认。"),
        "status": "open",
    }


def decide_approve_permission(
    card: Optional[Mapping[str, Any]],
    held: Optional[Mapping[str, Any]],
    card_id: str,
    *,
    config_valid: bool,
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "permission" or card.get("status") != "open":
        return {"ok": False, "receipt": failure("not_found", message="权限卡不存在或已处理。")}
    if held is None or held.get("card_id") != card_id:
        return {"ok": False, "receipt": failure("not_found", message="当前没有等待批准的调用。")}
    if not config_valid:
        return {
            "ok": False,
            "action": "revoke",
            "card_updates": {"status": "cancelled", "resolved": time.time()},
            "receipt": failure("revoked", message="模型服务或配置已变更，旧确认已失效。", executed=False),
        }
    return {
        "ok": True,
        "action": "execute_approved",
        "held": dict(held),
        "card_updates": {"status": "approved", "resolved": time.time()},
        "state": "running",
    }


def decide_decline_permission(
    card: Optional[Mapping[str, Any]],
    held: Optional[Mapping[str, Any]],
    card_id: str,
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "permission" or card.get("status") != "open":
        return {"ok": False, "receipt": failure("not_found", message="权限卡不存在或已处理。")}
    if held is None or held.get("card_id") != card_id:
        return {"ok": False, "receipt": failure("not_found", message="当前没有等待批准的调用。")}
    return {
        "ok": True,
        "action": "finish_call",
        "held": dict(held),
        "receipt": failure("declined", message="用户拒绝了该操作。", executed=False),
        "card_updates": {"status": "declined", "resolved": time.time()},
        "state": "running",
    }


# ------------------------------------------------------------------ 计划卡
def build_plan_card(
    call_id: str,
    args: Mapping[str, Any],
    existing_cards: Sequence[Mapping[str, Any]],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    plan = {
        "goal": str(args.get("goal") or ""),
        "deliverables": list(args.get("deliverables") or ()),
        "scope": str(args.get("scope") or ""),
        "excluded": list(args.get("excluded") or ()),
        "choices": list(args.get("choices") or ()),
        "assumptions": list(args.get("assumptions") or ()),
        "steps": _safe_json(list(args.get("steps") or ())),
        "changes": list(args.get("changes") or ()),
        "verification": str(args.get("verification") or ""),
    }
    max_revised = max(
        (int(c.get("version", 0)) for c in existing_cards
         if c.get("kind") == "plan" and c.get("revise_requested")),
        default=0,
    )
    card = {
        "kind": "plan",
        "card_id": make_card_id("plan"),
        "call_id": call_id,
        "version": 1 + max_revised,
        "plan": plan,
        "status": "open",
    }
    return plan, card


def decide_plan_action(
    card: Optional[Mapping[str, Any]],
    held: Optional[Mapping[str, Any]],
    card_id: str,
    version: int,
    action: str,
    edits: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "plan" or card.get("status") != "open":
        return {"ok": False, "receipt": failure("not_found", message="计划卡不存在或已处理。")}
    if int(version) != int(card.get("version") or 1):
        return {"ok": False, "receipt": failure("stale_plan", message="计划版本已变化，请刷新后再操作。")}
    normalized = str(action or "").strip().lower()
    if normalized == "revise" and not edits:
        return {
            "ok": True,
            "action": "request_revise",
            "receipt": {"ok": True, "revise_requested": True},
            "notice": ("请直接在对话中说明需要修改的内容，计划会更新为新的版本。", "plan_revise"),
        }
    if normalized in ("edit", "revise"):
        plan = dict(card.get("plan") or {})
        if edits:
            plan.update(_safe_json(dict(edits)))
        new_version = int(card.get("version") or 1) + 1
        return {
            "ok": True,
            "action": "edit",
            "version": new_version,
            "plan": plan,
            "card_updates": {"version": new_version, "plan": plan},
            "receipt": {"ok": True, "version": new_version, "plan": plan},
        }
    if held is None or held.get("card_id") != card_id:
        return {"ok": False, "receipt": failure("not_found", message="当前没有等待批准的计划。")}
    if normalized == "exit":
        return {
            "ok": True,
            "action": "exit",
            "card_updates": {"status": "done", "resolved": time.time()},
            "notice": ("已退出计划模式。", "plan_exit"),
            "receipt": {"ok": True, "decision": "exit"},
        }
    if normalized in ("approve", "accept", "execute", "confirm", "run", "goal"):
        receipt = {
            "ok": True,
            "approved": True,
            "plan": card.get("plan"),
            "version": int(card.get("version") or 1),
            "message": "用户已批准计划。",
        }
        return {
            "ok": True,
            "action": "approve",
            "switch_to_goal": (normalized == "goal"),
            "held": dict(held),
            "card_updates": {"status": "approved", "resolved": time.time()},
            "state": "running",
            "receipt": receipt,
        }
    if normalized in ("reject", "decline", "cancel"):
        receipt = failure("plan_declined", message="用户未批准计划。", executed=False)
        return {
            "ok": True,
            "action": "reject",
            "held": dict(held),
            "card_updates": {"status": "rejected", "resolved": time.time()},
            "state": "running",
            "receipt": receipt,
        }
    return {"ok": False, "receipt": failure("invalid_arguments", field="action", message="未知计划动作。")}


# ------------------------------------------------------------------ 冲突卡
def build_conflict_card(
    call_id: str,
    name: str,
    args: Mapping[str, Any],
    result: Mapping[str, Any],
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    action = str(result.get("conflict_action") or result.get("action") or "ask")
    reason = str(result.get("conflict_reason") or result.get("reason") or "")
    message = str(result.get("message") or "这一步与其他会话有冲突，需要你确认。")
    card_id = make_card_id("conflict")
    if action == "fork_draft":
        context = "独立草稿尚未写入。可等待对方结束后重新检查原工程，也可放弃这次操作。"
        options = [
            {"id": "wait", "label": "等待另一个会话完成",
             "reason": "保留当前基线，原工程变化后需要重新核对。", "recommended": True,
             "enabled": True, "disabled_reason": ""},
            {"id": "decline", "label": "不执行",
             "reason": "保留原工程。", "recommended": False,
             "enabled": True, "disabled_reason": ""},
        ]
    elif action == "pause_ask":
        context = "这一步尚未执行。可以等另一个会话完成，或仍然应用（会改变对方看到的数据），也可以跳过这一步。"
        options = [
            {"id": "wait", "label": "等待另一个会话完成",
             "reason": "等对方结束后再重新判断这一步。", "recommended": True,
             "enabled": True, "disabled_reason": ""},
            {"id": "apply", "label": "仍然应用",
             "reason": "立即应用这组设置，会改变对方看到的数据。", "recommended": False,
             "enabled": True, "disabled_reason": ""},
            {"id": "skip", "label": "跳过这一步",
             "reason": "不执行这一步，继续其余步骤。", "recommended": False,
             "enabled": True, "disabled_reason": ""},
        ]
    elif reason == "plugin_trial_conflict":
        context = "替换会结束另一会话正在使用的试用版本。只有明确同意后才会尝试替换。"
        options = [
            {"id": "apply", "label": "同意替换试用版本",
             "reason": "核对内容和试用权限后替换当前版本。", "recommended": False,
             "enabled": True, "disabled_reason": ""},
            {"id": "decline", "label": "保留当前版本",
             "reason": "放弃本次切换。", "recommended": True,
             "enabled": True, "disabled_reason": ""},
        ]
    else:
        context = "这一步尚未执行。请确认是否继续；拒绝时不会执行、覆盖或替换任何内容。"
        options = [
            {"id": "apply", "label": "继续",
             "reason": "按这次请求继续执行。", "recommended": False,
             "enabled": True, "disabled_reason": ""},
            {"id": "decline", "label": "不执行",
             "reason": "拒绝这一步，不覆盖、不替换任何内容。", "recommended": True,
             "enabled": True, "disabled_reason": ""},
        ]
    card = {
        "kind": "choice",
        "card_id": card_id,
        "status": "open",
        "prompt": message,
        "context": context,
        "options": options,
        "allow_text": False,
        "family": "conflict",
        "conflict_action": action,
    }
    hold = {
        "card_id": card_id,
        "call_id": call_id,
        "name": name,
        "args": dict(args or {}),
        "action": action,
        "reason": reason,
        "message": message,
        "status": "open",
    }
    return card, hold


def conflict_option_from_text(text: Any, action: Any) -> str:
    value = phrase(text)
    if value in NEGATIVE | {"skip", "skip this step", "cancel", "überspringen", "abbrechen", "nicht ausführen"}:
        return "skip" if action == "pause_ask" else "decline"
    if action in ("pause_ask", "fork_draft") and value in {
            "wait", "wait for the other session", "warten", "auf die andere sitzung warten"}:
        return "wait"
    # A short affirmative must never grant a live replacement or elevated permission.
    if action != "fork_draft" and value in {
            "apply anyway", "replace the trial version", "trotzdem anwenden", "testversion ersetzen"}:
        return "apply"
    compact = str(text or "").strip().replace(" ", "").replace("　", "").rstrip("。！!")
    if not compact:
        return ""
    if any(word in compact for word in ("拒绝", "不执行", "取消", "算了", "不要", "不同意",
                                        "跳过", "放弃", "不继续", "略过", "不用了", "保留当前版本")):
        return "skip" if action == "pause_ask" else "decline"
    if action in ("pause_ask", "fork_draft") and compact in _WAIT_ALIASES | {
            "等待另一个会话", "等它结束", "等一会儿"}:
        return "wait"
    # A question or an instruction mentioning "继续" is not consent to replace a live object.
    if action != "fork_draft" and compact in {
            "仍然应用", "继续应用", "还是应用", "照样应用", "同意替换试用版本", "确认替换试用版本"}:
        return "apply"
    return ""


def decide_conflict_resolution(
    hold: Optional[Mapping[str, Any]],
    card_id: str,
    option: Any,
    *,
    text: str = "",
) -> Dict[str, Any]:
    if not isinstance(hold, Mapping):
        return {"ok": False, "error_code": "not_found", "message": "冲突卡不存在或已处理。"}
    if hold.get("status") != "open":
        return {"ok": False, "error_code": "not_found", "message": "冲突卡不存在或已处理。"}
    if str(hold.get("card_id") or "") != str(card_id):
        return {"ok": False, "error_code": "not_found", "message": "冲突卡不存在或已处理。"}
    action = str(hold.get("action") or "ask")
    raw = str(option or "").strip()
    if action == "fork_draft":
        choice = conflict_option_from_text(raw or text, action)
        if raw in _DECLINE_ALIASES or raw in _SKIP_ALIASES:
            choice = "decline"
    elif action == "pause_ask":
        if raw in _WAIT_ALIASES:
            choice = "wait"
        elif raw in _APPLY_ALIASES:
            choice = "apply"
        elif raw in _SKIP_ALIASES or raw in _DECLINE_ALIASES:
            choice = "skip"
        else:
            choice = conflict_option_from_text(raw or text, action)
    else:
        if raw in _APPLY_ALIASES:
            choice = "apply"
        elif raw in _DECLINE_ALIASES or raw in _SKIP_ALIASES:
            choice = "decline"
        else:
            choice = conflict_option_from_text(raw or text, action)
    if choice not in ("wait", "apply", "skip", "decline"):
        return {
            "ok": False,
            "error_code": "invalid_arguments",
            "message": "请选择一个有效选项。",
            "notice": ("请选择一个有效选项。", "invalid_answer"),
        }
    call = {
        "call_id": hold.get("call_id"),
        "name": hold.get("name"),
        "args": dict(hold.get("args") or {}),
    }
    card_updates = {
        "status": "resolved",
        "choice": {"option": choice, "text": str(text or "")[:200]},
    }
    receipt: Optional[Dict[str, Any]] = None
    if choice == "skip":
        receipt = failure(
            "skipped",
            executed=False,
            message="已跳过这一步，其他步骤继续。",
            next_step="已跳过这一步。",
            next_action="这一步已跳过；请继续剩余步骤，不要重复这一步。",
        )
    elif choice == "decline":
        receipt = failure(
            "declined",
            executed=False,
            message=str(hold.get("message") or "已拒绝这一步，不会执行。"),
            next_action="用户拒绝执行这一步；不要覆盖、替换或重复该操作，请说明并继续可做的部分。",
        )
    return {
        "ok": True,
        "choice": choice,
        "call": call,
        "card_updates": card_updates,
        "receipt": receipt,
    }


# ------------------------------------------------------------------ 插件卡
def plugin_install_info(card: Mapping[str, Any]) -> Dict[str, Any]:
    project = card.get("project") if isinstance(card.get("project"), Mapping) else {}
    complete = bool(project.get("complete"))
    installed = str(card.get("installed_version") or "").strip()
    version = str(project.get("version") or card.get("version") or "").strip()
    digest = str(project.get("digest") or "").strip()
    installed_digest = str(card.get("installed_digest") or "").strip()
    changed = installed != version or bool(installed_digest and installed_digest != digest)
    can_install = bool(complete and not installed)
    can_update = bool(complete and installed and changed)
    return {
        "complete": complete,
        "installed_version": installed,
        "version": version,
        "digest": digest,
        "can_install": can_install,
        "can_update": can_update,
        "trial_loaded": bool(card.get("trial_loaded")),
    }


def select_pending_install_card(
    cards: Mapping[str, Dict[str, Any]],
    card_order: Sequence[str],
) -> Optional[Dict[str, Any]]:
    preferred_requested: Optional[Dict[str, Any]] = None
    preferred_trial: Optional[Dict[str, Any]] = None
    preferred_any: Optional[Dict[str, Any]] = None
    for card_id in reversed(card_order):
        card = cards.get(card_id)
        if not card or card.get("kind") != "plugin":
            continue
        info = plugin_install_info(card)
        if not (info["can_install"] or info["can_update"]):
            continue
        if card.get("install_dismissed") and str(card.get("dismissed_digest") or "") == info["digest"]:
            continue
        if card.get("install_requested") and preferred_requested is None:
            preferred_requested = card
        elif info["trial_loaded"] and preferred_trial is None:
            preferred_trial = card
        elif preferred_any is None:
            preferred_any = card
    return preferred_requested or preferred_trial or preferred_any


def dismiss_plugin_install_updates(card: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    if not card or card.get("kind") != "plugin":
        return None
    digest = plugin_install_info(card)["digest"]
    return {
        "install_dismissed": True,
        "install_requested": False,
        "dismissed_digest": digest,
    }


def project_result_updates(
    card: Optional[Mapping[str, Any]],
    *,
    trial_loaded: bool,
    installed_version: str = "",
) -> Optional[Dict[str, Any]]:
    if not card or card.get("kind") != "plugin":
        return None
    state: Dict[str, Any] = {"trial_loaded": bool(trial_loaded)}
    if installed_version:
        state["installed_version"] = installed_version
        state["installed_digest"] = (card.get("project") or {}).get("digest")
        state["install_requested"] = False
        state["install_dismissed"] = False
        state["dismissed_digest"] = ""
    return state


def evaluate_install_project_request(
    args: Mapping[str, Any],
    *,
    summary: Optional[Mapping[str, Any]],
    installed_version: str,
    trial_loaded: bool,
    existing_card: Optional[Mapping[str, Any]],
    report: Any,
    name: str = "request_install_project",
) -> Dict[str, Any]:
    project_id = str((args or {}).get("project_id") or "").strip()
    reason = str((args or {}).get("reason") or "").strip()
    if not isinstance(summary, Mapping) or not summary.get("complete"):
        return {
            "ok": False,
            "receipt": failure("incomplete_project", message="工程尚未包含完整清单或入口，请先补齐后再请求安装。"),
        }
    installed_ver = str(installed_version or "").strip()
    installed_digest = str((existing_card or {}).get("installed_digest") or "")
    version = str(summary.get("version") or "").strip()
    digest = str(summary.get("digest") or "").strip()
    selftest_status = "not_run"
    selftest_warning = ""
    if report is not None:
        report_digest = str(getattr(report, "content_sha256", "") or "").strip()
        details = dict(getattr(report, "details", {}) or {})
        if digest and report_digest and report_digest != digest:
            selftest_status = "stale"
            selftest_warning = "工程内容在最近一次自测后已修改，建议重新运行自测后再安装。"
        elif not getattr(report, "static_check_passed", True) or (
            details.get("numeric_state") == "failed"
            or details.get("interaction_state") == "failed"
            or details.get("smoke_state") == "failed"
        ):
            reason_text = (
                str(details.get("static_error") or "")
                or str(details.get("smoke_error") or "")
                or str(details.get("interaction_error") or "")
                or str(details.get("numeric_error") or "")
                or "自测未通过"
            )
            return {
                "ok": False,
                "receipt": failure(
                    "selftest_failed",
                    message=f"插件工程当前版本的离屏自测/冒烟未通过，已拦截安装请求：{reason_text}",
                ),
            }
        elif getattr(report, "passed", False) or details.get("smoke_state") == "passed":
            selftest_status = "passed"
        else:
            selftest_status = "not_run"
            selftest_warning = "尚未完成当前版本的离屏自测/冒烟测试，建议先自测确认不会影响主程序启动。"
    else:
        selftest_warning = "尚未完成当前版本的离屏自测/冒烟测试，建议先自测确认不会影响主程序启动。"
    changed = installed_ver != version or bool(installed_digest and installed_digest != digest)
    if installed_ver and not changed:
        return {
            "ok": True,
            "action": "already_installed",
            "receipt": {
                "ok": True,
                "project_id": project_id,
                "installed": True,
                "already_installed": True,
                "installed_version": installed_ver,
                "trial_loaded": bool(trial_loaded),
                "selftest_status": selftest_status,
                "message": f"插件「{project_id}」v{installed_ver} 已安装且内容未变更，无需重复安装。",
            },
        }
    payload = {
        "project_id": project_id,
        "project": dict(summary),
        "trial_loaded": bool(trial_loaded),
        "installed_version": installed_ver,
        "install_requested": True,
        "install_dismissed": False,
        "dismissed_digest": "",
        "install_reason": reason,
        "selftest_status": selftest_status,
        "selftest_warning": selftest_warning,
        "last_action": name,
        "status": "open",
    }
    action_label = "更新安装" if installed_ver else "安装"
    message = f"已在对话最底部与输入框上方显示「{action_label}」按钮，等待用户点击确认。"
    if selftest_warning:
        message += f" 注意：{selftest_warning}"
    return {
        "ok": True,
        "action": "request_click",
        "pause_after_batch": True,
        "payload": payload,
        "receipt_base": {
            "ok": True,
            "project_id": project_id,
            "installed": False,
            "awaiting_user_click": True,
            "installed_version": installed_ver,
            "trial_loaded": bool(trial_loaded),
            "selftest_status": selftest_status,
            "selftest_warning": selftest_warning,
            "message": message,
        },
    }


def decide_plugin_action(card: Optional[Mapping[str, Any]], action: str) -> Dict[str, Any]:
    if card is None or card.get("kind") != "plugin":
        return {"ok": False, "receipt": failure("not_found", message="插件卡不存在。")}
    project_id = str(card.get("project_id") or "")
    normalized = str(action or "").strip().lower()
    tool_name = PLUGIN_CARD_ACTIONS.get(normalized)
    if tool_name is None:
        return {
            "ok": False,
            "receipt": failure(
                "not_authorized",
                message="安装、导出等边界动作只能由用户在界面上显式操作，模型/卡片不提供该入口。",
                requires_ui_confirm=True,
            ),
        }
    args: Dict[str, Any] = {"project_id": project_id}
    if tool_name in ("load_project", "reload_project"):
        digest = str((card.get("project") or {}).get("digest") or (card.get("project") or {}).get("content_sha256") or "")
        if digest:
            args["confirmed_content_sha256"] = digest
    return {
        "ok": True,
        "tool_name": tool_name,
        "args": args,
    }


# ------------------------------------------------------------------ Skill 卡
def build_skill_card(args: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "kind": "skill",
        "card_id": make_card_id("skill"),
        "source_message_id": str(args.get("source_message_id") or ""),
        "name": str(args.get("name") or ""),
        "summary": str(args.get("summary") or ""),
        "body": str(args.get("body") or ""),
        "status": "open",
        "editable": True,
    }


def decide_skill_action(
    card: Optional[Mapping[str, Any]],
    action: str,
    edits: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    if card is None or card.get("kind") != "skill":
        return {"ok": False, "receipt": failure("not_found", message="Skill 预览卡不存在。")}
    normalized = str(action or "").strip().lower()
    if normalized == "cancel":
        return {
            "ok": True,
            "action": "cancel",
            "card_updates": {"status": "cancelled", "resolved": time.time()},
            "receipt": {"ok": True, "cancelled": True},
        }
    ed = dict(edits or {})
    name = str(ed.get("name") or card.get("name") or "").strip()
    summary = str(ed.get("summary") or card.get("summary") or "").strip()
    body = str(ed.get("body") or card.get("body") or "").strip()
    if normalized == "replace":
        skill_id = str(ed.get("skill_id") or card.get("skill_id") or "").strip()
        if not skill_id:
            return {"ok": False, "receipt": failure("invalid_arguments", field="skill_id", message="替换需要指定 Skill。")}
        return {
            "ok": True,
            "action": "replace",
            "skill_id": skill_id,
            "name": name,
            "summary": summary,
            "body": body,
        }
    return {
        "ok": True,
        "action": "save",
        "name": name,
        "summary": summary,
        "body": body,
    }


# ------------------------------------------------------------------ 恢复选择卡
def build_restore_choice_card(
    diffs: Sequence[str],
    summary: Any,
    *,
    card_id: Optional[str] = None,
) -> Dict[str, Any]:
    return {
        "kind": "choice",
        "card_id": card_id or ("restore-" + uuid.uuid4().hex[:8]),
        "status": "open",
        "prompt": "继续任务前需要核对差异",
        "context": "；".join(list(diffs)[:10]),
        "options": [
            {"id": "rebind", "label": "重新选择数据源或导出目录",
             "reason": "重新取得授权后再次核对，不沿用旧授权。",
             "recommended": True, "enabled": True, "disabled_reason": ""},
            {"id": "redo_missing", "label": "只重做缺失或变化的部分",
             "reason": "保留仍然有效的产物，只重做有差异的部分。",
             "recommended": False, "enabled": True, "disabled_reason": ""},
            {"id": "end", "label": "结束任务", "reason": "结束这个未完成任务，保留已有产物。",
             "recommended": False, "enabled": True, "disabled_reason": ""},
        ],
        "allow_text": True,
        "verify_summary": summary,
    }


def decide_restore_choice(option: str) -> str:
    normalized = str(option or "").strip()
    if normalized in ("end", "结束任务", "结束"):
        return "end"
    if normalized in ("redo_missing", "只重做缺失或变化的部分"):
        return "redo_missing"
    if normalized in ("rebind", "重新选择数据源或导出目录"):
        return "rebind"
    return ""


# ------------------------------------------------------------------ 前置条件卡
def build_precondition_card(
    call_id: str,
    name: str,
    args: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    task_id: str = "",
    scope_version: int = 1,
    approved_once: bool = False,
) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Build a host-controlled precondition card (e.g. export directory selection).

    Never exposes raw host filesystem paths in the card payload or receipts.
    """
    precondition = str(result.get("precondition") or "export_directory")
    target_label = str(result.get("target_title") or result.get("target_name") or args.get("page_id") or "结果")
    filename = str(result.get("filename") or args.get("filename") or "文件")
    card_id = make_card_id("precond")
    if precondition == "export_directory":
        title = "请选择导出目录"
        body = f"要把「{target_label}」保存为「{filename}」，还需要选择写入位置。文件尚未写出。"
        select_label = "选择目录…"
        skip_label = "跳过本次导出"
    else:
        title = "需要补齐执行条件"
        body = str(result.get("message") or "当前步骤尚未执行，请补齐所需条件后再继续。")
        select_label = "选择…"
        skip_label = "跳过本次操作"
    card = {
        "kind": "choice",
        "card_id": card_id,
        "status": "open",
        "family": "precondition",
        "precondition": precondition,
        "title": title,
        "prompt": title,
        "context": body,
        "error_message": "",
        "options": [
            {"id": "select", "label": select_label, "reason": "由你选择本机目录后自动继续原调用。",
             "recommended": True, "enabled": True, "disabled_reason": ""},
            {"id": "skip", "label": skip_label, "reason": "仅取消这一步，保留已完成结果。",
             "recommended": False, "enabled": True, "disabled_reason": ""},
        ],
        "allow_text": False,
        "tool": str(name),
        "filename": filename,
        "target_label": target_label,
        "task_id": str(task_id or ""),
        "scope_version": int(scope_version or 1),
    }
    hold = {
        "card_id": card_id,
        "call_id": call_id,
        "name": str(name),
        "args": dict(args or {}),
        "precondition": precondition,
        "task_id": str(task_id or ""),
        "scope_version": int(scope_version or 1),
        "approved_once": bool(approved_once),
        "status": "open",
    }
    return card, hold


def decide_precondition_action(
    hold: Optional[Mapping[str, Any]],
    card: Optional[Mapping[str, Any]],
    card_id: str,
    action: str,
    *,
    config_valid: bool = True,
    path_valid: Optional[bool] = None,
    path_error: str = "",
) -> Dict[str, Any]:
    """Decide precondition card transition without executing any side effects."""
    if not isinstance(hold, Mapping) or str(hold.get("card_id") or "") != str(card_id):
        return {"ok": False, "receipt": failure("not_found", message="前置条件卡不存在或已处理。")}
    if hold.get("status") != "open" or (isinstance(card, Mapping) and card.get("status") != "open"):
        return {"ok": False, "receipt": failure("not_found", message="前置条件卡已处理。")}
    norm = str(action or "").strip().lower()
    if norm in ("skip", "cancel", "decline", "跳过", "取消"):
        precondition = str(hold.get("precondition") or "export_directory")
        skip_msg = (
            "已取消本次导出，文件未写出，已有结果已保留。"
            if precondition == "export_directory"
            else "已取消本次操作，未执行，已有结果已保留。"
        )
        return {
            "ok": True,
            "action": "skip",
            "hold": dict(hold),
            "card_updates": {
                "status": "resolved",
                "error_message": "",
                "choice": {"option": "skip", "text": skip_msg},
            },
            "receipt": failure(
                "skipped",
                reason="cancelled_by_user",
                executed=False,
                precondition=precondition,
                message=skip_msg,
                next_action="该步骤已由用户取消，请不要自动再次发起；保留已有结果并继续其余独立工作。",
            ),
            "notice": (skip_msg, "precondition_skipped"),
        }
    if norm in ("select", "choose", "apply", "选择"):
        if not config_valid:
            return {
                "ok": False,
                "action": "revoke",
                "card_updates": {"status": "cancelled", "resolved": time.time()},
                "receipt": failure("revoked", message="模型服务或配置已变更，原等待卡片已失效。", executed=False),
            }
        if path_valid is False:
            err = str(path_error or "所选目录不存在或不可写，请重新选择。")[:240]
            return {
                "ok": False,
                "action": "retry",
                "card_updates": {"error_message": err},
                "receipt": failure("invalid_directory", executed=False, message=err),
            }
        return {
            "ok": True,
            "action": "resume",
            "hold": dict(hold),
            "card_updates": {
                "status": "resolved",
                "error_message": "",
                "choice": {"option": "select", "text": "已选择有效目录，继续原操作。"},
            },
        }
    return {"ok": False, "receipt": failure("invalid_arguments", field="action", message="未知操作。")}


__all__ = [
    "PLUGIN_CARD_ACTIONS",
    "PLUGIN_CARD_TRIGGER_TOOLS",
    "build_conflict_card",
    "build_permission_card",
    "build_plan_card",
    "build_precondition_card",
    "build_question_card",
    "build_restore_choice_card",
    "build_skill_card",
    "conflict_option_from_text",
    "decide_answer_question",
    "decide_approve_permission",
    "decide_conflict_resolution",
    "decide_decline_permission",
    "decide_decline_question",
    "decide_plan_action",
    "decide_plugin_action",
    "decide_precondition_action",
    "decide_restore_choice",
    "decide_skill_action",
    "dismiss_plugin_install_updates",
    "evaluate_install_project_request",
    "make_card_id",
    "plugin_install_info",
    "project_result_updates",
    "select_pending_install_card",
    "update_card_order",
]
