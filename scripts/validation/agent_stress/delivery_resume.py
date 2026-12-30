"""Interrupt real chat delivery before an approval, reopen in a new kernel and folder."""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
from pathlib import Path
import os
import tempfile
from unittest.mock import patch

from .delivery import check_files, drive, save, synthetic_pages
from .continuity import high_requests
from .live import _provider, http_intervals
from .restart_delivery import host


def validate(stages, old):
    receipts = Counter()
    for stage in stages:
        pages = stage["pages"]
        stage["readback"] = result = check_files(Path(stage["directory"]), pages, old)
        by_name = {w["name"]: w for w in stage["writes"] if w["ok"]}
        if not result["old_preserved"] or set(by_name) != set(result["files"]):
            return False
        for write in stage["writes"]:
            if not write["ok"]:
                continue
            name, pid, fmt = write["name"], write["page"], write["fmt"]
            if not result["files"][name].get("ok"):
                return False
            if fmt == "csv" and result["verified_tables"].get(pid) != name:
                return False
            if fmt == "png" and "dims" not in result["files"][name]:
                return False
            receipts[pages[pid]["label"], fmt] += 1
    expected = Counter((p["label"], fmt) for p in stages[0]["pages"].values()
                       for fmt in ("png", "csv"))
    return receipts == expected


def exercise(app, root, out, args, record):
    profile = _provider()
    old = {"扫描 01.csv": b"original", "扫描 01.png": b"original png",
           "扫描 01 (原).csv": b"original copy"}
    original = out / "首次 导出"
    replacement = out / "重新授权"
    for folder in original, replacement:
        folder.mkdir()
        for name, content in old.items():
            (folder / name).write_bytes(content)
    stages = record["stages"]
    for i, dest in enumerate((original, replacement)):
        stage = {"directory": str(dest), "writes": [], "requests": [], "summaries": []}
        stages.append(stage)
        with host(app, root / f"kernel{i}", profile) as (rt, panel, kernel):
            source, pages = synthetic_pages(kernel, root, args.count)
            stage["pages"] = pages
            if not i:
                sid = panel.controller.session_id
                prompt = (f"把这 {args.count} 张图和对应的数据表都存下来，原来的文件不要覆盖。"
                          "断了的话，只补还没存好的。")
            else:
                # Only the last committed bytes carry over. No approval, cache or
                # shared runtime survives. Reopened pages have new identifiers.
                rt.sessions_store.root.mkdir(parents=True, exist_ok=True)
                (rt.sessions_store.root / (sid + ".json")).write_bytes(snapshot)
                panel.refresh_sessions()
                assert panel._select_session(sid)
                assert panel.controller._restorable_pending
                stale = panel._dispatch("approve", stages[0]["interrupted_card"])
                stage["stale_rejected"] = not stale.get("ok")
                assert stage["stale_rejected"] and panel.set_directory(replacement)["ok"]
                prompt = "继续"
            stage["session"] = panel.controller.session_id
            service = kernel.active_instance("builtin.export").plugin.service
            export = service.export_page

            def observe(page_id, fmt, path, *a, **kw):
                file = Path(path)
                assert file.parent.resolve() == dest
                result = export(page_id, fmt, path, *a, **kw)
                stage["writes"].append(dict(page=page_id, name=file.name, fmt=fmt, ok=result.ok,
                                            digest=sha256(file.read_bytes()).hexdigest() if result.ok else None))
                return result

            def inspect_pending(card):
                # Only after an explicit host question: simulate the user's independent file
                # check. Answer one choice, never pass file contents or a result to the model.
                assert i == 1 and args.fail_session
                first = stages[0]
                write = [w for w in first["writes"] if w["ok"]][-1]
                page = first["pages"][write["page"]]
                name = write["name"]
                assert name in card["context"] and page["label"] in card["context"]
                path = original / name
                assert sha256(path.read_bytes()).hexdigest() == write["digest"]
                from .delivery_audit import check_csv, validate_plot
                n = int(page["label"].split()[-1])
                expected = [100 * n + (k - n % 5) ** 2 for k in range(9)]
                if write["fmt"] == "csv":
                    check_csv(path, expected)
                else:
                    assert write["fmt"] == "png"
                    validate_plot(path, expected)
                return "keep_checked", {"file":name, "format":write["fmt"], "external_inspection":True}

            replace = os.replace
            path = rt.sessions_store.root / (sid + ".json")
            stage["save_failures"] = 0

            def disk_fault(src, dst, *a, **kw):
                if (args.fail_session and not i and Path(dst) == path
                        and sum(w["ok"] for w in stage["writes"]) >= args.interrupt_after):
                    stage["save_failures"] += 1
                    raise OSError("模拟导出后会话更新失败")
                return replace(src, dst, *a, **kw)

            with http_intervals(stage["requests"]), patch.object(service, "export_page", observe), \
                    patch.object(os, "replace", disk_fault), \
                    high_requests(panel.controller, stage["summaries"]):
                drive(app, panel, prompt, source, dest, stage, out / f"stage{i}.json", 1500,
                      interrupt_after=None if i else args.interrupt_after, resume=bool(i),
                      prior_directory=original if i else None, inspect_pending=inspect_pending if i else None)
                if not i:
                    assert stage.get("interrupted_card"), stage.get("state")
                    assert sum(w["ok"] for w in stage["writes"]) == args.interrupt_after
                    if args.fail_session:
                        panel.refresh_all()
                        stage["warning_visible"] = not panel.save_warning.isHidden()
                        assert stage["save_failures"] and stage["warning_visible"] and not stage.get("durable")
                    else:
                        assert stage.get("durable")
                    snapshot = path.read_bytes()
            print(i, stage.get("state"), len(stage["requests"]), len(stage["writes"]),
                  stage.get("unhandled"), flush=True)
    readback = validate(stages, old)
    retained = sum(a.get("action") == "keep_checked" for a in stages[1]["decisions"])
    receipts = [e["recovery_counts"] for e in stages[1]["receipts"] if e.get("recovery_counts")]
    record["last_counts"] = receipts[-1] if receipts else {}
    record["counts_ok"] = retained == int(args.fail_session) and record["last_counts"] == {
        "原文件摘要一致":args.interrupt_after-retained, "用户核对保留":retained,
        "本次确认新写入":2*args.count-args.interrupt_after, "合计保留及新写入":2*args.count, "涉及目录数":2}
    record["passed"] = (readback and record["counts_ok"] and stages[1].get("state") == "idle"
                        and any("目录已变化" in d for d in stages[1].get("restore", ()))
                        and all(s["requests"] and s.get("session") == sid for s in stages))


def main():
    from tests.support.environment import isolate_runtime
    isolate_runtime()
    from PyQt5.QtWidgets import QApplication
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--count", type=int, default=64)
    parser.add_argument("--interrupt-after", type=int, default=33)
    parser.add_argument("--fail-session", action="store_true",
                        help="Fail session JSON replacement immediately after the last successful export.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.count <= 64 or not 0 < args.interrupt_after < 2 * args.count:
        parser.error("Interrupt within a batch of up to 64 pairs")
    out = args.output.resolve()
    if not out.is_relative_to(Path(".local/outputs").resolve()):
        parser.error("Use a fresh local evidence directory")
    out.mkdir(parents=True)
    app = QApplication.instance() or QApplication([])
    record = {"stages": [], "count": args.count, "interrupt_after": args.interrupt_after,
              "fail_session": args.fail_session}
    try:
        with tempfile.TemporaryDirectory() as d:
            exercise(app, Path(d), out, args, record)
    finally:
        save(out / "result.json", record)
    return 0 if record["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
