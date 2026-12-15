"""Batch admission, bounded correction and redacted tool diagnostics (no Qt)."""
import hashlib
import json
import re

from bandscope.agent.tools import Rejected, failure, invalid, is_write


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def operation_key(name, args):
    return fingerprint([name, {k: v for k, v in args.items() if k != "request_id"}])


def measurement_receipt(result):
    """Compact repeated probes without dropping actual windows or the delivery reference."""
    receipt = {k: v for k, v in result.items() if k not in ("summary", "axes")}
    if "measured" not in result:
        return receipt
    measured = dict(result["measured"])
    if measured.get("operation") == "profile":
        measured.pop("checks", None)
        if len(measured.get("boxes", ())) == 1:
            measured.pop("boxes")
        # In a one-trace comparison the aggregate peak is already the individual peak.
        if all(lo == hi for key, (lo, hi) in measured["indices"].items() if key != measured["axis"]):
            half = measured.get("half_max")
            if half:
                measured["half_max"] = dict(indices=half["indices"], threshold=half["threshold"])
    elif measured.get("operation") == "peaks":
        # Give column order once for all candidates instead of repeating keys for every point.
        x, y = measured["axes"]
        measured["columns"] = [x + "_index", y + "_index", x, y, "value"]
        measured["candidates"] = [
            dict(layer=group["layer"], points=[
                [p["indices"][x], p["indices"][y], p["coordinates"][x], p["coordinates"][y], p["value"]]
                for p in group["points"]])
            for group in measured["candidates"]]
    return dict(receipt, measured=measured)


def _object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate key")
    return result


def _reject_constant(_value):
    raise ValueError("non-finite JSON")


def _arguments(raw):
    try:
        if isinstance(raw, str) and len(raw) <= 65536:
            return json.loads(raw, object_pairs_hook=_object, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        pass
    raise invalid("arguments", "完整 JSON 对象，键名不能重复", "invalid_json")


def admit(calls, tools):
    """Validate IDs atomically. Bad arguments get a paired, recoverable receipt."""
    if not isinstance(calls, list) or len(calls) > 12:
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
            errors[call_id] = exc.receipt()
            if not isinstance(args, dict):
                args = {}
        clean.append(dict(id=call_id, type="function", function=dict(
            name=name, arguments="{}" if call_id in errors else json.dumps(args))))
        pending.append((call_id, name, args))
    return clean, pending, errors


class Recovery:
    """One turn. A batch can cost at most one additional model round."""
    def __init__(self):
        self.attempts = {}
        self.rounds = 0
        self.stop = ""
        self.last_failure = None
        self.stale_steps = set()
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
        if self.failed and (is_write(name, args) or (self.failed_write and target in self.failed_targets)
                            or (target in self.failed_targets and
                                (args.keys() & {"image_id", "result_id"} or name == "run_selection_edc"))):
            return failure("not_executed", reason="dependency_failed", executed=False,
                           next_action="先修正失败步骤，取得真实回执后再请求依赖项。")
        return None

    def after(self, name, args, result):
        if result["ok"]:
            # A successful re-read or corrective action legitimises one more try
            # of a stale step; rounds still bound the total number of retries.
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
        if code in {"declined", "revoked", "not_authorized", "write_unknown", "request_conflict",
                    "source_closing", "source_not_found", "page_not_found", "source_page_mismatch",
                    "result_missing", "decision_required"} or result.get("requires_user"):
            self.stop = code
            return
        if code == "image_declined":
            return
        step = fingerprint([name, target, args.get("action"), args.get("control_id"), args.get("operation")])
        if code == "stale_target":
            self.stale_steps.add(step)
        attempt = (result.get("reason", code), result.get("field"), operation_key(name, args))
        tried = self.attempts.setdefault(step, set())
        if attempt in tried or len(tried) >= 2 or (not self.recovering and self.rounds >= 5):
            self.stop = "recovery_limit"
            return
        tried.add(attempt)
        if not self.recovering:
            self.rounds += 1
            self.recovering = True
