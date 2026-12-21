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


def resource_keys(name, args):
    """Extract normalized resource dependency keys for a tool call (empty when ambiguous)."""
    if not isinstance(args, Mapping):
        return frozenset()
    keys = set()
    # Direct resource identifiers.
    for field in ("source_id", "page_id", "parent_page_id", "other_page_id", "source_page_id",
                  "view_id", "other_view_id", "target_view_id", "result_id", "filename"):
        val = args.get(field)
        if isinstance(val, str) and val.strip():
            keys.add((field.replace("parent_", "").replace("other_", "").replace("source_page_", "page_")
                      .replace("target_", ""), val.strip()))
    # Project + file path scoped together when both exist so sibling files stay independent.
    project_id = args.get("project_id")
    path = args.get("path")
    if isinstance(project_id, str) and project_id.strip():
        pid = project_id.strip()
        if isinstance(path, str) and path.strip():
            keys.add(("project_file", f"{pid}:{path.strip()}"))
        else:
            keys.add(("project_id", pid))
    return frozenset(keys)


def _output_resource_keys(name, args):
    """Keys that a call might mutate or produce (used for transitive blocking)."""
    keys = set(resource_keys(name, args))
    # Explicit write target overrides read-only source fallback when present.
    return frozenset(keys)


def _is_ambiguous_write(name, args):
    """True when a write lacks explicit resource identity, so independence cannot be proven."""
    if not is_write(name, args):
        return False
    return not resource_keys(name, args)


def _gap_key(name, args):
    """Stable gap identity for per-gap bounded recovery (excludes request_id and sensitive values)."""
    target = sorted(f"{k}={v}" for k, v in resource_keys(name, args))
    action = str(args.get("action") or args.get("operation") or args.get("control_id") or "") if isinstance(args, Mapping) else ""
    return fingerprint([str(name or ""), target, action])[:24]


#: Error codes considered deterministic when inputs are repeated verbatim.
DETERMINISTIC_FAILURE_CODES = frozenset({
    "invalid_arguments", "unsupported_page_kind", "unsupported_format",
    "file_exists", "invalid_selection", "no_selections", "invalid_value",
    "invalid_destination", "protected_page",
})

#: Read-only inspection tools safe to run even when a write target is unknown/paused.
READ_ONLY_RECONCILE_TOOLS = frozenset({
    "get_workspace", "describe_page", "inspect_controls", "list_page_types",
    "list_plugin_actions", "describe_plugin_action", "query_plugin_api",
    "inspect_plugin_contracts", "list_projects", "find_project",
    "search_project_files", "read_project_file", "diff_project", "check_project",
    "task_status", "task_stop",
})


class Recovery:
    """Bounded, dependency-aware recovery across a turn and persisted across resumes.

    Key guarantees:
    - Unknown or failed writes block ONLY dependent/ambiguous steps (transitively),
      allowing independent explicitly-authorized work to proceed once.
    - Deterministic identical repeats are blocked without executing and still
      consume the gap's correction budget (default 3 consecutive no-progress tries).
    - Unrelated successful tool calls NEVER reset another gap's failure count.
    - ``export_state()`` / ``load_state()`` persist unresolved counts across restarts.
    """

    MAX_IDENTICAL_STREAK = 8
    MAX_GAP_CORRECTIONS = 3

    def __init__(self, initial_state=None):
        self.attempts = {}
        self.rounds = 0
        self.stop = ""
        self.last_stop_details = {}
        self.last_failure = None
        self.stale_steps = set()
        self._streak_key = None
        self._streak_count = 0
        # Phase 4: dependency-scoped blocking sets (resource tuples).
        self.blocked_resources = set()          # persistent (unknown writes & paused gaps)
        self.batch_failed_resources = set()     # current-batch only (cleared on begin())
        self.unknown_write_resources = set()    # persistent until reconciled
        self._has_ambiguous_unknown = False
        self._has_ambiguous_failure = False
        self._admission_failed_ids = set()
        # Phase 5: per-gap no-progress counters & deterministic op blocks (persisted).
        self.gap_counts = {}
        self.paused_gaps = set()
        self.blocked_deterministic = set()
        # Follow-up Stage 4: bounded verification protocol (update_goal) tracking (persisted).
        self.goal_gap_counts = {}
        self.goal_paused_gaps = set()
        self.goal_failed_digests = {}
        self.begin({})
        if isinstance(initial_state, Mapping):
            self.load_state(initial_state)

    def _set_stop(self, code, name="", result=None):
        self.stop = str(code or "")
        src = result if isinstance(result, Mapping) else {}
        details = {"code": self.stop}
        if name:
            details["tool"] = str(name)[:80]
        for key in ("reason", "message", "next_action", "field"):
            val = src.get(key)
            if isinstance(val, str) and val.strip():
                details[key] = val.strip()[:400]
        if isinstance(src.get("executed"), bool):
            details["executed"] = src["executed"]
        self.last_stop_details = details

    def export_state(self):
        """Export redacted, JSON-safe recovery state for TaskRecord.retry_state."""
        return {
            "gap_counts": {str(k): int(v) for k, v in self.gap_counts.items() if isinstance(v, int) and v > 0},
            "paused_gaps": sorted(str(k) for k in self.paused_gaps),
            "blocked_deterministic": sorted(str(k) for k in self.blocked_deterministic)[-64:],
            "blocked_resources": [[str(k), str(v)] for k, v in sorted(self.blocked_resources)[:64]],
            "unknown_write_resources": [[str(k), str(v)] for k, v in sorted(self.unknown_write_resources)[:64]],
            "has_ambiguous_unknown": bool(self._has_ambiguous_unknown),
            "goal_gap_counts": {str(k): int(v) for k, v in self.goal_gap_counts.items() if isinstance(v, int) and v > 0},
            "goal_paused_gaps": sorted(str(k) for k in self.goal_paused_gaps),
            "goal_failed_digests": {str(k): sorted(set(str(x) for x in v))[-16:]
                                    for k, v in self.goal_failed_digests.items()
                                    if isinstance(v, (list, tuple, set)) and v},
        }

    def load_state(self, data):
        """Restore persisted recovery state (safe on missing/older/corrupt fields)."""
        if not isinstance(data, Mapping):
            return
        raw_counts = data.get("gap_counts")
        if isinstance(raw_counts, Mapping):
            for k, v in raw_counts.items():
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    self.gap_counts[str(k)] = v
        raw_paused = data.get("paused_gaps")
        if isinstance(raw_paused, (list, tuple, set)):
            self.paused_gaps = {str(k) for k in raw_paused if isinstance(k, str) and k}
        raw_det = data.get("blocked_deterministic")
        if isinstance(raw_det, (list, tuple, set)):
            self.blocked_deterministic = {str(k) for k in raw_det if isinstance(k, str) and k}
        for attr in ("blocked_resources", "unknown_write_resources"):
            raw = data.get(attr)
            if isinstance(raw, (list, tuple)):
                parsed = set()
                for pair in raw:
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        parsed.add((str(pair[0]), str(pair[1])))
                setattr(self, attr, parsed)
        if isinstance(data.get("has_ambiguous_unknown"), bool):
            self._has_ambiguous_unknown = data["has_ambiguous_unknown"]
        raw_gcounts = data.get("goal_gap_counts")
        if isinstance(raw_gcounts, Mapping):
            for k, v in raw_gcounts.items():
                if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
                    self.goal_gap_counts[str(k)] = v
        raw_gpaused = data.get("goal_paused_gaps")
        if isinstance(raw_gpaused, (list, tuple, set)):
            self.goal_paused_gaps = {str(k) for k in raw_gpaused if isinstance(k, str) and k}
        raw_gdig = data.get("goal_failed_digests")
        if isinstance(raw_gdig, Mapping):
            for k, v in raw_gdig.items():
                if isinstance(v, (list, tuple, set)):
                    self.goal_failed_digests[str(k)] = {str(x) for x in v if isinstance(x, str) and x}

    def clear_resource_block(self, keys):
        """Lift dependency block after read-only reconciliation confirms an outcome."""
        target = set(keys or ())
        self.blocked_resources.difference_update(target)
        self.batch_failed_resources.difference_update(target)
        self.unknown_write_resources.difference_update(target)
        if not self.unknown_write_resources:
            self._has_ambiguous_unknown = False
        if not self.batch_failed_resources:
            self._has_ambiguous_failure = False

    def clear_gap(self, gap_id):
        """Reset one gap after real progress, resolved prerequisite, or scope change."""
        gid = str(gap_id or "")
        self.gap_counts.pop(gid, None)
        self.paused_gaps.discard(gid)

    @staticmethod
    def goal_gap_key(task_id, scope_version, affected_ids):
        """Stable key for one verification-protocol gap independent of error code or wording."""
        norm_ids = sorted({str(cid).strip() for cid in (affected_ids or ()) if str(cid).strip()})
        if not norm_ids:
            norm_ids = ["*"]
        return "goal:" + fingerprint([str(task_id or ""), int(scope_version or 1), norm_ids])[:20]

    @staticmethod
    def goal_payload_digest(args):
        """Canonical digest of an update_goal payload (ignoring volatile keys and order)."""
        safe = args if isinstance(args, Mapping) else {}
        norm_items = []
        for field_name in ("criteria", "updates"):
            raw = safe.get(field_name)
            if isinstance(raw, (list, tuple)):
                for item in raw:
                    if isinstance(item, Mapping):
                        norm_items.append({
                            str(k): v for k, v in item.items()
                            if k not in ("request_id", "call_id", "time", "timestamp")
                        })
        norm_items.sort(key=lambda d: (str(d.get("id") or ""), json.dumps(d, sort_keys=True, ensure_ascii=False, default=str)))
        return fingerprint([str(safe.get("status") or ""), norm_items])[:24]

    def check_goal_gap(self, task_id, scope_version, target_ids, args=None):
        """Check whether a verification-protocol update targets a paused gap or verbatim repeat.

        Returns a non-executed failure receipt when blocked, else None.
        """
        ids = sorted({str(cid).strip() for cid in (target_ids or ()) if str(cid).strip()})
        keys_to_check = [self.goal_gap_key(task_id, scope_version, ids)]
        # Also match any single-criterion paused gap contained in this submission.
        for cid in ids:
            keys_to_check.append(self.goal_gap_key(task_id, scope_version, [cid]))
        # Match wildcard paused gap for this task/scope.
        keys_to_check.append(self.goal_gap_key(task_id, scope_version, ["*"]))
        for gkey in keys_to_check:
            if gkey in self.goal_paused_gaps:
                return failure(
                    "not_executed",
                    reason="verification_gap_paused",
                    executed=False,
                    gap_key=gkey,
                    criteria_ids=ids,
                    next_action="该验收条件已连续 3 次无效更新，已暂停对此缺口的自动纠错；请补充新证据、向用户提问或处理其他独立项。",
                )
        digest = self.goal_payload_digest(args) if isinstance(args, Mapping) else ""
        if digest:
            for gkey in keys_to_check:
                seen = self.goal_failed_digests.get(gkey)
                if seen and digest in seen:
                    count = int(self.goal_gap_counts.get(gkey, 0)) + 1
                    self.goal_gap_counts[gkey] = count
                    if count >= self.MAX_GAP_CORRECTIONS:
                        self.goal_paused_gaps.add(gkey)
                    return failure(
                        "not_executed",
                        reason="identical_verification_blocked",
                        executed=False,
                        gap_key=gkey,
                        attempts=count,
                        criteria_ids=ids,
                        next_action="相同无效验收更新已阻止重复提交；请按回执中的具体缺口与引用修正。",
                    )
        return None

    def record_goal_outcome(self, task_id, scope_version, affected_ids, *, rejected=False, progressed_ids=(), args=None):
        """Track verification-protocol progress strictly per (task_id, scope_version, gap).

        Unrelated tool successes NEVER reset these counters. A gap resets only
        when one of its criteria makes verified progress or scope changes.
        """
        for pid in (progressed_ids or ()):
            single_key = self.goal_gap_key(task_id, scope_version, [pid])
            self.goal_gap_counts.pop(single_key, None)
            self.goal_paused_gaps.discard(single_key)
            self.goal_failed_digests.pop(single_key, None)
        if not rejected:
            return {"paused": False, "attempts": 0, "gap_key": ""}
        ids = sorted({str(cid).strip() for cid in (affected_ids or ()) if str(cid).strip()})
        gkey = self.goal_gap_key(task_id, scope_version, ids)
        count = int(self.goal_gap_counts.get(gkey, 0)) + 1
        self.goal_gap_counts[gkey] = count
        if isinstance(args, Mapping):
            digest = self.goal_payload_digest(args)
            if digest:
                self.goal_failed_digests.setdefault(gkey, set()).add(digest)
        paused = count >= self.MAX_GAP_CORRECTIONS
        if paused:
            self.goal_paused_gaps.add(gkey)
        return {"paused": paused, "attempts": count, "gap_key": gkey, "criteria_ids": ids}

    def clear_goal_gaps_for_criteria(self, task_id, scope_version, criterion_ids):
        """Reset paused verification gaps only when concrete new evidence or valid scope change arrives."""
        for cid in (criterion_ids or ()):
            gkey = self.goal_gap_key(task_id, scope_version, [cid])
            self.goal_gap_counts.pop(gkey, None)
            self.goal_paused_gaps.discard(gkey)
            self.goal_failed_digests.pop(gkey, None)
        # Clear matching multi-id keys containing any cleared criterion? Keep conservative:
        # only clear wildcard when explicitly invoked with "*".
        if "*" in (criterion_ids or ()):
            wkey = self.goal_gap_key(task_id, scope_version, ["*"])
            self.goal_gap_counts.pop(wkey, None)
            self.goal_paused_gaps.discard(wkey)
            self.goal_failed_digests.pop(wkey, None)

    def _dependency_overlap(self, name, args):
        """Return blocking reason string if ``(name, args)`` depends on a blocked/unknown step."""
        # Read-only reconciliation tools stay allowed so unknown writes can be verified!
        if name in READ_ONLY_RECONCILE_TOOLS:
            return ""
        keys = resource_keys(name, args)
        if self._has_ambiguous_unknown:
            return "write_unknown_dependency"
        if keys & self.unknown_write_resources:
            return "write_unknown_dependency"
        if self._has_ambiguous_failure and is_write(name, args):
            return "dependency_failed"
        if keys & self.batch_failed_resources:
            return "dependency_failed"
        if keys & self.blocked_resources:
            return "dependency_failed"
        if (self.unknown_write_resources or self.blocked_resources or self.batch_failed_resources) and _is_ambiguous_write(name, args):
            # Missing resource declaration on a write cannot prove independence.
            return "write_unknown_dependency" if self.unknown_write_resources else "dependency_failed"
        return ""

    def begin(self, errors):
        self.errors = errors
        self._admission_failed_ids = set(errors.keys()) if isinstance(errors, Mapping) else set()
        self.failed = False
        self.recovering = False
        self.failed_targets = set()
        self.failed_write = False
        self.batch_failed_resources = set()
        self._has_ambiguous_failure = False

    def before(self, call_id, name, args):
        if self.stop:
            return failure("not_executed", reason=self.stop, executed=False)
        if call_id in self.errors:
            return self.errors[call_id]
        safe_args = args if isinstance(args, Mapping) else {}
        op_k = operation_key(name, safe_args)
        gkey = _gap_key(name, safe_args)
        # Phase 5: block verbatim deterministic retries (even with a new request_id)
        # and still count them toward the gap's correction limit!
        if op_k in self.blocked_deterministic:
            count = int(self.gap_counts.get(gkey, 0)) + 1
            self.gap_counts[gkey] = count
            if count >= self.MAX_GAP_CORRECTIONS:
                self.paused_gaps.add(gkey)
                self.blocked_resources.update(_output_resource_keys(name, safe_args))
            return failure(
                "not_executed",
                reason="identical_failure_blocked",
                executed=False,
                gap_key=gkey,
                attempts=count,
                next_action="相同参数已知必然失败，已阻止原样重发；请针对原因修正参数或改用等价方法。",
            )
        # Phase 5: block paused gap immediately without executing.
        if gkey in self.paused_gaps:
            return failure(
                "not_executed",
                reason="gap_paused",
                executed=False,
                gap_key=gkey,
                next_action="该缺口已连续多次纠错无进展，已暂停相关步骤；可继续独立步骤或请用户决定。",
            )
        # Phase 4: dependency-scoped blocking (propagates transitively when skipped).
        dep_reason = self._dependency_overlap(name, safe_args)
        if dep_reason:
            # Propagate this skipped call's own targets so downstream D depending on B is also paused!
            if dep_reason == "write_unknown_dependency":
                self.unknown_write_resources.update(_output_resource_keys(name, safe_args))
                self.blocked_resources.update(_output_resource_keys(name, safe_args))
            else:
                self.batch_failed_resources.update(_output_resource_keys(name, safe_args))
            return failure(
                "not_executed",
                reason=dep_reason,
                executed=False,
                next_action="前置步骤失败或写入结果待核实，已暂停相关依赖步骤；独立且已授权的步骤可继续。",
            )
        target = (safe_args.get("source_id"), safe_args.get("page_id"))
        if self.failed_write and (not resource_keys(name, safe_args)) and is_write(name, safe_args):
            return failure("not_executed", reason="dependency_failed", executed=False,
                           next_action="先修正失败的写入步骤，取得真实回执后再继续。")
        if target in self.failed_targets and target != (None, None):
            return failure("not_executed", reason="dependency_failed", executed=False,
                           next_action="先修正失败的写入步骤，取得真实回执后再继续。")
        return None

    def after(self, name, args, result):
        safe_args = args if isinstance(args, Mapping) else {}
        gkey = _gap_key(name, safe_args)
        keys = resource_keys(name, safe_args)
        if result["ok"]:
            # Only clear progress/failure tracking for THIS gap and its resource!
            # Unrelated successful reads/writes NEVER reset another failing gap's counter.
            if name == "update_goal":
                # Verification-protocol gaps are managed strictly by record_goal_outcome,
                # never cleared just because update_goal returned ok=True with rejected items.
                return
            if gkey in self.gap_counts or gkey in self.paused_gaps:
                self.gap_counts.pop(gkey, None)
                self.paused_gaps.discard(gkey)
            if self.stale_steps:
                for stale_step in self.stale_steps:
                    self.attempts.pop(stale_step, None)
                self.stale_steps.clear()
            return
        code = result["error_code"]
        if code == "not_executed":
            return
        # Out-of-scope skips and user-recoverable missing preconditions are local,
        # non-executed outcomes — never poison the whole turn with self.stop.
        if code == "skipped" and result.get("executed") is False:
            return
        if (code == "not_authorized"
                and result.get("reason") == "directory_not_selected"
                and result.get("recoverable_by_user") is True
                and result.get("executed") is False):
            return
        if name == "update_goal" and code == "criteria_narrowed":
            # Tracked per (task_id, scope_version, criteria) by record_goal_outcome.
            self.failed = True
            self.last_failure = name, result
            return
        self.failed = True
        self.last_failure = name, result
        target = tuple(v if isinstance(v, str) else None
                       for v in (safe_args.get("source_id"), safe_args.get("page_id")))
        if target != (None, None):
            self.failed_targets.add(target)
        if is_write(name, safe_args):
            self.failed_write = True
            if keys:
                # Non-executed failures block only the current batch so corrected retries
                # in the next model turn can proceed on the same target.
                self.batch_failed_resources.update(keys)
            else:
                self._has_ambiguous_failure = True
        if code == "not_authorized":
            reason = str(result.get("reason") or "")
            if reason in ("user_declined", "declined"):
                self._set_stop("declined", name, result)
                return
            recoverable_reasons = (
                "target_mismatch", "wrong_target", "project_mismatch",
                "source_mismatch", "page_mismatch",
            )
            if (reason in recoverable_reasons and result.get("executed") is False
                    and not result.get("requires_user")):
                pass
            else:
                self._set_stop("not_authorized", name, result)
                return
        elif code == "write_unknown":
            # If the write target is explicit, block ONLY that resource and its dependents
            # so independent authorized steps can still run; if ambiguous, stop the turn.
            if keys:
                self.unknown_write_resources.update(keys)
                self.blocked_resources.update(keys)
                return
            self._has_ambiguous_unknown = True
            self._set_stop("write_unknown", name, result)
            return
        elif code in {"declined", "revoked", "request_conflict",
                      "source_closing", "source_not_found", "page_not_found", "source_page_mismatch",
                      "result_missing", "decision_required"} or result.get("requires_user"):
            self._set_stop(code, name, result)
            return
        elif code == "image_declined":
            return
        op_k = operation_key(name, safe_args)
        # Schema/admission errors (empty/malformed args rejected before dispatch) are
        # already bounded by Turn.MAX_VALIDATION_FAILURES; do not pause corrected calls
        # that subsequently supply valid arguments for the same tool/target.
        is_admission_error = bool(
            code == "invalid_arguments"
            and result.get("executed") is False
            and not safe_args
            and "required_fields" in result
        )
        if code in DETERMINISTIC_FAILURE_CODES and result.get("executed") is False and not is_admission_error:
            self.blocked_deterministic.add(op_k)
        # Per-gap bounded correction count (NOT reset by unrelated successes!).
        if not is_admission_error:
            new_gap_count = int(self.gap_counts.get(gkey, 0)) + 1
            self.gap_counts[gkey] = new_gap_count
            if new_gap_count >= self.MAX_GAP_CORRECTIONS:
                self.paused_gaps.add(gkey)
                if keys:
                    self.blocked_resources.update(keys)
        step = fingerprint([name, target, safe_args.get("action"), safe_args.get("control_id"), safe_args.get("operation")])
        if code == "stale_target":
            self.stale_steps.add(step)
        attempt = (result.get("reason", code), result.get("field"), op_k)
        self.attempts.setdefault(step, set()).add(attempt)
        streak_key = (step, attempt)
        if streak_key == self._streak_key:
            self._streak_count += 1
        else:
            self._streak_key = streak_key
            self._streak_count = 1
        if self._streak_count >= self.MAX_IDENTICAL_STREAK:
            self._set_stop("recovery_limit", name, result)
            return
        if not self.recovering:
            self.rounds += 1
            self.recovering = True
