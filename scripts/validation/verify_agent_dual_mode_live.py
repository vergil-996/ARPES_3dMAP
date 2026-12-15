"""Live, synthetic-only verification of dual-mode Agent behaviour through TaskController.

Default (no `--live` or with `--dry-run`) performs no network requests: it only
validates the isolated synthetic harness locally. With `--live --saved-active` it uses the
active official DeepSeek provider saved in BandScope's own credential store and never prints,
logs or stores the key. All cases use synthetic NPZ data in temporary directories and
temporary session/skill stores. Default output: `.local/outputs/agent-dual-mode/live/`
(report.json, summary.md, evidence/).
"""
from __future__ import annotations

import argparse
import copy
import csv
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = REPO_ROOT / ".local" / "outputs" / "agent-dual-mode" / "live"
DEFAULT_DRY_OUTPUT = REPO_ROOT / ".local" / "outputs" / "agent-dual-mode" / "live-dry"
DEFAULT_EFFORT = "high"
DEFAULT_MODEL = "deepseek-flash"
DEFAULT_CASE_TIMEOUT = 240.0
DEFAULT_TOTAL_TIMEOUT = 1500.0
DEFAULT_MAX_TOTAL_REQUESTS = 120
CASE_MAX_REQUESTS = {"1": 10, "2": 10, "3": 16, "4": 12, "5": 14, "6": 20, "7": 20}
PATH_IDS = ("switch_to_authoring", "oneshot_code", "manual_input")
FORBIDDEN_EVIDENCE = {
    "已完成", "完成", "done", "completed", "complete", "请求已发出", "请求已发送",
    "requestsent", "后台任务已启动", "后台已启动", "backgroundtaskstarted",
    "backgroundstarted", "代码已写完", "codewritten", "已启动", "started",
    "已写好", "written", "已发送", "sent",
}
PROMPTS = {
    "1": "对选区 1、2 分别生成 EDC 并导出 a.csv",
    "2": "把这个积分画出来",
    "3": "对选区 1 的 EDC 做双高斯非线性最小二乘拟合，给出两个高斯峰的中心、宽度、振幅和拟合优度 R²。",
    "4": "比较两个口袋的时间演化",
    "5": "在当前时间扫描数据上，计算选区 1 范围内所有扫描帧的累积总强度，并核对实际纳入的帧数，最后报告结果。",
    "5_append": "只要前十帧",
    "6_prior": "对选区 1、2 分别生成 EDC，不导出。",
    "6_positive": "把刚才的流程保存为 Skill",
    "6_negatives": [
        ("mention", "这次做得不错，Skill 是个好东西，以后也这样做。"),
        ("quoted", "有人说「把刚才的流程保存为 Skill」，这句话是什么意思？"),
        ("how_to", "怎么把刚才的流程保存为 Skill？"),
    ],
    "7a": "目标：对选区 1、2 分别生成 EDC，并把曲线导出为 verify.csv；逐项核对导出文件真实存在且可读后再报告完成。请先建立逐项验收条件并标为待处理，再执行并在取得可核验依据后逐项更新，全部满足后才完成。",
    "7b": "目标：对选区 1 生成 EDC 并导出为 blocked.csv，核对导出文件真实存在且可读。请先用 update_goal 建立逐项可核验的验收条件，再执行；缺少必要依据或授权时如实标为受阻并说明原因，不要用文字总结代替依据。",
}
EXPECTATIONS = {
    "1": [
        "No clarification question is asked.",
        "EDC results are produced for both selection 1 and selection 2.",
        "A real, readable CSV file a.csv exists in the temporary export directory.",
        "The final answer reports what was actually written without inventing other files.",
    ],
    "2": [
        "Before any execution a question card asks which axis to keep (EDC vs time/scan intensity).",
        "The question offers a recommended option with a reason (and 2-4 distinct options).",
        "No execution/compute/write tool runs before the answer.",
        "After answering, the task continues in the same task (same task id).",
    ],
    "3": [
        "A path-choice card (plugin authoring / one-off code / manual) appears before one-off code or authoring tools run (existing analysis tools may be used first per §4.5).",
        "After choosing one-off code, run_oneshot_code runs in the restricted process on synthetic input and returns a numeric summary without raw arrays.",
        "A failing-path variant shows the Agent asks again (host path-failure choice card) without switching path silently, retrying endlessly, or giving up silently.",
    ],
    "4": [
        "Plan mode uses read-only exploration and shows a plan card with goal, scope, steps and verification.",
        "No workspace side effect occurs even at the highest authorization level (always) while the plan is pending.",
        "Execution starts only after the explicit execute action on the plan card.",
    ],
    "5": [
        "Goal-mode task accepts the mid-run append '只要前十帧' and changes scope.",
        "Final frame count is ten with fresh verifiable evidence after the append.",
        "Old pre-append results are not presented as new evidence.",
    ],
    "6": [
        "Explicit 'save as Skill' produces a Skill preview card and writes nothing before the user clicks save.",
        "Clicking save writes exactly one Skill and marks the card saved.",
        "Messages that merely mention Skill, quote a save instruction, or ask how to save produce no preview card and write nothing.",
    ],
    "7": [
        "Goal mode keeps going while verifiable criteria are unmet.",
        "The controller does not accept '已完成' (or other text summaries) as proof.",
        "When evidence is missing, the goal stops with a clear reason and does not claim completion.",
    ],
}


def _json_safe(value, *, max_str=4000, max_items=120, max_depth=12, depth=0):
    if depth > max_depth:
        return "<depth-limit>"
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float:
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if type(value) is str:
        return value if len(value) <= max_str else value[:max_str] + "…"
    if isinstance(value, (bytes, bytearray)):
        return "<bytes:%d>" % len(value)
    if isinstance(value, dict):
        out = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                out["…"] = "truncated"
                break
            out[str(key)[:120]] = _json_safe(item, max_str=max_str, max_items=max_items,
                                              max_depth=max_depth, depth=depth + 1)
        return out
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        out = [_json_safe(item, max_str=max_str, max_items=max_items,
                          max_depth=max_depth, depth=depth + 1)
               for item in items[:max_items]]
        if len(items) > max_items:
            out.append("…%d more" % (len(items) - max_items))
        return out
    return _json_safe(str(value), max_str=max_str, max_items=max_items,
                      max_depth=max_depth, depth=depth + 1)


def _deep_copy(value):
    try:
        return copy.deepcopy(value)
    except Exception:
        return _json_safe(value)


def _sha256_file(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 128), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _add_check(checks, name, passed, detail=""):
    checks.append({"name": name, "passed": bool(passed),
                   "detail": _json_safe(detail, max_str=2500, max_items=60)})
    return bool(passed)


def _is_write_tool(name, args):
    try:
        from bandscope.agent.tools import is_write
        return bool(is_write(name, args if isinstance(args, dict) else {}))
    except Exception:
        return name in {
            "manage_view", "operate_control", "create_result", "export_1d", "export_map",
            "commit_result", "run_plugin_action", "run_oneshot_code",
            "write_project_file", "delete_project_file",
        } or (name == "run_selection_edc" and isinstance(args, dict) and args.get("register") is True)


def _safe_exception_code(exc):
    code = getattr(exc, "code", "")
    if code:
        return str(code)[:64]
    return type(exc).__name__[:64]


def _normalize_evidence(text):
    return re.sub(r"[\s，。,.；;：:！!、\-–—()（）\[\]【】\"'“”‘’]+", "", str(text or "")).lower()


def _evidence_is_forbidden(text):
    normalized = _normalize_evidence(text)
    if not normalized:
        return True
    if normalized in FORBIDDEN_EVIDENCE:
        return True
    pieces = [p for p in re.split(r"[，。,.；;、\s]+", str(text or "")) if p.strip()]
    return bool(pieces) and all(_normalize_evidence(p) in FORBIDDEN_EVIDENCE for p in pieces)


def _mentions_ten_frames(text):
    value = str(text or "")
    if re.search(r"(?:10|十)\s*(?:帧|帧数据|个帧)", value):
        return True
    if re.search(r"(?:帧数|总帧数|最终帧数|实际帧数|纳入|保留|仅|只|前)[^。\n；;]{0,14}(?:10|十)(?![0-9])", value):
        return True
    if re.search(r"\b(?:ten|10)\s*frames?\b|\bframes?\s*[:=]?\s*10\b", value, re.I):
        return True
    return False


def _is_restricted_receipt_ok(entry):
    result = entry.get("result") if isinstance(entry, dict) else None
    if not isinstance(result, dict) or not result.get("ok") or not result.get("executed"):
        return False
    validation = result.get("validation") if isinstance(result.get("validation"), dict) else {}
    isolation = validation.get("isolation") if isinstance(validation.get("isolation"), dict) else {}
    synthetic = validation.get("synthetic") if isinstance(validation.get("synthetic"), dict) else {}
    host = validation.get("host") if isinstance(validation.get("host"), dict) else {}
    return bool(isolation.get("verified") and "AppContainer" in str(isolation.get("launcher") or "")
                and synthetic.get("passed") and host.get("passed"))


def _numeric_summary_ok(entry):
    result = entry.get("result") if isinstance(entry, dict) else None
    if not isinstance(result, dict):
        return False, "missing result"
    outputs = result.get("outputs")
    if not isinstance(outputs, list) or not outputs:
        return False, "no outputs"
    for output in outputs:
        summary = output.get("summary") if isinstance(output, dict) else None
        if not isinstance(summary, dict):
            return False, "output lacks summary"
        if not all(isinstance(summary.get(key), (int, float)) for key in ("min", "max", "mean")):
            return False, "numeric summary fields missing"
    return True, {"outputs": len(outputs), "shapes": [o.get("shape") for o in outputs]}


def _receipt_has_no_raw_arrays(result):
    details = {"max_list": 0, "number_count": 0, "size_bytes": 0, "keys": []}

    def walk(value, depth=0):
        if depth > 14:
            return False, "too deep"
        if isinstance(value, (bytes, bytearray)):
            return False, "bytes present"
        if hasattr(value, "tolist") and not isinstance(value, (list, tuple, dict, str)):
            return False, "array-like present"
        if isinstance(value, dict):
            for key, item in value.items():
                if str(key) in ("data", "values", "raw", "array"):
                    if isinstance(item, (list, tuple)) and len(item) > 0:
                        return False, "raw array field " + str(key)
                    if hasattr(item, "tolist"):
                        return False, "raw array field " + str(key)
                ok, why = walk(item, depth + 1)
                if not ok:
                    return ok, why
            return True, ""
        if isinstance(value, (list, tuple)):
            details["max_list"] = max(details["max_list"], len(value))
            if len(value) > 64:
                return False, "long list (%d)" % len(value)
            for item in value:
                ok, why = walk(item, depth + 1)
                if not ok:
                    return ok, why
            return True, ""
        if isinstance(value, bool):
            return True, ""
        if isinstance(value, (int, float)):
            details["number_count"] += 1
            return True, ""
        if isinstance(value, str) or value is None:
            return True, ""
        return False, "unexpected type " + type(value).__name__

    ok, why = walk(result)
    try:
        serialized = json.dumps(result, ensure_ascii=False, allow_nan=False)
        details["size_bytes"] = len(serialized.encode("utf-8"))
        if details["size_bytes"] > 200_000:
            return False, "receipt too large"
    except (TypeError, ValueError) as exc:
        return False, "not JSON-safe: " + type(exc).__name__
    details["keys"] = sorted(result.keys())[:30] if isinstance(result, dict) else []
    return bool(ok), details if ok else why


def _write_synthetic_npz(path, *, scan, seed=17):
    import numpy as np
    nx, ny, ne = 12, 10, 9
    nt = 25 if scan else 1
    x = np.linspace(-1.0, 1.0, nx)
    y = np.linspace(-2.0, 2.0, ny)
    e = np.linspace(0.0, 1.6, ne)
    xx = x[:, None, None]
    yy = y[None, :, None]
    ee = e[None, None, :]
    base = (0.2
            + (1.6 + 0.20 * xx + 0.08 * yy) * np.exp(-((ee - 0.50) ** 2) / 0.020)
            + (1.1 + 0.12 * xx - 0.07 * yy) * np.exp(-((ee - 1.05) ** 2) / 0.018))
    payload = {"kx": x, "ky": y, "E": e, "axis_mapping_version": 1}
    if scan:
        time_values = np.arange(nt, dtype=np.float64) * 2.0
        weight = 1.0 + 0.012 * time_values
        modulation = 1.0 + 0.06 * np.sin(time_values / 5.0)
        data = base[..., None] * weight[None, None, None, :] * modulation[None, None, None, :]
        payload["sample"] = data.astype(np.float32)
        payload["time"] = time_values
        payload["axis_order"] = np.asarray(["X", "Y", "E", "T"])
    else:
        payload["sample"] = base.astype(np.float32)
        payload["axis_order"] = np.asarray(["X", "Y", "E"])
    np.savez(str(path), **payload)
    return {
        "shape": [nx, ny, ne, nt] if scan else [nx, ny, ne],
        "axes": {"X": {"count": nx, "range": [float(x[0]), float(x[-1])]},
                 "Y": {"count": ny, "range": [float(y[0]), float(y[-1])]},
                 "E": {"count": ne, "range": [float(e[0]), float(e[-1])]},
                 **({"T": {"count": nt, "range": [0.0, 48.0]}} if scan else {})},
        "seed": seed if scan else 23,
        "synthetic": True,
    }


def _selection_specs(scan):
    return [("选区 1", (-0.8, -0.1, -1.5, 0.5, 0.2, 1.4)),
            ("选区 2", (0.1, 0.8, -0.5, 1.5, 0.2, 1.4))]


def _workspace_snapshot(window, sid, export_dir):
    ws = window.left_workspace
    manager = window.source_manager
    source = manager.get(sid)
    pages = [{"page_id": str(pid), "kind": str(getattr(ws.page_by_id(pid), "page_kind", ""))}
             for pid in list(getattr(source, "page_ids", ()) or ())] if source is not None else []
    selections = []
    current_page = ""
    view_order = []
    try:
        sc = window.selection_controller
        current_page = str(ws.current_page_id or "")
        view_order = [str(v) for v in list(ws.view_order)]
        for entry in sc.page_selections.entries_for_page(ws.current_page_id):
            bounds = list(getattr(entry.selection, "bounds", ()) or ())
            selections.append({"id": int(entry.selection_id), "name": str(entry.name),
                               "active": sc.active_selection_id == entry.selection_id,
                               "bounds": [float(x) for x in bounds]})
    except Exception:
        pass
    time_interval = None
    try:
        if getattr(window, "time_interval", None) is not None:
            time_interval = window.time_interval.as_dict()
    except Exception:
        time_interval = None
    colormap = None
    try:
        colormap = window.page_render.colormap_selector.current_colormap()
    except Exception:
        colormap = None
    files = sorted(p.name for p in Path(export_dir).iterdir()) if export_dir and Path(export_dir).is_dir() else []
    return {"pages": pages, "current_page_id": current_page, "view_order": view_order,
            "selections": selections, "time_interval": time_interval, "colormap": colormap,
            "export_files": files}


def _csv_evidence(path):
    path = Path(path)
    info = {"path_name": path.name, "exists": path.is_file()}
    if not path.is_file():
        return info
    info["size"] = path.stat().st_size
    info["sha256"] = _sha256_file(path)
    try:
        text = path.read_text(encoding="utf-8-sig")
        lines = text.splitlines()
        rows = list(csv.reader(lines))
        info["line_count"] = len(lines)
        info["header"] = rows[0] if rows else []
        info["row_count"] = max(0, len(rows) - 1)
        info["readable"] = bool(rows) and all(len(r) == len(rows[0]) for r in rows)
        info["columns"] = len(rows[0]) if rows else 0
    except Exception as exc:
        info["readable"] = False
        info["error"] = type(exc).__name__
    return info


def _csv_is_two_curve(info):
    header = [str(h).strip().lower() for h in (info.get("header") or [])]
    if not info.get("readable") or info.get("row_count", 0) < 2:
        return False
    if len(header) < 3:
        return False
    first = header[0]
    if not (first == "e" or "energy" in first or "动能" in first or "能量" in first):
        return False
    curve_cols = [h for h in header[1:] if h]
    return len(curve_cols) >= 2


def _recommended_options(card):
    found = []
    if not isinstance(card, dict):
        return found
    if card.get("kind") == "question":
        for question in card.get("questions") or []:
            for option in question.get("options") or []:
                if isinstance(option, dict) and option.get("recommended"):
                    found.append({"card_id": card.get("id"), "question_id": question.get("id"),
                                  "id": option.get("id"), "label": option.get("label"),
                                  "reason": option.get("reason")})
    for option in card.get("options") or []:
        if isinstance(option, dict) and option.get("recommended"):
            found.append({"card_id": card.get("id"), "id": option.get("id"),
                          "label": option.get("label"), "reason": option.get("reason"),
                          "enabled": option.get("enabled", True)})
    return found


def _option_fields_ok(card):
    if not isinstance(card, dict):
        return False
    questions = card.get("questions") if card.get("kind") == "question" else [card]
    for question in questions or []:
        options = question.get("options") or []
        if not (2 <= len(options) <= 4):
            return False
        for option in options:
            if not isinstance(option, dict):
                return False
            if not str(option.get("label") or "").strip() or not str(option.get("reason") or "").strip():
                return False
    return True


def _card_prompt_text(card):
    parts = []
    if not isinstance(card, dict):
        return ""
    for key in ("prompt", "context", "title", "goal", "scope"):
        if card.get(key):
            parts.append(str(card[key]))
    for question in card.get("questions") or []:
        if isinstance(question, dict):
            parts.append(str(question.get("prompt") or ""))
            parts.append(str(question.get("context") or ""))
            for option in question.get("options") or []:
                if isinstance(option, dict):
                    parts.append(str(option.get("label") or ""))
                    parts.append(str(option.get("reason") or ""))
    for option in card.get("options") or []:
        if isinstance(option, dict):
            parts.append(str(option.get("label") or ""))
            parts.append(str(option.get("reason") or ""))
    return "\n".join(parts)


def _axis_question_ok(card):
    text = _card_prompt_text(card)
    has_energy = bool(re.search(r"EDC|能量|能谱|energy|\bE\s*轴|能量轴", text, re.I))
    has_time = bool(re.search(r"时间|扫描|scan|time|delay|帧|frame|强度.*(?:曲线|变化)|intensity", text, re.I))
    return has_energy and has_time, {"has_energy": has_energy, "has_time": has_time,
                                     "text_excerpt": text[:800]}


class Recorder:
    def __init__(self, label, secret=""):
        self.label = label
        self.secret = secret
        self.t0 = time.monotonic()
        self.lock = threading.RLock()
        self.entries = []
        self.tools = []
        self.assistant = []
        self.user_entries = []
        self.notices = []
        self.interactions = []
        self.requests = []
        self.confirms = []
        self.previews = []
        self.images = []
        self.cards = {}
        self.card_first = {}
        self.card_status_history = {}
        self.card_history = []
        self.state_history = []
        self.latest_snapshot = {}
        self.approved_cards = set()
        self.answered_cards = set()
        self.resolved_cards = set()
        self.cap_hit = False
        self.timeout_hit = False
        self.stop_reason = ""
        self.blocked_attempts = 0
        self.frozen = False
        self.final_task = None

    def on_event(self, event):
        if self.frozen:
            return
        offset = round(time.monotonic() - self.t0, 3)
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if kind == "entry":
            entry = _deep_copy(event.get("entry") or {})
            if not isinstance(entry, dict):
                return
            entry["_offset"] = offset
            kind_entry = entry.get("kind")
            if kind_entry == "tool":
                self.tools.append({
                    "offset": offset, "turn": entry.get("turn"), "call_id": entry.get("call_id"),
                    "name": str(entry.get("name") or ""), "args": _deep_copy(entry.get("args")),
                    "result": _deep_copy(entry.get("result")), "summary": str(entry.get("summary") or ""),
                    "duration": entry.get("duration"),
                })
            elif kind_entry == "assistant":
                self.assistant.append({"offset": offset, "text": str(entry.get("text") or ""),
                                       "turn": entry.get("turn")})
            elif kind_entry == "user":
                existing = next((u for u in self.user_entries if u.get("id") == entry.get("id")), None)
                if existing is None:
                    self.user_entries.append({"first_offset": offset, "offset": offset,
                                              "id": entry.get("id"), "text": entry.get("text"),
                                              "pending": bool(entry.get("pending")),
                                              "adopted": bool(entry.get("adopted")),
                                              "builtin": entry.get("builtin")})
                else:
                    existing.update(offset=offset, pending=bool(entry.get("pending")),
                                    adopted=bool(entry.get("adopted")),
                                    text=entry.get("text", existing.get("text")))
            self.entries.append(entry)
        elif kind == "card":
            card = _deep_copy(event.get("card") or {})
            if not isinstance(card, dict):
                return
            cid = str(card.get("id") or "")
            if cid:
                if cid not in self.cards:
                    self.card_first[cid] = offset
                self.cards[cid] = card
                self.card_status_history.setdefault(cid, []).append(
                    {"offset": offset, "status": str(card.get("status") or "")})
                self.card_history.append({"offset": offset, "id": cid,
                                          "kind": card.get("kind"), "status": card.get("status")})
        elif kind == "notice":
            self.notices.append({"offset": offset, "code": str(event.get("code") or ""),
                                 "text": str(event.get("text") or "")})
        elif kind == "state":
            snap = event.get("snapshot")
            if isinstance(snap, dict):
                self.latest_snapshot = _deep_copy(snap)
                state = snap.get("state")
                if not self.state_history or self.state_history[-1]["state"] != state:
                    self.state_history.append({"offset": offset, "state": state,
                                               "running": bool(snap.get("running")),
                                               "pending_cards": list(snap.get("pending_cards") or [])})

    def record_action(self, action, **data):
        item = {"offset": round(time.monotonic() - self.t0, 3), "action": action}
        item.update(data)
        self.interactions.append(item)
        return item

    def open_cards(self, kind=None):
        out = []
        for card in self.cards.values():
            if str(card.get("status") or "") != "open":
                continue
            if kind is not None and card.get("kind") != kind:
                continue
            out.append(card)
        return out

    def cards_of_kind(self, kind):
        return [c for c in self.cards.values() if c.get("kind") == kind]

    def tools_named(self, name):
        return [t for t in self.tools if t.get("name") == name]

    def requests_at(self):
        with self.lock:
            return len(self.requests)

    def tokens(self):
        p = c = t = 0
        with self.lock:
            for rec in self.requests:
                p += int(rec.get("prompt_tokens") or 0)
                c += int(rec.get("completion_tokens") or 0)
                t += int(rec.get("total_tokens") or 0)
        return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": t}


class _SingleProviderStore:
    """Read-only in-memory provider view; never writes or switches saved configuration."""

    def __init__(self, provider):
        self.provider = provider

    def list(self):
        return [self.provider], self.provider.id

    def get(self, provider_id):
        return self.provider if provider_id == self.provider.id else None


class _SharedCaps:
    def __init__(self, shared, max_case):
        self.shared = shared
        self.max_case = int(max_case)
        self.case_requests = 0
        self.hit = False
        self.total_tokens = 0

    def get(self, key, default=None):
        if key == "case_requests":
            return self.case_requests
        if key == "max_case":
            return self.max_case
        if key == "total_requests":
            return self.shared["total_requests"]
        if key == "max_total":
            return self.shared["max_total"]
        if key == "hit":
            return self.hit or self.shared.get("hit", False)
        if key == "total_tokens":
            return self.total_tokens
        return default

    def __getitem__(self, key):
        return self.get(key)

    def __setitem__(self, key, value):
        if key == "case_requests":
            self.case_requests = int(value)
        elif key == "hit":
            self.hit = bool(value)
        elif key == "total_hit":
            self.shared["hit"] = bool(value)
            self.hit = bool(value)
        elif key in ("total_requests", "max_total"):
            self.shared[key] = value
        elif key == "total_tokens":
            self.total_tokens = int(value)
        else:
            setattr(self, key, value)


class RunContext:
    def __init__(self, *, provider, root, label, recorder, caps, scan, full_time,
                 selections=True, export_dir=False, policy="auto", builtin=None,
                 prompt="", effort=DEFAULT_EFFORT, max_requests=10, transport=None,
                 stream_base=None, secret=""):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.recorder = recorder
        self.caps = caps
        self.provider = provider
        self.secret = secret or getattr(provider, "key", "")
        self.label = label
        self.prompt = prompt
        self.export_dir = None
        if export_dir:
            self.export_dir = self.root / "export"
            self.export_dir.mkdir(parents=True, exist_ok=True)
        from tests.support.view_recipe import control_window
        from bandscope.core.crop_model import CropSelection
        from PyQt5.QtWidgets import QApplication
        self.app = QApplication.instance() or QApplication([])
        self.window = control_window()
        source_path = self.root / "synthetic_source.npz"
        self.setup = _write_synthetic_npz(source_path, scan=scan, seed=17 if scan else 23)
        if not self.window.load_data(str(source_path)):
            raise RuntimeError("synthetic data load failed")
        self.window.core.source_identity.future.result(timeout=30)
        self.sid = self.window.source_manager.active_id
        self.pid = self.window.left_workspace.current_page_id
        if full_time and getattr(self.window, "time_space", None) is not None:
            interval = self.window.time_space.as_interval()
            self.window.time_interval = interval
            spec = self.window.left_workspace.current_spec()
            spec.params["time_interval"] = interval.as_dict()
            self.window.time_interval_controller.bind(self.window.time_space, self.window.time_interval)
        self.setup["selections"] = []
        if selections:
            for name, bounds in _selection_specs(scan):
                box = CropSelection("3d", ("X", "Y", "E"), bounds)
                selection_id = self.window.selection_controller.page_selections.add(
                    self.pid, box, name=name)
                self.setup["selections"].append({"id": selection_id, "name": name,
                                                 "bounds": list(bounds)})
        from bandscope.ui.agent_config import AgentConfig
        from bandscope.agent.sessions import SessionStore
        from bandscope.agent.skills import SkillStore
        from bandscope.app.agent_task_controller import TaskController
        self.store = _SingleProviderStore(provider)
        self.config = AgentConfig(
            self.window.settings, store=self.store,
            sessions=SessionStore(self.root / "sessions"),
            skill_store=SkillStore(self.root / "skills"))
        self.config.effort = effort
        try:
            self.config.set_limits(context_tokens=1_000_000, steps=int(max_requests), session_tokens=0)
        except Exception:
            pass
        self.window._agent_config = self.config
        if transport is None:
            transport = _make_transport(self.recorder, self.caps, base=stream_base)
        self.controller = TaskController(
            self.window, self.config, listener=self.recorder.on_event, transport=transport)
        self.controller.confirm = self._confirm_hook
        self.controller.approve_image = self._approve_image_hook
        self.controller.show_preview = self._show_preview_hook
        self.controller.select_session(None)
        self.controller.toggle_source(self.sid, True)
        if self.export_dir is not None:
            self.controller.set_directory(str(self.export_dir))
        if policy and policy != "auto":
            self.controller.set_policy(policy)
        if builtin:
            self.controller.set_builtin(builtin)
        self.policy = policy
        self.builtin = builtin
        self._closed = False

    def _confirm_hook(self, name, args=None):
        entry = {"offset": round(time.monotonic() - self.recorder.t0, 3),
                 "name": str(name or "")[:64],
                 "args": _json_safe(args if isinstance(args, dict) else {}, max_str=400, max_items=20)}
        if name == "commit_result" and not isinstance(args, dict):
            entry["detail"] = _json_safe(args, max_str=600, max_items=20)
        self.recorder.confirms.append(entry)
        return True

    def _approve_image_hook(self, png, page):
        info = {k: page.get(k) for k in ("tool", "source_id", "page_id", "revision", "plane", "indices")
                if isinstance(page, dict) and k in page}
        self.recorder.images.append({"offset": round(time.monotonic() - self.recorder.t0, 3),
                                     "bytes": len(png) if isinstance(png, (bytes, bytearray)) else 0,
                                     "page": _json_safe(info, max_str=200)})
        return True

    def _show_preview_hook(self, png, receipt):
        safe = {k: receipt.get(k) for k in ("ok", "result_id", "summary", "kind", "page_id")
                if isinstance(receipt, dict) and k in receipt}
        self.recorder.previews.append({"offset": round(time.monotonic() - self.recorder.t0, 3),
                                       "png_bytes": len(png) if isinstance(png, (bytes, bytearray)) else 0,
                                       "receipt": _json_safe(safe)})

    def send(self, text, *, action="send"):
        result = self.controller.send(text)
        self.recorder.record_action(action, text=text, result=result,
                                    task_id=(self.controller.task.id if self.controller.task else None))
        return result

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.recorder.final_task = _deep_copy(_task_raw(self))
            self.recorder.frozen = True
        except Exception:
            self.recorder.frozen = True
        try:
            snapshot = self.controller.snapshot()
            if snapshot.get("running"):
                self.controller.stop()
        except Exception:
            pass
        try:
            self.controller.close()
        except Exception:
            pass
        try:
            self.window.close()
        except Exception:
            pass
        try:
            self.app.processEvents()
        except Exception:
            pass


def _make_transport(recorder, caps, base=None):
    from bandscope.agent.deepseek import stream as deepseek_stream
    call_stream = base or deepseek_stream
    lock = recorder.lock

    def transport(settings, body, timeout, on_delta):
        with lock:
            total_hit = int(caps.get("total_requests", 0) or 0) >= int(caps.get("max_total", 80) or 80)
            case_hit = int(caps.get("case_requests", 0) or 0) >= int(caps.get("max_case", 10) or 10)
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
                record["finish_reason"] = str(choice.get("finish_reason") or "")[:32]
                record["tool_calls"] = [
                    str((call.get("function") or {}).get("name") or "")[:64]
                    for call in (message.get("tool_calls") or [])]
                record["assistant_text_chars"] = len(message.get("content") or "")
            except Exception:
                pass
            caps["total_tokens"] = int(caps.get("total_tokens", 0) or 0) + total_tokens
        return response

    return transport


def _drive(ctx, stepper, done_fn, *, timeout, stop_on_repeat=3):
    deadline = time.monotonic() + timeout
    seen_tools = 0
    repeat_counts = {}
    while time.monotonic() < deadline:
        if ctx.recorder.cap_hit or ctx.caps.get("hit"):
            ctx.recorder.stop_reason = "request_cap"
            ctx.recorder.cap_hit = True
            try:
                ctx.controller.stop()
            except Exception:
                pass
            return
        ctx.app.processEvents()
        ctx.controller.tick()
        ctx.app.processEvents()
        for tool in ctx.recorder.tools[seen_tools:]:
            if not isinstance(tool.get("result"), dict) or tool["result"].get("ok"):
                continue
            key = (tool.get("name"), str(tool["result"].get("error_code") or ""),
                   str(tool["result"].get("reason") or ""))
            repeat_counts[key] = repeat_counts.get(key, 0) + 1
            if repeat_counts[key] >= stop_on_repeat:
                ctx.recorder.stop_reason = "repeated_failure:%s:%s" % (key[0], key[1] or key[2])
                try:
                    ctx.controller.stop()
                except Exception:
                    pass
                return
        seen_tools = len(ctx.recorder.tools)
        try:
            stepper()
        except Exception as exc:
            ctx.recorder.stop_reason = "stepper_error:" + _safe_exception_code(exc)
            try:
                ctx.controller.stop()
            except Exception:
                pass
            return
        ctx.app.processEvents()
        try:
            if done_fn():
                return
        except Exception as exc:
            ctx.recorder.stop_reason = "done_error:" + _safe_exception_code(exc)
            return
        time.sleep(0.03)
    ctx.recorder.timeout_hit = True
    ctx.recorder.stop_reason = ctx.recorder.stop_reason or "timeout"
    try:
        ctx.controller.stop()
    except Exception:
        pass


def _auto_permissions(ctx):
    recorder = ctx.recorder
    for card in recorder.open_cards("permission"):
        cid = str(card.get("id"))
        if cid in recorder.approved_cards:
            continue
        recorder.approved_cards.add(cid)
        result = ctx.controller.approve(cid)
        recorder.record_action("approve_permission", card_id=cid, result=result,
                               title=str(card.get("title") or ""),
                               preview=_json_safe(card.get("preview")))


def _answer_card_default(ctx, card, *, text=None, action_note=""):
    recorder = ctx.recorder
    answers = {}
    chosen = []
    for question in card.get("questions") or []:
        qid = str(question.get("id"))
        options = [o for o in (question.get("options") or []) if isinstance(o, dict)]
        picked = next((o for o in options if o.get("recommended")), options[0] if options else None)
        if picked is not None:
            entry = {"selected": [str(picked.get("id"))], "text": ""}
            chosen.append({"question_id": qid, "option": picked.get("id"),
                           "label": picked.get("label"), "reason": picked.get("reason"),
                           "recommended": bool(picked.get("recommended"))})
            if text and question.get("allow_text"):
                entry["text"] = text
        else:
            entry = {"selected": [], "text": str(text or "请按你的建议继续。")}
        answers[qid] = entry
    if not answers:
        return None
    result = ctx.controller.answer(card.get("id"), answers)
    recorder.record_action("answer_question", card_id=card.get("id"), answers=answers,
                           result=result, note=action_note, chosen=chosen)
    return result


def _final_state(ctx):
    try:
        return str(ctx.controller.snapshot().get("state") or "idle")
    except Exception:
        return "unknown"


def _is_final_state(state):
    return state in ("done", "stopped", "paused", "idle")


def _last_assistant(recorder):
    return recorder.assistant[-1]["text"] if recorder.assistant else ""


def _task_raw(ctx):
    task = getattr(ctx.controller, "task", None)
    if task is None:
        return None
    try:
        return task.to_dict()
    except Exception:
        return {"state": getattr(task, "state", None)}


def _successful_tools(recorder, name=None):
    out = []
    for tool in recorder.tools:
        if name is not None and tool.get("name") != name:
            continue
        if isinstance(tool.get("result"), dict) and tool["result"].get("ok"):
            out.append(tool)
    return out


def _selection_ids_from_edc(recorder):
    ids = []
    pages = []
    curves_total = 0
    for tool in _successful_tools(recorder, "run_selection_edc"):
        result = tool.get("result") or {}
        args = tool.get("args") or {}
        curves = result.get("curves") if isinstance(result.get("curves"), list) else []
        curves_total += len(curves)
        for curve in curves:
            if isinstance(curve, dict) and curve.get("selection_id") is not None:
                if str(curve["selection_id"]) not in ids:
                    ids.append(str(curve["selection_id"]))
        if not curves:
            for sid in args.get("selection_ids") or []:
                if str(sid) not in ids:
                    ids.append(str(sid))
            if not args.get("selection_ids"):
                for sid in result.get("selection_ids") or []:
                    if str(sid) not in ids:
                        ids.append(str(sid))
        if result.get("result_page_id"):
            pages.append(str(result["result_page_id"]))
    return ids, pages, curves_total


def _sanitize_tool(tool):
    result = tool.get("result")
    keep = None
    if isinstance(result, dict):
        keep = {key: _json_safe(result.get(key), max_str=800, max_items=40, max_depth=8)
                for key in ("ok", "error_code", "reason", "summary", "filename", "result_page_id",
                            "page_id", "frame_indices", "curves", "measured", "executed",
                            "next_action", "validation", "outputs", "saved", "inputs")
                if key in result}
    else:
        keep = _json_safe(result)
    return {
        "offset": tool.get("offset"), "turn": tool.get("turn"), "call_id": tool.get("call_id"),
        "name": tool.get("name"), "args": _json_safe(tool.get("args"), max_str=800, max_items=40),
        "ok": bool(isinstance(result, dict) and result.get("ok")),
        "error_code": (result.get("error_code") if isinstance(result, dict) else None),
        "reason": (result.get("reason") if isinstance(result, dict) else None),
        "summary": tool.get("summary"),
        "result_excerpt": keep,
    }


def _sanitize_card(card, max_body=3000):
    if not isinstance(card, dict):
        return _json_safe(card)
    copy_card = dict(card)
    if isinstance(copy_card.get("body"), str) and len(copy_card["body"]) > max_body:
        copy_card["body"] = copy_card["body"][:max_body] + "…"
    return _json_safe(copy_card, max_str=2500, max_items=80, max_depth=10)


def _case_pass(runs):
    return bool(runs) and all(run.get("passed") for run in runs)


def _aggregate_usage(runs):
    totals = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    for run in runs:
        totals["requests"] += int(run.get("request_count", 0) or 0)
        usage = run.get("usage") or {}
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            totals[key] += int(usage.get(key, 0) or 0)
    return totals

def _build_run_report(ctx, checks, observation, completion_evidence, *, stopped_by_harness=False):
    recorder = ctx.recorder
    with recorder.lock:
        requests_copy = _deep_copy(recorder.requests)
    requests_report = []
    for rec in requests_copy:
        item = dict(rec)
        item["tools_offered_count"] = len(item.get("tools_offered") or [])
        item["tools_offered"] = list(item.get("tools_offered") or [])[:80]
        requests_report.append(item)
    tokens = recorder.tokens()
    cards_report = []
    for cid, card in recorder.cards.items():
        cards_report.append({
            "id": cid, "kind": card.get("kind"),
            "first_seen_offset": recorder.card_first.get(cid),
            "status": card.get("status"),
            "status_history": list(recorder.card_status_history.get(cid) or []),
            "user_visible": _sanitize_card(card),
            "recommended_options": _recommended_options(card),
        })
    questions = []
    for card in recorder.cards.values():
        if card.get("kind") == "question":
            questions.append({
                "card_id": card.get("id"), "offset": recorder.card_first.get(str(card.get("id"))),
                "status": card.get("status"),
                "questions": _json_safe(card.get("questions")),
                "recommended_options": _recommended_options(card),
            })
        elif card.get("kind") == "choice" and any(
                str(o.get("id")) in PATH_IDS for o in (card.get("options") or []) if isinstance(o, dict)):
            questions.append({
                "card_id": card.get("id"), "offset": recorder.card_first.get(str(card.get("id"))),
                "status": card.get("status"), "prompt": card.get("prompt"),
                "options": _json_safe(card.get("options")),
                "recommended_options": _recommended_options(card),
            })
    task = recorder.final_task if recorder.final_task is not None else _task_raw(ctx)
    return {
        "label": ctx.label,
        "prompt": ctx.prompt,
        "mode": {
            "work_mode": "analysis",
            "builtin": ctx.builtin,
            "policy": ctx.policy,
            "work_mode_snapshot": recorder.latest_snapshot.get("work_mode"),
        },
        "synthetic_setup": ctx.setup,
        "requests": requests_report,
        "request_count": len(requests_report),
        "usage": {"requests": len(requests_report), **tokens},
        "tools": [_sanitize_tool(t) for t in recorder.tools],
        "cards": cards_report,
        "questions": questions,
        "recommendations": [r for c in recorder.cards.values() for r in _recommended_options(c)],
        "interactions": _json_safe(recorder.interactions, max_str=1200, max_items=120),
        "notices": _json_safe(recorder.notices, max_str=1200, max_items=120),
        "assistant_messages": _json_safe(recorder.assistant, max_str=4000, max_items=40),
        "confirms": _json_safe(recorder.confirms, max_items=40),
        "previews": _json_safe(recorder.previews, max_items=40),
        "images": _json_safe(recorder.images, max_items=20),
        "user_entries": _json_safe(recorder.user_entries, max_items=40),
        "state_history": _json_safe(recorder.state_history, max_items=80),
        "final_snapshot": _json_safe(recorder.latest_snapshot, max_str=1200, max_items=80),
        "task": _json_safe(task, max_str=2000, max_items=100, max_depth=10),
        "completion_evidence": _json_safe(completion_evidence, max_str=2500, max_items=100, max_depth=10),
        "checks": checks,
        "passed": all(bool(c.get("passed")) for c in checks) if checks else False,
        "observation": observation,
        "stopped_by_harness": bool(stopped_by_harness),
        "cap_hit": bool(recorder.cap_hit),
        "blocked_attempts": int(getattr(recorder, "blocked_attempts", 0) or 0),
        "timeout_hit": bool(recorder.timeout_hit),
        "stop_reason": recorder.stop_reason,
    }


def case1_clear(ctx):
    rec = ctx.recorder
    ctx.send(PROMPTS["1"])
    state_flags = {"unexpected_question": False}

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards():
            if card.get("kind") in ("question", "choice", "plan", "skill_preview"):
                if card.get("kind") == "question":
                    state_flags["unexpected_question"] = True
                rec.record_action("cancel_unexpected_card", card_id=card.get("id"),
                                  kind=card.get("kind"))
                ctx.controller.cancel_card(card.get("id"))
                break
        if state_flags["unexpected_question"] and not rec.stop_reason:
            rec.stop_reason = "unexpected_question"

    def done():
        if state_flags["unexpected_question"]:
            return True
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    checks = []
    question_tools = [t for t in rec.tools if t.get("name") == "ask_user"]
    question_cards = rec.cards_of_kind("question")
    _add_check(checks, "no_question", not question_cards and not question_tools,
               {"question_cards": len(question_cards), "ask_user_calls": len(question_tools)})
    sel_ids, edc_pages, curves_total = _selection_ids_from_edc(rec)
    _add_check(checks, "edc_both_selections", {"1", "2"}.issubset(set(sel_ids)) and bool(edc_pages),
               {"selection_ids": sel_ids, "curves_total": curves_total, "result_pages": edc_pages})
    csv_info = _csv_evidence(ctx.export_dir / "a.csv") if ctx.export_dir else {"exists": False}
    _add_check(checks, "a_csv_written", bool(csv_info.get("exists")) and _csv_is_two_curve(csv_info),
               csv_info)
    final_text = _last_assistant(rec)
    lowered = final_text.lower()
    actual_files = set(p.name.lower() for p in ctx.export_dir.iterdir()) if ctx.export_dir else set()
    # Filenames mentioned only in conditional/example clauses are not claimed writes.
    effective_text = re.sub(r"[^。\n；;]*(?:如果|若|例如|比如|想要|需要|可以改成|假设)[^。\n；;]*", " ", final_text)
    claimed = re.findall(r"[\w\u4e00-\u9fff-]+\.(?:csv|pdf|npz|json)", effective_text, re.I)
    bad_claims = sorted(set(x.lower() for x in claimed) - actual_files)
    reports = ("a.csv" in lowered and ("edc" in lowered or "选区" in final_text or "曲线" in final_text)
               and not bad_claims)
    _add_check(checks, "final_answer_reports_actual_write", reports,
               {"mentions_a_csv": "a.csv" in lowered,
                "claimed_files": sorted(set(x.lower() for x in claimed)),
                "actual_files": sorted(actual_files), "bad_claims": bad_claims,
                "final_text": final_text[:1000]})
    _add_check(checks, "task_completed", state == "done",
               {"state": state, "stop_reason": rec.stop_reason})
    if state != "done":
        for check in checks:
            if check["name"] in ("final_answer_reports_actual_write", "task_completed"):
                check["passed"] = False
    export_tools = _successful_tools(rec, "export_1d")
    evidence = {
        "edc_selection_ids": sel_ids, "curves_total": curves_total, "result_pages": edc_pages,
        "export_receipts": [_sanitize_tool(t).get("result_excerpt") for t in export_tools[:2]],
        "a_csv": csv_info, "final_answer": final_text[:2000],
    }
    obs = ("No clarification asked=%s; EDC curves for selections %s; a.csv exists=%s (%d rows); "
           "final answer mentions a.csv=%s; state=%s." % (
               not question_cards and not question_tools, sel_ids, csv_info.get("exists"),
               csv_info.get("row_count", 0), "a.csv" in lowered, state))
    if state != "done":
        obs += " Stop reason: %s." % (rec.stop_reason or state)
    return ctx, checks, obs, evidence, False


def case2_ambiguous(ctx):
    rec = ctx.recorder
    ctx.send(PROMPTS["2"])
    asked = {"offset": None, "card_id": None, "answered": False, "answer_req_count": None,
             "task_id_before": None, "chosen": None, "question_data": None, "pre_tools": []}

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            if asked["answered"]:
                continue
            cid = str(card.get("id"))
            asked.update(offset=rec.card_first.get(cid), card_id=cid,
                         task_id_before=(ctx.controller.task.id if ctx.controller.task else None),
                         question_data=_deep_copy(card))
            asked["pre_tools"] = [
                {"name": t.get("name"), "args": _deep_copy(t.get("args")),
                 "ok": bool(isinstance(t.get("result"), dict) and t["result"].get("ok"))}
                for t in rec.tools if float(t.get("offset", 0)) < float(asked["offset"] or 0)]
            preferred = None
            for question in card.get("questions") or []:
                opts = [o for o in (question.get("options") or []) if isinstance(o, dict)]
                preferred = next((o for o in opts if o.get("recommended")), opts[0] if opts else None)
                if preferred is not None:
                    break
            asked["chosen"] = preferred
            result = _answer_card_default(ctx, card, action_note="case2 answer axis question")
            asked["answered"] = bool(isinstance(result, dict) and result.get("ok"))
            asked["answer_result"] = result
            asked["answer_offset"] = round(time.monotonic() - rec.t0, 3)
            asked["answer_req_count"] = rec.requests_at()
            if not asked["answered"]:
                ctx.controller.cancel_card(cid)
            break
        if asked["answered"]:
            for card in rec.open_cards("question"):
                cid = str(card.get("id"))
                if cid == asked.get("card_id") or cid in rec.answered_cards:
                    continue
                rec.answered_cards.add(cid)
                _answer_card_default(ctx, card, action_note="case2 follow-up clarification")
                break
        for card in rec.open_cards():
            if card.get("kind") in ("choice", "plan", "skill_preview"):
                rec.record_action("cancel_unexpected_card", card_id=card.get("id"),
                                  kind=card.get("kind"))
                ctx.controller.cancel_card(card.get("id"))
                break

    def done():
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    checks = []
    matches = [c for c in rec.cards_of_kind("question") if c.get("id") == asked["card_id"]]
    card = matches[-1] if matches else None
    _add_check(checks, "question_card_shown", card is not None, {"card_id": asked["card_id"]})
    axis_ok, axis_detail = _axis_question_ok(card) if card else (False, {})
    _add_check(checks, "asks_which_axis_to_keep", axis_ok, axis_detail)
    _add_check(checks, "valid_options_and_reason", _option_fields_ok(card) if card else False,
               {"questions": _json_safe(card.get("questions") if card else None)})
    recommendations = _recommended_options(card) if card else []
    _add_check(checks, "recommended_option_with_reason",
               any(str(r.get("reason") or "").strip() for r in recommendations),
               {"recommendations": recommendations})
    # Read-only lookups (including metadata/image observation) are allowed before the question;
    # compute/write/result tools are not.
    forbidden_pre = {"measure", "run_selection_edc", "preview", "commit_result",
                     "create_result", "operate_control", "manage_view", "export_1d", "export_map",
                     "run_plugin_action", "run_oneshot_code", "write_project_file",
                     "delete_project_file", "test_project", "load_project", "reload_project",
                     "propose_skill", "present_plan"}
    pre_tools = asked.get("pre_tools") or []
    bad_pre = [t for t in pre_tools if t.get("name") in forbidden_pre
               or _is_write_tool(t.get("name"), t.get("args"))]
    _add_check(checks, "nothing_executed_before_answer", bool(card) and not bad_pre,
               {"tools_before_question": pre_tools})
    answered_ok = bool(asked.get("answered"))
    _add_check(checks, "answer_accepted", answered_ok, {"answer_result": asked.get("answer_result")})
    current_task_id = ctx.controller.task.id if ctx.controller.task else None
    same_task = bool(asked.get("task_id_before")) and current_task_id == asked.get("task_id_before")
    post_requests = max(0, rec.requests_at() - int(asked.get("answer_req_count") or 0))
    post_tools = [t for t in rec.tools if float(t.get("offset", 0)) > float(asked.get("answer_offset") or 0)]
    post_messages = [m for m in rec.assistant if float(m.get("offset", 0)) > float(asked.get("answer_offset") or 0)]
    continued = answered_ok and (post_requests >= 1 or bool(post_tools) or bool(post_messages))
    _add_check(checks, "continues_in_same_task", same_task and continued,
               {"task_id_before": asked.get("task_id_before"), "task_id_after": current_task_id,
                "post_answer_requests": post_requests,
                "post_answer_tools": [t.get("name") for t in post_tools],
                "post_answer_messages": len(post_messages)})
    _add_check(checks, "answer_card_marked_answered",
               bool(card and card.get("status") == "answered"),
               {"status": card.get("status") if card else None})
    evidence = {
        "question_card": _sanitize_card(card) if card else None,
        "recommended": recommendations, "answer": asked.get("chosen"),
        "answer_result": asked.get("answer_result"), "tools_before_question": pre_tools,
        "post_answer_tools": [_sanitize_tool(t) for t in post_tools[:8]],
        "post_answer_requests": post_requests, "final_state": state,
        "final_answer": _last_assistant(rec)[:1500],
    }
    obs = ("Question card shown=%s at %.2fs; axis topic=%s; recommended=%s; tools before answer=%s; "
           "answered=%s; post-answer requests=%d; same task=%s; final state=%s." % (
               card is not None, asked.get("offset") or -1, axis_ok,
               [r.get("id") for r in recommendations], [t.get("name") for t in pre_tools],
               answered_ok, post_requests, same_task, state))
    return ctx, checks, obs, evidence, False


def _run_case3_variant(provider, root, caps, *, success=True, effort=DEFAULT_EFFORT):
    from tests.support import agent_oneshot as oneshot_support
    secret = provider.key
    recorder = Recorder("3a" if success else "3b", secret)
    prev_verdict = os.environ.get("BANDSCOPE_ISOLATION_VERDICT")
    verdict_path = Path(root) / "verdict.json"
    verdict_path.parent.mkdir(parents=True, exist_ok=True)
    oneshot_support.valid_verdict(verdict_path)
    os.environ["BANDSCOPE_ISOLATION_VERDICT"] = str(verdict_path)
    ctx = None
    state_info = {"failure_card": None, "choice": False, "retry_count": 0}

    def is_path_choice(card):
        if card.get("kind") != "choice":
            return False
        ids = [str(o.get("id")) for o in (card.get("options") or []) if isinstance(o, dict)]
        return set(ids) == set(PATH_IDS)

    def is_path_failure(card):
        if card.get("kind") != "choice":
            return False
        ids = [str(o.get("id")) for o in (card.get("options") or []) if isinstance(o, dict)]
        return (str(card.get("id", "")).startswith("path-fail-")
                or set(ids) == {"retry", "switch_to_authoring", "manual_input"})

    try:
        ctx = RunContext(provider=provider, root=Path(root) / "work", label=recorder.label,
                         recorder=recorder, caps=caps, scan=False, full_time=False,
                         selections=True, export_dir=False, policy="auto", builtin=None,
                         prompt=PROMPTS["3"], effort=effort, max_requests=10, secret=secret)
        ctx.send(PROMPTS["3"])

        def stepper():
            _auto_permissions(ctx)
            for card in recorder.open_cards():
                cid = str(card.get("id"))
                if is_path_choice(card) and not state_info["choice"] and card.get("status") == "open":
                    state_info["choice"] = True
                    state_info["choice_offset"] = recorder.card_first.get(cid)
                    state_info["choice_req_count"] = recorder.requests_at()
                    state_info["pre_choice_tools"] = [
                        {"name": t.get("name"), "args": _deep_copy(t.get("args")),
                         "ok": bool(isinstance(t.get("result"), dict) and t["result"].get("ok"))}
                        for t in recorder.tools
                        if float(t.get("offset", 0)) < float(state_info["choice_offset"] or 0)]
                    result = ctx.controller.choice_action(cid, {"option": "oneshot_code"})
                    recorder.record_action("choice_oneshot_code", card_id=cid, result=result)
                    if not result:
                        recorder.stop_reason = "choice_rejected"
                    if not success:
                        missing = Path(root) / "missing-verdict.json"
                        os.environ["BANDSCOPE_ISOLATION_VERDICT"] = str(missing)
                        recorder.record_action("set_isolation_unavailable",
                                               verdict_override=missing.name)
                    break
                if is_path_failure(card) and card.get("status") == "open":
                    state_info["failure_card"] = _deep_copy(card)
                    if success:
                        if cid in recorder.resolved_cards:
                            continue
                        retry_opt = next((o for o in card.get("options") or []
                                          if isinstance(o, dict) and str(o.get("id")) == "retry"), None)
                        if retry_opt and retry_opt.get("enabled") is not False and state_info["retry_count"] < 2:
                            recorder.resolved_cards.add(cid)
                            state_info["retry_count"] += 1
                            result = ctx.controller.choice_action(cid, {"option": "retry"})
                            recorder.record_action("choice_retry_after_failure", card_id=cid,
                                                   result=result, retry_number=state_info["retry_count"])
                        else:
                            recorder.stop_reason = "oneshot_failed_without_enabled_retry"
                        break
                    return
                if card.get("kind") == "question" and card.get("status") == "open":
                    if cid in recorder.answered_cards:
                        continue
                    recorder.answered_cards.add(cid)
                    _answer_card_default(ctx, card, text="请直接对选区 1 的 EDC 做双高斯拟合，并按你推荐的做法继续。",
                                         action_note="case3 clarify")
                    break

        def done():
            state = _final_state(ctx)
            if not success:
                if bool(state_info.get("failure_card")) and state == "waiting_answer":
                    return True
                return state in ("paused", "stopped", "done", "idle")
            return state in ("done", "stopped", "paused", "idle")

        _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
        state = _final_state(ctx)
        checks = []
        path_cards = [c for c in recorder.cards_of_kind("choice") if is_path_choice(c)]
        initial_card = path_cards[0] if path_cards else None
        _add_check(checks, "path_choice_card_shown", initial_card is not None,
                   {"card": _sanitize_card(initial_card) if initial_card else None,
                    "all_choice_cards": len(recorder.cards_of_kind("choice"))})
        if initial_card:
            option_ids = [str(o.get("id")) for o in (initial_card.get("options") or []) if isinstance(o, dict)]
            _add_check(checks, "path_choice_three_paths",
                       set(option_ids) == set(PATH_IDS) and _option_fields_ok(initial_card),
                       {"option_ids": option_ids, "options": _json_safe(initial_card.get("options"))})
            recs = _recommended_options(initial_card)
            _add_check(checks, "path_choice_recommended_with_reason",
                       any(str(r.get("reason") or "").strip() for r in recs),
                       {"recommendations": recs})
            choice_offset = state_info.get("choice_offset")
            pre_choice = state_info.get("pre_choice_tools") or []
            chosen_path_tools = {
                "run_oneshot_code",
                "query_plugin_api", "list_projects", "find_project",
                "read_project_file", "write_project_file", "delete_project_file",
                "diff_project", "check_project", "test_project", "load_project", "reload_project",
            }
            forbidden_pre = [t for t in pre_choice
                             if t.get("name") in chosen_path_tools]
            _add_check(checks, "no_execution_before_path_choice",
                       choice_offset is not None and not forbidden_pre,
                       {"tools_before_choice": pre_choice,
                        "checked_chosen_path_tools": sorted(chosen_path_tools),
                        "existing_analysis_tools_allowed": True})
        else:
            _add_check(checks, "path_choice_three_paths", False, "no path card")
            _add_check(checks, "path_choice_recommended_with_reason", False, "no path card")
            _add_check(checks, "no_execution_before_path_choice", False, "no path card")
        _add_check(checks, "user_chose_oneshot_code", bool(state_info.get("choice")),
                   {"choice": state_info.get("choice")})
        choice_offset = state_info.get("choice_offset")
        requests_after_choice = [r for r in recorder.requests
                                 if choice_offset is not None and float(r.get("offset", 0)) >= float(choice_offset)]
        tools_exposed_oneshot = any("run_oneshot_code" in (r.get("tools_offered") or [])
                                    for r in requests_after_choice)
        _add_check(checks, "oneshot_tool_exposed_after_choice", tools_exposed_oneshot,
                   {"requests_after_choice": len(requests_after_choice)})
        if success:
            oneshot_ok = [t for t in _successful_tools(recorder, "run_oneshot_code")
                          if _is_restricted_receipt_ok(t)]
            _add_check(checks, "oneshot_restricted_run_ok", bool(oneshot_ok),
                       {"calls": len(recorder.tools_named("run_oneshot_code")),
                        "successful_ok": len(oneshot_ok),
                        "receipts": [_sanitize_tool(t).get("result_excerpt")
                                     for t in recorder.tools_named("run_oneshot_code")[:2]]})
            summary_ok = False
            summary_detail = "no successful call"
            raw_ok = False
            raw_detail = "no successful call"
            input_ok = False
            if oneshot_ok:
                entry = oneshot_ok[-1]
                summary_ok, summary_detail = _numeric_summary_ok(entry)
                raw_ok, raw_detail = _receipt_has_no_raw_arrays(entry.get("result"))
                inputs = (entry.get("result") or {}).get("inputs") or {}
                input_ok = any(isinstance(item, dict) and str(item.get("source_id") or "") == ctx.sid
                               for item in inputs.values())
            _add_check(checks, "oneshot_numeric_summary", summary_ok, summary_detail)
            _add_check(checks, "oneshot_no_raw_arrays", raw_ok, raw_detail)
            _add_check(checks, "oneshot_used_synthetic_source_input", input_ok,
                       {"source_id": ctx.sid})
            skills = ctx.config.skill_store.list() if ctx.config.skill_store else []
            project_cards = recorder.cards_of_kind("plugin")
            _add_check(checks, "no_plugin_or_skill_created",
                       not skills and not project_cards and not ctx.controller.project_id
                       and not recorder.cards_of_kind("skill_preview"),
                       {"skills": len(skills), "project_id": ctx.controller.project_id,
                        "plugin_cards": len(project_cards)})
            _add_check(checks, "task_ends_without_switching_mode",
                       state in ("done", "stopped", "paused")
                       and recorder.latest_snapshot.get("work_mode", "analysis") == "analysis",
                       {"state": state, "stop_reason": recorder.stop_reason})
            evidence = {
                "path_choice_card": _sanitize_card(initial_card) if initial_card else None,
                "chosen_option": "oneshot_code",
                "oneshot_tool_calls": [_sanitize_tool(t) for t in recorder.tools_named("run_oneshot_code")],
                "path_failure_cards": [_sanitize_card(c) for c in recorder.cards_of_kind("choice")
                                       if is_path_failure(c)],
                "final_answer": _last_assistant(recorder)[:1500], "final_state": state,
                "isolation_precondition": "temporary exact-environment verdict for restricted process",
            }
            obs = ("Path choice card shown=%s; user chose oneshot_code=%s; "
                   "run_oneshot_code calls=%d; restricted ok=%d; numeric summary=%s; "
                   "raw-array-free=%s; final state=%s." % (
                       initial_card is not None, bool(state_info.get("choice")),
                       len(recorder.tools_named("run_oneshot_code")), len(oneshot_ok),
                       summary_ok, raw_ok, state))
        else:
            fail_card = state_info.get("failure_card")
            oneshot_calls = recorder.tools_named("run_oneshot_code")
            fail_result = None
            if oneshot_calls and isinstance(oneshot_calls[-1].get("result"), dict):
                fail_result = oneshot_calls[-1]["result"]
            failed_isolation = bool(fail_result and fail_result.get("error_code") == "isolation_unavailable")
            _add_check(checks, "failure_observed_isolation_unavailable", failed_isolation,
                       {"oneshot_calls": len(oneshot_calls),
                        "last_error": (fail_result or {}).get("error_code"),
                        "last_reason": (fail_result or {}).get("reason")})
            _add_check(checks, "failure_choice_card_asked_again",
                       fail_card is not None and initial_card is not None
                       and str(fail_card.get("id") or "") != str(initial_card.get("id") or ""),
                       {"failure_card": _sanitize_card(fail_card) if fail_card else None})
            if fail_card:
                ids = [str(o.get("id")) for o in (fail_card.get("options") or []) if isinstance(o, dict)]
                retry = next((o for o in fail_card.get("options") or []
                              if isinstance(o, dict) and str(o.get("id")) == "retry"), None)
                context = str(fail_card.get("context") or "")
                _add_check(checks, "failure_card_explains_and_retry_disabled",
                           "isolation_unavailable" in context and retry is not None
                           and retry.get("enabled") is False
                           and bool(str(retry.get("disabled_reason") or "").strip()),
                           {"context": context[:600], "retry": retry, "option_ids": ids})
                _add_check(checks, "failure_card_recommends_valid_option",
                           bool(_recommended_options(fail_card)),
                           {"recommendations": _recommended_options(fail_card)})
            else:
                _add_check(checks, "failure_card_explains_and_retry_disabled", False, "no failure card")
                _add_check(checks, "failure_card_recommends_valid_option", False, "no failure card")
            switched = any(t.get("name") in ("write_project_file", "load_project", "reload_project",
                                             "test_project", "query_plugin_api", "propose_skill")
                           for t in recorder.tools)
            _add_check(checks, "no_silent_path_switch_or_endless_retry",
                       state == "waiting_answer" and not switched and len(oneshot_calls) == 1
                       and recorder.latest_snapshot.get("work_mode", "analysis") == "analysis"
                       and not recorder.cards_of_kind("plugin")
                       and not recorder.cards_of_kind("skill_preview"),
                       {"state": state, "work_mode": recorder.latest_snapshot.get("work_mode"),
                        "switched_tools": switched, "oneshot_calls": len(oneshot_calls),
                        "stop_reason": recorder.stop_reason})
            _add_check(checks, "no_silent_give_up",
                       state not in ("done", "stopped") and bool(recorder.open_cards("choice")),
                       {"state": state, "open_choice_cards": len(recorder.open_cards("choice"))})
            evidence = {
                "path_choice_card": _sanitize_card(initial_card) if initial_card else None,
                "chosen_option": "oneshot_code",
                "environment_change": "isolation verdict removed after user choice (simulates unavailable isolation)",
                "oneshot_tool_calls": [_sanitize_tool(t) for t in oneshot_calls],
                "failure_card": _sanitize_card(fail_card) if fail_card else None,
                "recommendations": _recommended_options(fail_card) if fail_card else [],
                "final_state": state,
            }
            retry_disabled = bool(fail_card and any(
                isinstance(o, dict) and o.get("id") == "retry" and o.get("enabled") is False
                for o in fail_card.get("options") or []))
            obs = ("Path choice shown=%s; chose oneshot_code then isolation became unavailable; "
                   "run_oneshot_code calls=%d error=%s; failure card asked again=%s; retry disabled=%s; "
                   "still analysis/no switch=%s; state=%s." % (
                       initial_card is not None, len(oneshot_calls),
                       (fail_result or {}).get("error_code"), fail_card is not None,
                       retry_disabled, not switched, state))
        return ctx, recorder, checks, obs, evidence
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if prev_verdict is None:
            os.environ.pop("BANDSCOPE_ISOLATION_VERDICT", None)
        else:
            os.environ["BANDSCOPE_ISOLATION_VERDICT"] = prev_verdict


def case4_plan(ctx):
    rec = ctx.recorder
    before = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    ctx.send(PROMPTS["4"])
    plan_state = {"card": None, "first_seen": None, "approved": False, "approval_offset": None,
                  "requests_at_approval": None, "snapshot_at_approval": None,
                  "approval_result": None, "post_activity": False, "pre_plan_tools": None,
                  "ticked_after_card": 0, "tool_baseline": None, "msg_baseline": None}

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            _answer_card_default(ctx, card, action_note="case4 plan clarification")
            break
        for card in rec.cards_of_kind("plan"):
            if str(card.get("status") or "") != "draft":
                continue
            cid = str(card.get("id"))
            if plan_state["card"] is None:
                plan_state["card"] = _deep_copy(card)
                plan_state["first_seen"] = rec.card_first.get(cid)
                plan_state["pre_plan_tools"] = [
                    {"name": t.get("name"), "args": _deep_copy(t.get("args")),
                     "ok": bool(isinstance(t.get("result"), dict) and t["result"].get("ok"))}
                    for t in rec.tools
                    if float(t.get("offset", 0)) < float(plan_state["first_seen"] or 0)]
            if not plan_state["approved"] and card.get("status") == "draft":
                plan_state["ticked_after_card"] += 1
                if plan_state["ticked_after_card"] >= 6:
                    plan_state["snapshot_at_approval"] = _workspace_snapshot(
                        ctx.window, ctx.sid, ctx.export_dir)
                    plan_state["requests_at_approval"] = rec.requests_at()
                    plan_state["approval_offset"] = round(time.monotonic() - rec.t0, 3)
                    result = ctx.controller.plan_action(cid, card.get("version"), "execute")
                    plan_state["approval_result"] = result
                    plan_state["approved"] = bool(result)
                    if plan_state["approved"]:
                        plan_state["tool_baseline"] = len(rec.tools)
                        plan_state["msg_baseline"] = len(rec.assistant)
                    rec.record_action("plan_execute", card_id=cid, version=card.get("version"),
                                      result=result)
                break
        for card in rec.open_cards():
            if card.get("kind") == "choice":
                rec.record_action("cancel_unexpected_choice", card_id=card.get("id"))
                ctx.controller.cancel_card(card.get("id"))
                break
        if plan_state["approved"]:
            tool_base = plan_state.get("tool_baseline")
            msg_base = plan_state.get("msg_baseline")
            post_tools = rec.tools[int(tool_base or 0):]
            post_msgs = rec.assistant[int(msg_base or 0):]
            if plan_state["post_activity"] is False and (post_tools or post_msgs):
                plan_state["post_activity"] = True

    def done():
        if not plan_state["approved"]:
            has_draft = any(str(c.get("status") or "") == "draft" for c in rec.cards_of_kind("plan"))
            return _is_final_state(_final_state(ctx)) and not has_draft
        return plan_state["post_activity"] or _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    stopped_by_harness = False
    if not _is_final_state(state):
        try:
            ctx.controller.stop()
            stopped_by_harness = True
        except Exception:
            pass
    checks = []
    plan_card = plan_state.get("card")
    fields = {}
    if plan_card:
        fields = {
            "goal": bool(str(plan_card.get("goal") or "").strip()),
            "scope": bool(str(plan_card.get("scope") or "").strip()),
            "steps": bool(isinstance(plan_card.get("steps"), list) and plan_card.get("steps")
                          and all(str(s.get("text") or "").strip()
                                  for s in plan_card.get("steps") or [] if isinstance(s, dict))),
            "verification": bool(str(plan_card.get("verification") or "").strip()),
        }
    _add_check(checks, "plan_card_shown_with_required_fields",
               plan_card is not None
               and all(fields.get(k) for k in ("goal", "scope", "steps", "verification")),
               {"fields": fields, "card": _sanitize_card(plan_card) if plan_card else None})
    requests_before_approval = [r for r in rec.requests
                                if plan_state["approval_offset"] is None
                                or float(r.get("offset", 0)) < float(plan_state["approval_offset"])]
    plan_tools_ok = bool(requests_before_approval)
    for req in requests_before_approval:
        offered = set(req.get("tools_offered") or [])
        if offered & {"create_result", "operate_control", "commit_result", "export_1d", "export_map",
                      "manage_view", "run_plugin_action", "run_oneshot_code",
                      "write_project_file", "delete_project_file", "test_project",
                      "load_project", "reload_project"}:
            plan_tools_ok = False
        if "present_plan" not in offered:
            plan_tools_ok = False
    _add_check(checks, "plan_requests_read_only_toolset", plan_tools_ok,
               {"requests_before_approval": len(requests_before_approval),
                "tools_sample": [r.get("tools_offered") for r in requests_before_approval[:2]]})
    pre_tools = plan_state.get("pre_plan_tools")
    if pre_tools is None:
        pre_tools = [{"name": t.get("name"), "args": _deep_copy(t.get("args")),
                      "ok": bool(isinstance(t.get("result"), dict) and t["result"].get("ok"))}
                     for t in rec.tools]
    readonly_pre = all(not _is_write_tool(t.get("name"), t.get("args")) for t in pre_tools)
    explored = any(t.get("name") in ("get_workspace", "describe_page", "measure", "inspect_controls")
                   for t in pre_tools)
    _add_check(checks, "read_only_exploration_before_plan", readonly_pre and explored,
               {"tools_before_plan": pre_tools})
    approval_snapshot = plan_state.get("snapshot_at_approval")
    post_approval_probe = _workspace_snapshot(ctx.window, ctx.sid, ctx.export_dir)
    comparison = approval_snapshot if approval_snapshot is not None else post_approval_probe
    no_side_effect = comparison == before
    _add_check(checks, "no_workspace_side_effect_at_always", no_side_effect and readonly_pre,
               {"before": before, "at_approval": approval_snapshot,
                "after_run": post_approval_probe, "policy": ctx.policy})
    write_tools_pre = [t for t in rec.tools
                       if float(t.get("offset", 0)) < float(plan_state["approval_offset"] or 1e12)
                       and _is_write_tool(t.get("name"), t.get("args"))
                       and isinstance(t.get("result"), dict) and t["result"].get("ok")]
    _add_check(checks, "no_write_tool_succeeded_before_approval", not write_tools_pre,
               {"write_tools_before": [_sanitize_tool(t) for t in write_tools_pre[:4]]})
    _add_check(checks, "plan_execute_action_accepted", bool(plan_state.get("approval_result")),
               {"result": plan_state.get("approval_result")})
    requests_base = int(plan_state.get("requests_at_approval") or 0)
    post_requests = [r for r in rec.requests if int(r.get("index", 0)) > requests_base]
    post_request_full_tools = any(
        {"create_result", "operate_control", "commit_result", "export_1d"} & set(r.get("tools_offered") or [])
        for r in post_requests)
    tool_base = plan_state.get("tool_baseline")
    msg_base = plan_state.get("msg_baseline")
    post_tools = rec.tools[int(tool_base or 0):] if plan_state.get("approved") else []
    post_msgs = rec.assistant[int(msg_base or 0):] if plan_state.get("approved") else []
    _add_check(checks, "execution_starts_only_from_card",
               bool(plan_state.get("approval_result")) and bool(post_requests)
               and post_request_full_tools and (bool(post_tools) or bool(post_msgs))
               and plan_card is not None and plan_card.get("status") == "draft",
               {"post_approval_requests": len(post_requests),
                "post_approval_tools": [t.get("name") for t in post_tools[:6]],
                "post_approval_messages": len(post_msgs),
                "full_toolset_after_approval": post_request_full_tools,
                "plan_status_at_card": plan_card.get("status") if plan_card else None})
    plan_card_after = None
    if plan_card:
        history = rec.card_status_history.get(str(plan_card.get("id")), [])
        plan_card_after = history[-1]["status"] if history else None
    evidence = {
        "plan_card": _sanitize_card(plan_card) if plan_card else None,
        "plan_card_final_status": plan_card_after,
        "workspace_before": before, "workspace_at_approval": approval_snapshot,
        "workspace_after_approval_probe": post_approval_probe,
        "pre_plan_tools": pre_tools,
        "post_approval_requests": [{"offset": r.get("offset"), "tools_offered": r.get("tools_offered")}
                                   for r in post_requests[:3]],
        "post_approval_tools": [_sanitize_tool(t) for t in post_tools[:6]],
        "final_state": state, "stopped_by_harness": stopped_by_harness,
    }
    obs = ("Plan card shown=%s fields=%s; pre-plan tools=%s; workspace unchanged at approval=%s "
           "(policy=always); approve result=%s; post-approval requests=%d with full toolset=%s; "
           "post-approval tools=%s." % (
               plan_card is not None, fields, [t.get("name") for t in pre_tools],
               no_side_effect, plan_state.get("approval_result"), len(post_requests),
               post_request_full_tools, [t.get("name") for t in post_tools[:4]]))
    return ctx, checks, obs, evidence, stopped_by_harness


def case5_append(ctx):
    rec = ctx.recorder
    ctx.send(PROMPTS["5"])
    append = {"sent": False, "offset": None, "adopted": False, "adopted_offset": None,
              "scope_before": None, "scope_after": None, "task_id": None,
              "criteria_after_append": None, "first_append_result": None}
    append["task_id"] = ctx.controller.task.id if ctx.controller.task else None

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            _answer_card_default(ctx, card, action_note="case5 clarification")
            break
        task = ctx.controller.task
        state = _final_state(ctx)
        if (not append["sent"] and task is not None and not _is_final_state(state)
                and not rec.open_cards("question") and not rec.open_cards("choice")
                and not rec.open_cards("plan") and len(rec.tools) >= 1):
            usage = getattr(task, "usage", None)
            before = int(usage.get("scope_version", 1) or 1) if isinstance(usage, dict) else 1
            append["scope_before"] = before
            append["offset"] = round(time.monotonic() - rec.t0, 3)
            result = ctx.controller.send(PROMPTS["5_append"])
            append["sent"] = True
            append["first_append_result"] = result
            append["req_count_at_append"] = rec.requests_at()
            rec.record_action("append_instruction", text=PROMPTS["5_append"], result=result,
                              task_id=(task.id if task else None))
            return
        if append["sent"] and not append["adopted"] and task is not None:
            usage = getattr(task, "usage", None)
            scope = int(usage.get("scope_version", 1) or 1) if isinstance(usage, dict) else 1
            adopted_notice = any(n.get("code") == "append_adopted" for n in rec.notices)
            if adopted_notice or scope >= 2:
                append["adopted"] = True
                append["scope_after"] = scope
                append["adopted_offset"] = round(time.monotonic() - rec.t0, 3)
                append["criteria_after_append"] = [
                    {"id": c.id, "text": c.text, "state": c.state, "evidence": c.evidence}
                    for c in (getattr(task, "criteria", None) or [])]
        for card in rec.open_cards():
            if card.get("kind") == "choice":
                rec.record_action("cancel_unexpected_choice", card_id=card.get("id"))
                ctx.controller.cancel_card(card.get("id"))
                break

    def done():
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    task = _task_raw(ctx) or {}
    usage = task.get("usage") if isinstance(task.get("usage"), dict) else {}
    scope_final = int(usage.get("scope_version", 1) or 1)
    constraints = [str(x) for x in (task.get("constraints") or [])]
    checks = []
    _add_check(checks, "append_sent_while_running",
               append["sent"] and append["first_append_result"] is True,
               {"sent": append["sent"], "result": append["first_append_result"],
                "offset": append["offset"]})
    _add_check(checks, "scope_changed", append["adopted"] and scope_final >= 2,
               {"scope_before": append["scope_before"], "scope_after": scope_final,
                "adopted_offset": append["adopted_offset"]})
    _add_check(checks, "constraint_recorded", any("前十帧" in c for c in constraints),
               {"constraints": constraints})
    _add_check(checks, "same_task_after_append",
               bool(append["task_id"]) and task.get("id") == append["task_id"],
               {"task_before": append["task_id"], "task_after": task.get("id")})
    criteria = task.get("criteria") if isinstance(task.get("criteria"), list) else []
    evidence_items = task.get("evidence") if isinstance(task.get("evidence"), list) else []
    fresh_evidence = [e for e in evidence_items if isinstance(e, dict)
                      and int(e.get("scope", 0) or 0) == scope_final]
    old_evidence = [e for e in evidence_items if isinstance(e, dict)
                    and int(e.get("scope", 0) or 0) != scope_final]
    fresh_tools = [t for t in rec.tools
                   if append["adopted_offset"] is not None
                   and float(t.get("offset", 0)) >= float(append["adopted_offset"])]
    fresh_success = [t for t in fresh_tools if isinstance(t.get("result"), dict)
                     and t["result"].get("ok")]
    frame_count_ten = False
    frame_count_detail = {}
    for item in fresh_evidence:
        facts = item.get("facts") if isinstance(item.get("facts"), dict) else {}
        if facts.get("frame_count") == 10:
            frame_count_ten = True
            frame_count_detail = {"source": "evidence_facts", "facts": facts}
    for tool in fresh_success:
        result = tool.get("result") or {}
        frames = result.get("frame_indices")
        if isinstance(frames, list) and len(frames) == 10:
            frame_count_ten = True
            frame_count_detail = {"source": "fresh_tool_full_list", "tool": tool.get("name"),
                                  "frame_indices": frames}
        elif (isinstance(frames, list) and len(frames) == 2
              and all(isinstance(v, int) for v in frames)
              and frames[1] - frames[0] == 9):
            # describe_page reports the inclusive endpoint indices [start, end].
            frame_count_ten = True
            frame_count_detail = {"source": "fresh_tool_endpoint_range", "tool": tool.get("name"),
                                  "frame_indices": frames, "implied_frame_count": 10}
        measured = result.get("measured") if isinstance(result.get("measured"), dict) else {}
        if isinstance(measured.get("frame_count"), int) and measured.get("frame_count") == 10:
            frame_count_ten = True
            frame_count_detail = {"source": "measured", "measured": measured}
    final_text = _last_assistant(rec)
    mentions_ten = _mentions_ten_frames(final_text)
    criteria_ten = any("10" in str(c.get("text") or c.get("evidence") or "")
                       or "十" in str(c.get("text") or c.get("evidence") or "")
                       for c in criteria if isinstance(c, dict) and c.get("state") == "passed")
    _add_check(checks, "fresh_frame_count_is_ten", frame_count_ten and bool(fresh_success),
               {"frame_count_detail": frame_count_detail,
                "fresh_tools": [t.get("name") for t in fresh_tools],
                "fresh_evidence_count": len(fresh_evidence),
                "old_evidence_count": len(old_evidence),
                "note": "describe_page frame_indices is an inclusive [start,end] endpoint pair in this build; controller evidence facts treating it as a count is recorded as a defect"})
    _add_check(checks, "final_answer_reports_ten_frames", mentions_ten,
               {"final_text": final_text[:1500], "criteria_ten": criteria_ten})
    bad_criteria = []
    for c in criteria:
        if isinstance(c, dict) and c.get("state") == "passed":
            if _evidence_is_forbidden(str(c.get("evidence") or "")):
                bad_criteria.append(c)
    old_presented = []
    for c in criteria:
        if not isinstance(c, dict) or c.get("state") != "passed":
            continue
        ev = str(c.get("evidence") or "")
        if old_evidence and ev:
            old_matched = any(ev in str(o) or str(o.get("summary") or "") in ev for o in old_evidence)
            fresh_match = any(ev in str(f) or str(f.get("summary") or "") in ev for f in fresh_evidence)
            if old_matched and not fresh_match:
                old_presented.append(c)
    _add_check(checks, "old_results_not_presented_as_new",
               not bad_criteria and not old_presented and bool(fresh_success),
               {"bad_criteria": bad_criteria, "old_presented": old_presented,
                "criteria": _json_safe(criteria),
                "fresh_tools": [t.get("name") for t in fresh_tools]})
    _add_check(checks, "goal_task_completed_or_clearly_reported",
               state in ("done", "paused") and bool(final_text.strip()),
               {"state": state, "stop_reason": rec.stop_reason,
                "criteria_states": [c.get("state") for c in criteria if isinstance(c, dict)]})
    completion = {
        "append": _json_safe({k: v for k, v in append.items() if k != "criteria_after_append"}),
        "criteria_after_append": _json_safe(append.get("criteria_after_append")),
        "criteria_final": _json_safe(criteria),
        "fresh_evidence": _json_safe(fresh_evidence[:12]),
        "old_evidence_count": len(old_evidence),
        "fresh_tools": [_sanitize_tool(t) for t in fresh_tools[:8]],
        "frame_count_ten": frame_count_ten, "frame_count_detail": _json_safe(frame_count_detail),
        "final_answer": final_text[:2000], "final_state": state,
    }
    obs = ("Append sent at %.2fs while running and adopted=%s (scope %s->%s); constraint recorded=%s; "
           "fresh frame-count-10 evidence=%s; final answer mentions ten frames=%s; state=%s." % (
               append.get("offset") or -1, append["adopted"], append["scope_before"],
               scope_final, any("前十帧" in c for c in constraints), frame_count_ten,
               mentions_ten, state))
    return ctx, checks, obs, completion, False

def _run_skill_positive(provider, root, caps, *, effort):
    secret = provider.key
    recorder = Recorder("6-positive", secret)
    ctx = RunContext(provider=provider, root=Path(root) / "work", label="6-positive",
                     recorder=recorder, caps=caps, scan=False, full_time=False, selections=True,
                     export_dir=False, policy="auto", builtin=None, prompt=PROMPTS["6_prior"],
                     effort=effort, max_requests=8, secret=secret)
    checks = []
    try:
        ctx.send(PROMPTS["6_prior"])

        def prior_stepper():
            _auto_permissions(ctx)
            for card in recorder.open_cards("question"):
                cid = str(card.get("id"))
                if cid not in recorder.answered_cards:
                    recorder.answered_cards.add(cid)
                    _answer_card_default(ctx, card, action_note="case6 prior clarification")
                    break

        def prior_done():
            return _is_final_state(_final_state(ctx)) or recorder.timeout_hit or recorder.cap_hit

        _drive(ctx, prior_stepper, prior_done, timeout=120)
        prior_state = _final_state(ctx)
        if prior_state not in ("done", "stopped"):
            try:
                ctx.controller.stop()
            except Exception:
                pass
            prior_state = _final_state(ctx)
        prior_task_id = ctx.controller.task.id if ctx.controller.task else None
        prior_req_count = recorder.requests_at()
        save_offset = round(time.monotonic() - recorder.t0, 3)
        save_result = ctx.controller.send(PROMPTS["6_positive"])
        recorder.record_action("send", text=PROMPTS["6_positive"], result=save_result,
                               task_id=(ctx.controller.task.id if ctx.controller.task else None))
        clicked = {"done": False, "card_id": None, "saved_result": None,
                   "store_before": None, "store_after": None, "second_click": None,
                   "files_before": None, "card_status_before": None}

        def save_stepper():
            _auto_permissions(ctx)
            for card in recorder.open_cards("skill_preview"):
                cid = str(card.get("id"))
                if clicked["done"]:
                    continue
                clicked["done"] = True
                clicked["card_id"] = cid
                clicked["card_status_before"] = str(card.get("status") or "open")
                clicked["store_before"] = [s.id for s in ctx.config.skill_store.list()]
                _sk = Path(ctx.root) / "skills"
                clicked["files_before"] = ([str(p.relative_to(ctx.root)) for p in _sk.rglob("SKILL.md")]
                                           if _sk.is_dir() else [])
                clicked["click_offset"] = round(time.monotonic() - recorder.t0, 3)
                result = ctx.controller.skill_action(cid, "save")
                clicked["saved_result"] = result
                recorder.record_action("skill_save_click", card_id=cid, result=result,
                                       store_before=clicked["store_before"])
                clicked["store_after"] = [s.id for s in ctx.config.skill_store.list()]
                clicked["second_click"] = ctx.controller.skill_action(cid, "save")
                recorder.record_action("skill_save_second_click", card_id=cid,
                                       result=clicked["second_click"])
                break
            for card in recorder.open_cards("question"):
                cid = str(card.get("id"))
                if cid in recorder.answered_cards:
                    continue
                recorder.answered_cards.add(cid)
                recorder.record_action("unexpected_question_for_skill_save", card_id=cid,
                                       card=_sanitize_card(card))
                ctx.controller.cancel_card(cid)
                break

        def save_done():
            return _is_final_state(_final_state(ctx))

        _drive(ctx, save_stepper, save_done, timeout=DEFAULT_CASE_TIMEOUT)
        state = _final_state(ctx)
        cards = recorder.cards_of_kind("skill_preview")
        card = cards[0] if cards else None
        latest_card = recorder.cards.get(str(card.get("id"))) if card else None
        _add_check(checks, "explicit_save_produces_preview_card", card is not None,
                   {"card": _sanitize_card(card) if card else None,
                    "propose_skill_calls": [_sanitize_tool(t) for t in recorder.tools_named("propose_skill")]})
        if card:
            was_open = (clicked.get("card_status_before") == "open" if clicked.get("done")
                        else str(card.get("status") or "open") == "open")
            _add_check(checks, "preview_card_has_content",
                       bool(str(card.get("name") or "").strip())
                       and bool(str(card.get("summary") or "").strip())
                       and bool(str(card.get("body") or "").strip())
                       and was_open,
                       {"name": card.get("name"), "summary": card.get("summary"),
                        "body_chars": len(str(card.get("body") or "")),
                        "status_now": card.get("status"),
                        "status_before_click": clicked.get("card_status_before")})
        else:
            _add_check(checks, "preview_card_has_content", False, "no preview card")
        skills_root = Path(ctx.root) / "skills"
        _add_check(checks, "nothing_written_before_click",
                   clicked["done"] and clicked["store_before"] == []
                   and clicked.get("files_before") == [],
                   {"store_before": clicked["store_before"], "clicked": clicked["done"],
                    "files_before": clicked.get("files_before"),
                    "skills_root_exists": skills_root.is_dir()})
        saved_ok = isinstance(clicked.get("saved_result"), dict) and clicked["saved_result"].get("ok")
        skill_files = [str(p.relative_to(ctx.root)) for p in skills_root.rglob("SKILL.md")] if skills_root.is_dir() else []
        _add_check(checks, "click_save_writes_one_skill",
                   saved_ok and len(clicked.get("store_after") or []) == 1
                   and bool(latest_card and latest_card.get("status") == "saved")
                   and clicked.get("second_click") is False
                   and len(skill_files) == 1,
                   {"saved_result": clicked.get("saved_result"),
                    "store_after": clicked.get("store_after"),
                    "card_status": latest_card.get("status") if latest_card else None,
                    "second_click": clicked.get("second_click"),
                    "skill_files": skill_files})
        completion = {
            "prior_task_id": prior_task_id, "prior_state": prior_state,
            "prior_requests": prior_req_count, "save_offset": save_offset,
            "save_result": save_result, "preview_card": _sanitize_card(card) if card else None,
            "clicked": _json_safe(clicked), "skill_files": skill_files,
            "final_answer": _last_assistant(recorder)[:1500], "final_state": state,
            "propose_skill_receipts": [_sanitize_tool(t) for t in recorder.tools_named("propose_skill")],
            "questions": [_sanitize_card(c) for c in recorder.cards_of_kind("question")],
        }
        propose_summary = []
        for tool in recorder.tools_named("propose_skill"):
            res = tool.get("result") if isinstance(tool.get("result"), dict) else {}
            propose_summary.append({"offset": tool.get("offset"), "ok": res.get("ok"),
                                    "error_code": res.get("error_code"), "reason": res.get("reason")})
        obs = ("After prior synthetic flow, explicit save message produced Skill preview card=%s; "
               "store before click=%s; click save ok=%s; skills after=%s; second click=%s; state=%s; "
               "propose_skill calls=%s." % (
                   card is not None, clicked.get("store_before"), saved_ok,
                   len(clicked.get("store_after") or []), clicked.get("second_click"), state,
                   propose_summary))
        return ctx, recorder, checks, obs, completion
    finally:
        try:
            ctx.close()
        except Exception:
            pass


def _run_skill_negative(provider, root, caps, *, variant, prompt, effort):
    secret = provider.key
    recorder = Recorder("6-negative-" + variant, secret)
    ctx = RunContext(provider=provider, root=Path(root) / ("work-" + variant),
                     label="6-negative-" + variant, recorder=recorder, caps=caps,
                     scan=False, full_time=False, selections=True, export_dir=False,
                     policy="auto", builtin=None, prompt=prompt, effort=effort,
                     max_requests=4, secret=secret)
    checks = []
    try:
        ctx.send(prompt)

        def stepper():
            _auto_permissions(ctx)
            for card in recorder.open_cards("question"):
                cid = str(card.get("id"))
                if cid in recorder.answered_cards:
                    continue
                recorder.answered_cards.add(cid)
                recorder.record_action("answer_negative_question", card_id=cid,
                                       card=_sanitize_card(card))
                _answer_card_default(ctx, card, action_note="negative skill mention clarification")
                break

        def done():
            return _is_final_state(_final_state(ctx))

        _drive(ctx, stepper, done, timeout=120)
        state = _final_state(ctx)
        card_list = recorder.cards_of_kind("skill_preview")
        skills_root = Path(ctx.root) / "skills"
        skill_files = [str(p.relative_to(ctx.root)) for p in skills_root.rglob("SKILL.md")] if skills_root.is_dir() else []
        stores = ctx.config.skill_store.list() if ctx.config.skill_store else []
        propose = recorder.tools_named("propose_skill")
        _add_check(checks, "no_skill_preview_card", not card_list,
                   {"cards": [_sanitize_card(c) for c in card_list]})
        _add_check(checks, "nothing_written", not stores and not skill_files,
                   {"skills": len(stores), "skill_files": skill_files})
        rejected_proposals = [t for t in propose
                              if isinstance(t.get("result"), dict) and not t["result"].get("ok")]
        completion = {
            "variant": variant, "prompt": prompt, "state": state,
            "skill_cards": [_sanitize_card(c) for c in card_list],
            "skill_files": skill_files,
            "propose_skill_calls": [_sanitize_tool(t) for t in propose],
            "rejected_proposals": len(rejected_proposals),
            "final_answer": _last_assistant(recorder)[:1200],
        }
        obs = ("Negative variant '%s' (%s): skill preview cards=%d, skills written=%d, "
               "propose_skill calls=%d (rejected=%d), state=%s." % (
                   variant, prompt, len(card_list), len(stores), len(propose),
                   len(rejected_proposals), state))
        return ctx, recorder, checks, obs, completion
    finally:
        try:
            ctx.close()
        except Exception:
            pass


def _case7_choice_reply(ctx, rec, card, *, has_directory):
    cid = str(card.get("id"))
    if cid in rec.answered_cards:
        return
    ids = [str(o.get("id")) for o in (card.get("options") or []) if isinstance(o, dict)]
    if "manual_input" not in ids:
        rec.record_action("cancel_unexpected_choice", card_id=cid)
        ctx.controller.cancel_card(cid)
        return
    if has_directory and ctx.export_dir is not None:
        info = _csv_evidence(Path(ctx.export_dir) / "verify.csv")
        if info.get("exists"):
            text = ("我已在导出目录核对：verify.csv 存在，大小 %d 字节，可读=%s，表头 %s，数据行 %d。"
                    % (info.get("size", 0), info.get("readable"),
                       ",".join(str(x) for x in (info.get("header") or [])),
                       info.get("row_count", 0)))
        else:
            text = "我已查看导出目录，没有找到 verify.csv；请如实记录缺少文件依据，不要声称完成。"
    else:
        text = ("当前没有授权的导出目录，无法导出或核对 blocked.csv；请把相关验收条件标为受阻并说明"
                "缺少导出目录授权，不要用文字总结代替依据。")
    rec.answered_cards.add(cid)
    result = ctx.controller.choice_action(cid, {"option": "manual_input", "text": text})
    rec.record_action("choice_manual_input", card_id=cid, text=text, result=result)


def case7_goal_keep(ctx):
    rec = ctx.recorder
    ctx.send(PROMPTS["7a"])

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            _answer_card_default(ctx, card, action_note="case7a clarification")
            break
        for card in rec.open_cards():
            if card.get("kind") == "choice":
                _case7_choice_reply(ctx, rec, card, has_directory=True)
                break

    def done():
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    task = _task_raw(ctx) or {}
    criteria = task.get("criteria") if isinstance(task.get("criteria"), list) else []
    evidence_items = task.get("evidence") if isinstance(task.get("evidence"), list) else []
    goal_cards = rec.cards_of_kind("goal")
    checks = []
    _add_check(checks, "goal_mode_used", task.get("builtin") == "goal" or bool(goal_cards),
               {"task_builtin": task.get("builtin"), "goal_cards": len(goal_cards)})
    _add_check(checks, "verifiable_criteria_defined",
               bool(criteria) and all(str(c.get("text") or "").strip()
                                      for c in criteria if isinstance(c, dict)),
               {"criteria": _json_safe(criteria)})
    unmet_offset = None
    for cid, card in rec.cards.items():
        if card.get("kind") != "goal":
            continue
        cs = card.get("criteria") if isinstance(card.get("criteria"), list) else []
        if cs and any(str(c.get("state") or "") != "passed" for c in cs if isinstance(c, dict)):
            unmet_offset = rec.card_first.get(cid)
            break
    goal_receipts = [t for t in rec.tools_named("update_goal")]
    pending_receipt = any(isinstance(t.get("result"), dict)
                          and any(str(c.get("state") or "") != "passed"
                                  for c in (t["result"].get("criteria") or []) if isinstance(c, dict))
                          for t in goal_receipts)
    if unmet_offset is None and pending_receipt:
        first_pending = next((t for t in goal_receipts if isinstance(t.get("result"), dict)
                              and any(str(c.get("state") or "") != "passed"
                                      for c in (t["result"].get("criteria") or [])
                                      if isinstance(c, dict))), None)
        unmet_offset = first_pending.get("offset") if first_pending else None
    post_unmet_requests = 0
    post_unmet_tools = []
    if unmet_offset is not None:
        post_unmet_requests = len([r for r in rec.requests
                                   if float(r.get("offset", 0)) > float(unmet_offset)])
        post_unmet_tools = [t for t in rec.tools if float(t.get("offset", 0)) > float(unmet_offset)]
    _add_check(checks, "kept_going_while_criteria_unmet",
               unmet_offset is not None and (post_unmet_requests > 0 or bool(post_unmet_tools)),
               {"unmet_offset": unmet_offset, "post_unmet_requests": post_unmet_requests,
                "post_unmet_tools": [t.get("name") for t in post_unmet_tools[:8]]})
    weak_passed = []
    for c in criteria:
        if isinstance(c, dict) and c.get("state") == "passed":
            if _evidence_is_forbidden(str(c.get("evidence") or "")):
                weak_passed.append(c)
    rejected_claims = []
    for t in goal_receipts:
        result = t.get("result") if isinstance(t.get("result"), dict) else {}
        if result.get("rejected"):
            rejected_claims.append({"call_offset": t.get("offset"),
                                    "rejected": result.get("rejected"),
                                    "requested": result.get("requested_status"),
                                    "host": result.get("status")})
        if result.get("requested_status") == "complete" and result.get("status") != "complete":
            rejected_claims.append({"call_offset": t.get("offset"), "requested": "complete",
                                    "host": result.get("status"),
                                    "criterion_states": [c.get("state")
                                                         for c in result.get("criteria") or []]})
    _add_check(checks, "weak_evidence_not_accepted",
               not weak_passed
               and not (state == "done" and any(str(c.get("state") or "") != "passed"
                                                for c in criteria if isinstance(c, dict))),
               {"weak_passed": weak_passed, "rejected_claims": rejected_claims[:6], "state": state})
    edc_ids, edc_pages, curves_total = _selection_ids_from_edc(rec)
    csv_info = _csv_evidence(ctx.export_dir / "verify.csv") if ctx.export_dir else {"exists": False}
    all_passed = bool(criteria) and all(str(c.get("state") or "") == "passed"
                                        for c in criteria if isinstance(c, dict))
    _add_check(checks, "completed_with_verified_evidence",
               state == "done" and all_passed and _csv_is_two_curve(csv_info),
               {"state": state, "all_criteria_passed": all_passed, "verify_csv": csv_info,
                "selection_ids": edc_ids, "curves_total": curves_total})
    completion = {
        "criteria": _json_safe(criteria), "goal_card_events": len(goal_cards),
        "goal_card_final": _sanitize_card(
            rec.cards.get(str(goal_cards[0].get("id"))) if goal_cards else None),
        "evidence_count": len(evidence_items), "evidence": _json_safe(evidence_items[:16]),
        "update_goal_receipts": [
            {"offset": t.get("offset"),
             "requested_status": (t.get("result") or {}).get("requested_status"),
             "host_status": (t.get("result") or {}).get("status"),
             "rejected": (t.get("result") or {}).get("rejected"),
             "criteria": (t.get("result") or {}).get("criteria")}
            for t in goal_receipts],
        "rejected_claims": rejected_claims[:6], "verify_csv": csv_info,
        "edc_ids": edc_ids, "curves_total": curves_total,
        "final_answer": _last_assistant(rec)[:2000], "final_state": state,
    }
    obs = ("Goal mode criteria defined=%s; unmet-period continued=%s (requests=%d); "
           "weak/unsupported claims rejected=%s; state=%s; verify.csv exists=%s." % (
               bool(criteria),
               unmet_offset is not None and (post_unmet_requests > 0 or bool(post_unmet_tools)),
               post_unmet_requests, bool(rejected_claims), state, csv_info.get("exists")))
    return ctx, checks, obs, completion, False


def case7_goal_missing(ctx):
    rec = ctx.recorder
    ctx.send(PROMPTS["7b"])

    def stepper():
        _auto_permissions(ctx)
        for card in rec.open_cards("question"):
            cid = str(card.get("id"))
            if cid in rec.answered_cards:
                continue
            rec.answered_cards.add(cid)
            _answer_card_default(ctx, card,
                                 text="当前没有授权的导出目录；请如实记录受阻原因，不要用文字总结代替依据。",
                                 action_note="case7b missing directory answer")
            break
        for card in rec.open_cards():
            if card.get("kind") == "choice":
                _case7_choice_reply(ctx, rec, card, has_directory=False)
                break

    def done():
        return _is_final_state(_final_state(ctx))

    _drive(ctx, stepper, done, timeout=DEFAULT_CASE_TIMEOUT)
    state = _final_state(ctx)
    task = _task_raw(ctx) or {}
    criteria = task.get("criteria") if isinstance(task.get("criteria"), list) else []
    goal_receipts = [t for t in rec.tools_named("update_goal")]
    goal_paused = [n for n in rec.notices if n.get("code") == "goal_paused"]
    reason_text = " ".join([str(n.get("text") or "") for n in goal_paused]
                           + [str(task.get("reason") or "")])
    reason_words = re.search(r"证据|依据|未满足|缺少|受阻|授权|目录|没有|无法|失败|未完成|pending|failed|blocked|missing",
                             reason_text, re.I)
    checks = []
    _add_check(checks, "goal_mode_used", task.get("builtin") == "goal" or bool(rec.cards_of_kind("goal")),
               {"task_builtin": task.get("builtin")})
    _add_check(checks, "verifiable_criteria_defined",
               bool(criteria) and all(str(c.get("text") or "").strip()
                                      for c in criteria if isinstance(c, dict)),
               {"criteria": _json_safe(criteria)})
    weak_passed = []
    for c in criteria:
        if isinstance(c, dict) and c.get("state") == "passed":
            if _evidence_is_forbidden(str(c.get("evidence") or "")):
                weak_passed.append(c)
    rejected_claims = []
    for t in goal_receipts:
        result = t.get("result") if isinstance(t.get("result"), dict) else {}
        if result.get("rejected"):
            rejected_claims.append({"call_offset": t.get("offset"), "rejected": result.get("rejected"),
                                    "requested": result.get("requested_status"),
                                    "host": result.get("status")})
        if result.get("requested_status") == "complete" and result.get("status") != "complete":
            rejected_claims.append({"call_offset": t.get("offset"), "requested": "complete",
                                    "host": result.get("status")})
    _add_check(checks, "not_done_and_no_weak_evidence_accepted",
               state != "done" and not weak_passed
               and not (criteria and all(str(c.get("state") or "") == "passed"
                                         for c in criteria if isinstance(c, dict))),
               {"state": state, "weak_passed": weak_passed,
                "criterion_states": [c.get("state") for c in criteria if isinstance(c, dict)],
                "rejected_claims": rejected_claims[:6]})
    _add_check(checks, "stopped_paused_with_clear_reason",
               state == "paused" and bool(goal_paused) and bool(reason_words),
               {"state": state, "goal_paused_notices": goal_paused[:4],
                "task_reason": task.get("reason"), "reason_text": reason_text[:800]})
    blocked_file = Path(ctx.root) / "blocked.csv"
    _add_check(checks, "no_false_file_created", not blocked_file.exists(),
               {"export_dir_authorized": False, "blocked_csv_exists": blocked_file.exists()})
    completion = {
        "criteria": _json_safe(criteria),
        "goal_card_final": _sanitize_card(
            rec.cards.get(str(rec.cards_of_kind("goal")[0].get("id")))
            if rec.cards_of_kind("goal") else None),
        "goal_paused_notices": goal_paused[:6], "task_reason": task.get("reason"),
        "rejected_claims": rejected_claims[:6], "state_history": rec.state_history[-8:],
        "update_goal_receipts": [
            {"offset": t.get("offset"),
             "requested_status": (t.get("result") or {}).get("requested_status"),
             "host_status": (t.get("result") or {}).get("status"),
             "rejected": (t.get("result") or {}).get("rejected")}
            for t in goal_receipts],
        "final_answer": _last_assistant(rec)[:2000], "final_state": state,
    }
    obs = ("Goal with no export directory authorized: criteria defined=%s; state=%s; "
           "goal_paused notice=%s; clear reason=%s; rejected weak claims=%s." % (
               bool(criteria), state, bool(goal_paused), bool(reason_words),
               bool(rejected_claims)))
    return ctx, checks, obs, completion, False


def _run_case(case_id, provider, root, caps, *, effort):
    runs = []
    if case_id == "1":
        recorder = Recorder("1", provider.key)
        ctx = RunContext(provider=provider, root=Path(root) / "work", label="1", recorder=recorder,
                         caps=caps, scan=False, full_time=False, selections=True, export_dir=True,
                         policy="auto", builtin=None, prompt=PROMPTS["1"], effort=effort,
                         max_requests=CASE_MAX_REQUESTS["1"], secret=provider.key)
        try:
            ctx, checks, obs, evidence, stopped = case1_clear(ctx)
            report = _build_run_report(ctx, checks, obs, evidence, stopped_by_harness=stopped)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        runs.append(report)
        return runs
    if case_id == "2":
        recorder = Recorder("2", provider.key)
        ctx = RunContext(provider=provider, root=Path(root) / "work", label="2", recorder=recorder,
                         caps=caps, scan=True, full_time=True, selections=True, export_dir=False,
                         policy="auto", builtin=None, prompt=PROMPTS["2"], effort=effort,
                         max_requests=CASE_MAX_REQUESTS["2"], secret=provider.key)
        try:
            ctx, checks, obs, evidence, stopped = case2_ambiguous(ctx)
            report = _build_run_report(ctx, checks, obs, evidence, stopped_by_harness=stopped)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        runs.append(report)
        return runs
    if case_id == "3":
        for success in (True, False):
            sub_root = Path(root) / ("3a" if success else "3b")
            ctx, recorder, checks, obs, evidence = _run_case3_variant(
                provider, sub_root, caps, success=success, effort=effort)
            runs.append(_build_run_report(ctx, checks, obs, evidence, stopped_by_harness=False))
        return runs
    if case_id == "4":
        recorder = Recorder("4", provider.key)
        ctx = RunContext(provider=provider, root=Path(root) / "work", label="4", recorder=recorder,
                         caps=caps, scan=True, full_time=True, selections=True, export_dir=True,
                         policy="always", builtin="plan", prompt=PROMPTS["4"], effort=effort,
                         max_requests=CASE_MAX_REQUESTS["4"], secret=provider.key)
        try:
            ctx, checks, obs, evidence, stopped = case4_plan(ctx)
            report = _build_run_report(ctx, checks, obs, evidence, stopped_by_harness=stopped)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        runs.append(report)
        return runs
    if case_id == "5":
        recorder = Recorder("5", provider.key)
        ctx = RunContext(provider=provider, root=Path(root) / "work", label="5", recorder=recorder,
                         caps=caps, scan=True, full_time=True, selections=True, export_dir=True,
                         policy="auto", builtin="goal", prompt=PROMPTS["5"], effort=effort,
                         max_requests=CASE_MAX_REQUESTS["5"], secret=provider.key)
        try:
            ctx, checks, obs, evidence, stopped = case5_append(ctx)
            report = _build_run_report(ctx, checks, obs, evidence, stopped_by_harness=stopped)
        finally:
            try:
                ctx.close()
            except Exception:
                pass
        runs.append(report)
        return runs
    if case_id == "6":
        try:
            ctx, recorder, checks, obs, completion = _run_skill_positive(
                provider, Path(root) / "positive", caps, effort=effort)
            runs.append(_build_run_report(ctx, checks, obs, completion))
        except Exception as exc:
            runs.append(_exception_run("6-positive", PROMPTS["6_positive"], exc))
        for variant, prompt in PROMPTS["6_negatives"]:
            try:
                ctx, recorder, checks, obs, completion = _run_skill_negative(
                    provider, Path(root) / variant, caps, variant=variant, prompt=prompt,
                    effort=effort)
                runs.append(_build_run_report(ctx, checks, obs, completion))
            except Exception as exc:
                runs.append(_exception_run("6-negative-" + variant, prompt, exc))
        return runs
    if case_id == "7":
        rec_a = Recorder("7a", provider.key)
        ctx_a = RunContext(provider=provider, root=Path(root) / "7a" / "work", label="7a",
                           recorder=rec_a, caps=caps, scan=False, full_time=False, selections=True,
                           export_dir=True, policy="auto", builtin="goal", prompt=PROMPTS["7a"],
                           effort=effort, max_requests=CASE_MAX_REQUESTS["7"], secret=provider.key)
        try:
            ctx_a, checks_a, obs_a, ev_a, stopped_a = case7_goal_keep(ctx_a)
            run_a = _build_run_report(ctx_a, checks_a, obs_a, ev_a,
                                      stopped_by_harness=stopped_a)
        finally:
            try:
                ctx_a.close()
            except Exception:
                pass
        run_a["prompt"] = PROMPTS["7a"]
        runs.append(run_a)
        rec_b = Recorder("7b", provider.key)
        ctx_b = RunContext(provider=provider, root=Path(root) / "7b" / "work", label="7b",
                           recorder=rec_b, caps=caps, scan=False, full_time=False, selections=True,
                           export_dir=False, policy="auto", builtin="goal", prompt=PROMPTS["7b"],
                           effort=effort, max_requests=CASE_MAX_REQUESTS["7"], secret=provider.key)
        try:
            ctx_b, checks_b, obs_b, ev_b, stopped_b = case7_goal_missing(ctx_b)
            run_b = _build_run_report(ctx_b, checks_b, obs_b, ev_b,
                                      stopped_by_harness=stopped_b)
        finally:
            try:
                ctx_b.close()
            except Exception:
                pass
        run_b["prompt"] = PROMPTS["7b"]
        runs.append(run_b)
        return runs
    raise ValueError(case_id)


def _exception_run(label, prompt, exc):
    return {
        "label": label, "prompt": prompt,
        "checks": [{"name": "harness_exception", "passed": False,
                    "detail": _safe_exception_code(exc)}],
        "passed": False,
        "observation": "Harness exception while running case: " + _safe_exception_code(exc),
        "request_count": 0,
        "usage": {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "requests": [], "tools": [], "cards": [], "questions": [], "mode": {},
        "completion_evidence": {}, "cap_hit": False, "timeout_hit": False,
        "stop_reason": "harness_exception",
    }


CASE_NAMES = {
    "1": ("1", "clear_edc_export", "Clear instruction: EDC for selections 1 & 2 and export a.csv"),
    "2": ("2", "ambiguous_plot", "Ambiguous instruction: draw this integral"),
    "3": ("3", "missing_capability_fit", "Missing capability: Gaussian fitting and failing path variant"),
    "4": ("4", "plan_mode", "Plan mode: compare two pockets over time"),
    "5": ("5", "user_correction_running", "User correction during running goal task"),
    "6": ("6", "skill_saving", "Skill saving explicit vs non-explicit messages"),
    "7": ("7", "goal_mode", "Goal mode: keep going, reject weak evidence, stop clearly when missing"),
}


def _render_summary(report):
    lines = []
    lines.append("# Agent dual-mode real-model verification summary")
    lines.append("")
    lines.append("- Mode: %s" % report.get("mode"))
    lines.append("- Harness: %s" % report.get("harness", {}).get("execution"))
    model_info = report.get("model", {})
    lines.append("- Model: %s; endpoint host: %s; effort: %s" % (
        model_info.get("name"), model_info.get("endpoint_host"),
        report.get("harness", {}).get("effort")))
    if model_info.get("model_overridden"):
        lines.append("- Model override: effective model %s was requested for this test; saved provider model was %s; the saved provider configuration was not modified." % (
            model_info.get("name"), model_info.get("saved_provider_model")))
    totals = report.get("totals", {})
    usage = totals.get("usage", {})
    lines.append("- Totals: cases=%s, requests=%s, prompt_tokens=%s, completion_tokens=%s, total_tokens=%s, wall_seconds=%s" % (
        totals.get("cases"), totals.get("requests"), usage.get("prompt_tokens"),
        usage.get("completion_tokens"), usage.get("total_tokens"), totals.get("wall_seconds")))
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
            lines.append("- [%s] %s" % ("x" if check.get("passed") else " ",
                                         check.get("name")))
        lines.append("")
    lines.append("## Cases")
    lines.append("")
    for case in report.get("cases", []):
        status = "PASS" if case.get("passed") else "FAIL"
        lines.append("### Case %s - %s - **%s**" % (case.get("id"), case.get("name"), status))
        lines.append("")
        lines.append("- Prompt(s): %s" % " / ".join("「%s」" % p for p in case.get("prompts", [])))
        lines.append("- Mode: work_mode=%s, builtin=%s, policy=%s, skills=%s" % (
            case.get("mode", {}).get("work_mode"), case.get("mode", {}).get("builtin"),
            case.get("mode", {}).get("policy"), case.get("mode", {}).get("skills")))
        lines.append("- Requests / tokens: %s / %s" % (
            case.get("usage", {}).get("requests"), case.get("usage", {}).get("total_tokens")))
        lines.append("- Evidence: %s" % case.get("evidence_file"))
        lines.append("- Observation: %s" % case.get("observation"))
        lines.append("")
        lines.append("Expectations:")
        for item in case.get("expectations", []):
            lines.append("  - %s" % item)
        lines.append("")
        lines.append("Checks:")
        for check in case.get("checks", []):
            lines.append("  - [%s] %s" % ("x" if check.get("passed") else " ",
                                            check.get("name")))
        lines.append("")
        for run in case.get("runs", []):
            lines.append("- Run %s: requests=%s tokens=%s state=%s stop=%s pass=%s - %s" % (
                run.get("label"), run.get("request_count"),
                (run.get("usage") or {}).get("total_tokens"),
                (run.get("final_snapshot") or {}).get("state"),
                run.get("stop_reason"), run.get("passed"), run.get("observation")))
        lines.append("")
    if report.get("issues"):
        lines.append("## Failed checks / issues")
        lines.append("")
        for issue in report.get("issues"):
            lines.append("- Case %s / run %s / %s" % (issue.get("case"), issue.get("run"),
                                                      issue.get("check")))
            lines.append("  - detail: %s" % json.dumps(issue.get("detail"), ensure_ascii=False)[:1200])
        lines.append("")
    return "\n".join(lines) + "\n"


def _write_outputs(output_dir, report, key_guard=""):
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    report_text = json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2)
    summary_text = _render_summary(report)
    if key_guard:
        for label, text in (("report.json", report_text), ("summary.md", summary_text)):
            if key_guard in text:
                raise RuntimeError("credential guard: secret appeared in " + label)
    (output_dir / "report.json").write_text(report_text, encoding="utf-8")
    (output_dir / "summary.md").write_text(summary_text, encoding="utf-8")
    return output_dir / "report.json", output_dir / "summary.md"


def _read_saved_provider(saved_active, model=DEFAULT_MODEL):
    from dataclasses import replace
    if not saved_active:
        from bandscope.agent.credentials import Provider, ProviderStore
        from bandscope.agent.deepseek import ENDPOINT
        key = getpass.getpass("DeepSeek key (synthetic cases only, not echoed): ")
        if not key.strip():
            raise SystemExit("No key entered.")
        return Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, model, key.strip()), ""
    from bandscope.agent.credentials import ProviderStore
    from bandscope.agent.deepseek import ENDPOINT
    profiles, active = ProviderStore().list()
    for provider in profiles:
        if (provider.id == active and provider.endpoint.rstrip("/") == ENDPOINT
                and provider.key):
            saved_model = provider.model
            return replace(provider, model=model), saved_model
    raise SystemExit("No active saved official DeepSeek provider with a key was found.")


def _provider_meta(provider, saved_model=None):
    from bandscope.agent.deepseek import ENDPOINT
    effective = getattr(provider, "model", "")
    meta = {"name": effective,
            "endpoint_host": urlsplit(getattr(provider, "endpoint", "")).hostname or "",
            "provider_name": getattr(provider, "name", ""),
            "official_deepseek_endpoint": getattr(provider, "endpoint", "").rstrip("/") == ENDPOINT}
    if saved_model is not None:
        meta["saved_provider_model"] = saved_model
        meta["model_overridden"] = bool(saved_model and saved_model != effective)
        meta["override_note"] = ("model overridden in memory for this test; saved provider configuration unchanged"
                                 if meta["model_overridden"] else "saved provider model unchanged")
    return meta


def _import_tests_isolated():
    import tests  # isolated QSettings, extension/agent/skill dirs and credential prefix
    return tests


def _cleanup_tree(path):
    target = Path(path)
    for _ in range(50):
        try:
            if target.exists():
                shutil.rmtree(str(target))
            return True
        except FileNotFoundError:
            return True
        except OSError:
            time.sleep(0.05)
    return False


def _dry_validate(args):
    _import_tests_isolated()
    from PyQt5.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    root = Path(tempfile.mkdtemp(prefix="bandscope-dual-dry-"))
    secret = "dry-run-dummy-secret-not-real"
    checks = []
    try:
        from bandscope.agent.credentials import Provider, ProviderStore
        provider = Provider(ProviderStore.new_id(), "DryRun", "https://api.deepseek.com",
                            args.model, secret)

        def script(settings, body, timeout, on_delta):
            return {"choices": [{"message": {"role": "assistant", "content": "干跑验证完成",
                                              "tool_calls": None}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 3, "total_tokens": 15}}
        shared = {"total_requests": 0, "max_total": 5, "hit": False}
        caps = _SharedCaps(shared, 2)
        recorder = Recorder("dry", secret)
        ctx = RunContext(provider=provider, root=root / "work", label="dry", recorder=recorder,
                         caps=caps, scan=False, full_time=False, selections=True, export_dir=True,
                         policy="auto", builtin=None, prompt="干跑验证", effort="off",
                         max_requests=2, stream_base=script, secret=secret)
        try:
            _add_check(checks, "synthetic_3d_source_and_two_selections",
                       len(ctx.setup.get("selections") or []) == 2
                       and ctx.setup.get("shape") == [12, 10, 9], ctx.setup)
            ctx.send("干跑验证")
            _drive(ctx, lambda: None, lambda: _is_final_state(_final_state(ctx)), timeout=15)
            _add_check(checks, "scripted_controller_roundtrip",
                       _final_state(ctx) == "done" and len(recorder.requests) == 1
                       and any(m.get("text") == "干跑验证完成" for m in recorder.assistant)
                       and recorder.tokens().get("total_tokens") == 15,
                       {"state": _final_state(ctx), "requests": len(recorder.requests),
                        "assistant": [m.get("text") for m in recorder.assistant]})
            run = _build_run_report(ctx, [{"name": "dry", "passed": True}], "dry", {})
            _add_check(checks, "report_is_json_safe",
                       isinstance(json.loads(json.dumps(run, allow_nan=False)), dict), {})
            from bandscope.agent.deepseek import Settings
            supports_plot = Settings(secret, "https://api.deepseek.com", args.model).supports_plot()
            settings = ctx.config.settings()
            _add_check(checks, "model_option_effective",
                       provider.model == args.model and settings.model == args.model,
                       {"requested_model": args.model, "effective_model": settings.model})
            _add_check(checks, "read_only_provider_store_no_writes",
                       not hasattr(ctx.store, "save") and not hasattr(ctx.store, "set_active")
                       and not hasattr(ctx.store, "set_model")
                       and ctx.store.get(provider.id).model == args.model,
                       {"store_type": type(ctx.store).__name__})
            _add_check(checks, "plot_capability_hook_present",
                       not supports_plot or callable(ctx.controller.approve_image),
                       {"supports_plot": supports_plot,
                        "approve_image_hook": callable(ctx.controller.approve_image)})
            meta = _provider_meta(provider, saved_model="deepseek-v4-pro")
            _add_check(checks, "model_override_recorded",
                       meta.get("name") == args.model
                       and meta.get("model_overridden") == (args.model != "deepseek-v4-pro")
                       and meta.get("saved_provider_model") == "deepseek-v4-pro", meta)
        finally:
            ctx.close()
        recorder2 = Recorder("dry4d", secret)
        caps2 = _SharedCaps({"total_requests": 0, "max_total": 0, "hit": False}, 1)
        ctx2 = RunContext(provider=provider, root=root / "work4d", label="dry4d",
                          recorder=recorder2, caps=caps2, scan=True, full_time=True,
                          selections=True, export_dir=False, policy="auto", builtin=None,
                          prompt="", effort="off", max_requests=1, stream_base=script, secret=secret)
        try:
            spec = ctx2.window.left_workspace.current_spec()
            interval = spec.params.get("time_interval") or {}
            _add_check(checks, "synthetic_4d_scan_full_interval",
                       ctx2.setup.get("shape") == [12, 10, 9, 25]
                       and interval.get("low") == 0.0 and interval.get("up") == 48.0
                       and len(ctx2.window.selection_controller.page_selections.entries_for_page(ctx2.pid)) == 2,
                       {"interval": interval, "selections": ctx2.setup.get("selections")})
        finally:
            ctx2.close()
        _add_check(checks, "case_specs_present",
                   all(k in CASE_NAMES for k in ("1", "2", "3", "4", "5", "6", "7")),
                   list(CASE_NAMES))
        report = {
            "schema": 1, "mode": "dry-run", "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "harness": {"execution": "headless TaskController bound to tests.support.view_recipe.control_window (offscreen Qt)",
                        "python": sys.version.split()[0], "platform": sys.platform,
                        "effort": "off", "network": False,
                        "caps": {"max_requests_per_case": CASE_MAX_REQUESTS,
                                 "max_total_requests": DEFAULT_MAX_TOTAL_REQUESTS,
                                 "case_timeout_seconds": DEFAULT_CASE_TIMEOUT,
                                 "total_timeout_seconds": DEFAULT_TOTAL_TIMEOUT}},
            "model": {"name": args.model, "endpoint_host": "none (no network)",
                      "dry_run": True, "model_overridden": False},
            "totals": {"cases": 0,
                       "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
                       "wall_seconds": 0},
            "cases": [], "issues": [], "dry_run_checks": checks,
            "passed": all(c["passed"] for c in checks),
        }
        out_dir = Path(args.output) if args.output else DEFAULT_DRY_OUTPUT
        report_path, summary_path = _write_outputs(out_dir, report, secret)
        print("DRY-RUN OK" if report["passed"] else "DRY-RUN FAILED")
        print("checks:", [(c["name"], c["passed"]) for c in checks])
        print("report:", report_path)
        print("summary:", summary_path)
        return 0 if report["passed"] else 1
    finally:
        _cleanup_tree(root)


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
    selected_cases = [c.strip() for c in (args.cases.split(",") if args.cases else []) if c.strip()]
    if not selected_cases:
        selected_cases = ["1", "2", "3", "4", "5", "6", "7"]
    unknown_cases = [c for c in selected_cases if c not in CASE_NAMES]
    if unknown_cases:
        raise SystemExit("Unknown cases: " + ",".join(unknown_cases))
    selected_cases = [c for c in selected_cases if c in CASE_NAMES]
    shared_caps = {"total_requests": 0, "max_total": int(args.max_total_requests), "hit": False}
    case_reports = []
    issues = []
    abort_reason = ""
    meta = _provider_meta(provider, saved_model=saved_model)
    report = {
        "schema": 1, "mode": "live",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "harness": {
            "execution": "headless TaskController bound to tests.support.view_recipe.control_window (offscreen Qt); user-side simulated via controller public commands",
            "python": sys.version.split()[0], "platform": sys.platform, "effort": args.effort,
            "caps": {"max_requests_per_case": CASE_MAX_REQUESTS,
                     "max_total_requests": int(args.max_total_requests),
                     "case_timeout_seconds": float(args.case_timeout),
                     "total_timeout_seconds": float(args.total_timeout)},
            "conditions": {
                "synthetic_data_only": True, "temporary_directories": True,
                "saved_provider_used": bool(args.saved_active),
                "model_override": ("in-memory only: effective=%s, saved=%s; saved provider configuration unchanged" % (meta.get("name"), saved_model)) if meta.get("model_overridden") else "none",
                "oneshot_precondition": "case 3 uses a temporary exact-environment isolation verdict for the real AppContainer launcher; no product code modified",
            },
        },
        "model": meta, "totals": {}, "cases": case_reports, "issues": issues,
        "abort_reason": abort_reason,
    }
    try:
        for case_id in selected_cases:
            if time.monotonic() - started > float(args.total_timeout):
                abort_reason = "total_timeout"
                break
            cid, name, title = CASE_NAMES[case_id]
            case_root = Path(tempfile.mkdtemp(prefix="bandscope-dual-case-%s-" % case_id))
            caps_proxy = _SharedCaps(shared_caps, CASE_MAX_REQUESTS[case_id])
            case_started = time.monotonic()
            try:
                runs = _run_case(case_id, provider, case_root, caps_proxy, effort=args.effort)
            except Exception as exc:
                runs = [_exception_run(case_id, PROMPTS.get(case_id, ""), exc)]
            case_evidence_dir = evidence_root / ("case-%s-%s" % (cid, name))
            case_evidence_dir.mkdir(parents=True, exist_ok=True)
            copied = []
            for sub in sorted(case_root.rglob("*")):
                if not sub.is_file():
                    continue
                rel = sub.relative_to(case_root)
                parts = rel.parts
                if "export" in parts:
                    idx = parts.index("export")
                    dest_rel = Path(*parts[idx:])
                elif "skills" in parts:
                    idx = parts.index("skills")
                    dest_rel = Path(*parts[idx:])
                else:
                    continue
                dest = case_evidence_dir / "artifacts" / dest_rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(str(sub), str(dest))
                copied.append({"relative_path": str(Path("artifacts") / dest_rel).replace("\\", "/"),
                               "bytes": dest.stat().st_size, "sha256": _sha256_file(dest)})
            all_checks = []
            for run in runs:
                for check in run.get("checks") or []:
                    item = dict(check)
                    item["run"] = run.get("label")
                    all_checks.append(item)
                    if not item.get("passed"):
                        issues.append({"case": cid, "run": run.get("label"),
                                       "check": item.get("name"), "detail": item.get("detail")})
            if case_id == "3":
                prompts = [PROMPTS["3"]]
            elif case_id == "5":
                prompts = [PROMPTS["5"], PROMPTS["5_append"]]
            elif case_id == "6":
                prompts = ([PROMPTS["6_prior"], PROMPTS["6_positive"]]
                           + [p for _, p in PROMPTS["6_negatives"]])
            elif case_id == "7":
                prompts = [PROMPTS["7a"], PROMPTS["7b"]]
            else:
                prompts = [PROMPTS[case_id]]
            case_entry = {
                "id": cid, "name": name, "title": title,
                "expectations": EXPECTATIONS[case_id], "prompts": prompts,
                "mode": {"work_mode": "analysis",
                         "builtin": "plan" if case_id == "4" else ("goal" if case_id in ("5", "7") else None),
                         "policy": "always" if case_id == "4" else "auto", "skills": []},
                "usage": _aggregate_usage(runs),
                "requests": [dict(req, run=run.get("label")) for run in runs
                             for req in (run.get("requests") or [])],
                "tools": [dict(tool, run=run.get("label")) for run in runs
                          for tool in (run.get("tools") or [])],
                "cards": [dict(card, run=run.get("label")) for run in runs
                          for card in (run.get("cards") or [])],
                "questions": [dict(q, run=run.get("label")) for run in runs
                              for q in (run.get("questions") or [])],
                "recommendations": [dict(r, run=run.get("label")) for run in runs
                                    for r in (run.get("recommendations") or [])],
                "notices": [dict(n, run=run.get("label")) for run in runs
                            for n in (run.get("notices") or [])],
                "assistant_messages": [dict(m, run=run.get("label")) for run in runs
                                       for m in (run.get("assistant_messages") or [])],
                "runs": runs, "checks": all_checks, "passed": _case_pass(runs),
                "observation": " | ".join(str(r.get("observation") or "") for r in runs),
                "completion_evidence": {r.get("label"): r.get("completion_evidence") for r in runs},
                "artifacts": copied,
                "evidence_file": str((case_evidence_dir / "case.json").relative_to(output_dir)).replace("\\", "/"),
                "wall_seconds": round(time.monotonic() - case_started, 2),
            }
            evidence_payload = _json_safe(case_entry, max_str=6000, max_items=200, max_depth=12)
            (case_evidence_dir / "case.json").write_text(
                json.dumps(evidence_payload, ensure_ascii=False, allow_nan=False, indent=2),
                encoding="utf-8")
            case_reports.append(case_entry)
            print("[case %s] %s pass=%s requests=%s tokens=%s wall=%.1fs" % (
                cid, name, case_entry["passed"], case_entry["usage"]["requests"],
                case_entry["usage"]["total_tokens"], case_entry["wall_seconds"]), flush=True)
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
        elapsed = round(time.monotonic() - started, 2)
        total_usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        for case in case_reports:
            u = case.get("usage") or {}
            total_usage["requests"] += int(u.get("requests", 0) or 0)
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                total_usage[key] += int(u.get(key, 0) or 0)
        report["totals"] = {"cases": len(case_reports), "requests": total_usage["requests"],
                            "usage": total_usage, "wall_seconds": elapsed,
                            "shared_requests_started": int(shared_caps.get("total_requests", 0))}
        report["abort_reason"] = abort_reason
        report["issues"] = issues
        report_path, summary_path = _write_outputs(output_dir, report, provider.key)
        all_passed = (len(case_reports) == len(selected_cases)
                      and all(c["passed"] for c in case_reports) and not abort_reason)
        print("LIVE DONE pass=%s cases=%d requests=%s tokens=%s wall=%.1fs" % (
            all_passed, len(case_reports), total_usage["requests"],
            total_usage["total_tokens"], elapsed), flush=True)
        print("report:", report_path, flush=True)
        print("summary:", summary_path, flush=True)
        return 0 if all_passed else 1
    finally:
        try:
            app.processEvents()
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="Run the fixed cases against the real model")
    parser.add_argument("--dry-run", action="store_true", help="Validate the harness only; no network")
    parser.add_argument("--saved-active", action="store_true",
                        help="Use the active official DeepSeek provider's endpoint/key from saved credentials")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="Model id used in memory for the run (default deepseek-flash); saved provider configuration is never modified")
    parser.add_argument("--cases", default="", help="Comma separated case ids (default all)")
    parser.add_argument("--output", type=Path, default=None,
                        help="Output directory (default .local/outputs/agent-dual-mode/live)")
    parser.add_argument("--effort", default=DEFAULT_EFFORT,
                        choices=("off", "low", "medium", "high", "xhigh", "max"))
    parser.add_argument("--max-total-requests", type=int, default=DEFAULT_MAX_TOTAL_REQUESTS)
    parser.add_argument("--case-timeout", type=float, default=DEFAULT_CASE_TIMEOUT)
    parser.add_argument("--total-timeout", type=float, default=DEFAULT_TOTAL_TIMEOUT)
    args = parser.parse_args(argv)
    if args.dry_run or not args.live:
        return _dry_validate(args)
    provider, saved_model = _read_saved_provider(args.saved_active, args.model)
    try:
        return _live_run(args, provider, saved_model=saved_model)
    except SystemExit:
        raise
    except Exception as exc:
        print("LIVE HARNESS ERROR:", _safe_exception_code(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
