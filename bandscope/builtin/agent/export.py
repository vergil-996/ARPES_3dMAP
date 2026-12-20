"""A self-contained, redacted record of one agent session for the development team.

Pure standard library: no Qt, no credential store, no settings, no network. The
caller passes any known secrets so they can be masked verbatim; nothing else is
read from the machine. A bundle is written only where the user chooses.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import sys
import time
import zipfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .recovery import fingerprint
from .sessions import jsonable
from .tools import TOOLS
from bandscope.app_metadata import APP_NAME, APP_VERSION, current_build_flavor

EXPORT_VERSION = 1
#: Longest single string kept in a bundle, and the largest bundle that is written.
MAX_FIELD = 64 * 1024
MAX_BUNDLE = 64 * 1024 * 1024

_SECRET = "<密钥>"
_CREDENTIALS = "<凭据>"
_PATH = "<路径>"
_MAIL = "<邮箱>"
#: One directory or file name of a path. A separator is one or two slashes, which
#: also covers the doubled backslashes of a path inside a JSON string.
_NAME = r"[^\s\"'<>|*?\r\n\\/]+"
_SEPARATOR = r"[\\/]{1,2}"

_KEY_LIKE = re.compile(r"sk-[A-Za-z0-9_\-]{16,}")
_BEARER = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-]{16,}")
_ASSIGNED = re.compile(r"(?i)(api[_-]?key|token|secret|password)(\"?\s*[:=]\s*\"?)([^\s\"',;]{8,})")
# The two patterns below start with a run of the same characters, so each is anchored
# to the start of a run: without that the engine retries inside long runs and the
# scan of a few hundred kilobytes turns quadratic.
_URL_CREDENTIALS = re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]*://)[^/\s:@]+:[^/\s@]+@")
_WINDOWS_PATH = re.compile(r"(?<![A-Za-z0-9_:])(?:[A-Za-z]:|\\{2,4}" + _NAME + r")" + _SEPARATOR
                           + r"(?:" + _NAME + _SEPARATOR + r")*(" + _NAME + r")")
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_RULES = (
    ("key_like", _KEY_LIKE, _SECRET),
    ("bearer", _BEARER, "Bearer " + _SECRET),
    ("assigned", _ASSIGNED, lambda match: match.group(1) + match.group(2) + _SECRET),
    ("url_credentials", _URL_CREDENTIALS, lambda match: match.group(1) + _CREDENTIALS + "@"),
    ("windows_path", _WINDOWS_PATH, lambda match: _PATH + "\\" + match.group(1)),
    ("email", _EMAIL, _MAIL),
)

_README = """BandScope Agent 会话记录导出包

这个压缩包由 BandScope Agent 窗口的「导出…」生成，用来发给开发团队核查问题。
本程序不会上传任何内容；压缩包是否发送、发给谁由你决定。请先解压检查再发送。

文件
- manifest.json   导出格式版本、生成时间、应用与系统版本、会话计数、脱敏与截断统计、文件校验。
- session.json    会话记录：可见条目（对话、工具调用、审批、通知）、发给模型的历史、每轮元数据、系统提示全文。
- session.md      同一份记录的可读时间线。
- tools.json      导出时 Agent 的工具定义快照与指纹。
- note.txt        你在导出窗口填写的说明。

处理规则
- 密钥、URL 内凭据、绝对路径、邮箱地址替换为占位符，命中次数见 manifest.json 的 redaction。
- 单个字符串超过 64 KB、整包超过 64 MB 的部分会被截断，见 manifest.json 的 truncation。
- 失败的工具调用不含模型当时传的参数原文，只保留工具名、出错字段、原因和修正提示。
- 不含科学图 PNG；只记录是否请求过图、是否同意发送、接收方和取样回执。
- 不含 API 密钥、提供商显示名、导出目录、数据源别名和原始实验数据。

字段提示
- entries[].time 与 turn 是条目时间和所属轮次；工具条目的 call_id、duration、client
  分别是调用编号、耗时和外部 MCP 客户端名；notice 的 code 是原始错误码。
- turns[] 是每轮的模型、思考强度、提示词与工具指纹、逐次请求用量、压缩事件和停止码。
- 仍可能包含你在提问或文件名里写下的内容，请自行核对。

汇总：python scripts/diagnostics/agent_session_report.py <本压缩包>
"""


@dataclass(frozen=True)
class Bundle:
    """The files of one export, ready to be written."""

    files: dict            # name -> bytes, manifest.json included
    manifest: dict
    generated_at: float
    stamp: float           # zip entry time: when the session was last updated

    @property
    def size(self):
        return sum(len(data) for data in self.files.values())

    def text(self, name):
        return self.files[name].decode("utf-8")


def redact_text(text, secrets=(), hits=None):
    """Mask known secrets, key-like values, URL credentials, absolute paths and e-mail addresses.

    Identifiers (revisions, source, page and request ids), tool names, error codes
    and numbers are left alone. The hits dictionary collects how often each rule fired.
    """
    hits = {} if hits is None else hits
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 8 and secret in text:
            hits["known_secret"] = hits.get("known_secret", 0) + text.count(secret)
            text = text.replace(secret, _SECRET)
    for name, pattern, replacement in _RULES:
        text, count = pattern.subn(replacement, text)
        if count:
            hits[name] = hits.get(name, 0) + count
    return text


def _clip(text, where, truncations):
    size = len(text.encode("utf-8"))
    if size <= MAX_FIELD:
        return text
    cut = text.encode("utf-8")[:MAX_FIELD].decode("utf-8", "ignore")
    lost = size - len(cut.encode("utf-8"))
    truncations.append({"where": where, "bytes": lost})
    return cut + f"…[已截断 {lost} 字节]"


_ALWAYS_OMIT_SOURCE_KEYS = frozenset({"source", "source_code", "script", "old_text", "new_text", "snippet", "diff"})
_SOURCE_KEYS = _ALWAYS_OMIT_SOURCE_KEYS | frozenset({"code", "content", "reasoning_content"})
_IMAGE_KEYS = frozenset({"image", "images", "image_data", "image_url", "png", "data_url",
                         "base64", "attachment", "attachments"})
_ARRAY_KEYS = frozenset({"values", "data", "array", "samples", "trace"})
_BASE64_TEXT = re.compile(r"[A-Za-z0-9+/]{512,}={0,2}")


def _number_count(value, depth=0):
    if isinstance(value, bool):
        return 0
    if isinstance(value, (int, float)):
        return 1
    if isinstance(value, list) and depth < 4:
        total = 0
        for item in value:
            if isinstance(item, (int, float)) and not isinstance(item, bool):
                total += 1
            elif isinstance(item, list):
                nested = _number_count(item, depth + 1)
                if nested == 0:
                    return 0
                total += nested
            else:
                return 0
        return total
    return 0


def _strip_sensitive(value, key="", scan_base64=True, omit_all_content=False):
    """Remove full source code, snippets, diffs, image payloads and raw numeric arrays."""
    if isinstance(value, dict):
        clean = {}
        for name, item in value.items():
            lowered = name.lower() if isinstance(name, str) else ""
            if lowered in _ALWAYS_OMIT_SOURCE_KEYS and isinstance(item, str) and item:
                clean[name] = "<源码已省略>"
                continue
            if lowered in _SOURCE_KEYS and isinstance(item, str) and (
                    omit_all_content or len(item) > 80 or "\n" in item):
                clean[name] = "<源码已省略>"
                continue
            if lowered in _IMAGE_KEYS and item not in (None, "", False):
                clean[name] = "<图片已省略>"
                continue
            if _number_count(item) > 32:
                clean[name] = {"omitted": "raw_array", "length": _number_count(item)}
                continue
            clean[name] = _strip_sensitive(item, lowered, scan_base64, omit_all_content=omit_all_content)
        return clean
    if isinstance(value, list):
        if _number_count(value) > 32:
            return {"omitted": "raw_array", "length": _number_count(value)}
        return [_strip_sensitive(item, key, scan_base64, omit_all_content=omit_all_content) for item in value]
    if isinstance(value, str):
        if value.startswith("data:image/"):
            return "<图片已省略>"
        if scan_base64 and len(value) >= 512 and _BASE64_TEXT.fullmatch(value):
            return "<数据已省略>"
    return value


def _sanitize_json_string(raw, *, omit_all_content=True):
    if not isinstance(raw, str) or not raw:
        return raw
    stripped = raw.lstrip()
    if not stripped or stripped[0] not in ("{", "["):
        return raw
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        return raw
    if not isinstance(parsed, (dict, list)):
        return raw
    cleaned = _strip_sensitive(parsed, scan_base64=False, omit_all_content=omit_all_content)
    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))


def _clean(value, secrets, hits, truncations, where):
    """A redacted copy of one JSON value; oversized strings are cut and listed."""
    if isinstance(value, str):
        return _clip(redact_text(value, secrets, hits), where, truncations)
    if isinstance(value, dict):
        clean = {}
        for key, item in value.items():
            name = redact_text(key, secrets, hits) if isinstance(key, str) else str(key)
            clean[name] = _clean(item, secrets, hits, truncations,
                                 f"{where}.{name[:40]}" if len(where) < 120 else where)
        return clean
    if isinstance(value, (list, tuple)):
        return [_clean(item, secrets, hits, truncations, f"{where}[{index}]")
                for index, item in enumerate(value)]
    return value


def _dump(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True).encode("utf-8")


def _pretty(value):
    return json.dumps(value, ensure_ascii=False, indent=2)


def _clock(stamp, fmt="%H:%M:%S"):
    if isinstance(stamp, (int, float)) and not isinstance(stamp, bool) and stamp > 0:
        return time.strftime(fmt, time.localtime(stamp))
    return "-"


def _entry_lines(entry):
    kind = entry.get("kind")
    turn = entry.get("turn")
    head = f"[{_clock(entry.get('time'))}]" + (f" 轮次 {turn}" if isinstance(turn, int) else "")
    if kind in ("user", "assistant", "reasoning", "notice"):
        label = {"user": "用户", "assistant": "回复", "reasoning": "思考", "notice": "通知"}[kind]
        code = f"（{entry['code']}）" if kind == "notice" and entry.get("code") else ""
        return [f"{head} **{label}**{code}", "", entry.get("text", ""), ""]
    if kind == "approval":
        who = {"agent": "Agent", "mcp": "外部 MCP"}.get(entry.get("actor"), "")
        recipient = f" · 接收方 {entry['recipient']}" if entry.get("recipient") else ""
        decision = "已允许" if entry.get("approved") else "已拒绝"
        extra = f"（{who}{recipient}）" if who or recipient else ""
        return [f"{head} **{decision}** {entry.get('name', '')}{extra}", ""]
    if kind in ("question", "plan", "goal", "plugin", "skill", "choice"):
        labels = {"question": "提问", "plan": "计划", "goal": "目标", "plugin": "插件",
                  "skill": "Skill", "choice": "选择"}
        rest = {key: value for key, value in entry.items() if key not in ("kind", "time", "turn")}
        lines = [f"{head} **{labels[kind]}**"]
        if isinstance(entry.get("text"), str) and entry["text"].strip():
            lines += ["", entry["text"]]
        if rest:
            lines += ["", "```json", _pretty(rest), "```"]
        return lines + [""]
    if kind == "tool":
        if entry.get("origin") == "mcp":
            origin = "外部 MCP" + (f"（{entry['client']}）" if entry.get("client") else "")
        else:
            origin = "Agent"
        seconds = entry.get("duration")
        duration = f" · {seconds:.3f} s" if isinstance(seconds, (int, float)) else ""
        lines = [f"{head} **工具** {entry.get('name', '')}（{origin}）· {entry.get('summary', '')}{duration}"]
        if entry.get("call_id"):
            lines.append(f"- 调用编号：{entry['call_id']}")
        return lines + ["", "参数：", "```json", _pretty(entry.get("args", {})), "```", "",
                        "回执：", "```json", _pretty(entry.get("result", {})), "```", ""]
    return []


def transcript(record):
    """A readable timeline of one session record (the redacted dictionary, not the session)."""
    lines = [f"# {record.get('title', '')}", "",
             f"- 会话 ID：{record.get('id', '')}",
             f"- 创建：{_clock(record.get('created'), '%Y-%m-%d %H:%M:%S')}",
             f"- 最后更新：{_clock(record.get('updated'), '%Y-%m-%d %H:%M:%S')}",
             f"- 计费 tokens：{record.get('tokens', 0)}（最后一次请求上下文 {record.get('context_tokens', 0)}）",
             "", "## 轮次元数据", ""]
    turns = record.get("turns") or []
    if not turns:
        lines.append("（无：此会话在记录轮次元数据之前保存，或只有外部 MCP 调用。）")
    for turn in turns:
        requests = turn.get("requests") or []
        usage_src = turn.get("usage_source") or "未知"
        resp_mode = turn.get("response_mode") or "未知"
        caps = turn.get("capabilities")
        cap_line = ""
        if isinstance(caps, dict) and caps:
            cap_line = (
                f" · 预设 {caps.get('preset', '未知')}"
                f" · 工具 {caps.get('tool_calling', '未知')}"
                f" · 视觉 {caps.get('vision', '未知')}"
                + (f"（{caps.get('image_role')}）" if caps.get("vision") and caps.get("image_role") else "")
                + f" · 推理 {caps.get('reasoning_format', '未知')}"
                + f" · 输出字段 {caps.get('output_field', '未知')}"
                + f" · 流式用量 {caps.get('stream_usage', '未知')}"
            )
        lines += [
            f"### 第 {turn.get('index', 0) + 1} 轮 · {_clock(turn.get('started'))} → {_clock(turn.get('ended'))}",
            "",
            f"- 模型：{turn.get('model', '')} @ {turn.get('endpoint_host', '')} · 思考强度 {turn.get('effort', '')}"
            f" · 响应格式 {resp_mode} · 用量来源 {usage_src}"
            f" · 授权 {turn.get('grant_mode', '')} · 仅问答 {turn.get('chat_only', False)}"
            f" · 授权来源数 {turn.get('source_count', 0)}"
            + cap_line,
            f"- 提示词指纹 {turn.get('prompt_fingerprint', '')} · 工具指纹 {turn.get('tool_fingerprint', '')}"
            f" · 提供的工具 {len(turn.get('tools') or [])} 个",
            f"- 请求 {len(requests)} 次 · tokens {turn.get('tokens', 0)}"
            f" · 上下文 {turn.get('context_tokens', 0)}/{turn.get('context_window', 0)}"
            f" · 工具调用 {turn.get('tool_calls', 0)}（失败 {turn.get('tool_failures', 0)}）"
            f" · 已同意发图 {turn.get('images_approved', 0)} · 恢复轮数 {turn.get('recovery_rounds', 0)}",
            f"- 停止码：{turn.get('stop_code') or '（正常结束）'}",
        ]
        for item in requests:
            error = f" · 错误 {item['error']}" if item.get("error") else ""
            retry = ""
            attempts = item.get("attempt_count")
            if isinstance(attempts, int) and attempts > 1:
                reason = item.get("last_retry_reason") or ""
                wait_ms = item.get("retry_wait_ms") or 0
                retry = f" · 尝试 {attempts} 次（等待 {wait_ms} ms" + (f"，{reason}" if reason else "") + "）"
            src_label = {"reported": "实报", "estimated": "估算", "unknown": "未知"}.get(
                str(item.get("usage_source") or ""), "未知"
            )
            req_tokens = (
                "未知" if src_label == "未知" and int(item.get("total_tokens", 0) or 0) == 0
                else f"{item.get('total_tokens', 0)} tokens（{src_label}）"
            )
            lines.append(f"  - 请求 {_clock(item.get('started'))} · {req_tokens}"
                         f" · 结束原因 {item.get('finish_reason') or '-'}"
                         f" · 工具调用 {item.get('tool_calls', 0)} · 图片 {item.get('images', 0)}{retry}{error}")
        for item in turn.get("compactions") or []:
            lines.append(f"  - 压缩 {_clock(item.get('time'))} · 替换 {item.get('replaced', 0)} 条"
                         f" · 摘要 {'成功' if item.get('summarized') else '失败'}"
                         f" · 摘要 tokens {item.get('summary_tokens', 0)}")
        lines.append("")
    if record.get("task"):
        lines += ["## 任务记录", "", "```json", _pretty(record["task"]), "```", ""]
    lines += ["## 时间线", ""]
    for entry in record.get("entries") or []:
        lines += _entry_lines(entry)
    prompts = record.get("prompts") or {}
    if prompts:
        lines += ["## 系统提示全文", ""]
        for key, text in prompts.items():
            lines += [f"### {key}", "", "```", text, "```", ""]
    return "\n".join(lines) + "\n"


def _tools():
    names = sorted(TOOLS)
    return {"fingerprint": fingerprint([[name, TOOLS[name].schema()] for name in names])[:16],
            "tools": {name: {"description": TOOLS[name].description, "parameters": TOOLS[name].schema()}
                      for name in names}}


def _shrink(record, overflow):
    """Replace the largest tool receipts with size markers until the record fits."""
    candidates = []
    for entry in record.get("entries") or []:
        result = entry.get("result")
        if entry.get("kind") == "tool" and isinstance(result, dict) and "truncated" not in result:
            candidates.append((len(_dump(result)), "result", entry))
    for message in record.get("messages") or []:
        content = message.get("content")
        if message.get("role") == "tool" and isinstance(content, str) and "已截断" not in content:
            candidates.append((len(content.encode("utf-8")), "content", message))
    dropped = []
    for size, key, holder in sorted(candidates, key=lambda item: -item[0]):
        if overflow <= 0:
            break
        marker = {"truncated": True, "bytes": size, "reason": "bundle_too_large"}
        if key == "result":
            holder["result"] = marker
            dropped.append({"where": "tool result", "bytes": size})
        else:
            holder["content"] = json.dumps(marker, ensure_ascii=False)
            dropped.append({"where": "tool message", "bytes": size})
        overflow -= size
    return dropped


def _manifest(record, files, hits, truncations, generated_at, context, has_note):
    entries = record.get("entries") or []
    kinds = Counter(entry.get("kind") for entry in entries)
    tools = Counter(entry["name"] for entry in entries if entry.get("kind") == "tool")
    failures = Counter()
    for entry in entries:
        result = entry.get("result")
        if entry.get("kind") == "tool" and isinstance(result, dict) and result.get("ok") is False:
            failures[str(result.get("error_code", "unknown"))] += 1
    stamps = [entry["time"] for entry in entries
              if isinstance(entry.get("time"), (int, float)) and not isinstance(entry["time"], bool)
              and entry["time"] > 0]
    return {
        "export_version": EXPORT_VERSION,
        "generated_at": generated_at,
        "generator": {"app": APP_NAME, "version": APP_VERSION, "build": current_build_flavor(),
                      "python": sys.version.split()[0], "qt": str((context or {}).get("qt", "")),
                      "os": platform.platform()},
        "session": {"id": record.get("id"), "title": record.get("title"), "created": record.get("created"),
                    "updated": record.get("updated"), "tokens": record.get("tokens"),
                    "context_tokens": record.get("context_tokens"), "entries": dict(kinds),
                    "tool_calls": dict(tools), "failures": dict(failures),
                    "turns": len(record.get("turns") or []),
                    "first_entry": min(stamps) if stamps else None,
                    "last_entry": max(stamps) if stamps else None},
        "redaction": {"rules": dict(hits), "fields": sum(hits.values())},
        "truncation": {"fields": len(truncations), "where": truncations[:100]},
        "note": has_note,
        "files": [{"name": name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
                  for name, data in sorted(files.items())],
    }


def build(session, *, note="", secrets=(), context=None, generated_at=None):
    """The redacted files of one session. Raises ValueError when the record cannot fit."""
    generated_at = time.time() if generated_at is None else float(generated_at)
    hits, truncations = {}, []
    data = jsonable(session.to_dict())
    data.pop("recipient_contexts", None)  # Local recovery cache, never part of a diagnostic export.
    for entry in data.get("entries") or []:
        if isinstance(entry, dict) and entry.get("kind") in (
                "question", "plan", "goal", "plugin", "skill", "choice"):
            sanitized = _strip_sensitive(entry)
            entry.clear()
            entry.update(sanitized)
        elif isinstance(entry, dict) and entry.get("kind") == "tool":
            tool_name = str(entry.get("name") or "")
            omit_content = tool_name in (
                "search_project_files", "read_project_file", "write_project_file",
                "edit_project_file", "diff_project", "run_oneshot_code",
            )
            for field in ("args", "result"):
                if isinstance(entry.get(field), dict):
                    entry[field] = _strip_sensitive(
                        entry[field], scan_base64=False, omit_all_content=omit_content
                    )
    for message in data.get("messages") or []:
        if not isinstance(message, dict):
            continue
        message.pop("reasoning_content", None)
        role = message.get("role")
        if role == "tool" and isinstance(message.get("content"), str):
            message["content"] = _sanitize_json_string(message["content"], omit_all_content=True)
        elif role == "assistant" and isinstance(message.get("tool_calls"), list):
            for call in message["tool_calls"]:
                if isinstance(call, dict) and isinstance(call.get("function"), dict):
                    fn = call["function"]
                    if isinstance(fn.get("arguments"), str):
                        fn["arguments"] = _sanitize_json_string(fn["arguments"], omit_all_content=True)
    if isinstance(data.get("task"), dict):
        data["task"] = _strip_sensitive(data["task"])
    record = _clean(data, tuple(secrets), hits, truncations, "session")
    note = (note or "").strip()[:2000]
    files = {"README.txt": _README.encode("utf-8"),
             "note.txt": note.encode("utf-8"),
             "session.json": _dump(record),
             "session.md": transcript(record).encode("utf-8"),
             "tools.json": _dump(_tools())}
    overflow = sum(len(data) for data in files.values()) - MAX_BUNDLE
    if overflow > 0:
        dropped = _shrink(record, overflow)
        if not dropped:
            raise ValueError("bundle_too_large")
        truncations.extend(dropped)
        files["session.json"] = _dump(record)
        files["session.md"] = transcript(record).encode("utf-8")
    manifest = _manifest(record, files, hits, truncations, generated_at, context, bool(note))
    files["manifest.json"] = _dump(manifest)
    if sum(len(data) for data in files.values()) > MAX_BUNDLE:
        raise ValueError("bundle_too_large")
    return Bundle(files=files, manifest=manifest, generated_at=generated_at, stamp=float(session.updated))


def write_bundle(path, bundle):
    """Write the zip atomically: a temporary file next to the target, then one rename."""
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    stamp = time.localtime(bundle.stamp)[:6]
    if stamp[0] < 1980:  # the zip format has no earlier timestamps
        stamp = (1980, 1, 1, 0, 0, 0)
    try:
        with zipfile.ZipFile(temporary, "w", zipfile.ZIP_DEFLATED) as archive:
            for name in sorted(bundle.files):
                info = zipfile.ZipInfo(name, date_time=stamp)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o600 << 16
                archive.writestr(info, bundle.files[name])
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def default_filename(session, when=None):
    """A neutral file name: the session id and its time, never its title."""
    stamp = time.localtime(session.updated if when is None else when)
    return f"BandScope-agent-{session.id[:8]}-{time.strftime('%Y%m%d-%H%M', stamp)}.zip"
