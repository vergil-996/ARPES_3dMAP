# -*- coding: utf-8 -*-
"""Synthetic benchmark for Phase 4C read-batch concurrency (Section 7.1).

Compares forced-serial (concurrency=1) vs parallel (concurrency=2) across
batch sizes 1, 2, 4, 8 for both numeric ``measure`` and ``read_project_file``,
plus a two-session contention check.  Saves raw timings and summary JSON to
``.local/outputs/phase4-benchmark.json``.
"""
from __future__ import annotations

import json
import os
import platform
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List

import numpy as np

from bandscope.builtin.agent.controller import ChatController
from bandscope.builtin.agent.credentials import Provider
from bandscope.builtin.agent.jobs import JobRunner
from bandscope.builtin.agent.runtime import AgentRuntime
from bandscope.contracts.agent import AuthorizationLevel
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.services import WorkspaceReceipt
from bandscope.kernel.projects import ProjectStore


class _FakeCtx:
    def __init__(self, data_dir: Path) -> None:
        self.plugin_id = "builtin.agent"
        self.data_dir = data_dir

    def settings_store(self):
        return None

    def contributions(self, _ext_id: str):
        return ()

    def publish(self, *_args, **_kwargs):
        return None


class _FakeWorkspace:
    def __init__(self, source_id: str, page_id: str) -> None:
        self.source_id = source_id
        self.page_id = page_id
        self._page = SimpleNamespace(
            page_id=page_id,
            source_id=source_id,
            page_kind="volume3d",
            title="bench-vol",
            state_version=1,
            provenance={"params": {}},
        )
        self._source = SimpleNamespace(source_id=source_id, name="bench", label="bench")
        self._view = SimpleNamespace(view_id="view-1", page_id=page_id, source_id=source_id, view_state="active")

    def list_sources(self):
        return [self._source]

    def list_pages(self, source_id=None):
        return [self._page] if (source_id is None or source_id == self.source_id) else []

    def list_views(self):
        return [self._view]

    def get_page(self, page_id: str):
        return self._page if page_id == self.page_id else None

    def active_page(self):
        return self._page

    def active_view(self):
        return self._view

    def get_source(self, source_id: str):
        return self._source if source_id == self.source_id else None

    def activate_page(self, page_id: str):
        return WorkspaceReceipt(ok=(page_id == self.page_id), page_id=page_id)


def _tool_reply(calls):
    return {
        "choices": [{
            "message": {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
                    for cid, name, args in calls
                ],
            },
            "finish_reason": "tool_calls",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _final_reply(text="ok"):
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }


def _percentile(values: List[float], pct: float) -> float:
    ordered = sorted(values)
    if not ordered:
        return 0.0
    idx = min(len(ordered) - 1, max(0, int(round((pct / 100.0) * (len(ordered) - 1)))))
    return ordered[idx]


def _make_runtime(tmp: Path, snap: DataSnapshot) -> AgentRuntime:
    ws = _FakeWorkspace("src-1", "page-1")

    class _DataSvc:
        def capture_view_data(self, page_id=None, scope=None, **kw):
            return snap

    rt = AgentRuntime(_FakeCtx(tmp / "agent-data"), workspace=ws, data=_DataSvc(), session_root=tmp / "sessions")
    rt.jobs = JobRunner(max_heavy=2, max_memory_bytes=512 * 1024 * 1024)
    prov = Provider(id="0123456789abcdef", name="Bench", endpoint="https://example.invalid/v1",
                    model="deepseek-flash", key="k")
    rt.config.save(prov, active=prov.id)
    rt.config.set_temp_key(prov.id, "k")
    rt.set_authorization_level(AuthorizationLevel.AUTO)
    return rt


def _make_bench_project(rt: AgentRuntime, project_id: str = "bench_proj", file_count: int = 8) -> None:
    rt.projects.store.create(project_id, name="Bench")
    for i in range(file_count):
        lines = "\n".join(f"VAR_{i}_{j} = {j}  # benchmark payload line" for j in range(180))
        rt.projects.store.write_file(project_id, f"mod_{i}.py", (lines + "\n").encode("utf-8"), summary="bench")


def _run_one(rt: AgentRuntime, sess_id: str, calls: list, *, concurrency_kw: dict) -> Dict[str, Any]:
    rt.set_read_batch_concurrency(**concurrency_kw)
    reqs = []
    replies = [_tool_reply(calls), _final_reply("done")]

    def transport(settings, body, on_delta=None, cancel_token=None, **kw):
        idx = len(reqs)
        reqs.append(body)
        return replies[min(idx, len(replies) - 1)]

    ctrl = ChatController(rt, sess_id, transport=transport)
    max_tick_gap = 0.0
    t0 = time.perf_counter()
    last_tick = t0
    ctrl.send("bench")
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        now = time.perf_counter()
        gap = now - last_tick
        if gap > max_tick_gap:
            max_tick_gap = gap
        last_tick = now
        ctrl.tick()
        if ctrl.state == "idle":
            break
        time.sleep(0.001)
    elapsed = time.perf_counter() - t0
    metrics = dict(ctrl._last_read_batch_metrics or {})
    ctrl.close()
    rt._measure_results.clear()
    return {
        "elapsed_ms": elapsed * 1000.0,
        "max_tick_gap_ms": max_tick_gap * 1000.0,
        "max_concurrent_running": metrics.get("max_concurrent_running", 1),
        "max_concurrent_submitted": metrics.get("max_concurrent_submitted", 1),
    }


def main() -> int:
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    rng = np.random.default_rng(2026)
    shape = (48, 48, 48)
    arr = rng.normal(10.0, 2.0, size=shape).astype(np.float64)
    snap = DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.VOLUME_3D,
        source_id="src-1",
        page_id="page-1",
        view_id="view-1",
        data_generation=1,
        array=arr,
        axes=(
            AxisSpec(role="X", label="kx", unit="1/A", values=np.linspace(-1.0, 1.0, shape[0]), is_monotonic=True, is_uniform=True),
            AxisSpec(role="Y", label="ky", unit="1/A", values=np.linspace(-1.0, 1.0, shape[1]), is_monotonic=True, is_uniform=True),
            AxisSpec(role="E", label="E", unit="eV", values=np.linspace(0.5, -1.5, shape[2]), is_monotonic=True, is_uniform=True),
        ),
    )

    out_path = Path(".local/outputs/phase4-benchmark.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    repeats = 20
    warmup = 2
    sizes = (1, 2, 4, 8)
    report: Dict[str, Any] = {
        "environment": {
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "cpu_count": os.cpu_count(),
            "shape": list(shape),
            "warmup": warmup,
            "repeats": repeats,
        },
        "measure": {},
        "read_project_file": {},
    }

    with tempfile.TemporaryDirectory() as tmp:
        rt = _make_runtime(Path(tmp), snap)
        try:
            _make_bench_project(rt, "bench_proj", file_count=8)
            msess = rt.active_session()
            rt.set_session_target(msess.id, "src-1", "page-1")
            psess = rt.create_session("author")
            psess.work_mode = "authoring"
            psess.project_id = "bench_proj"
            rt.sessions_store.save(psess)

            for cat in ("measure", "read_project_file"):
                sess_id = msess.id if cat == "measure" else psess.id
                for n in sizes:
                    if cat == "measure":
                        calls = [
                            (f"m-{i}", "measure", {
                                "page_id": "page-1",
                                "operation": "stats",
                                "ranges": {"X": [i % 6, 42 - (i % 6)], "E": [i % 5, 43 - (i % 5)]},
                                "border": 2,
                            })
                            for i in range(n)
                        ]
                    else:
                        calls = [
                            (f"r-{i}", "read_project_file", {
                                "project_id": "bench_proj",
                                "path": f"mod_{i % 8}.py",
                                "start_line": 1,
                                "end_line": 120,
                            })
                            for i in range(n)
                        ]
                    for _ in range(warmup):
                        _run_one(rt, sess_id, calls, concurrency_kw={cat: 1})
                        _run_one(rt, sess_id, calls, concurrency_kw={cat: 2})
                    serial_times: List[float] = []
                    parallel_times: List[float] = []
                    max_running = 1
                    max_gap_s = 0.0
                    max_gap_p = 0.0
                    for _ in range(repeats):
                        rs = _run_one(rt, sess_id, calls, concurrency_kw={cat: 1})
                        rp = _run_one(rt, sess_id, calls, concurrency_kw={cat: 2})
                        serial_times.append(rs["elapsed_ms"])
                        parallel_times.append(rp["elapsed_ms"])
                        max_running = max(max_running, int(rp["max_concurrent_running"]))
                        max_gap_s = max(max_gap_s, rs["max_tick_gap_ms"])
                        max_gap_p = max(max_gap_p, rp["max_tick_gap_ms"])
                    s_med = statistics.median(serial_times)
                    p_med = statistics.median(parallel_times)
                    s_p95 = _percentile(serial_times, 95.0)
                    p_p95 = _percentile(parallel_times, 95.0)
                    gain_pct = ((s_med - p_med) / s_med * 100.0) if s_med > 0 else 0.0
                    report[cat][str(n)] = {
                        "serial_median_ms": round(s_med, 2),
                        "parallel_median_ms": round(p_med, 2),
                        "serial_p95_ms": round(s_p95, 2),
                        "parallel_p95_ms": round(p_p95, 2),
                        "median_gain_pct": round(gain_pct, 2),
                        "max_concurrent_running": max_running,
                        "serial_max_tick_gap_ms": round(max_gap_s, 2),
                        "parallel_max_tick_gap_ms": round(max_gap_p, 2),
                    }
                    print(f"{cat} n={n}: serial={s_med:.1f}ms (p95={s_p95:.1f}ms) | "
                          f"parallel={p_med:.1f}ms (p95={p_p95:.1f}ms) | gain={gain_pct:+.1f}% | max_run={max_running}",
                          flush=True)
        finally:
            rt.close()

    # Enablement decision per Section 7.1
    report["enablement"] = {}
    for cat in ("measure", "read_project_file"):
        r1 = report[cat]["1"]
        r4 = report[cat]["4"]
        single_ok = r1["parallel_median_ms"] <= r1["serial_median_ms"] * 1.10
        p95_ok = r4["parallel_p95_ms"] <= r4["serial_p95_ms"] * 1.10
        gain_ok = r4["median_gain_pct"] >= 10.0
        report["enablement"][cat] = {
            "enable_default_2": bool(single_ok and p95_ok and gain_ok),
            "single_ok": single_ok,
            "p95_ok": p95_ok,
            "gain_ok": gain_ok,
            "n4_gain_pct": r4["median_gain_pct"],
        }
        print(f"Decision {cat}: enable_default_2={report['enablement'][cat]['enable_default_2']} "
              f"(gain={r4['median_gain_pct']:+.1f}%, single_ok={single_ok}, p95_ok={p95_ok})")

    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Saved: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
