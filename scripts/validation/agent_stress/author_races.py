"""Ordered, measured overlap of stale file mutations through two real project stores."""
from __future__ import annotations

import argparse
import concurrent.futures
import json
from pathlib import Path
import tempfile
import threading
import time
from unittest.mock import patch


def contend(first, second, *, reverse, index, delete=False):
    from bandscope.kernel import projects
    target = ("lab.race", "notes.txt")
    baseline = first.write_file(*target, f"initial {index}\n").digest
    valid = threading.Event()
    loser_started = threading.Event()
    ids = {}
    row = dict(index=index, first="full" if reverse else "edit", second_delete=delete, baseline=baseline)
    original_lock = projects._lock_for_root
    original_write = projects._atomic_write

    def before_lock(root):
        if threading.get_ident() == ids.get("second"):
            row["second_start"] = time.perf_counter_ns()
            loser_started.set()
        return original_lock(root)

    def before_disk(path, content):
        if path == first.root / target[0] / target[1]:
            row.setdefault("writes", []).append(time.perf_counter_ns())
            if threading.get_ident() == ids["first"]:
                row["validated"] = time.perf_counter_ns()
                valid.set()
                assert loser_started.wait(5)
                row["publication"] = time.perf_counter_ns()
        return original_write(path, content)

    def call(store, lead):
        if not lead:
            assert valid.wait(5)
        slot = "first" if lead else "second"
        ids[slot] = threading.get_ident()
        try:
            if delete and not lead:
                return store.delete_file(*target, baseline_digest=baseline)
            if lead == reverse:
                return store.write_file(*target, "full", baseline_digest=baseline)
            return store.replace_file_with_baseline(*target, expected_baseline=baseline, transform=lambda _: b"edit")
        except projects.ProjectError as exc:
            return exc.code
        finally:
            row[slot + "_end"] = time.perf_counter_ns()

    with (patch.object(projects, "_lock_for_root", before_lock),
          patch.object(projects, "_atomic_write", before_disk),
          concurrent.futures.ThreadPoolExecutor(2) as pool):
        a = pool.submit(call, first, True)
        b = pool.submit(call, second, False)
        winner, rejected = a.result(), b.result()
    row.update(winner=winner.digest, rejected=rejected, actual=first.file_digest(*target))
    row["overlap"] = row["validated"] < row["second_start"] < row["publication"] < row["first_end"]
    row["passed"] = (row["overlap"] and row["winner"] == row["actual"] and rejected == "conflict"
                     and len(row["writes"]) == 1 and first.read_file(*target).decode() == row["first"])
    return row


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--count", type=int, default=100)
    args = p.parse_args()
    from bandscope.kernel.projects import ProjectStore
    args.out.mkdir(parents=True)
    passed = 0
    with tempfile.TemporaryDirectory() as directory, (args.out / "races.jsonl").open("x", encoding="utf8") as log:
        first = ProjectStore(Path(directory))
        second = ProjectStore(Path(directory))
        first.create("lab.race")
        for index in range(args.count):
            for reverse in (False, True):
                for delete in (False, True):
                    row = contend(first, second, reverse=reverse, index=index, delete=delete)
                    print(json.dumps(row), file=log, flush=True)
                    passed += row["passed"]
    print(f"verified {passed}/{4*args.count} overlapping writer pairs")
    return int(passed != 4*args.count)


if __name__ == "__main__":
    raise SystemExit(main())
