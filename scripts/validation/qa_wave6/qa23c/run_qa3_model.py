# -*- coding: utf-8 -*-
"""R11E QA-3 acceptance for model-produced plugins (Wave 6, isolated copy).

Usage (from the isolated copy root, after the live model run finishes):

    .venv\\Scripts\\python.exe scripts/validation/qa_wave6/qa23c/run_qa3_model.py --case all

By default it reads the live model-produced plugin projects under
.local/outputs/wave6-b/live/qa3-2d and .../qa3-3d and gates on
.local/outputs/wave6-b/live-report.json (completed + final_state idle +
active_instance_loaded true).  If the live run failed or produced no usable
project the script records that and stops without touching the model artifact.

Per case it runs:
  1. offscreen interactive selftest via bandscope.kernel.selftest_runner.run_selftest
  2. offscreen placeholder round-trip (save recipe -> plugin absent -> read-only
     placeholder -> export rejected -> lossless re-save)
  3. native main-window live run (child process with QT_QPA_PLATFORM=windows):
     2D: param card, 3-point drag fit on a transformed 2D map (e_flipped +
         z_rotated), result page residual; 3D: ray peak on 4D single-frame vs
         time-interval-sum views, 3D trajectory overlays, camera not stolen,
         Esc cleanup, result page; then hot reload state restore.

This script never modifies the model-produced plugin source (it copies the
project into a temporary external plugin root), never calls a real model and
never writes outside .local/outputs/wave6-b and this scaffold directory.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]
for entry in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from _qa3c_common import (  # noqa: E402
    CASES,
    LIVE_REPORT,
    OUT_ROOT,
    Checks,
    jsonable,
    pretty,
    read_json,
    write_json,
)

DEFAULT_REPORT = OUT_ROOT / "qa3-model-report.json"


# --------------------------------------------------------------------------- eligibility


def _live_case_eligibility(case_key: str, project_override: str = "") -> dict[str, Any]:
    info = CASES[case_key]
    plugin_id = info["plugin_id"]
    live_case = info["live_case"]
    checks = Checks(f"eligibility_{case_key}")
    if project_override:
        project_dir = Path(project_override)
        exists = bool(
            project_dir.is_dir()
            and (project_dir / "plugin.json").is_file()
            and (project_dir / "entry.py").is_file()
        )
        checks.check("project_override_exists", exists, str(project_dir))
        return {
            "eligible": bool(exists),
            "reason": "project_override" if exists else "project_override_invalid",
            "project_dir": str(project_dir),
            "live_report": None,
            "checks": checks.summary(),
        }
    live: dict[str, Any] = {
        "live_report_path": str(LIVE_REPORT),
        "live_report_exists": LIVE_REPORT.is_file(),
        "live_report_mtime": None,
        "live_report_generated_at": None,
        "live_case_entry": None,
        "case_report_path": str(OUT_ROOT / "live" / live_case / "report.json"),
        "case_report_exists": False,
        "case_report": {},
        "aggregate_cases": [],
    }
    project_dir = info["project"]
    aggregate_generated_at = None
    if LIVE_REPORT.is_file():
        try:
            live["live_report_mtime"] = LIVE_REPORT.stat().st_mtime
            aggregate = read_json(LIVE_REPORT)
            aggregate_generated_at = aggregate.get("generated_at")
            live["live_report_generated_at"] = aggregate_generated_at
            cases = aggregate.get("cases") or {}
            live["aggregate_cases"] = sorted(cases.keys())
            live["live_case_entry"] = cases.get(live_case)
        except Exception as exc:  # noqa: BLE001
            live["live_report_error"] = f"{type(exc).__name__}: {exc}"
    entry = live.get("live_case_entry") or {}
    case_report_path = OUT_ROOT / "live" / live_case / "report.json"
    case_report: dict[str, Any] = {}
    if case_report_path.is_file():
        live["case_report_exists"] = True
        try:
            case_report = read_json(case_report_path)
        except Exception as exc:  # noqa: BLE001
            live["case_report_error"] = f"{type(exc).__name__}: {exc}"
    live["case_report"] = {
        key: case_report.get(key)
        for key in (
            "case",
            "project_id",
            "completed",
            "final_state",
            "last_error",
            "timed_out",
            "duration_s",
            "active_instance_loaded",
            "project_dir",
            "project_files",
            "error",
            "finished_at",
        )
        if key in case_report
    }
    if case_report.get("project_dir"):
        project_dir = Path(str(case_report["project_dir"]))
    live["resolved_project_dir"] = str(project_dir)
    checks.check(
        "live_report_present",
        bool(live["live_report_exists"] and entry),
        {
            "path": str(LIVE_REPORT),
            "exists": live["live_report_exists"],
            "aggregate_cases": live.get("aggregate_cases"),
            "live_case_entry_present": bool(entry),
        },
    )
    checks.check(
        "live_report_fresh_with_qa3_cases",
        bool(
            isinstance(aggregate_generated_at, (int, float))
            and float(aggregate_generated_at) > 1797493094.0
            and "qa3-2d" in set(live.get("aggregate_cases") or [])
            and "qa3-3d" in set(live.get("aggregate_cases") or [])
        ),
        {
            "generated_at": aggregate_generated_at,
            "required_greater_than": 1797493094.0,
            "aggregate_cases": live.get("aggregate_cases"),
            "note": "当前 live-report.json 仅含 ping（15:38 单次 ping 复验）时此检查失败，属预期提前结果",
        },
    )
    checks.check(
        "live_case_completed",
        bool(entry.get("completed")) and bool(case_report.get("completed")),
        {"aggregate_completed": entry.get("completed"), "report_completed": case_report.get("completed")},
    )
    checks.check(
        "live_case_final_state_idle",
        str(entry.get("final_state") or "") == "idle"
        and str(case_report.get("final_state") or "") == "idle",
        {
            "aggregate_final_state": entry.get("final_state"),
            "report_final_state": case_report.get("final_state"),
        },
    )
    checks.check(
        "live_case_last_error_empty",
        entry.get("last_error") in ("", None) and case_report.get("last_error") in ("", None),
        {
            "aggregate_last_error": entry.get("last_error"),
            "report_last_error": case_report.get("last_error"),
        },
    )
    checks.check(
        "live_case_not_timed_out",
        not bool(entry.get("timed_out")) and not bool(case_report.get("timed_out")),
        {"aggregate_timed_out": entry.get("timed_out"), "report_timed_out": case_report.get("timed_out")},
    )
    checks.check(
        "live_case_active_instance_loaded",
        bool(entry.get("active_instance_loaded")) and bool(case_report.get("active_instance_loaded")),
        {
            "aggregate_active_instance_loaded": entry.get("active_instance_loaded"),
            "report_active_instance_loaded": case_report.get("active_instance_loaded"),
        },
    )
    project_exists = bool(
        project_dir.is_dir()
        and (project_dir / "plugin.json").is_file()
        and (project_dir / "entry.py").is_file()
    )
    checks.check(
        "model_project_dir_usable",
        project_exists,
        {
            "project_dir": str(project_dir),
            "exists": project_dir.is_dir(),
            "has_manifest": (project_dir / "plugin.json").is_file(),
            "has_entry": (project_dir / "entry.py").is_file(),
            "project_files": case_report.get("project_files"),
        },
    )
    summary = checks.summary()
    eligible = summary["failed"] == 0
    return {
        "eligible": bool(eligible),
        "reason": "ok" if eligible else "live_case_unusable",
        "project_dir": str(project_dir),
        "live_report": live,
        "checks": summary,
    }


# --------------------------------------------------------------------------- selftest


def _run_selftest_phase(case_key: str, project_dir: Path, plugin_id: str, timeout: float) -> dict[str, Any]:
    from bandscope.kernel.selftest_runner import run_selftest

    checks = Checks(f"selftest_{case_key}")
    report_dict: dict[str, Any] = {}
    error = ""
    try:
        report = run_selftest(
            project_dir,
            plugin_id=plugin_id,
            timeout=float(timeout),
            load_bundled=True,
        )
        report_dict = jsonable(report)
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
        checks.check("offscreen_selftest_runs", False, {"error": error, "traceback": traceback.format_exc()})
    if report_dict:
        checks.check("offscreen_selftest_runs", True, {"project_id": report_dict.get("project_id")})
        checks.check(
            "offscreen_selftest_static_check_passed",
            bool(report_dict.get("static_check_passed")),
            {"static_problems": (report_dict.get("details") or {}).get("static_problems")},
        )
        checks.check(
            "offscreen_selftest_numeric_passed",
            bool(report_dict.get("numeric_passed")),
            {
                "state": (report_dict.get("details") or {}).get("numeric_state"),
                "error": (report_dict.get("details") or {}).get("numeric_error"),
                "result": (report_dict.get("details") or {}).get("numeric_result"),
            },
        )
        checks.check(
            "offscreen_selftest_interaction_passed",
            bool(report_dict.get("interaction_passed")),
            {
                "state": (report_dict.get("details") or {}).get("interaction_state"),
                "error": (report_dict.get("details") or {}).get("interaction_error"),
                "result": (report_dict.get("details") or {}).get("interaction_result"),
            },
        )
        checks.check(
            "offscreen_selftest_overall_passed",
            bool(report_dict.get("passed")),
            {
                "content_sha256": report_dict.get("content_sha256"),
                "duration_seconds": report_dict.get("duration_seconds"),
            },
        )
    selftest_path = OUT_ROOT / f"qa3-model-{case_key}-selftest.json"
    write_json(selftest_path, report_dict if report_dict else {"error": error})
    return {
        "report_path": str(selftest_path),
        "report": report_dict,
        "error": error,
        "summary": checks.summary(),
    }


# --------------------------------------------------------------------------- child phases


def _run_child_phase(
    case_key: str,
    kind: str,
    project_dir: Path,
    *,
    timeout: float,
    platform: str,
) -> dict[str, Any]:
    result_path = OUT_ROOT / f"qa3-model-{case_key}-{kind}-result.json"
    log_path = OUT_ROOT / f"qa3-model-{case_key}-{kind}.log"
    if result_path.is_file():
        try:
            result_path.unlink()
        except OSError:
            pass
    flag = "--internal-main-window" if kind == "main_window" else "--internal-placeholder"
    env = os.environ.copy()
    env["QT_QPA_PLATFORM"] = platform
    env["MPLBACKEND"] = "Agg"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    command = [
        sys.executable,
        str(Path(__file__).resolve()),
        flag,
        case_key,
        "--project",
        str(project_dir),
        "--result",
        str(result_path),
    ]
    started = time.monotonic()
    stdout = ""
    stderr = ""
    returncode = None
    timed_out = False
    try:
        completed = subprocess.run(
            command,
            cwd=str(REPO_ROOT),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout),
        )
        returncode = completed.returncode
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
    except Exception as exc:  # noqa: BLE001
        stderr = f"spawn error: {type(exc).__name__}: {exc}"
    duration = round(time.monotonic() - started, 3)
    try:
        log_path.write_text(
            f"command: {command}\nplatform: {platform}\nreturncode: {returncode}\n"
            f"timed_out: {timed_out}\nduration_s: {duration}\n"
            f"--- stdout ---\n{stdout}\n--- stderr ---\n{stderr}\n",
            encoding="utf-8",
        )
    except OSError:
        pass
    checks = Checks(kind)
    child_result: dict[str, Any] = {}
    if result_path.is_file():
        try:
            child_result = read_json(result_path)
        except Exception as exc:  # noqa: BLE001
            checks.check(f"{kind}_result_readable", False, f"{type(exc).__name__}: {exc}")
    checks.check(
        f"{kind}_child_executed",
        bool((not timed_out) and returncode is not None and result_path.is_file()),
        {
            "returncode": returncode,
            "timed_out": timed_out,
            "result_path": str(result_path),
            "log_path": str(log_path),
            "stderr_tail": stderr[-800:],
            "stdout_tail": stdout[-400:],
        },
    )
    if child_result:
        if child_result.get("error"):
            checks.check(f"{kind}_child_error", False, child_result.get("error"))
        for record in child_result.get("checks") or ():
            item = {"name": f"{kind}_{record.get('name', '')}", "passed": bool(record.get("passed"))}
            if "detail" in record:
                item["detail"] = record["detail"]
            checks.items.append(item)
    else:
        checks.check(f"{kind}_result_present", False, {"log_path": str(log_path)})
    summary = checks.summary()
    return {
        "passed": summary["failed"] == 0,
        "returncode": returncode,
        "timed_out": timed_out,
        "duration_s": duration,
        "log_path": str(log_path),
        "result_path": str(result_path),
        "result": child_result,
        "checks": summary["checks"],
        "total": summary["total"],
        "failed": summary["failed"],
        "failures": summary["failures"],
        "error": child_result.get("error") if child_result else None,
    }


# --------------------------------------------------------------------------- acceptance


def _run_acceptance_case(case_key: str, project_override: str, args: argparse.Namespace) -> dict[str, Any]:
    info = CASES[case_key]
    plugin_id = info["plugin_id"]
    eligibility = _live_case_eligibility(case_key, project_override=project_override)
    result: dict[str, Any] = {
        "case": case_key,
        "label": info["label"],
        "plugin_id": plugin_id,
        "project_dir": eligibility["project_dir"],
        "eligible": eligibility["eligible"],
        "eligibility": eligibility,
        "selftest": None,
        "placeholder": None,
        "main_window": None,
        "checks": [],
        "total": 0,
        "failed": 0,
        "passed": False,
        "started_at": time.time(),
    }
    if not eligibility["eligible"]:
        result["status"] = "not_eligible"
        result["finished_at"] = time.time()
        return result
    project_dir = Path(eligibility["project_dir"])
    all_checks = Checks(f"qa3_model_{case_key}")
    selftest = _run_selftest_phase(case_key, project_dir, plugin_id, args.selftest_timeout)
    result["selftest"] = {
        "report_path": selftest["report_path"],
        "error": selftest["error"],
        "report_summary": {
            key: (selftest["report"] or {}).get(key)
            for key in (
                "project_id",
                "content_sha256",
                "numeric_passed",
                "interaction_passed",
                "static_check_passed",
                "passed",
                "duration_seconds",
            )
        },
        "details": {
            key: ((selftest["report"] or {}).get("details") or {}).get(key)
            for key in (
                "numeric_state",
                "numeric_error",
                "interaction_state",
                "interaction_error",
                "static_problems",
                "numeric_result",
                "interaction_result",
            )
            if key in ((selftest["report"] or {}).get("details") or {})
        },
        "checks": selftest["summary"]["checks"],
        "total": selftest["summary"]["total"],
        "failed": selftest["summary"]["failed"],
        "passed": selftest["summary"]["failed"] == 0,
    }
    all_checks.extend(
        [
            {"name": item["name"], "passed": item["passed"], "detail": item.get("detail")}
            for item in selftest["summary"]["checks"]
        ]
    )
    placeholder = _run_child_phase(
        case_key,
        "placeholder",
        project_dir,
        timeout=args.child_timeout,
        platform="offscreen",
    )
    result["placeholder"] = placeholder
    for item in placeholder["checks"]:
        all_checks.items.append(item)
    main_window = _run_child_phase(
        case_key,
        "main_window",
        project_dir,
        timeout=args.child_timeout,
        platform="windows",
    )
    result["main_window"] = main_window
    for item in main_window["checks"]:
        all_checks.items.append(item)
    summary = all_checks.summary()
    seen_names: dict[str, int] = {}
    normalized_checks: list[dict[str, Any]] = []
    for item in summary["checks"]:
        name = item["name"]
        count = seen_names.get(name, 0)
        seen_names[name] = count + 1
        copy_item = dict(item)
        if count:
            copy_item["name"] = f"{name}#{count + 1}"
        normalized_checks.append(copy_item)
    failures = [item for item in normalized_checks if not item["passed"]]
    result["checks"] = normalized_checks
    result["total"] = len(normalized_checks)
    result["failed"] = len(failures)
    result["failures"] = failures
    result["passed"] = bool(eligibility["eligible"] and result["failed"] == 0)
    result["status"] = "passed" if result["passed"] else "failed"
    result["finished_at"] = time.time()
    return result


def _print_case_summary(case_key: str, result: Mapping[str, Any]) -> None:
    print(f"=== QA-3 {case_key} | {result.get('plugin_id')} ===")
    print(f"  project: {result.get('project_dir')}")
    if not result.get("eligible"):
        print("  status: NOT ELIGIBLE (live model run did not produce a usable plugin)")
        failures = ((result.get("eligibility") or {}).get("checks") or {}).get("failures") or []
        for item in failures:
            print(f"    FAIL {item.get('name')} -> {pretty(item.get('detail'))[:300]}")
        return
    for phase in ("selftest", "placeholder", "main_window"):
        block = result.get(phase) or {}
        print(
            f"  {phase}: total={block.get('total')} failed={block.get('failed')} "
            f"passed={block.get('passed')}"
        )
        failures = block.get("failures")
        if failures is None:
            failures = [item for item in (block.get("checks") or []) if not item.get("passed")]
        for item in failures:
            print(f"    FAIL {item.get('name')} -> {pretty(item.get('detail'))[:300]}")
    print(
        f"  OVERALL: status={result.get('status')} total={result.get('total')} "
        f"failed={result.get('failed')}"
    )
    for item in result.get("failures") or []:
        print(f"    FAIL {item.get('name')} -> {pretty(item.get('detail'))[:300]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R11E QA-3 model plugin acceptance")
    parser.add_argument("--case", default="all", choices=["all", "2d", "3d"])
    parser.add_argument("--project-2d", default="")
    parser.add_argument("--project-3d", default="")
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--skip-live-check", action="store_true")
    parser.add_argument("--selftest-timeout", type=float, default=120.0)
    parser.add_argument("--child-timeout", type=float, default=300.0)
    parser.add_argument("--internal-main-window", default="", choices=["", "2d", "3d"])
    parser.add_argument("--internal-placeholder", default="", choices=["", "2d", "3d"])
    parser.add_argument("--project", default="")
    parser.add_argument("--result", default="")
    args = parser.parse_args(argv)

    if args.internal_main_window:
        from _qa3c_main_window import run_main_window_case

        if not args.project or not args.result:
            parser.error("--internal-main-window requires --project and --result")
        return int(run_main_window_case(args.internal_main_window, args.project, args.result))
    if args.internal_placeholder:
        from _qa3c_placeholder import run_placeholder_case

        if not args.project or not args.result:
            parser.error("--internal-placeholder requires --project and --result")
        return int(run_placeholder_case(args.internal_placeholder, args.project, args.result))

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    keys = ["2d", "3d"] if args.case == "all" else [args.case]
    overrides = {"2d": args.project_2d, "3d": args.project_3d}
    report: dict[str, Any] = {
        "generated_at": time.time(),
        "script": str(Path(__file__).resolve()),
        "repo_root": str(REPO_ROOT),
        "cases": {},
        "summary": {},
    }
    for key in keys:
        override = overrides.get(key, "")
        if args.skip_live_check and not override:
            candidate = CASES[key]["project"]
            override = str(candidate) if candidate.is_dir() else ""
        try:
            case_result = _run_acceptance_case(key, override, args)
        except Exception as exc:  # noqa: BLE001
            case_result = {
                "case": key,
                "label": CASES[key]["label"],
                "plugin_id": CASES[key]["plugin_id"],
                "eligible": False,
                "status": "error",
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc(),
                "passed": False,
                "total": 0,
                "failed": 1,
                "failures": [
                    {"name": "scaffold_exception", "passed": False, "detail": f"{type(exc).__name__}: {exc}"}
                ],
            }
        report["cases"][key] = case_result
    summary = {}
    for key, case_result in report["cases"].items():
        summary[key] = {
            "eligible": bool(case_result.get("eligible")),
            "status": case_result.get("status"),
            "passed": bool(case_result.get("passed")),
            "total": int(case_result.get("total") or 0),
            "failed": int(case_result.get("failed") or 0),
            "selftest_passed": bool((case_result.get("selftest") or {}).get("passed")),
            "placeholder_passed": bool((case_result.get("placeholder") or {}).get("passed")),
            "main_window_passed": bool((case_result.get("main_window") or {}).get("passed")),
        }
    report["summary"] = summary
    report_path = Path(args.report)
    write_json(report_path, report)
    for key in keys:
        print()
        _print_case_summary(key, report["cases"][key])
    print()
    print("report:", str(report_path))
    all_eligible_passed = all(
        bool(item.get("eligible")) and bool(item.get("passed")) for item in summary.values()
    )
    any_eligible = any(bool(item.get("eligible")) for item in summary.values())
    if all_eligible_passed:
        return 0
    return 1 if any_eligible else 2


if __name__ == "__main__":
    raise SystemExit(main())
