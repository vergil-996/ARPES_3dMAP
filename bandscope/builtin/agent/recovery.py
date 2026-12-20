"""Batch admission, bounded correction and redacted tool diagnostics (no Qt)."""
import hashlib
import json
import re
from typing import Mapping

from .tools import Rejected, failure, invalid, is_write


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def operation_key(name, args):
    return fingerprint([name, {k: v for k, v in args.items() if k != "request_id"}])


def measurement_receipt(result):
    """Compact repeated probes without dropping actual windows, evidence, axes, or delivery refs."""
    receipt = {k: v for k, v in result.items() if k not in ("summary",)}
    # Current measurements already bound trace summaries and peak lists.
    measured = result.get("measured")
    if isinstance(measured, Mapping):
        for key in ("peak", "half_max", "peaks"):
            if key in measured and receipt.get(key) == measured[key]:
                receipt.pop(key, None)
    return receipt


def _object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def _reject_constant(_value):
    raise ValueError("non-finite JSON")


MAX_ARGUMENTS_CHARS = 65536


def _arguments(raw):
    if isinstance(raw, str) and len(raw) > MAX_ARGUMENTS_CHARS:
        raise invalid(
            "arguments",
            f"工具参数 JSON 总长度不能超过 {MAX_ARGUMENTS_CHARS} 个字符",
            "arguments_too_long",
            "请缩小修改范围或拆分为独立步骤后重试，禁止截断后执行。",
        )
    try:
        if isinstance(raw, str):
            return json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        pass
    raise invalid("arguments", "完整 JSON 对象，键名不能重复", "invalid_json")


_PROJECT_ID = re.compile(r"[a-z][a-z0-9_.-]{1,63}")


def _type_summary(rule):
    """One short declared-type hint for a schema property."""
    if not isinstance(rule, Mapping):
        return "JSON"
    kind = str(rule.get("type") or "JSON")
    if "enum" in rule:
        values = [str(item)[:32] for item in rule["enum"][:12]]
        return f"{kind} 枚举[" + "/".join(values) + "]"
    if kind == "array":
        items = rule.get("items")
        base = "array<" + (_type_summary(items) if isinstance(items, Mapping) else "JSON") + ">"
        low, high = rule.get("minItems"), rule.get("maxItems")
        if low is not None or high is not None:
            return f"{base}[{low if low is not None else 0},{high if high is not None else '∞'}]"
        return base
    if kind == "string":
        if "pattern" in rule:
            return "string(pattern " + str(rule["pattern"])[:80] + ")"
        return "string"
    if kind in ("integer", "number"):
        low, high = rule.get("minimum"), rule.get("maximum")
        if low is not None and high is not None:
            return f"{kind}[{low},{high}]"
        if low is not None:
            return f"{kind}>={low}"
        if high is not None:
            return f"{kind}<={high}"
        return kind
    return kind


def _admit_receipt(exc, name, tool, context):
    """Schema and project hints for a schema-validation failure receipt."""
    receipt = exc.receipt()
    if receipt.get("error_code") != "invalid_arguments":
        return receipt
    receipt["tool"] = name
    schema = tool.schema() if hasattr(tool, "schema") else {}
    schema = schema if isinstance(schema, Mapping) else {}
    receipt["required_fields"] = [str(field) for field in (schema.get("required") or ())
                                  if isinstance(field, str)]
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        receipt["field_types"] = {str(field): _type_summary(rule)
                                  for field, rule in list(properties.items())[:32]
                                  if isinstance(field, str)}
    else:
        receipt["field_types"] = {}
    if isinstance(context, Mapping) and context.get("work_mode") == "authoring":
        if receipt.get("reason") == "arguments_too_long":
            hint = "请缩小修改范围或拆分为独立步骤，大文件修改请优先使用 search_project_files、分段 read_project_file 和 edit_project_file。"
            existing = str(receipt.get("next_action") or "").strip()
            receipt["next_action"] = (existing + " " + hint).strip() if existing else hint
        project_id = context.get("project_id")
        project_id = project_id.strip() if isinstance(project_id, str) else ""
        if _PROJECT_ID.fullmatch(project_id):
            receipt["current_project_id"] = project_id
            hint = f"当前工程 id 为 {project_id}，需要 project_id 时请把 project_id 设为该值。"
            existing = str(receipt.get("next_action") or "").strip()
            receipt["next_action"] = (existing + " " + hint).strip() if existing else hint
    return receipt


def admit(calls, tools, *, context=None):
    """Validate IDs atomically. Bad arguments get a paired, recoverable receipt."""
    if not isinstance(calls, list) or len(calls) > 64:
        raise Rejected("unexpected_tools")
    ids = set()
    clean, pending, errors = [], [], {}
    for call in calls:
        call_id = call.get("id") if isinstance(call, dict) else None
        if (not isinstance(call_id, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,200}", call_id)
                or call_id in ids):
            raise Rejected("unpaired_calls")
        ids.add(call_id)
        fn = call.get("function")
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or fn["name"] not in tools:
            raise Rejected("unknown_tool")
        name = fn["name"]
        args = {}
        try:
            args = _arguments(fn.get("arguments"))
            tools[name].validate(args)
        except Rejected as exc:
            errors[call_id] = _admit_receipt(exc, name, tools[name], context)
            if not isinstance(args, dict):
                args = {}
        clean.append(dict(id=call_id, type="function", function=dict(
            name=name, arguments="{}" if call_id in errors else json.dumps(args))))
        pending.append((call_id, name, args))
    return clean, pending, errors


class Recovery:
    """One turn. Return tool errors to the model; only stop on true infinite loops."""

    MAX_IDENTICAL_STREAK = 8

    def __init__(self):
        self.attempts = {}
        self.rounds = 0
        self.stop = ""
        self.last_failure = None
        self.stale_steps = set()
        self._streak_key = None
        self._streak_count = 0
        self.begin({})

    def begin(self, errors):
        self.errors = errors
        self.failed = False
        self.recovering = False
        self.failed_targets = set()
        self.failed_write = False

    def before(self, call_id, name, args):
        if self.stop:
            return failure("not_executed", reason=self.stop, executed=False)
        if call_id in self.errors:
            return self.errors[call_id]
        target = (args.get("source_id"), args.get("page_id"))
        if self.failed_write and (is_write(name, args) or target in self.failed_targets):
            return failure("not_executed", reason="dependency_failed", executed=False,
                           next_action="先修正失败的写入步骤，取得真实回执后再继续。")
        return None

    def after(self, name, args, result):
        if result["ok"]:
            self._streak_key = None
            self._streak_count = 0
            if self.stale_steps:
                for stale_step in self.stale_steps:
                    self.attempts.pop(stale_step, None)
                self.stale_steps.clear()
            return
        if result["error_code"] == "not_executed":
            return
        self.failed = True
        code = result["error_code"]
        self.last_failure = name, result
        target = tuple(v if isinstance(v, str) else None
                       for v in (args.get("source_id"), args.get("page_id")))
        self.failed_targets.add(target)
        self.failed_write |= is_write(name, args)
        if code == "not_authorized":
            reason = str(result.get("reason") or "")
            if reason in ("user_declined", "declined"):
                self.stop = "declined"
                return
            recoverable_reasons = (
                "target_mismatch", "wrong_target", "project_mismatch",
                "source_mismatch", "page_mismatch",
            )
            if (reason in recoverable_reasons and result.get("executed") is False
                    and not result.get("requires_user")):
                # Confirmed non-executed target mismatch under valid auth: allow bounded re-generation.
                pass
            else:
                self.stop = "not_authorized"
                return
        elif code in {"declined", "revoked", "write_unknown", "request_conflict",
                      "source_closing", "source_not_found", "page_not_found", "source_page_mismatch",
                      "result_missing", "decision_required"} or result.get("requires_user"):
            self.stop = code
            return
        elif code == "image_declined":
            return
        step = fingerprint([name, target, args.get("action"), args.get("control_id"), args.get("operation")])
        if code == "stale_target":
            self.stale_steps.add(step)
        attempt = (result.get("reason", code), result.get("field"), operation_key(name, args))
        self.attempts.setdefault(step, set()).add(attempt)
        streak_key = (step, attempt)
        if streak_key == self._streak_key:
            self._streak_count += 1
        else:
            self._streak_key = streak_key
            self._streak_count = 1
        if self._streak_count >= self.MAX_IDENTICAL_STREAK:
            self.stop = "recovery_limit"
            return
        if not self.recovering:
            self.rounds += 1
            self.recovering = True
