# -*- coding: utf-8 -*-
"""BandScope 2.0 (current working tree) parity measurement harness.

Usage:
    python scripts/validation/parity/v2_harness.py --out-dir <dir> [--tree <repo root>]
        [--data <npz>] [--only op1,op2] [--samples 100] [--op-budget-seconds 120]

Runs ONE native-window session (QT_QPA_PLATFORM=windows) with full isolation
from _parity_common and drives the 13 operations from SPEC.md through the
user-visible controls of the 2.0 working tree.  Writes report.json (SPEC
schema) plus screenshots under <out-dir>/screenshots/.

Never modifies product source, never uses git stash/checkout/reset/clean/commit/add,
and never grabs the desktop: screenshots use window.grab()/widget.grab() or the
Win32 PrintWindow pattern from diag_3d_view.py.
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

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_TREE = SCRIPT_DIR.parents[2]
DEFAULT_DATA = DEFAULT_TREE / ".local" / "data" / "WSe2_step.npz"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
try:
    import _parity_common as common
except Exception:  # pragma: no cover
    from scripts.validation.parity import _parity_common as common  # type: ignore

VERSION = "2.0-current"
MODULE_LOAD_MS = time.perf_counter() * 1000.0


def log(message: str) -> None:
    print("[v2-harness]", message, flush=True)


def describe_commit(tree: Path) -> str:
    try:
        sha = subprocess.check_output(
            ["git", "-C", str(tree), "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).decode("utf-8", "replace").strip()
    except Exception as exc:  # noqa: BLE001
        sha = f"unknown ({exc.__class__.__name__})"
    try:
        porcelain = subprocess.check_output(
            ["git", "-C", str(tree), "status", "--porcelain"],
            stderr=subprocess.DEVNULL,
            timeout=10,
        ).decode("utf-8", "replace").splitlines()
        dirty = []
        for line in porcelain:
            if not line.strip():
                continue
            path = line[3:].strip() if len(line) > 3 else line.strip()
            if path.startswith("scripts/validation/parity/"):
                continue  # the harness files themselves are untracked measurement tooling
            dirty.append(line.strip())
        if dirty:
            return f"{sha} + uncommitted working-tree changes ({len(dirty)} paths outside scripts/validation/parity; measured as-is)"
        return f"{sha} (working tree clean outside scripts/validation/parity)"
    except Exception as exc:  # noqa: BLE001
        return f"{sha} + uncommitted working-tree changes (git status unavailable: {exc.__class__.__name__})"


def ordered_operations(results: dict, op_ids) -> list:
    return [results[op_id] for op_id in op_ids if op_id in results]


def write_partial(out_dir: Path, report: dict, results: dict, ops) -> None:
    try:
        report["operations"] = ordered_operations(results, ops.OP_IDS)
        common.write_report(out_dir, report)
    except Exception:
        pass


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="BandScope 2.0 parity measurement harness")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--tree", type=Path, default=DEFAULT_TREE, help="repo root providing the bandscope package")
    parser.add_argument("--data", type=Path, default=None, help="npz file to load (default .local/data/WSe2_step.npz)")
    parser.add_argument("--only", type=str, default="", help="comma-separated operation IDs to run")
    parser.add_argument("--samples", type=int, default=100, help="target valid samples per operation")
    parser.add_argument("--op-budget-seconds", type=float, default=120.0, help="soft time budget per operation")
    args = parser.parse_args(argv)

    tree = Path(args.tree).resolve()
    data_path = Path(args.data).resolve() if args.data is not None else (tree / ".local" / "data" / "WSe2_step.npz").resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1) Import bandscope from --tree exactly like diag_3d_view.py.
    os.chdir(str(tree))
    if str(tree) != (sys.path[0] if sys.path else ""):
        sys.path.insert(0, str(tree))

    if not (tree / "bandscope").is_dir():
        log(f"ERROR: {tree} does not contain a bandscope package")
        return 2
    if not data_path.is_file():
        log(f"ERROR: data file not found: {data_path}")
        return 2

    paths = common.prepare_isolation(out_dir, "windows")
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication

    common.setup_qt_isolation(paths, QSettings)
    # 与真实启动链路一致（bootstrap.py:214-220）：先配置高分屏属性，再创建 QApplication。
    # 否则本进程不是 DPI 感知，窗口尺寸与 DPR 与 1.x 侧不可比。
    from bandscope.kernel.bootstrap import configure_qt_high_dpi, configure_qt_plugin_path

    configure_qt_high_dpi()
    configure_qt_plugin_path()
    app = QApplication.instance() or QApplication(sys.argv[:1])
    platform_name = str(app.platformName())
    log(f"qt platform={platform_name} tree={tree} data={data_path} out={out_dir}")

    report = common.report_skeleton(VERSION, describe_commit(tree))
    results: dict = {}
    ctx = None
    runtime = None
    window = None
    startup = None
    ops = None

    try:
        # Import our ops module only after QApplication + isolation exist (it imports PyQt5).
        import v2_ops as ops  # type: ignore

        startup = ops.StartupTimer()
        if startup.process_start_source.startswith("module import"):
            startup.t_proc = MODULE_LOAD_MS
        log(f"process start source: {startup.process_start_source}")

        # 2) Boot micro-kernel and create/show the native main window.
        from bandscope.contracts.services import CORE_SHELL
        from bandscope.kernel.lifecycle import KernelRuntime

        runtime = KernelRuntime(data_root=paths["data_root"])
        receipt = runtime.boot()
        boot_ok = bool(getattr(receipt, "ok", False))
        activated = list(getattr(receipt, "activated", ()) or ())
        log(f"boot ok={boot_ok} healthy={getattr(receipt, 'healthy', None)} safe_mode={getattr(receipt, 'safe_mode', None)} activated={len(activated)}")
        # 隔离环境无网络：2.0 启动 5 秒后的自动更新检查同样会失败并弹出模态框
        # （builtin/updates/controller.py 的 _on_check_failed），会卡住测量脚本自己的等待循环。
        # 把最近检查时间写成当前时刻，使自动检查不到期；手动检查路径不受影响。
        try:
            from datetime import datetime as _dt, timezone as _tz

            from bandscope.builtin.updates.service import LAST_CHECK_SETTING

            updates_plugin = runtime.active_instance("builtin.updates").plugin
            store = getattr(updates_plugin.service, "_settings", None)
            if store is None:
                raise RuntimeError("update service has no settings store")
            store.setValue(
                LAST_CHECK_SETTING,
                _dt.now(_tz.utc).isoformat().replace("+00:00", "Z"),
            )
            log("auto update check disabled in isolated profile (last_check seeded)")
        except Exception as exc:  # noqa: BLE001
            report["errors"].append("could not seed updates/last_check_utc: %r" % (exc,))
        if not boot_ok:
            report["errors"].append(
                "kernel boot not ok: ok=%s healthy=%s safe_mode=%s activated=%d" % (
                    boot_ok, getattr(receipt, "healthy", None), getattr(receipt, "safe_mode", None), len(activated)
                )
            )
        if platform_name != "windows":
            report["errors"].append(f"Qt platform is {platform_name!r}, expected 'windows' (native window)")

        shell = runtime.services.lookup(CORE_SHELL)
        if shell is None:
            raise RuntimeError("core.shell service unavailable after boot")
        window = shell._ensure_window_raw()
        if window is None:
            raise RuntimeError("shell._ensure_window_raw() returned None")
        startup.attach_window(window)
        common.start_modal_watchdog(app, log)
        window.showMaximized()
        window.raise_()
        window.activateWindow()
        startup.wait_visible_and_paint(app, window, timeout_s=30.0)
        log(
            "startup: visible=%s first_paint=%s launch_ms=%s paint_ms=%s"
            % (
                startup.t_visible is not None,
                startup.t_first_paint is not None,
                None if startup.t_visible is None else round(startup.t_visible - startup.t_proc, 2),
                None if (startup.t_first_paint is None or startup.t_visible is None) else round(startup.t_first_paint - startup.t_visible, 2),
            )
        )
        foreground_ok = common.ensure_foreground(window)
        log(f"foreground window: {foreground_ok}")
        if not foreground_ok:
            report["errors"].append(
                "measured window is not the Windows foreground window; timings are invalid"
            )

        # 3) Context, environment, operations.
        ctx = ops.HarnessContext(
            app=app,
            window=window,
            runtime=runtime,
            out_dir=out_dir,
            data_path=data_path,
            tree=tree,
            report=report,
            target_samples=args.samples,
            op_budget_s=args.op_budget_seconds,
        )

        data_shape = ops.npz_sample_shape(data_path)
        theme_name = ""
        try:
            from bandscope.ui import theme as _theme

            theme_name = str(_theme.current_theme() or "")
        except Exception:
            theme_name = ""
        if not theme_name:
            try:
                getter = getattr(shell, "current_theme", None)
                if callable(getter):
                    theme_name = str(getter() or "")
            except Exception:
                theme_name = ""
        report["environment"] = common.environment_block(
            app, window, data_path, data_shape,
            extra={
                "theme": theme_name,
                "auto_update_check": "disabled in isolated profile (updates/last_check_utc seeded)",
            },
        )
        ops.pump_events(app, 0.5)

        only = [item.strip() for item in str(args.only or "").split(",") if item.strip()]
        if only:
            unknown = [item for item in only if item not in ops.OP_IDS]
            if unknown:
                report["errors"].append("unknown --only operation ids ignored: " + ", ".join(unknown))
            selected = {item for item in only if item in ops.OP_IDS}
        else:
            selected = set(ops.OP_IDS)

        if "startup_first_frame" in selected:
            results["startup_first_frame"] = ops.op_startup_first_frame(ctx, startup)
            write_partial(out_dir, report, results, ops)

        for op_id in ops.EXECUTION_ORDER:
            if op_id not in selected:
                continue
            log(f"op {op_id} ...")
            if not common.is_foreground(window):
                regained = common.ensure_foreground(window, 3.0)
                ctx.warn(f"window lost foreground before {op_id}; regained={regained}")
            started = time.time()
            try:
                entry = ops.run_operation(ctx, op_id)
            except Exception:  # noqa: BLE001
                tb = traceback.format_exc()
                ctx.warn(f"harness exception in {op_id}:\n" + tb)
                entry = common.operation_entry(
                    op_id,
                    ops.OP_TITLES.get(op_id, op_id),
                    notes="harness exception; see errors",
                    skipped=True,
                    reason="harness exception: " + tb.splitlines()[-1][:240],
                )
            results[op_id] = entry
            log(
                f"op {op_id} done in {time.time() - started:.2f}s: skipped={entry.get('skipped')} "
                f"samples={entry.get('samples')} missing={(entry.get('feedback_ms') or {}).get('missing_feedback')}"
            )
            write_partial(out_dir, report, results, ops)

        # Final window evidence.
        report["environment"]["foreground_at_end"] = bool(common.is_foreground(window))
        ctx.capture_window_pair("final")
        report["operations"] = ordered_operations(results, ops.OP_IDS)
        report_path = common.write_report(out_dir, report)
        log(f"report written: {report_path}")
    except Exception:  # noqa: BLE001
        tb = traceback.format_exc()
        report["errors"].append(tb)
        log("FATAL " + tb[-1500:])
        try:
            common.write_report(out_dir, report)
        except Exception:
            pass
        return 1
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        try:
            if window is not None:
                window.close()
                app.processEvents()
                time.sleep(0.15)
                app.processEvents()
        except Exception:
            pass
        if runtime is not None:
            try:
                runtime.shutdown()
                app.processEvents()
                time.sleep(0.1)
            except Exception:
                pass
        try:
            if ops is not None:
                report["operations"] = ordered_operations(results, ops.OP_IDS)
            common.write_report(out_dir, report)
        except Exception:
            pass
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
