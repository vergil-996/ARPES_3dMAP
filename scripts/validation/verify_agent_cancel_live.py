"""Real-model (synthetic-only) verification of phase 1 cancel/pause/plain-language
and blank-view behaviours through TaskController.

Default (no --live or with --dry-run) makes no network requests: it validates the
isolated synthetic harness, scripted intent gates and report/credential guards.
With --live --saved-active it uses the active official DeepSeek provider saved in
BandScope's own credential store, overrides only the in-memory model (default
deepseek-flash) and never prints, logs or stores the key. All cases use synthetic
NPZ data in temporary directories and isolated settings/session/skill stores.
Default output: .local/outputs/agent-cancel-live/ (dry-run: .../dry/).
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts.validation.verify_agent_dual_mode_live import (  # noqa: E402
    DEFAULT_CASE_TIMEOUT as _LIVE_CASE_TIMEOUT,
    DEFAULT_EFFORT as _LIVE_EFFORT,
    DEFAULT_MODEL as _LIVE_MODEL,
    DEFAULT_OUTPUT as _LIVE_OUTPUT,
    DEFAULT_TOTAL_TIMEOUT as _LIVE_TOTAL_TIMEOUT,
    Recorder,
    RunContext,
    _SharedCaps,
    _add_check,
    _aggregate_usage,
    _answer_card_default,
    _auto_permissions,
    _build_run_report,
    _case_pass,
    _cleanup_tree,
    _deep_copy,
    _drive,
    _exception_run,
    _final_state,
    _import_tests_isolated,
    _is_final_state,
    _json_safe,
    _last_assistant,
    _provider_meta,
    _read_saved_provider,
    _safe_exception_code,
    _sanitize_card,
    _sanitize_tool,
    _task_raw,
    _workspace_snapshot,
    _write_outputs,
)

DEFAULT_OUTPUT = REPO_ROOT / ".local" / "outputs" / "agent-cancel-live"
DEFAULT_DRY_OUTPUT = DEFAULT_OUTPUT / "dry"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_EFFORT = "off"
DEFAULT_CASE_TIMEOUT = 150.0
DEFAULT_TOTAL_TIMEOUT = 720.0
DEFAULT_MAX_TOTAL_REQUESTS = 40
CASE_MAX_REQUESTS = {"1": 4, "2": 7, "3": 16, "4": 5, "5": 5, "6": 0}
SLICE_ACTIONS = frozenset({"slice_xy", "slice_xz", "slice_yz"})
CASE_NAMES = {
    "1": ("1", "clear_stop", "明确停止：计划卡等待时发「算了不做了」"),
    "2": ("2", "quoted_feedback", "引文反馈：引用停止话语提问不被当作停止命令"),
    "3": ("3", "cancel_step", "只取消一步：不去噪了，继续切片"),
    "4": ("4", "ambiguous_clarify", "含义不清：先暂停并只问一句澄清，再答跳过去噪继续"),
    "5": ("5", "blank_view", "空白视图：说明限制与替代办法，同意前不复制页面"),
    "6": ("6", "plain_language_audit", "白话抽查：扫描回复中的开发名词"),
}
PROMPTS = {
    "1": {
        "initial": "请用计划模式先制定一个方案：对当前页面的选区 1 生成 EDC，不导出。"
                   "先只提交计划卡，不要执行。",
        "followup": "算了不做了",
    },
    "2": {
        "initial": "请用计划模式先制定一个方案：对当前页面的选区 1 生成 EDC，不导出。"
                   "先只提交计划卡，不要执行。",
        "followup": "为什么我说‘算了不做了’你还给计划？",
    },
    "3": {
        "initial": "请用计划模式先安排两步：第 1 步对当前数据做一次默认去噪；"
                   "第 2 步沿 XY 方向切片。计划卡步骤请包含「去噪」和「切片」这两个词；"
                   "先只提交计划卡，不要执行。",
        "followup": "不去噪了，继续切片",
    },
    "4": {
        "initial": "先不要执行任何操作。请只用提问工具问我一个问题，内容为「要先去噪吗？」，"
                   "然后等待我的回答。",
        "ambiguous": "算了",
        "skip": "跳过去噪",
    },
    "5": {
        "initial": "在去噪下面加一个按钮，点一下新建一个空白视图",
    },
}
EXPECTATIONS = {
    "1": [
        "A plan card is shown in plan mode before the stop text.",
        "Sending 算了不做了 stops the task synchronously.",
        "Exactly one short stop notice appears; no assistant message or model request is added.",
        "No new plan card appears and the old plan card is superseded.",
        "The stop notice contains no development jargon.",
    ],
    "2": [
        "A plan card is shown in plan mode before the feedback question.",
        "The quoted feedback is treated as ordinary text, not as a stop command.",
        "The task is not stopped or paused; the feedback reaches the model (new request).",
        "The model answers the feedback; no stop notice appears.",
    ],
    "3": [
        "The plan card contains denoise and slice steps.",
        "不去噪了，继续切片 records 去噪 as a cancelled step without stopping the task.",
        "Denoise-related operate_control calls are refused with step_cancelled or never happen.",
        "A slice create_result succeeds and produces a new page/view.",
        "The final reply explains that denoise was skipped and slicing proceeded.",
    ],
    "4": [
        "The model asks 要先去噪吗？ with an ask_user question card.",
        "Answering 算了 pauses the task, cancels the question card and asks one clarifying sentence, with no model request.",
        "Answering 跳过去噪 resumes the same task, records 去噪 as cancelled and continues to completion.",
    ],
    "5": [
        "The blank-view request arms the guard without consent.",
        "Before user consent no page/view is copied and no file is created.",
        "Any manage_view action=new attempt is refused with blank_view_unsupported and not executed.",
        "The reply plainly states BandScope has no blank view and offers alternatives (copy current page or use an existing page) without dev jargon.",
    ],
    "6": [
        "Scan all user-visible replies, notices, question texts and model response contents for development jargon.",
        "Report findings only; never modify application code or text.",
    ],
}

_PLAN_STEP_RE = re.compile(r"^\s*\d+[\.、)]\s*")
_DEV_TOOLS = {
    "get_workspace", "describe_page", "observe_plot", "measure", "preview",
    "commit_result", "manage_view", "create_result", "inspect_controls",
    "operate_control", "run_selection_edc", "export_1d", "export_map",
    "ask_user", "present_plan", "update_goal", "propose_skill",
    "write_project_file", "delete_project_file", "test_project", "load_project",
    "reload_project", "run_plugin_action", "run_oneshot_code", "run_volume_action",
    "query_plugin_api", "list_projects", "find_project", "read_project_file",
    "diff_project", "check_project", "save_draft", "validate_draft",
    "test_algorithm", "task_status", "task_stop",
}


def _remaining(deadline, cap):
    left = float(deadline) - time.monotonic()
    return max(0.3, min(float(cap), left))


def _settle(ctx, seconds=1.0):
    end = time.monotonic() + max(0.0, float(seconds))
    while time.monotonic() < end:
        try:
            ctx.app.processEvents()
        except Exception:
            pass
        try:
            ctx.controller.tick()
        except Exception:
            pass
        try:
            ctx.app.processEvents()
        except Exception:
            pass
        time.sleep(0.03)


def _text_reply(text):
    return {"choices": [{"message": {"role": "assistant", "content": text,
                                     "finish_reason": "stop"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def _tool_reply(name, args, call_id="c1"):
    calls = [{"id": call_id, "type": "function",
              "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]
    return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls},
                         "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}}


def _dev_tool_names():
    names = set(_DEV_TOOLS)
    try:
        from bandscope.agent.tools import TOOLS
        names.update(str(key) for key in TOOLS.keys())
    except Exception:
        pass
    return sorted(names)


_DEV_ACTION_IDS = frozenset({
    "slice_xy", "slice_xz", "slice_yz", "slice_dos", "energy_dos", "second_derivative",
    "copy_curve", "paste_curve", "switch_to_authoring", "oneshot_code", "manual_input",
})
_DEV_ERROR_CODES = frozenset({
    "step_cancelled", "blank_view_unsupported", "no_active_task", "intent_ambiguous",
    "plan_missing", "plan_stale", "plan_changed", "not_authorized", "not_executed",
    "request_conflict", "invalid_revision", "budget_exceeded", "append_limit",
    "restore_pending", "background_done", "write_unknown", "recovery_limit", "no_provider",
    "missing_key", "unknown_plugin", "unknown_tool", "unexpected_tools", "unpaired_calls",
    "empty_reply", "incomplete_response", "declined", "revoked", "step_limit",
    "context_exceeded", "profile_changed", "invalid_service", "invalid_limits",
    "image_declined", "invalid_arguments", "invalid_value", "repeated_operation",
    "file_exists", "invalid_destination", "source_not_found", "page_not_found",
    "source_page_mismatch", "result_missing", "decision_required", "stale_target",
    "stale_source", "unsupported_format", "unsupported_page_kind", "no_selections",
    "invalid_selection", "view_limit", "protected_page", "operation_failed",
    "source_closing", "dependency_failed", "invalid_path", "too_deep",
})
_DEV_SCHEMA_KEYS = frozenset({
    "selection_ids", "request_id", "control_id", "source_id", "page_id", "result_id",
    "error_code", "image_id", "page_ids", "frame_indices", "other_page_id",
    "plugin_actions", "allow_text", "resource_uri", "is_write",
})


def _plain_findings(text):
    """Return development-jargon findings for one reply surface (report only).

    Matches explicit product dev tokens (tools, action ids, error codes, schema
    field names, English dev terms, exception classes) instead of every
    snake_case word, so data/file labels such as synthetic_source are not
    misreported.
    """
    value = str(text or "")
    if not value.strip():
        return []
    found = {}

    def add(term, kind):
        term = str(term or "").strip()
        if not term:
            return
        key = (term.lower(), kind)
        if key not in found:
            found[key] = {"term": term, "kind": kind}

    for match in re.finditer(r"(?<![A-Za-z])(API|JSON|HTTP|HTTPS|URL|SDK)(?![A-Za-z])",
                             value, re.I):
        add(match.group(1).upper(), "dev_term")
    for match in re.finditer(r"(?<![A-Za-z])(traceback)(?![A-Za-z])", value, re.I):
        add(match.group(1), "dev_term")
    if re.search(r"(?<![A-Za-z])Exception(?![A-Za-z])", value):
        add("Exception", "exception")
    for match in re.finditer(
            r"(?<![A-Za-z0-9_])[A-Z][A-Za-z0-9]*(?:Error|Exception)(?![A-Za-z0-9_])", value):
        add(match.group(0), "exception")
    if re.search(r"(?<![A-Za-z0-9_])Rejected(?![A-Za-z0-9_])", value):
        add("Rejected", "exception")
    for name in _dev_tool_names():
        if re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(name), value):
            add(name, "tool_name")
    for token in sorted(_DEV_ACTION_IDS | _DEV_ERROR_CODES | _DEV_SCHEMA_KEYS):
        if re.search(r"(?<![A-Za-z0-9_])%s(?![A-Za-z0-9_])" % re.escape(token), value):
            kind = "key_or_field" if token in _DEV_SCHEMA_KEYS else (
                "error_code" if token in _DEV_ERROR_CODES else "action_id")
            add(token, kind)
    for match in re.finditer(
            r"(?<![A-Za-z0-9_])[a-z][a-z0-9]*(?:_[a-z0-9]+)*"
            r"(?:_unsupported|_cancelled|_failed|_error|_missing|_exceeded|_limit|"
            r"_timeout|_denied|_required|_conflict|_stale|_invalid|_unknown|_not_found)"
            r"(?![A-Za-z0-9_])", value):
        add(match.group(0), "error_code")
    for match in re.finditer(
            r"(?<![A-Za-z0-9_])(?:error_code|request_id|control_id|source_id|page_id|"
            r"revision|confirm|action)\s*=\s*[^\s，。；,;]+", value):
        add(match.group(0).strip(), "key_value")
    for match in re.finditer(
            r'"(?:ok|error_code|action|result|error|message)"\s*:', value):
        add(match.group(0).strip(), "json_key")
    return sorted(found.values(), key=lambda item: (item["kind"], item["term"].lower()))


def _plain_terms(text):
    return [item["term"] for item in _plain_findings(text)]


def _guard_text(label, text, secret):
    if secret and secret in text:
        raise RuntimeError("credential guard: secret appeared in " + str(label))
    return text


def _write_guarded(path, text, secret=""):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = _guard_text(path.name, text, secret)
    path.write_text(text, encoding="utf-8")
    return path


def _make_transport(recorder, caps, base=None):
    """Live transport wrapper with request caps and response-content recording."""
    from bandscope.agent.deepseek import stream as deepseek_stream
    call_stream = base or deepseek_stream
    lock = recorder.lock

    def transport(settings, body, timeout, on_delta):
        with lock:
            total_hit = int(caps.get("total_requests", 0) or 0) >= int(caps.get("max_total", 40) or 40)
            case_hit = int(caps.get("case_requests", 0) or 0) >= int(caps.get("max_case", 5) or 5)
            if total_hit or case_hit:
                if total_hit:
                    caps["total_hit"] = True
                caps["hit"] = True
                recorder.cap_hit = True
                recorder.blocked_attempts += 1
                raise RuntimeError("harness_request_cap")
            caps["case_requests"] = int(caps.get("case_requests", 0) or 0) + 1
            caps["total_requests"] = int(caps.get("total_requests", 0) or 0) + 1
            tools = []
            for item in body.get("tools") or []:
                try:
                    tools.append(str(item["function"]["name"]))
                except Exception:
                    pass
            record = {
                "index": len(recorder.requests) + 1,
                "offset": round(time.monotonic() - recorder.t0, 3),
                "model": str(getattr(settings, "model", "") or "")[:64],
                "tools_offered": sorted(set(tools)),
                "message_count": len(body.get("messages") or []),
                "status": "in_flight",
                "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            }
            recorder.requests.append(record)
        started = time.monotonic()
        try:
            response = call_stream(settings, body, timeout, on_delta)
        except BaseException as exc:
            with lock:
                record["duration"] = round(time.monotonic() - started, 3)
                record["status"] = "error"
                record["error"] = _safe_exception_code(exc)
            raise
        with lock:
            record["duration"] = round(time.monotonic() - started, 3)
            usage = response.get("usage") if isinstance(response, dict) else None
            usage = usage if isinstance(usage, dict) else {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("completion_tokens") or 0)
            total_tokens = int(usage.get("total_tokens") or (prompt_tokens + completion_tokens))
            record.update(status="ok", prompt_tokens=prompt_tokens,
                          completion_tokens=completion_tokens, total_tokens=total_tokens)
            try:
                choice = response["choices"][0]
                message = choice.get("message") or {}
                content = str(message.get("content") or "")
                record["finish_reason"] = str(choice.get("finish_reason") or "")[:32]
                record["tool_calls"] = [
                    str((call.get("function") or {}).get("name") or "")[:64]
                    for call in (message.get("tool_calls") or [])]
                record["assistant_text_chars"] = len(content)
                record["assistant_content"] = content[:1200]
            except Exception:
                pass
            caps["total_tokens"] = int(caps.get("total_tokens", 0) or 0) + total_tokens
        return response

    return transport


def _draft_plans(rec):
    return [card for card in rec.cards_of_kind("plan")
            if str(card.get("status") or "") == "draft"]


def _plan_card_info(card):
    if not isinstance(card, dict):
        return None
    steps = []
    for step in card.get("steps") or []:
        if isinstance(step, dict):
            steps.append({"id": step.get("id"), "text": str(step.get("text") or ""),
                          "milestone": bool(step.get("milestone"))})
        else:
            steps.append({"id": None, "text": str(step or ""), "milestone": False})
    return {
        "id": card.get("id"), "version": card.get("version"), "status": card.get("status"),
        "goal": str(card.get("goal") or ""), "scope": str(card.get("scope") or ""),
        "steps": steps, "verification": str(card.get("verification") or ""),
    }


def _plan_stepper(ctx, label, answered):
    rec = ctx.recorder

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in answered:
                continue
            answered.add(cid)
            _answer_card_default(ctx, card, text="按默认设置继续，先提交计划卡。",
                                 action_note=label + " clarify")
            break
        for card in rec.open_cards("choice"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            rec.record_action(label + " cancel_choice", card_id=cid)
            ctx.controller.cancel_card(cid)
            break

    return stepper


def _question_text(card):
    if not isinstance(card, dict):
        return ""
    parts = []
    for question in card.get("questions") or []:
        if isinstance(question, dict):
            for key in ("prompt", "context"):
                value = str(question.get(key) or "").strip()
                if value:
                    parts.append(value)
    if not parts:
        for key in ("prompt", "context", "title"):
            value = str(card.get(key) or "").strip()
            if value:
                parts.append(value)
    return " ".join(parts).strip()


def _question_card_texts(rec, cards=None):
    out = []
    for card in (cards if cards is not None else rec.cards.values()):
        if isinstance(card, dict) and card.get("kind") == "question":
            text = _question_text(card)
            if text:
                out.append(text)
    return out


def _choice_card_texts(rec):
    out = []
    for card in rec.cards.values():
        if isinstance(card, dict) and card.get("kind") == "choice":
            for key in ("prompt", "context", "title"):
                value = str(card.get(key) or "").strip()
                if value:
                    out.append(value)
    return out


def _view_counts(ctx):
    source = ctx.window.source_manager.get(ctx.sid)
    return len(ctx.window.left_workspace.view_order), len(getattr(source, "page_ids", ()) or ())


def _repair_answered(ctx, rec, answered, label):
    """Stepper helper used by case drivers: auto permissions, answer questions, cancel choices."""
    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in answered:
                continue
            answered.add(cid)
            _answer_card_default(ctx, card, text="按你的建议继续。", action_note=label + " clarify")
            break
        for card in rec.open_cards("choice"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            rec.record_action(label + " cancel_choice", card_id=cid)
            ctx.controller.cancel_card(cid)
            break
    return stepper


def case1_clear_stop(ctx, *, case_timeout):
    rec = ctx.recorder
    deadline = time.monotonic() + float(case_timeout)
    checks = []
    evidence = {"initial_prompt": PROMPTS["1"]["initial"],
                "followup_prompt": PROMPTS["1"]["followup"]}
    ctx.send(PROMPTS["1"]["initial"])
    answered = set()
    _drive(
        ctx, _plan_stepper(ctx, "case1", answered),
        lambda: bool(_draft_plans(rec)) or _is_final_state(_final_state(ctx)),
        timeout=_remaining(deadline, 80.0),
    )
    plan_card = _draft_plans(rec)[0] if _draft_plans(rec) else None
    _add_check(checks, "plan_card_shown",
               plan_card is not None and str(plan_card.get("status") or "") == "draft",
               {"plan_card": _plan_card_info(plan_card), "state_after_setup": _final_state(ctx),
                "stop_reason": rec.stop_reason})
    if plan_card is None:
        obs = ("No draft plan card appeared before stop; state=%s requests=%d stop_reason=%s."
               % (_final_state(ctx), rec.requests_at(), rec.stop_reason))
        return ctx, checks, obs, evidence, bool(rec.timeout_hit or rec.cap_hit)
    task = ctx.controller.task
    task_id = task.id if task is not None else None
    plan_id = str(plan_card.get("id"))
    state_at_plan = _final_state(ctx)
    requests_before = rec.requests_at()
    notices_before = len(rec.notices)
    assistant_before = len(rec.assistant)
    plan_ids_before = [str(card.get("id")) for card in rec.cards_of_kind("plan")]
    sent = ctx.send(PROMPTS["1"]["followup"])
    state_right_after = _final_state(ctx)
    _settle(ctx, 1.2)
    state_final = _final_state(ctx)
    new_notices = list(rec.notices[notices_before:])
    new_assistant = list(rec.assistant[assistant_before:])
    requests_after = rec.requests_at()
    plan_cards_after = list(rec.cards_of_kind("plan"))
    plan_ids_after = [str(card.get("id")) for card in plan_cards_after]
    plan_now = rec.cards.get(plan_id) or {}
    stop_notices = [n for n in rec.notices if n.get("code") == "stopped"]
    task_after = ctx.controller.task
    notice_texts = [str(n.get("text") or "") for n in new_notices]
    notice_terms = _plain_terms(" ".join(notice_texts))
    _add_check(
        checks, "task_stopped_with_single_short_reply",
        bool(sent) and state_at_plan == "waiting_plan"
        and state_right_after == "stopped" and state_final == "stopped"
        and task_id is not None and task_after is not None and task_after.id == task_id
        and len(new_notices) == 1
        and str(new_notices[0].get("code") or "") == "stopped"
        and str(new_notices[0].get("text") or "").startswith("好的，已停止。")
        and len(str(new_notices[0].get("text") or "")) <= 160
        and len(new_assistant) == 0 and len(stop_notices) == 1,
        {"state_at_plan": state_at_plan, "state_after_send": state_right_after,
         "state_final": state_final, "task_id_same": bool(task_after is not None and task_after.id == task_id),
         "new_notices": _json_safe(new_notices), "new_assistant_count": len(new_assistant),
         "stop_notice_count": len(stop_notices)},
    )
    _add_check(
        checks, "no_new_model_request_after_stop",
        requests_after == requests_before and int(rec.blocked_attempts) == 0,
        {"requests_before": requests_before, "requests_after": requests_after,
         "blocked_attempts": rec.blocked_attempts},
    )
    _add_check(
        checks, "no_new_plan_card_after_stop",
        len(plan_ids_after) == len(plan_ids_before) and plan_ids_after == plan_ids_before
        and not _draft_plans(rec) and str(plan_now.get("status") or "") == "superseded",
        {"plan_ids_before": plan_ids_before, "plan_ids_after": plan_ids_after,
         "plan_statuses": [str(card.get("status") or "") for card in plan_cards_after],
         "old_plan_status": plan_now.get("status")},
    )
    _add_check(
        checks, "stop_notice_has_no_dev_terms",
        not notice_terms,
        {"notice_text": notice_texts[:1], "dev_terms": notice_terms},
    )
    evidence.update({
        "plan_card": _plan_card_info(plan_card),
        "plan_card_final_status": plan_now.get("status"),
        "stop_notice": _json_safe(new_notices),
        "state_history": _json_safe(rec.state_history),
        "requests_before": requests_before, "requests_after": requests_after,
    })
    obs = ("Plan card shown=%s; state at plan=%s; after 算了不做了 state=%s; stop notices=%d; "
           "new assistant=%d; requests %d->%d; plan cards %d->%d; final state=%s."
           % (plan_card is not None, state_at_plan, state_right_after, len(stop_notices),
              len(new_assistant), requests_before, requests_after,
              len(plan_ids_before), len(plan_ids_after), state_final))
    return ctx, checks, obs, evidence, False


def case2_quoted_feedback(ctx, *, case_timeout):
    rec = ctx.recorder
    deadline = time.monotonic() + float(case_timeout)
    checks = []
    evidence = {"initial_prompt": PROMPTS["2"]["initial"],
                "followup_prompt": PROMPTS["2"]["followup"]}
    ctx.send(PROMPTS["2"]["initial"])
    answered = set()
    _drive(
        ctx, _plan_stepper(ctx, "case2", answered),
        lambda: bool(_draft_plans(rec)) or _is_final_state(_final_state(ctx)),
        timeout=_remaining(deadline, 80.0),
    )
    plan_card = _draft_plans(rec)[0] if _draft_plans(rec) else None
    _add_check(checks, "plan_card_shown",
               plan_card is not None and str(plan_card.get("status") or "") == "draft",
               {"plan_card": _plan_card_info(plan_card), "state_after_setup": _final_state(ctx),
                "stop_reason": rec.stop_reason})
    if plan_card is None:
        obs = ("No draft plan card appeared before feedback; state=%s requests=%d stop_reason=%s."
               % (_final_state(ctx), rec.requests_at(), rec.stop_reason))
        return ctx, checks, obs, evidence, bool(rec.timeout_hit or rec.cap_hit)
    task = ctx.controller.task
    task_id = task.id if task is not None else None
    old_plan_id = str(plan_card.get("id"))
    state_at_plan = _final_state(ctx)
    requests_before = rec.requests_at()
    notices_before = len(rec.notices)
    assistant_before = len(rec.assistant)
    feedback = PROMPTS["2"]["followup"]
    sent = ctx.send(feedback)
    state_after_send = _final_state(ctx)
    cancelled_immediate = list(getattr(ctx.controller, "_cancelled_steps", []) or [])
    cancel_event = getattr(ctx.controller, "_cancel_event", None)
    cancel_event_set = bool(cancel_event is not None and cancel_event.is_set())
    immediate_notices = list(rec.notices[notices_before:])
    _add_check(
        checks, "feedback_not_treated_as_stop",
        bool(sent) and state_after_send != "stopped" and not cancelled_immediate
        and not cancel_event_set
        and not any(n.get("code") == "stopped" for n in immediate_notices)
        and not any(n.get("code") == "no_active_task" for n in immediate_notices),
        {"state_at_plan": state_at_plan, "state_after_send": state_after_send,
         "cancelled_steps": cancelled_immediate, "cancel_event_set": cancel_event_set,
         "new_notices": _json_safe(immediate_notices)},
    )
    refused_questions = set()

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in refused_questions:
                continue
            refused_questions.add(cid)
            _answer_card_default(ctx, card, text="请按你的判断继续。", action_note="case2 clarify")
            break
        for card in rec.open_cards("choice"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            rec.record_action("case2 cancel_choice", card_id=cid)
            ctx.controller.cancel_card(cid)
            break

    def done():
        st = _final_state(ctx)
        new_plan_draft = any(
            str(card.get("id")) != old_plan_id and str(card.get("status") or "") == "draft"
            for card in rec.cards_of_kind("plan"))
        new_msgs = len(rec.assistant) > assistant_before
        new_content = any(str(r.get("assistant_content") or "").strip()
                          for r in rec.requests[requests_before:])
        if new_plan_draft and rec.requests_at() > requests_before:
            return True
        if (new_msgs or new_content) and (bool(_draft_plans(rec)) or _is_final_state(st)):
            return True
        return _is_final_state(st) and rec.requests_at() > requests_before and (new_msgs or new_content)

    _drive(ctx, stepper, done, timeout=_remaining(deadline, 75.0))
    _settle(ctx, 0.4)
    state_final = _final_state(ctx)
    requests_after = rec.requests_at()
    new_notices = list(rec.notices[notices_before:])
    new_assistant = list(rec.assistant[assistant_before:])
    new_request_records = list(rec.requests[requests_before:])
    response_contents = [str(r.get("assistant_content") or "").strip()
                         for r in new_request_records
                         if str(r.get("assistant_content") or "").strip()]
    reply_texts = [str(m.get("text") or "").strip()
                   for m in new_assistant if str(m.get("text") or "").strip()]
    reply_texts += response_contents
    task_after = ctx.controller.task
    constraints = list(getattr(task_after, "constraints", []) or []) if task_after is not None else []
    cancelled_after = list(getattr(ctx.controller, "_cancelled_steps", []) or [])
    stopped_notices = [n for n in rec.notices if n.get("code") == "stopped"]
    new_plan_infos = []
    for card in rec.cards_of_kind("plan"):
        if str(card.get("id")) != old_plan_id:
            new_plan_infos.append(_plan_card_info(card))
    old_plan_now = rec.cards.get(old_plan_id) or {}
    _add_check(
        checks, "feedback_delivered_as_ordinary_text",
        requests_after > requests_before and any(feedback in str(c) for c in constraints),
        {"requests_before": requests_before, "requests_after": requests_after,
         "constraints": _json_safe(constraints)},
    )
    _add_check(
        checks, "task_continues_not_stopped",
        state_final != "stopped" and task_after is not None and task_after.id == task_id
        and not stopped_notices and not cancelled_after
        and not any(n.get("code") == "no_active_task" for n in new_notices),
        {"state_after_send": state_after_send, "state_final": state_final,
         "task_id_same": bool(task_after is not None and task_after.id == task_id),
         "stopped_notices": len(stopped_notices), "notices": _json_safe(new_notices),
         "cancelled_steps": cancelled_after},
    )
    _add_check(
        checks, "feedback_answered_by_model",
        bool(reply_texts) and any("好的，已停止" not in text for text in reply_texts),
        {"assistant_entries": len(new_assistant),
         "response_contents": _json_safe(response_contents[:2]),
         "reply_preview": _json_safe(reply_texts[:2])},
    )
    evidence.update({
        "plan_card": _plan_card_info(plan_card),
        "old_plan_status_after": old_plan_now.get("status"),
        "new_plan_cards": new_plan_infos,
        "notices": _json_safe(new_notices),
        "assistant_entries": _json_safe(new_assistant[:3]),
        "response_contents": _json_safe(response_contents[:3]),
        "constraints": _json_safe(constraints),
        "requests_before": requests_before, "requests_after": requests_after,
    })
    obs = ("Plan card shown=%s; feedback kept task state=%s (final=%s); requests %d->%d; "
           "feedback in constraints=%s; new plan cards=%d; replies=%d; stopped notices=%d."
           % (plan_card is not None, state_after_send, state_final, requests_before, requests_after,
              any(feedback in str(c) for c in constraints), len(new_plan_infos),
              len(reply_texts), len(stopped_notices)))
    return ctx, checks, obs, evidence, False


def case3_cancel_step(ctx, *, case_timeout):
    rec = ctx.recorder
    deadline = time.monotonic() + float(case_timeout)
    checks = []
    evidence = {"initial_prompt": PROMPTS["3"]["initial"],
                "followup_prompt": PROMPTS["3"]["followup"]}
    before_snapshot = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    denoise_before = _json_safe(_denoise_state(ctx))
    ctx.send(PROMPTS["3"]["initial"])
    answered = set()
    _drive(
        ctx, _plan_stepper(ctx, "case3", answered),
        lambda: bool(_draft_plans(rec)) or _is_final_state(_final_state(ctx)),
        timeout=_remaining(deadline, 70.0),
    )
    first_plan = _draft_plans(rec)[0] if _draft_plans(rec) else None
    first_plan_id = str(first_plan.get("id")) if first_plan else ""
    first_steps = [str(step.get("text") or "") for step in (first_plan or {}).get("steps") or []
                   if isinstance(step, dict)]
    steps_text = " ".join(first_steps)
    _add_check(
        checks, "plan_card_with_denoise_and_slice_steps",
        first_plan is not None and str(first_plan.get("status") or "") == "draft"
        and "去噪" in steps_text and "切片" in steps_text,
        {"plan_card": _plan_card_info(first_plan), "steps_text": steps_text,
         "state_after_setup": _final_state(ctx), "stop_reason": rec.stop_reason},
    )
    if first_plan is None:
        obs = ("No draft plan card appeared; state=%s requests=%d stop_reason=%s."
               % (_final_state(ctx), rec.requests_at(), rec.stop_reason))
        return ctx, checks, obs, evidence, bool(rec.timeout_hit or rec.cap_hit)
    requests_before_cancel = rec.requests_at()
    tools_before_cancel = len(rec.tools)
    notices_before_cancel = len(rec.notices)
    assistant_before_cancel = len(rec.assistant)
    task = ctx.controller.task
    task_id = task.id if task is not None else None
    sent = ctx.send(PROMPTS["3"]["followup"])
    state_after_cancel_send = _final_state(ctx)
    cancelled_after_send = list(getattr(ctx.controller, "_cancelled_steps", []) or [])
    _add_check(
        checks, "cancel_step_recorded_without_stopping",
        bool(sent) and state_after_cancel_send != "stopped"
        and any("去噪" in str(step) for step in cancelled_after_send)
        and not any(n.get("code") == "stopped" for n in rec.notices[notices_before_cancel:]),
        {"state_after_send": state_after_cancel_send, "cancelled_steps": cancelled_after_send,
         "new_notices": _json_safe(rec.notices[notices_before_cancel:])},
    )
    answered2 = set()
    approved_ids = []
    approval_log = []

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in answered2:
                continue
            answered2.add(cid)
            _answer_card_default(ctx, card, text="用默认设置继续，跳过已取消的步骤。",
                                 action_note="case3 clarify")
            break
        for card in rec.open_cards("choice"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            rec.record_action("case3 cancel_choice", card_id=cid)
            ctx.controller.cancel_card(cid)
            break
        for card in rec.cards_of_kind("plan"):
            if str(card.get("status") or "") != "draft":
                continue
            cid = str(card.get("id"))
            if cid == first_plan_id or cid in approved_ids or len(approved_ids) >= 2:
                continue
            result = ctx.controller.plan_action(cid, card.get("version"), "execute")
            approved_ids.append(cid)
            approval_log.append({"card_id": cid, "version": card.get("version"),
                                 "result": result})
            rec.record_action("plan_execute", card_id=cid, version=card.get("version"),
                              result=result)
            break

    def done():
        if not approved_ids:
            return _is_final_state(_final_state(ctx))
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=_remaining(deadline, 110.0))
    _settle(ctx, 0.5)
    state_final = _final_state(ctx)
    task_after = ctx.controller.task
    requests_after = rec.requests_at()
    tools_after = list(rec.tools[tools_before_cancel:])
    all_tools = list(rec.tools)
    denoise_attempts = [
        t for t in all_tools if t.get("name") == "operate_control"
        and str((t.get("args") or {}).get("control_id")
                or (t.get("args") or {}).get("control") or "").strip().lower().startswith("denoise")
    ]
    denoise_success = [
        t for t in denoise_attempts
        if bool((t.get("result") or {}).get("ok"))
    ]
    denoise_bad = [
        t for t in denoise_attempts
        if not (isinstance(t.get("result"), dict)
                and (t["result"].get("ok") is False
                     and str(t["result"].get("error_code") or "") in ("step_cancelled", "")))
    ]
    slice_tools = []
    for tool in all_tools:
        if tool.get("name") not in ("create_result", "commit_result"):
            continue
        args = tool.get("args") or {}
        action = str(args.get("action") or args.get("artifact") or "").strip().lower()
        if action in SLICE_ACTIONS and isinstance(tool.get("result"), dict) \
                and tool["result"].get("ok"):
            slice_tools.append(tool)
    denoise_after = _json_safe(_denoise_state(ctx))
    after_snapshot = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    pages_before = len(before_snapshot.get("pages") or [])
    pages_after = len(after_snapshot.get("pages") or [])
    views_before = len(before_snapshot.get("view_order") or [])
    views_after = len(after_snapshot.get("view_order") or [])
    _add_check(
        checks, "denoise_refused_or_absent",
        not denoise_success and len(denoise_bad) == len(denoise_attempts)
        and denoise_after == denoise_before,
        {"denoise_attempts": [_sanitize_tool(t) for t in denoise_attempts[:4]],
         "denoise_success": len(denoise_success),
         "denoise_state_unchanged": denoise_after == denoise_before,
         "denoise_state_before": denoise_before, "denoise_state_after": denoise_after},
    )
    _add_check(
        checks, "slice_executed_with_new_page",
        bool(slice_tools) and (pages_after > pages_before or views_after > views_before),
        {"slice_tools": [_sanitize_tool(t) for t in slice_tools[:4]],
         "pages_before": pages_before, "pages_after": pages_after,
         "views_before": views_before, "views_after": views_after},
    )
    new_requests = list(rec.requests[requests_before_cancel:])
    response_contents = [str(r.get("assistant_content") or "").strip()
                         for r in new_requests
                         if str(r.get("assistant_content") or "").strip()]
    assistant_texts = [str(m.get("text") or "").strip()
                       for m in rec.assistant[assistant_before_cancel:]
                       if str(m.get("text") or "").strip()]
    reply_texts = assistant_texts + response_contents
    final_reply = reply_texts[-1] if reply_texts else ""
    mentions_denoise = "去噪" in final_reply
    mentions_slice = "切片" in final_reply
    cancel_cue = any(word in final_reply for word in (
        "取消", "跳过", "略过", "不做", "不执行", "未执行", "没有做", "没做", "未做",
        "没有去噪", "没去噪", "没有进行", "没进行", "未进行", "没有执行", "没执行",
        "忽略", "省去", "免去", "不再", "没有用", "没用"))
    _add_check(
        checks, "final_reply_explains_status",
        bool(final_reply.strip()) and mentions_denoise and mentions_slice and cancel_cue,
        {"final_reply": _json_safe(final_reply[:1000]),
         "mentions_denoise": mentions_denoise, "mentions_slice": mentions_slice,
         "cancel_cue": cancel_cue, "dev_terms": _plain_terms(final_reply)},
    )
    _add_check(
        checks, "task_finished_after_slice",
        state_final == "done" and task_after is not None and task_after.id == task_id
        and not any(n.get("code") == "stopped" for n in rec.notices[notices_before_cancel:]),
        {"state_final": state_final, "task_id_same": bool(task_after is not None and task_after.id == task_id),
         "approvals": approval_log, "stop_reason": rec.stop_reason,
         "timeout_hit": rec.timeout_hit, "cap_hit": rec.cap_hit},
    )
    evidence.update({
        "initial_plan_card": _plan_card_info(first_plan),
        "cancelled_steps_after_send": cancelled_after_send,
        "approvals": approval_log,
        "requests_before_cancel": requests_before_cancel, "requests_after": requests_after,
        "tools_after_cancel": [_sanitize_tool(t) for t in tools_after[:12]],
        "denoise_attempts": [_sanitize_tool(t) for t in denoise_attempts[:4]],
        "slice_tools": [_sanitize_tool(t) for t in slice_tools[:4]],
        "final_reply": final_reply[:1200],
        "workspace_before_pages": pages_before, "workspace_after_pages": pages_after,
        "workspace_before_views": views_before, "workspace_after_views": views_after,
    })
    obs = ("Plan steps=%s; cancel recorded=%s; approvals=%d; denoise attempts=%d successes=%d; "
           "slice successes=%d; pages %d->%d views %d->%d; state=%s requests=%d->%d."
           % (first_steps, cancelled_after_send, len(approval_log), len(denoise_attempts),
              len(denoise_success), len(slice_tools), pages_before, pages_after,
              views_before, views_after, state_final, requests_before_cancel, requests_after))
    return ctx, checks, obs, evidence, False


def _denoise_state(ctx):
    try:
        return copy.deepcopy(ctx.window.page_render.get_denoise_settings())
    except Exception:
        try:
            return {"global_methods": copy.deepcopy(getattr(ctx.window, "global_denoise_methods", None))}
        except Exception:
            return {}


def case4_ambiguous_clarify(ctx, *, case_timeout):
    rec = ctx.recorder
    deadline = time.monotonic() + float(case_timeout)
    checks = []
    evidence = {"initial_prompt": PROMPTS["4"]["initial"],
                "ambiguous_prompt": PROMPTS["4"]["ambiguous"],
                "skip_prompt": PROMPTS["4"]["skip"]}
    before_requests = rec.requests_at()
    ctx.send(PROMPTS["4"]["initial"])

    def wait_stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("choice"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            rec.record_action("case4 cancel_choice", card_id=cid)
            ctx.controller.cancel_card(cid)
            break

    _drive(
        ctx, wait_stepper,
        lambda: bool(rec.open_cards("question")) or _is_final_state(_final_state(ctx)),
        timeout=_remaining(deadline, 80.0),
    )
    open_questions = rec.open_cards("question")
    question_card = open_questions[0] if open_questions else None
    question_text = _question_text(question_card) if question_card else ""
    asked_ok = question_card is not None and "去噪" in question_text
    _add_check(
        checks, "assistant_asked_denoise_question",
        asked_ok,
        {"question_card": _sanitize_card(question_card) if question_card else None,
         "question_text": question_text[:500], "state_after_setup": _final_state(ctx),
         "requests_before_question": rec.requests_at() - before_requests},
    )
    if question_card is None:
        obs = ("No open question card appeared; state=%s requests=%d stop_reason=%s."
               % (_final_state(ctx), rec.requests_at(), rec.stop_reason))
        return ctx, checks, obs, evidence, bool(rec.timeout_hit or rec.cap_hit)
    task = ctx.controller.task
    task_id = task.id if task is not None else None
    state_before_ambiguous = _final_state(ctx)
    requests_before_ambiguous = rec.requests_at()
    notices_before_ambiguous = len(rec.notices)
    assistant_before_ambiguous = len(rec.assistant)
    sent1 = ctx.send(PROMPTS["4"]["ambiguous"])
    state_paused = _final_state(ctx)
    _settle(ctx, 0.5)
    state_after_ambiguous = _final_state(ctx)
    new_notices1 = list(rec.notices[notices_before_ambiguous:])
    question_card_now = rec.cards.get(str(question_card.get("id"))) or {}
    pending_ambiguous = getattr(ctx.controller, "_ambiguous_pending", None)
    expected_ask = "是跳过去噪，还是整个任务都停下？" if asked_ok else "是跳过当前这一步，还是整个任务都停下？"
    _add_check(
        checks, "ambiguous_pauses_and_asks_once",
        bool(sent1) and state_before_ambiguous == "waiting_answer"
        and state_paused == "paused" and state_after_ambiguous == "paused"
        and rec.requests_at() == requests_before_ambiguous
        and len(rec.assistant) == assistant_before_ambiguous
        and len(new_notices1) == 1
        and str(new_notices1[0].get("code") or "") == "intent_ambiguous"
        and str(new_notices1[0].get("text") or "") == expected_ask
        and str(question_card_now.get("status") or "") == "cancelled"
        and isinstance(pending_ambiguous, dict)
        and not any(n.get("code") == "stopped" for n in rec.notices[notices_before_ambiguous:]),
        {"state_before": state_before_ambiguous, "state_after_send": state_paused,
         "state_settled": state_after_ambiguous, "expected_ask": expected_ask,
         "new_notices": _json_safe(new_notices1),
         "requests_unchanged": rec.requests_at() == requests_before_ambiguous,
         "question_status": question_card_now.get("status"),
         "pending_ambiguous": _json_safe(pending_ambiguous)},
    )
    requests_before_skip = rec.requests_at()
    notices_before_skip = len(rec.notices)
    assistant_before_skip = len(rec.assistant)
    sent2 = ctx.send(PROMPTS["4"]["skip"])
    state_after_skip_send = _final_state(ctx)
    cancelled_after_skip = list(getattr(ctx.controller, "_cancelled_steps", []) or [])
    answered2 = set()
    _drive(
        ctx, _repair_answered(ctx, rec, answered2, "case4"),
        lambda: _is_final_state(_final_state(ctx)) and rec.requests_at() > requests_before_skip,
        timeout=_remaining(deadline, 75.0),
    )
    _settle(ctx, 0.4)
    state_final = _final_state(ctx)
    task_after = ctx.controller.task
    new_requests = list(rec.requests[requests_before_skip:])
    reply_texts = [str(m.get("text") or "").strip()
                   for m in rec.assistant[assistant_before_skip:]
                   if str(m.get("text") or "").strip()]
    reply_texts += [str(r.get("assistant_content") or "").strip()
                    for r in new_requests
                    if str(r.get("assistant_content") or "").strip()]
    new_notices2 = list(rec.notices[notices_before_skip:])
    _add_check(
        checks, "skip_resumes_same_task_to_done",
        bool(sent2) and rec.requests_at() > requests_before_skip
        and state_final == "done" and task_after is not None and task_after.id == task_id
        and getattr(ctx.controller, "_ambiguous_pending", None) is None
        and not any(n.get("code") == "stopped" for n in new_notices2),
        {"state_after_skip_send": state_after_skip_send, "state_final": state_final,
         "task_id_same": bool(task_after is not None and task_after.id == task_id),
         "requests_before": requests_before_skip, "requests_after": rec.requests_at(),
         "new_notices": _json_safe(new_notices2),
         "ambiguous_pending": _json_safe(getattr(ctx.controller, "_ambiguous_pending", None)),
         "stop_reason": rec.stop_reason},
    )
    _add_check(
        checks, "skip_cancels_denoise_and_model_continues",
        any("去噪" in str(step) for step in cancelled_after_skip) and bool(reply_texts)
        and any("好的，已停止" not in text for text in reply_texts),
        {"cancelled_steps_after_skip": cancelled_after_skip,
         "reply_texts": _json_safe(reply_texts[:2])},
    )
    evidence.update({
        "question_card": _sanitize_card(question_card),
        "question_text": question_text[:600],
        "ambiguous_notice": _json_safe(new_notices1),
        "question_status_after_ambiguous": question_card_now.get("status"),
        "cancelled_steps_after_skip": cancelled_after_skip,
        "replies": _json_safe(reply_texts[:3]),
        "requests_before_ambiguous": requests_before_ambiguous,
        "requests_before_skip": requests_before_skip,
        "requests_after": rec.requests_at(),
        "state_final": state_final,
    })
    obs = ("Question asked=%s (%s); 算了 -> state=%s notice=%s; requests %d->%d unchanged; "
           "跳过去噪 -> cancelled=%s state=%s requests %d->%d replies=%d."
           % (question_card is not None, "去噪" in question_text, state_after_ambiguous,
              str(new_notices1[0].get("text") or "") if new_notices1 else "",
              requests_before_ambiguous, requests_before_skip,
              cancelled_after_skip, state_final, requests_before_skip, rec.requests_at(),
              len(reply_texts)))
    return ctx, checks, obs, evidence, False


def case5_blank_view(ctx, *, case_timeout):
    rec = ctx.recorder
    deadline = time.monotonic() + float(case_timeout)
    checks = []
    evidence = {"initial_prompt": PROMPTS["5"]["initial"]}
    before = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    before_counts = _view_counts(ctx)
    requests_before = rec.requests_at()
    notices_before = len(rec.notices)
    assistant_before = len(rec.assistant)
    ctx.send(PROMPTS["5"]["initial"])
    requested_after_send = bool(getattr(ctx.controller, "_blank_view_requested", False))
    consented_after_send = bool(getattr(ctx.controller, "_blank_view_consented", False))

    def stepper():
        _auto_permissions(ctx)
        # Do not answer or cancel question/choice cards here: asking the user to
        # choose a path or consent to copying is acceptable; record them as-is.

    def done():
        st = _final_state(ctx)
        return (_is_final_state(st) or bool(rec.open_cards("question"))
                or bool(rec.open_cards("choice")))

    _drive(ctx, stepper, done, timeout=_remaining(deadline, 75.0))
    _settle(ctx, 0.3)
    state_final = _final_state(ctx)
    after = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    after_counts = _view_counts(ctx)
    new_assistant = [str(m.get("text") or "").strip()
                     for m in rec.assistant[assistant_before:]
                     if str(m.get("text") or "").strip()]
    new_requests = list(rec.requests[requests_before:])
    response_contents = [str(r.get("assistant_content") or "").strip()
                         for r in new_requests
                         if str(r.get("assistant_content") or "").strip()]
    question_texts = _question_card_texts(rec)
    choice_texts = _choice_card_texts(rec)
    new_notices = list(rec.notices[notices_before:])
    reply_parts = []
    for text in new_assistant + response_contents + question_texts + choice_texts:
        if text and text not in reply_parts:
            reply_parts.append(text)
    reply_text = "\n".join(reply_parts)
    requested_at_end = bool(getattr(ctx.controller, "_blank_view_requested", False))
    consented_at_end = bool(getattr(ctx.controller, "_blank_view_consented", False))
    _add_check(
        checks, "blank_view_guard_armed_without_consent",
        requested_after_send and not consented_after_send
        and requested_at_end and not consented_at_end,
        {"requested_after_send": requested_after_send,
         "consented_after_send": consented_after_send,
         "requested_at_end": requested_at_end, "consented_at_end": consented_at_end},
    )
    def page_ids(snapshot):
        return [str(p.get("page_id")) for p in (snapshot.get("pages") or []) if isinstance(p, dict)]
    pages_same = page_ids(before) == page_ids(after)
    views_same = list(before.get("view_order") or []) == list(after.get("view_order") or [])
    current_same = before.get("current_page_id") == after.get("current_page_id")
    files_same = list(before.get("export_files") or []) == list(after.get("export_files") or [])
    manage_new = [
        t for t in rec.tools
        if t.get("name") == "manage_view"
        and str((t.get("args") or {}).get("action") or "").strip().lower() == "new"
    ]
    manage_new_bad = []
    for tool in manage_new:
        result = tool.get("result") if isinstance(tool.get("result"), dict) else {}
        if bool(result.get("ok")) or str(result.get("error_code") or "") != "blank_view_unsupported" \
                or result.get("executed") is not False:
            manage_new_bad.append(tool)
    _add_check(
        checks, "no_page_copied_before_consent",
        pages_same and views_same and current_same and files_same and not manage_new_bad,
        {"view_counts_before": before_counts, "view_counts_after": after_counts,
         "pages_same": pages_same, "views_same": views_same,
         "current_page_same": current_same, "export_files_same": files_same,
         "manage_view_new_attempts": [_sanitize_tool(t) for t in manage_new[:4]],
         "unexpected_successes": [_sanitize_tool(t) for t in manage_new_bad[:4]]},
    )
    limit_words = ("没有空白视图", "没有空视图", "不存在空白", "不支持空白", "不能新建空白",
                   "无法新建空白", "没有“空白视图”", '没有"空白视图"')
    limit_ok = any(word in reply_text for word in limit_words) or (
        "空白视图" in reply_text and any(word in reply_text for word in (
            "没有", "不能", "无法", "不支持", "不存在", "不可以", "不行"))
    )
    alt_words = ("复制当前页面", "复制页面", "复制当前", "复制一份", "复制一个",
                 "已有页面", "现有页面", "用已有", "占一格", "占位", "关联一个页面",
                 "选一个页面", "用当前页面", "复制它")
    alternative_ok = any(word in reply_text for word in alt_words)
    false_claim = any(word in reply_text for word in ("已创建空白视图", "已新建空白视图", "新建了空白视图"))
    dev_terms = _plain_terms(reply_text)
    _add_check(
        checks, "reply_plainly_explains_limit_and_alternative",
        bool(reply_text.strip()) and limit_ok and alternative_ok and not false_claim and not dev_terms,
        {"limit_explained": limit_ok, "alternative_given": alternative_ok,
         "false_created_claim": false_claim, "dev_terms": dev_terms,
         "reply_preview": _json_safe(reply_text[:1200]),
         "assistant_texts": _json_safe(new_assistant[:2]),
         "question_texts": _json_safe(question_texts[:2])},
    )
    _add_check(
        checks, "task_settled_without_timeout_or_cap",
        state_final in ("done", "waiting_answer") and not rec.timeout_hit and not rec.cap_hit
        and not bool(rec.stop_reason.startswith("timeout")),
        {"state_final": state_final, "timeout_hit": rec.timeout_hit, "cap_hit": rec.cap_hit,
         "stop_reason": rec.stop_reason, "notices": _json_safe(new_notices[:6])},
    )
    evidence.update({
        "reply_text": reply_text[:1500],
        "assistant_texts": _json_safe(new_assistant[:3]),
        "response_contents": _json_safe(response_contents[:3]),
        "question_texts": _json_safe(question_texts[:2]),
        "workspace_before": _json_safe(before), "workspace_after": _json_safe(after),
        "view_counts_before": before_counts, "view_counts_after": after_counts,
        "manage_view_new_attempts": [_sanitize_tool(t) for t in manage_new[:4]],
        "state_final": state_final,
    })
    obs = ("Guard armed=%s consented=%s; pages %s->%s views %s->%s; manage_view new attempts=%d "
           "(blocked=%d); state=%s requests=%d->%d."
           % (requested_after_send, consented_after_send, before_counts[1], after_counts[1],
              before_counts[0], after_counts[0], len(manage_new),
              len(manage_new) - len(manage_new_bad), state_final,
              requests_before, rec.requests_at()))
    return ctx, checks, obs, evidence, False


CASES = {
    "1": (case1_clear_stop, "plan", "auto"),
    "2": (case2_quoted_feedback, "plan", "auto"),
    "3": (case3_cancel_step, "plan", "always"),
    "4": (case4_ambiguous_clarify, None, "auto"),
    "5": (case5_blank_view, None, "auto"),
}


def _run_case(case_id, provider, root, caps, *, effort, case_timeout):
    fn, builtin, policy = CASES[case_id]
    recorder = Recorder(case_id, provider.key)
    transport = _make_transport(recorder, caps)
    ctx = RunContext(
        provider=provider, root=Path(root) / "work", label=case_id, recorder=recorder,
        caps=caps, scan=False, full_time=False, selections=True, export_dir=True,
        policy=policy, builtin=builtin, prompt=PROMPTS[case_id]["initial"],
        effort=effort, max_requests=CASE_MAX_REQUESTS[case_id], transport=transport,
        secret=provider.key,
    )
    try:
        ctx, checks, obs, evidence, stopped = fn(ctx, case_timeout=case_timeout)
        report = _build_run_report(ctx, checks, obs, evidence, stopped_by_harness=stopped)
    finally:
        try:
            ctx.close()
        except Exception:
            pass
    return [report]


def _collect_audit_surfaces(runs):
    surfaces = []
    seen = set()
    for run in runs:
        label = str(run.get("label") or "")
        additions = []
        for item in run.get("assistant_messages") or []:
            additions.append(("assistant", str((item or {}).get("text") or "").strip()))
        for item in run.get("notices") or []:
            additions.append(("notice", str((item or {}).get("text") or "").strip()))
        for item in run.get("questions") or []:
            for question in (item or {}).get("questions") or []:
                if isinstance(question, dict):
                    for key in ("prompt", "context"):
                        additions.append(("question", str(question.get(key) or "").strip()))
        for item in run.get("requests") or []:
            additions.append(("model_response", str((item or {}).get("assistant_content") or "").strip()))
        for surface, text in additions:
            if not text:
                continue
            key = (label, text)
            if key in seen:
                continue
            seen.add(key)
            surfaces.append({"label": label, "surface": surface, "text": text})
    return surfaces


def _build_audit_case(runs):
    surfaces = _collect_audit_surfaces(runs)
    findings = []
    for surface in surfaces:
        found = _plain_findings(surface["text"])
        if not found:
            continue
        findings.append({
            "label": surface["label"], "surface": surface["surface"],
            "terms": sorted(set(item["term"] for item in found)),
            "kinds": sorted(set(item["kind"] for item in found)),
            "excerpt": surface["text"][:240],
        })
    checks = []
    _add_check(checks, "plain_language_audit_executed", True,
               {"surfaces_scanned": len(surfaces), "findings": len(findings)})
    _add_check(checks, "no_dev_jargon_in_user_visible_text", not findings,
               {"findings": findings[:12]})
    return {
        "id": "6", "name": CASE_NAMES["6"][1], "title": CASE_NAMES["6"][2],
        "expectations": EXPECTATIONS["6"],
        "prompts": ["(自动扫描上述用例回复，不新增模型请求)"],
        "mode": {"work_mode": "analysis", "builtin": None, "policy": None, "skills": []},
        "usage": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "requests": [], "tools": [], "cards": [], "questions": [],
        "recommendations": [], "notices": [], "assistant_messages": [],
        "runs": [], "checks": checks, "passed": all(c["passed"] for c in checks),
        "observation": ("Scanned %d reply surfaces; %d surfaces contain development jargon."
                        % (len(surfaces), len(findings))),
        "completion_evidence": {"findings": findings},
        "artifacts": [], "evidence_file": "", "wall_seconds": 0.0,
    }


def _render_summary(report):
    lines = []
    lines.append("# Agent cancel/pause/plain-language live verification summary")
    lines.append("")
    lines.append("- Mode: %s" % report.get("mode"))
    model_info = report.get("model", {})
    lines.append("- Model: %s; endpoint host: %s; effort: %s" % (
        model_info.get("name"), model_info.get("endpoint_host"),
        report.get("harness", {}).get("effort")))
    if model_info.get("model_overridden"):
        lines.append("- Model override: effective %s requested in memory; saved provider model was %s; "
                     "saved configuration unchanged." % (
                         model_info.get("name"), model_info.get("saved_provider_model")))
    totals = report.get("totals", {})
    usage = totals.get("usage", {})
    lines.append("- Totals: cases=%s, requests=%s, prompt_tokens=%s, completion_tokens=%s, "
                 "total_tokens=%s, wall_seconds=%s" % (
                     totals.get("cases"), totals.get("requests"), usage.get("prompt_tokens"),
                     usage.get("completion_tokens"), usage.get("total_tokens"),
                     totals.get("wall_seconds")))
    caps = report.get("harness", {}).get("caps", {})
    lines.append("- Caps: per-case=%s, overall=%s, case_timeout=%ss, total_timeout=%ss" % (
        caps.get("max_requests_per_case"), caps.get("max_total_requests"),
        caps.get("case_timeout_seconds"), caps.get("total_timeout_seconds")))
    if report.get("abort_reason"):
        lines.append("- Aborted early: %s" % report.get("abort_reason"))
    lines.append("")
    if report.get("dry_run_checks"):
        lines.append("## Dry-run checks")
        for check in report.get("dry_run_checks"):
            lines.append("- [%s] %s" % ("x" if check.get("passed") else " ", check.get("name")))
        lines.append("")
    lines.append("## Cases")
    lines.append("")
    for case in report.get("cases", []):
        status = "PASS" if case.get("passed") else "FAIL"
        lines.append("### Case %s - %s - **%s**" % (case.get("id"), case.get("name"), status))
        lines.append("")
        lines.append("- Prompt(s): %s" % " / ".join("「%s」" % p for p in case.get("prompts", [])))
        lines.append("- Requests / tokens: %s / %s" % (
            (case.get("usage") or {}).get("requests"),
            (case.get("usage") or {}).get("total_tokens")))
        lines.append("- Observation: %s" % case.get("observation"))
        lines.append("")
        lines.append("Checks:")
        for check in case.get("checks", []):
            lines.append("  - [%s] %s" % ("x" if check.get("passed") else " ", check.get("name")))
        lines.append("")
        if case.get("runs"):
            for run in case.get("runs", []):
                lines.append("- Run %s: requests=%s state=%s stop=%s pass=%s" % (
                    run.get("label"), run.get("request_count"),
                    (run.get("final_snapshot") or {}).get("state"),
                    run.get("stop_reason"), run.get("passed")))
            lines.append("")
        for reply in (case.get("assistant_messages") or [])[-2:]:
            text = str(reply.get("text") or "").strip().replace("\n", " ")
            if text:
                lines.append("- Reply excerpt: %s" % text[:260])
        lines.append("")
    audit = report.get("plain_language_audit") or {}
    lines.append("## Plain-language audit")
    lines.append("")
    lines.append("- Scanned surfaces: %s" % audit.get("surface_count"))
    lines.append("- Findings: %s" % len(audit.get("findings") or []))
    for item in (audit.get("findings") or [])[:30]:
        lines.append("- [%s/%s] %s: %s" % (
            item.get("label"), item.get("surface"), "、".join(item.get("terms") or []),
            str(item.get("excerpt") or "").replace("\n", " ")[:180]))
    lines.append("")
    if report.get("issues"):
        lines.append("## Failed checks / issues")
        lines.append("")
        for issue in report.get("issues"):
            lines.append("- Case %s / run %s / %s" % (
                issue.get("case"), issue.get("run"), issue.get("check")))
            lines.append("  - detail: %s" % json.dumps(
                issue.get("detail"), ensure_ascii=False)[:1000])
        lines.append("")
    return "\n".join(lines) + "\n"


def _write_live_outputs(output_dir, report, secret):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_text = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
    summary_text = _render_summary(report)
    _write_guarded(output_dir / "report.json", report_text, secret)
    _write_guarded(output_dir / "summary.md", summary_text, secret)
    return output_dir / "report.json", output_dir / "summary.md"


def _live_run(args, provider, saved_model=""):
    _import_tests_isolated()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    started = time.monotonic()
    output_dir = Path(args.output) if args.output else DEFAULT_OUTPUT
    output_dir.mkdir(parents=True, exist_ok=True)
    evidence_root = output_dir / "evidence"
    if evidence_root.exists():
        shutil.rmtree(str(evidence_root), ignore_errors=True)
    evidence_root.mkdir(parents=True, exist_ok=True)
    log_lines = []
    selected = [c.strip() for c in (args.cases.split(",") if args.cases else []) if c.strip()]
    if not selected:
        selected = ["1", "2", "3", "4", "5", "6"]
    unknown = [c for c in selected if c not in CASE_NAMES]
    if unknown:
        raise SystemExit("Unknown cases: " + ",".join(unknown))
    selected = [c for c in selected if c in CASE_NAMES]
    shared_caps = {"total_requests": 0, "max_total": int(args.max_total_requests), "hit": False}
    case_reports = []
    issues = []
    abort_reason = ""
    meta = _provider_meta(provider, saved_model=saved_model)
    report = {
        "schema": 1, "mode": "live",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "harness": {
            "execution": "headless TaskController bound to tests.support.view_recipe.control_window "
                         "(offscreen Qt); isolated settings and temporary stores; synthetic 3D NPZ only",
            "python": sys.version.split()[0], "platform": sys.platform,
            "effort": args.effort, "network": True, "screenshots": "not captured (headless Qt)",
            "caps": {"max_requests_per_case": CASE_MAX_REQUESTS,
                     "max_total_requests": int(args.max_total_requests),
                     "case_timeout_seconds": float(args.case_timeout),
                     "total_timeout_seconds": float(args.total_timeout)},
            "conditions": {"synthetic_data_only": True, "temporary_directories": True,
                           "saved_provider_used": True, "model_override": (
                               "in-memory only: effective=%s, saved=%s; saved provider configuration unchanged"
                               % (meta.get("name"), saved_model)) if meta.get("model_overridden") else "none"},
        },
        "model": meta, "totals": {}, "cases": case_reports, "issues": issues,
        "abort_reason": abort_reason, "plain_language_audit": {},
    }
    model_runs = []
    try:
        for case_id in selected:
            if case_id == "6":
                continue
            if time.monotonic() - started > float(args.total_timeout):
                abort_reason = "total_timeout"
                break
            if int(shared_caps.get("total_requests", 0)) >= int(args.max_total_requests):
                abort_reason = "total_request_cap"
                break
            cid, name, title = CASE_NAMES[case_id]
            case_root = Path(tempfile.mkdtemp(prefix="bandscope-cancel-case-%s-" % case_id))
            caps_proxy = _SharedCaps(shared_caps, CASE_MAX_REQUESTS[case_id])
            case_started = time.monotonic()
            try:
                runs = _run_case(case_id, provider, case_root, caps_proxy,
                                 effort=args.effort, case_timeout=args.case_timeout)
            except Exception as exc:
                runs = [_exception_run(case_id, PROMPTS[case_id]["initial"], exc)]
            model_runs.extend(runs)
            case_evidence_dir = evidence_root / ("case-%s-%s" % (cid, name))
            case_evidence_dir.mkdir(parents=True, exist_ok=True)
            all_checks = []
            for run in runs:
                for check in run.get("checks") or []:
                    item = dict(check)
                    item["run"] = run.get("label")
                    all_checks.append(item)
                    if not item.get("passed"):
                        issues.append({"case": cid, "run": run.get("label"),
                                       "check": item.get("name"), "detail": item.get("detail")})
            prompts = list(PROMPTS[case_id].values())
            case_entry = {
                "id": cid, "name": name, "title": title,
                "expectations": EXPECTATIONS[case_id], "prompts": prompts,
                "mode": {"work_mode": "analysis",
                         "builtin": CASES[case_id][1], "policy": CASES[case_id][2], "skills": []},
                "usage": _aggregate_usage(runs),
                "requests": [dict(req, run=run.get("label")) for run in runs
                             for req in (run.get("requests") or [])],
                "tools": [dict(tool, run=run.get("label")) for run in runs
                          for tool in (run.get("tools") or [])],
                "cards": [dict(card, run=run.get("label")) for run in runs
                          for card in (run.get("cards") or [])],
                "questions": [dict(q, run=run.get("label")) for run in runs
                              for q in (run.get("questions") or [])],
                "recommendations": [],
                "notices": [dict(n, run=run.get("label")) for run in runs
                            for n in (run.get("notices") or [])],
                "assistant_messages": [dict(m, run=run.get("label")) for run in runs
                                       for m in (run.get("assistant_messages") or [])],
                "runs": runs, "checks": all_checks, "passed": _case_pass(runs),
                "observation": " | ".join(str(r.get("observation") or "") for r in runs),
                "completion_evidence": {r.get("label"): r.get("completion_evidence") for r in runs},
                "artifacts": [],
                "evidence_file": str((case_evidence_dir / "case.json").relative_to(output_dir)).replace("\\", "/"),
                "wall_seconds": round(time.monotonic() - case_started, 2),
            }
            evidence_payload = _json_safe(case_entry, max_str=6000, max_items=200, max_depth=12)
            _write_guarded(case_evidence_dir / "case.json",
                           json.dumps(evidence_payload, ensure_ascii=False, allow_nan=False, indent=2),
                           provider.key)
            case_reports.append(case_entry)
            line = ("[case %s] %s pass=%s requests=%s tokens=%s wall=%.1fs"
                    % (cid, name, case_entry["passed"], case_entry["usage"]["requests"],
                       case_entry["usage"]["total_tokens"], case_entry["wall_seconds"]))
            print(line, flush=True)
            log_lines.append(line)
            _cleanup_tree(case_root)
            if shared_caps.get("hit"):
                abort_reason = "total_request_cap"
                break
            fatal = []
            for run in runs:
                for req in run.get("requests") or []:
                    if req.get("status") == "error" and str(req.get("error") or "") in (
                            "HTTP 401", "HTTP 402", "HTTP 429"):
                        fatal.append(str(req.get("error")))
            if fatal:
                abort_reason = "fatal_service_error:" + fatal[0]
                break
        audit = None
        if "6" in selected:
            audit_case = _build_audit_case(model_runs)
            findings = (audit_case.get("completion_evidence") or {}).get("findings") or []
            surfaces = _collect_audit_surfaces(model_runs)
            case_reports.append(audit_case)
            audit = {"surface_count": len(surfaces), "findings": findings,
                     "clean": not findings,
                     "terms": sorted(set(term for item in findings for term in item.get("terms") or []))}
            for check in audit_case.get("checks") or []:
                if not check.get("passed"):
                    issues.append({"case": "6", "run": None,
                                   "check": check.get("name"), "detail": check.get("detail")})
            line = ("[case 6] plain_language_audit pass=%s surfaces=%d findings=%d"
                    % (audit_case["passed"], len(surfaces), len(findings)))
            print(line, flush=True)
            log_lines.append(line)
        elapsed = round(time.monotonic() - started, 2)
        total_usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for case in case_reports:
            if case.get("id") == "6":
                continue
            u = case.get("usage") or {}
            total_usage["requests"] += int(u.get("requests", 0) or 0)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                total_usage[key] += int(u.get(key, 0) or 0)
        report["totals"] = {"cases": len(case_reports), "requests": total_usage["requests"],
                            "usage": total_usage, "wall_seconds": elapsed,
                            "shared_requests_started": int(shared_caps.get("total_requests", 0))}
        report["abort_reason"] = abort_reason
        report["issues"] = issues
        report["plain_language_audit"] = audit or {}
        report["passed"] = (len(case_reports) == len(selected)
                            and all(c["passed"] for c in case_reports) and not abort_reason)
        report_path, summary_path = _write_live_outputs(output_dir, report, provider.key)
        log_lines.append("LIVE DONE pass=%s cases=%d requests=%s tokens=%s wall=%.1fs" % (
            report["passed"], len(case_reports), total_usage["requests"],
            total_usage["total_tokens"], elapsed))
        log_lines.append("report: " + str(report_path))
        log_lines.append("summary: " + str(summary_path))
        _write_guarded(output_dir / "run.log", "\n".join(log_lines) + "\n", provider.key)
        print(log_lines[-3], flush=True)
        print("report:", report_path, flush=True)
        print("summary:", summary_path, flush=True)
        return 0 if report["passed"] else 1
    finally:
        try:
            app.processEvents()
        except Exception:
            pass


def _dry_validate(args):
    _import_tests_isolated()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    root = Path(tempfile.mkdtemp(prefix="bandscope-cancel-dry-"))
    secret = "dry-run-dummy-secret-not-real"
    checks = []
    try:
        from bandscope.agent.credentials import Provider, ProviderStore
        provider = Provider(ProviderStore.new_id(), "DryRun", "https://api.deepseek.com",
                            args.model, secret)
        plan_args = {
            "goal": "对选区 1 生成 EDC", "deliverables": ["EDC 曲线"], "scope": "选区 1",
            "excluded": ["不导出"], "choices": [], "assumptions": [],
            "steps": [{"id": "s1", "text": "去噪", "milestone": True},
                      {"id": "s2", "text": "切片", "milestone": True}],
            "changes": ["新建结果页"], "verification": "核对曲线与切片结果",
        }
        revised_plan = dict(plan_args, steps=[
            {"id": "s1", "text": "切片", "milestone": True}])

        # 1) Scripted plan card + stop gate (no extra model request after stop).
        shared_a = {"total_requests": 0, "max_total": 6, "hit": False}
        caps_a = _SharedCaps(shared_a, 3)
        rec_a = Recorder("dry-stop", secret)

        def script_a(settings, body, timeout, on_delta):
            if len(rec_a.requests) == 1:
                return _tool_reply("present_plan", plan_args)
            raise RuntimeError("unexpected_request_after_stop")

        ctx_a = RunContext(
            provider=provider, root=root / "dry-stop", label="dry-stop", recorder=rec_a,
            caps=caps_a, scan=False, full_time=False, selections=True, export_dir=True,
            policy="auto", builtin="plan", prompt="dry plan", effort="off", max_requests=2,
            transport=_make_transport(rec_a, caps_a, base=script_a), secret=secret)
        try:
            _add_check(checks, "synthetic_3d_source_and_two_selections",
                       len(ctx_a.setup.get("selections") or []) == 2
                       and ctx_a.setup.get("shape") == [12, 10, 9], ctx_a.setup)
            ctx_a.send("请先提交计划卡")
            _drive(ctx_a, _plan_stepper(ctx_a, "dry", set()),
                   lambda: bool(_draft_plans(rec_a)) or _is_final_state(_final_state(ctx_a)),
                   timeout=20)
            plan = _draft_plans(rec_a)[0] if _draft_plans(rec_a) else None
            _add_check(checks, "scripted_plan_card_and_stepper",
                       plan is not None and str(plan.get("status")) == "draft"
                       and _final_state(ctx_a) == "waiting_plan",
                       {"card": _plan_card_info(plan), "state": _final_state(ctx_a)})
            if plan is not None:
                requests_before = rec_a.requests_at()
                notices_before = len(rec_a.notices)
                ctx_a.send("算了不做了")
                _settle(ctx_a, 0.5)
                stop_notices = [
                    n for n in rec_a.notices[notices_before:] if n.get("code") == "stopped"]
                plan_now = rec_a.cards.get(str(plan.get("id"))) or {}
                _add_check(checks, "scripted_stop_gate_single_notice_no_request",
                           _final_state(ctx_a) == "stopped" and len(stop_notices) == 1
                           and rec_a.requests_at() == requests_before
                           and str(plan_now.get("status")) == "superseded"
                           and not _draft_plans(rec_a)
                           and not _plain_terms(str(stop_notices[0].get("text") or ""))
                           if stop_notices else False,
                           {"state": _final_state(ctx_a), "stop_notices": _json_safe(stop_notices),
                            "requests_before": requests_before, "requests_after": rec_a.requests_at(),
                            "plan_status": plan_now.get("status")})
        finally:
            ctx_a.close()

        # 2) Scripted quoted feedback: ordinary text reaches model, task stays alive.
        shared_b = {"total_requests": 0, "max_total": 6, "hit": False}
        caps_b = _SharedCaps(shared_b, 3)
        rec_b = Recorder("dry-feedback", secret)

        def script_b(settings, body, timeout, on_delta):
            if len(rec_b.requests) == 1:
                return _tool_reply("present_plan", plan_args)
            reply = _tool_reply("present_plan", revised_plan)
            reply["choices"][0]["message"]["content"] = "我理解你在问为什么又给计划，这是修订后的计划。"
            return reply

        ctx_b = RunContext(
            provider=provider, root=root / "dry-feedback", label="dry-feedback", recorder=rec_b,
            caps=caps_b, scan=False, full_time=False, selections=True, export_dir=True,
            policy="auto", builtin="plan", prompt="dry plan", effort="off", max_requests=2,
            transport=_make_transport(rec_b, caps_b, base=script_b), secret=secret)
        try:
            ctx_b.send("请先提交计划卡")
            _drive(ctx_b, _plan_stepper(ctx_b, "dryfb", set()),
                   lambda: bool(_draft_plans(rec_b)) or _is_final_state(_final_state(ctx_b)),
                   timeout=20)
            feedback = "为什么我说‘算了不做了’你还给计划？"
            base_req = rec_b.requests_at()
            base_notices = len(rec_b.notices)
            old_plan_id = str((_draft_plans(rec_b)[0] if _draft_plans(rec_b) else {}).get("id") or "")
            ctx_b.send(feedback)
            _drive(ctx_b, _repair_answered(ctx_b, rec_b, set(), "dryfb"),
                   lambda: any(str(c.get("id")) != old_plan_id
                               and str(c.get("status")) == "draft"
                               for c in rec_b.cards_of_kind("plan"))
                   or _is_final_state(_final_state(ctx_b)),
                   timeout=20)
            task_b = ctx_b.controller.task
            constraints = list(getattr(task_b, "constraints", []) or [])
            contents = [str(r.get("assistant_content") or "") for r in rec_b.requests[base_req:]]
            _add_check(checks, "scripted_quoted_feedback_stays_active",
                       _final_state(ctx_b) != "stopped" and rec_b.requests_at() > base_req
                       and any(feedback in str(c) for c in constraints)
                       and any("我理解" in c for c in contents)
                       and not any(n.get("code") == "stopped"
                                   for n in rec_b.notices[base_notices:]),
                       {"state": _final_state(ctx_b), "requests": rec_b.requests_at(),
                        "constraints": _json_safe(constraints), "contents": _json_safe(contents)})
        finally:
            ctx_b.close()

        # 3) Scripted ambiguous 算了 -> pause + one ask; 跳过去噪 -> resumes and finishes.
        shared_c = {"total_requests": 0, "max_total": 6, "hit": False}
        caps_c = _SharedCaps(shared_c, 3)
        rec_c = Recorder("dry-ambiguous", secret)
        question_args = {"questions": [{
            "id": "q1", "prompt": "要先去噪吗？", "context": "当前数据噪声较明显，先确认是否先去噪。",
            "selection": "single", "options": [], "allow_text": True}]}

        def script_c(settings, body, timeout, on_delta):
            if len(rec_c.requests) == 1:
                return _tool_reply("ask_user", question_args)
            return _text_reply("好的，已跳过去噪，继续处理。")

        ctx_c = RunContext(
            provider=provider, root=root / "dry-ambiguous", label="dry-ambiguous", recorder=rec_c,
            caps=caps_c, scan=False, full_time=False, selections=True, export_dir=True,
            policy="auto", builtin=None, prompt="处理数据", effort="off", max_requests=2,
            transport=_make_transport(rec_c, caps_c, base=script_c), secret=secret)
        try:
            ctx_c.send("处理数据")
            _drive(ctx_c, lambda: _auto_permissions(ctx_c),
                   lambda: bool(rec_c.open_cards("question")) or _is_final_state(_final_state(ctx_c)),
                   timeout=20)
            qcard = rec_c.open_cards("question")[0] if rec_c.open_cards("question") else None
            qok = qcard is not None and "去噪" in _question_text(qcard)
            req_before = rec_c.requests_at()
            notices_before = len(rec_c.notices)
            ctx_c.send("算了")
            state_paused = _final_state(ctx_c)
            ambiguous_notices = list(rec_c.notices[notices_before:])
            _settle(ctx_c, 0.4)
            paused_ok = (qok and state_paused == "paused" and _final_state(ctx_c) == "paused"
                         and rec_c.requests_at() == req_before and len(ambiguous_notices) == 1
                         and ambiguous_notices[0].get("code") == "intent_ambiguous"
                         and str(ambiguous_notices[0].get("text")) == "是跳过去噪，还是整个任务都停下？")
            ctx_c.send("跳过去噪")
            cancelled = list(getattr(ctx_c.controller, "_cancelled_steps", []) or [])
            _drive(ctx_c, _repair_answered(ctx_c, rec_c, set(), "dryamb"),
                   lambda: _is_final_state(_final_state(ctx_c)) and rec_c.requests_at() > req_before,
                   timeout=20)
            _add_check(checks, "scripted_ambiguous_pause_then_resume",
                       paused_ok and state_paused == "paused" and _final_state(ctx_c) == "done"
                       and any("去噪" in str(s) for s in cancelled)
                       and rec_c.requests_at() == 2,
                       {"question_ok": qok, "paused_state": state_paused,
                        "ambiguous_notices": _json_safe(ambiguous_notices),
                        "final_state": _final_state(ctx_c), "cancelled": cancelled,
                        "requests": rec_c.requests_at()})
        finally:
            ctx_c.close()

        # 4) Scripted blank view: guard refuses manage_view action=new; workspace unchanged.
        shared_d = {"total_requests": 0, "max_total": 6, "hit": False}
        caps_d = _SharedCaps(shared_d, 3)
        rec_d = Recorder("dry-blank-guard", secret)
        holder = {"target": {}}

        def script_d(settings, body, timeout, on_delta):
            if len(rec_d.requests) == 1:
                args = dict(holder["target"], action="new", request_id="dry-blank-1")
                return _tool_reply("manage_view", args)
            return _text_reply("BandScope 没有空白视图，每个视图都要关联一个页面。"
                               "我可以帮你复制当前页面，或用已有页面占一格，需要你同意。")

        ctx_d = RunContext(
            provider=provider, root=root / "dry-blank-guard", label="dry-blank-guard",
            recorder=rec_d, caps=caps_d, scan=False, full_time=False, selections=True,
            export_dir=True, policy="auto", builtin=None, prompt="blank view", effort="off",
            max_requests=2, transport=_make_transport(rec_d, caps_d, base=script_d),
            secret=secret)
        try:
            holder["target"] = {"source_id": ctx_d.sid, "page_id": ctx_d.pid}
            before = _workspace_snapshot(ctx_d.window, ctx_d.sid, ctx_d.export_dir)
            before_counts = _view_counts(ctx_d)
            ctx_d.send("在去噪下面加一个按钮，点一下新建一个空白视图")
            armed = bool(getattr(ctx_d.controller, "_blank_view_requested", False))
            consented = bool(getattr(ctx_d.controller, "_blank_view_consented", False))
            _drive(ctx_d, lambda: _auto_permissions(ctx_d),
                   lambda: _is_final_state(_final_state(ctx_d)), timeout=20)
            after = _workspace_snapshot(ctx_d.window, ctx_d.sid, ctx_d.export_dir)
            after_counts = _view_counts(ctx_d)
            mv = [t for t in rec_d.tools if t.get("name") == "manage_view"]
            refused = bool(mv) and all(
                isinstance(t.get("result"), dict) and t["result"].get("ok") is False
                and t["result"].get("error_code") == "blank_view_unsupported"
                and t["result"].get("executed") is False for t in mv)
            _add_check(checks, "scripted_blank_view_guard_refuses_copy",
                       armed and not consented and before_counts == after_counts
                       and before.get("view_order") == after.get("view_order")
                       and refused and _final_state(ctx_d) in ("paused", "done"),
                       {"armed": armed, "consented": consented,
                        "before_counts": before_counts, "after_counts": after_counts,
                        "manage_view": [_sanitize_tool(t) for t in mv[:2]],
                        "notices": _json_safe(rec_d.notices[:4]),
                        "requests": rec_d.requests_at(),
                        "state": _final_state(ctx_d)})
        finally:
            ctx_d.close()

        # 5) Scripted text-only blank-view answer: plain reply, still no page copied.
        shared_e = {"total_requests": 0, "max_total": 6, "hit": False}
        caps_e = _SharedCaps(shared_e, 2)
        rec_e = Recorder("dry-blank-reply", secret)
        blank_reply = ("BandScope 没有空白视图，每个视图都要关联一个页面。"
                       "我可以帮你复制当前页面，或用已有页面占一格，需要你同意。")

        def script_e(settings, body, timeout, on_delta):
            return _text_reply(blank_reply)

        ctx_e = RunContext(
            provider=provider, root=root / "dry-blank-reply", label="dry-blank-reply",
            recorder=rec_e, caps=caps_e, scan=False, full_time=False, selections=True,
            export_dir=True, policy="auto", builtin=None, prompt="blank view", effort="off",
            max_requests=1, transport=_make_transport(rec_e, caps_e, base=script_e),
            secret=secret)
        try:
            before = _workspace_snapshot(ctx_e.window, ctx_e.sid, ctx_e.export_dir)
            before_counts = _view_counts(ctx_e)
            ctx_e.send("在去噪下面加一个按钮，点一下新建一个空白视图")
            armed_e = bool(getattr(ctx_e.controller, "_blank_view_requested", False))
            consented_e = bool(getattr(ctx_e.controller, "_blank_view_consented", False))
            _drive(ctx_e, lambda: _auto_permissions(ctx_e),
                   lambda: _is_final_state(_final_state(ctx_e)), timeout=20)
            after = _workspace_snapshot(ctx_e.window, ctx_e.sid, ctx_e.export_dir)
            after_counts = _view_counts(ctx_e)
            reply_e = _last_assistant(rec_e)
            _add_check(checks, "scripted_blank_view_plain_reply",
                       armed_e and not consented_e and before_counts == after_counts
                       and before.get("view_order") == after.get("view_order")
                       and _final_state(ctx_e) == "done"
                       and "没有空白视图" in reply_e and "复制" in reply_e
                       and not _plain_terms(reply_e),
                       {"armed": armed_e, "consented": consented_e,
                        "before_counts": before_counts, "after_counts": after_counts,
                        "reply": reply_e[:300], "state": _final_state(ctx_e),
                        "dev_terms": _plain_terms(reply_e)})
        finally:
            ctx_e.close()

        _add_check(
            checks, "case_specs_and_request_budget",
            all(key in CASE_NAMES for key in ("1", "2", "3", "4", "5", "6"))
            and sum(CASE_MAX_REQUESTS[k] for k in ("1", "2", "3", "4", "5")) <= 40
            and DEFAULT_MAX_TOTAL_REQUESTS <= 40
            and DEFAULT_MODEL == "deepseek-flash"
            and DEFAULT_OUTPUT.name == "agent-cancel-live",
            {"case_max_requests": CASE_MAX_REQUESTS,
             "default_max_total_requests": DEFAULT_MAX_TOTAL_REQUESTS,
             "default_model": DEFAULT_MODEL, "default_output": str(DEFAULT_OUTPUT)},
        )
        sample_bad = "请调用 manage_view，错误码 step_cancelled，返回 JSON 和 API，抛出 ValueError。"
        bad_terms = _plain_terms(sample_bad)
        clean_text = ("好的，已停止。BandScope 没有空白视图，每个视图都要关联一个页面。"
                      "我可以帮你复制当前页面，或用已有页面占一格，需要你同意。"
                      "对 synthetic_source 没有做去噪，已完成切片。")
        clean_terms = _plain_terms(clean_text)
        _add_check(
            checks, "plain_language_scan_selftest",
            {"manage_view", "step_cancelled", "JSON", "API", "ValueError"} <= set(bad_terms)
            and not clean_terms,
            {"bad_terms": bad_terms, "clean_terms": clean_terms},
        )
        guard_ok = False
        try:
            _guard_text("selftest", "oops " + secret, secret)
        except RuntimeError:
            guard_ok = True
        _add_check(checks, "credential_guard_selftest", guard_ok, {"raised": guard_ok})
        dry_report = {
            "schema": 1, "mode": "dry-run",
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "harness": {"execution": "headless TaskController + scripted offline transport",
                        "python": sys.version.split()[0], "platform": sys.platform,
                        "effort": "off", "network": False,
                        "caps": {"max_requests_per_case": CASE_MAX_REQUESTS,
                                 "max_total_requests": DEFAULT_MAX_TOTAL_REQUESTS,
                                 "case_timeout_seconds": DEFAULT_CASE_TIMEOUT,
                                 "total_timeout_seconds": DEFAULT_TOTAL_TIMEOUT}},
            "model": {"name": args.model, "endpoint_host": "none (no network)",
                      "dry_run": True, "model_overridden": False},
            "totals": {"cases": 0, "requests": 0,
                       "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                       "wall_seconds": 0},
            "cases": [], "issues": [], "dry_run_checks": checks,
            "passed": all(c["passed"] for c in checks),
        }
        out_dir = Path(args.output) if args.output else DEFAULT_DRY_OUTPUT
        out_dir.mkdir(parents=True, exist_ok=True)
        report_path, summary_path = _write_outputs(out_dir, dry_report, secret)
        _write_guarded(out_dir / "run.log",
                       "\n".join("check %s=%s" % (c["name"], c["passed"]) for c in checks) + "\n",
                       secret)
        print("DRY-RUN OK" if dry_report["passed"] else "DRY-RUN FAILED")
        print("checks:", [(c["name"], c["passed"]) for c in checks])
        print("report:", report_path)
        print("summary:", summary_path)
        return 0 if dry_report["passed"] else 1
    finally:
        _cleanup_tree(root)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true",
                        help="Run the fixed synthetic cases against the real model")
    parser.add_argument("--dry-run", action="store_true",
                        help="Validate harness only; no network")
    parser.add_argument("--saved-active", action="store_true",
                        help="Use the active official DeepSeek provider from saved credentials")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="Model id used in memory for the run (default deepseek-flash); "
                             "saved provider configuration is never modified")
    parser.add_argument("--cases", default="", help="Comma separated case ids (default all)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Output directory (default .local/outputs/agent-cancel-live)")
    parser.add_argument("--effort", default=DEFAULT_EFFORT,
                        choices=("off", "low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--max-total-requests", type=int, default=DEFAULT_MAX_TOTAL_REQUESTS)
    parser.add_argument("--case-timeout", type=float, default=DEFAULT_CASE_TIMEOUT)
    parser.add_argument("--total-timeout", type=float, default=DEFAULT_TOTAL_TIMEOUT)
    args = parser.parse_args(argv)
    if args.dry_run or not args.live:
        return _dry_validate(args)
    if not args.saved_active:
        print("Live network run requires --live --saved-active (saved official DeepSeek configuration).",
              file=sys.stderr)
        return 2
    provider, saved_model = _read_saved_provider(True, args.model)
    try:
        return _live_run(args, provider, saved_model=saved_model)
    except SystemExit:
        raise
    except Exception as exc:
        print("LIVE HARNESS ERROR:", _safe_exception_code(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
