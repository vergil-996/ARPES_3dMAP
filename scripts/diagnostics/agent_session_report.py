"""Summarize one BandScope Agent session record: an exported zip or a session JSON file.

Standard library only, so it runs beside the app without its dependencies.

    python scripts/diagnostics/agent_session_report.py <bundle.zip|session.json> [--timeline] [--json]
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import zipfile
from collections import Counter
from pathlib import Path


def load(path):
    """The session record inside an exported bundle, or a session file as it is."""
    path = Path(path)
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            return json.loads(archive.read("session.json").decode("utf-8"))
    return json.loads(path.read_text(encoding="utf-8"))


def clock(stamp):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stamp)) if stamp else "-"


def summarize(record):
    """Counts, per-turn facts and the writes a session left behind."""
    entries = record.get("entries") or []
    kinds = Counter(entry.get("kind") for entry in entries)
    tools = Counter(entry["name"] for entry in entries if entry.get("kind") == "tool")
    failures = Counter()
    writes = []
    for entry in entries:
        result = entry.get("result") if entry.get("kind") == "tool" else None
        if not isinstance(result, dict):
            continue
        if result.get("ok") is False:
            failures[str(result.get("error_code", "unknown"))] += 1
        elif result.get("result_page_id") or result.get("filename"):
            writes.append({"tool": entry.get("name"), "page_id": result.get("result_page_id"),
                           "filename": result.get("filename")})
    stamps = [entry["time"] for entry in entries if entry.get("time")]
    turns = record.get("turns") or []
    return {
        "id": record.get("id"), "title": record.get("title"),
        "created": record.get("created"), "updated": record.get("updated"),
        "span": {"first": min(stamps) if stamps else None, "last": max(stamps) if stamps else None,
                 "minutes": round((max(stamps) - min(stamps)) / 60, 1) if len(stamps) > 1 else 0.0},
        "tokens": record.get("tokens", 0), "context_tokens": record.get("context_tokens", 0),
        "entries": dict(kinds), "tool_calls": dict(tools), "failures": dict(failures),
        "turns": [{"index": turn.get("index"), "started": turn.get("started"), "ended": turn.get("ended"),
                   "model": turn.get("model"), "endpoint_host": turn.get("endpoint_host"),
                   "effort": turn.get("effort"), "requests": len(turn.get("requests") or []),
                   "tokens": turn.get("tokens"), "tool_calls": turn.get("tool_calls"),
                   "tool_failures": turn.get("tool_failures"), "images_approved": turn.get("images_approved"),
                   "compactions": len(turn.get("compactions") or []),
                   "recovery_rounds": turn.get("recovery_rounds"), "stop_code": turn.get("stop_code", "")}
                  for turn in turns],
        "writes": writes,
    }


def _fmt_metric(value):
    return "未知" if value is None else str(value)


def render(summary):
    """The summary as plain text."""
    lines = [f"会话：{summary['title']}（{summary['id']}）",
             f"时间跨度：{clock(summary['span']['first'])} → {clock(summary['span']['last'])}"
             f"（{summary['span']['minutes']} 分钟）",
             f"计费 tokens：{summary['tokens']}（最后一次上下文 {summary['context_tokens']}）",
             "条目：" + " · ".join(f"{kind} {count}" for kind, count in sorted(summary["entries"].items())),
             f"工具调用：{sum(summary['tool_calls'].values())}"]
    lines += [f"  {name} {count}" for name, count in sorted(summary["tool_calls"].items(), key=lambda item: -item[1])]
    lines.append(f"失败：{sum(summary['failures'].values())}")
    lines += [f"  {code} {count}" for code, count in sorted(summary["failures"].items(), key=lambda item: -item[1])]
    lines.append(f"轮次：{len(summary['turns'])}")
    for turn in summary["turns"]:
        lines.append(f"  #{turn['index']} {clock(turn['started'])} → {clock(turn['ended'])}"
                     f" · {turn['model']} @ {turn['endpoint_host']} · {turn['effort']}"
                     f" · 请求 {_fmt_metric(turn['requests'])} · tokens {_fmt_metric(turn['tokens'])}"
                     f" · 工具 {_fmt_metric(turn['tool_calls'])}（失败 {_fmt_metric(turn['tool_failures'])}）"
                     f" · 发图 {_fmt_metric(turn['images_approved'])} · 压缩 {_fmt_metric(turn['compactions'])}"
                     f" · 恢复 {_fmt_metric(turn['recovery_rounds'])} · 停止码 {turn['stop_code'] or '-'}")
    lines.append(f"写入：{len(summary['writes'])}")
    lines += [f"  {write['tool']} · 页面 {write['page_id'] or '-'} · 文件 {write['filename'] or '-'}"
              for write in summary["writes"]]
    return "\n".join(lines)


def timeline(record):
    """One line per transcript entry."""
    lines = []
    for entry in record.get("entries") or []:
        stamp = time.strftime("%H:%M:%S", time.localtime(entry["time"])) if entry.get("time") else "--:--:--"
        turn = entry.get("turn")
        head = f"[{stamp}]" + (f" 轮次 {turn}" if isinstance(turn, int) else "")
        kind = entry.get("kind")
        if kind == "tool":
            result = entry.get("result")
            ok = "成功" if isinstance(result, dict) and result.get("ok") else "失败"
            lines.append(f"{head} 工具 {entry.get('name')} · {ok} · {entry.get('summary', '')}")
        elif kind == "approval":
            lines.append(f"{head} {'允许' if entry.get('approved') else '拒绝'} {entry.get('name')}")
        elif kind == "notice":
            lines.append(f"{head} 通知（{entry.get('code', '-')}） {entry.get('text', '')}")
        else:
            text = " ".join(str(entry.get("text", "")).split())
            lines.append(f"{head} {kind} {text[:120]}")
    return lines


def main(argv=None):
    parser = argparse.ArgumentParser(description="汇总一份 BandScope Agent 会话记录")
    parser.add_argument("path", help="导出的压缩包或会话 JSON 文件")
    parser.add_argument("--timeline", action="store_true", help="逐条打印时间线")
    parser.add_argument("--json", action="store_true", help="输出机器可读的汇总")
    args = parser.parse_args(argv)
    record = load(args.path)
    summary = summarize(record)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    print(render(summary))
    if args.timeline:
        print()
        print("\n".join(timeline(record)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
