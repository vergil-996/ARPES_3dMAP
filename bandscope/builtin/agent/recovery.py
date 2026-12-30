"""Stateless tool-batch admission, argument validation and receipt helpers (no Qt)."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Mapping

from .tools import Rejected, invalid

MAX_ARGUMENTS_CHARS = 65536

_PROJECT_ID = re.compile(r"[a-z][a-z0-9_.-]{1,63}")

# Only explicit present-tense claims about an actual instance. "No install
# was performed" and "if already installed" do not assert an instance exists.
_INSTANCE_CLAIM = re.compile(
    r"(?:(?:当前|目前)(?:窗口(?:里|中)?)?(?:正在)?(?:运行|使用)|正在使用|(?:正在)?运行|在用|已加载)"
    r"(?:中)?的?(?:插件|版本|实例|版)"
    r"(?:仍|还是|依然|没有变化|不变|未变|不受影响|未受影响|是)"
    r"|当前窗口(?:里|中)?(?:正在)?运行的(?:仍是|还是|依然是)"
    r"|(?:已安装版|试用版)(?:里|中|上)(?:看到的|显示的|显示|看到)(?:依然|仍|还是|是)"
    r"|(?:界面|窗口)(?:上|里|中)的运行效果(?:不变|未变|保持不变)"
)


def claims_project_instance(text: str) -> bool:
    """Detect clear status assertions in prose, ignoring quoted file examples."""
    prose = re.sub(r"```.*?```|`[^`\n]*`|[“「][^”」\n]*[”」]", "", text, flags=re.S)
    for sentence in re.split(r"[。！？\n]", prose.replace("**", "")):
        if re.search(r"如果|若|假如|假设|可能|尚未核实|无法确认|不确定|是否|其他插件", sentence):
            continue
        for match in _INSTANCE_CLAIM.finditer(sentence):
            if not re.search(r"(?:没有|并非|不是|不能说|未确认|不代表|未|无|不存在)$",
                             sentence[:match.start()].rstrip()):
                return True
    return False


def fingerprint(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def measurement_receipt(result):
    """Compact repeated probes without dropping actual windows, evidence, axes, or delivery refs."""
    receipt = {k: v for k, v in result.items() if k not in ("summary",)}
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
        if not isinstance(fn, dict) or not isinstance(fn.get("name"), str) or not fn["name"].strip():
            raise Rejected("unknown_tool")
        if fn["name"] not in tools:
            raise Rejected("unknown_tool", reason="not_in_menu", executed=False)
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


__all__ = [
    "MAX_ARGUMENTS_CHARS",
    "_admit_receipt",
    "_arguments",
    "admit",
    "fingerprint",
    "measurement_receipt",
]
