# -*- coding: utf-8 -*-
"""WSe2 real-data numerical and native-window acceptance for BandScope 2.0.

Modes:
  numeric  - offscreen runtime + public data service/processing numeric parity
             against independent numpy/scipy references on the real dataset.
  native   - QT_QPA_PLATFORM=windows real window: load WSe2 through the shell
             command, render frame 12 and time-interval sum pages with the native
             VTK backend, save screenshots for maintainer visual review.

The script never writes to the user's real settings/registry: it isolates
LOCALAPPDATA/APPDATA/TEMP/QSettings into a fresh directory under --out-dir.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
DEFAULT_DATA = REPO_ROOT / ".local" / "data" / "WSe2_step.npz"
EXPECTED_SHAPE = (150, 150, 200, 25)


def prepare_isolation(out_dir: Path, platform_name: str) -> Dict[str, Path]:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = out_dir / "isolated" / stamp
    paths = {
        "root": root,
        "data_root": root / "data_root",
        "localappdata": root / "localappdata",
        "appdata": root / "appdata",
        "temp": root / "temp",
        "agent": root / "agent",
        "personal": root / "personal",
        "projects": root / "projects",
        "extensions": root / "extensions",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    os.environ["QT_QPA_PLATFORM"] = platform_name
    os.environ["MPLBACKEND"] = "Agg"
    os.environ["LOCALAPPDATA"] = str(paths["localappdata"])
    os.environ["APPDATA"] = str(paths["appdata"])
    os.environ["TEMP"] = str(paths["temp"])
    os.environ["TMP"] = str(paths["temp"])
    os.environ["BANDSCOPE_AGENT_HOME"] = str(paths["agent"])
    os.environ["BANDSCOPE_PERSONAL_ROOT"] = str(paths["personal"])
    os.environ["BANDSCOPE_PROJECT_ROOT"] = str(paths["projects"])
    os.environ["BANDSCOPE_EXTENSION_ROOT"] = str(paths["extensions"])
    os.environ["HTTP_PROXY"] = "http://127.0.0.1:9"
    os.environ["HTTPS_PROXY"] = "http://127.0.0.1:9"
    return paths


def setup_qt_isolation(paths: Dict[str, Path], QSettings) -> None:
    QSettings.setDefaultFormat(QSettings.IniFormat)
    settings_dir = paths["appdata"] / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    for scope in (QSettings.UserScope, QSettings.SystemScope):
        QSettings.setPath(QSettings.IniFormat, scope, str(settings_dir))
    original_init = QSettings.__init__

    def patched(self, *args, **kwargs):
        if len(args) == 2 and all(isinstance(arg, str) for arg in args):
            args = (QSettings.IniFormat, QSettings.UserScope) + args
        original_init(self, *args, **kwargs)

    QSettings.__init__ = patched


def pump(app, seconds: float, step: float = 0.05) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        app.processEvents()
        time.sleep(step)


def write_report(out_dir: Path, name: str, report: Dict[str, Any]) -> Path:
    path = out_dir / name
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def load_reference(data_path: Path) -> Dict[str, Any]:
    import numpy as np

    with np.load(str(data_path), allow_pickle=False) as archive:
        keys = list(archive.files)
        sample = np.asarray(archive["sample"])
        time_axis = np.asarray(archive["time"], dtype=np.float64)
        kx = np.asarray(archive["kx"], dtype=np.float64)
        ky = np.asarray(archive["ky"], dtype=np.float64)
        axis_order = [str(item) for item in np.asarray(archive["axis_order"]).reshape(-1).tolist()]
        mapping_version = str(np.asarray(archive["axis_mapping_version"]).reshape(-1)[0])
    return {
        "keys": keys,
        "sample": sample,
        "time": time_axis,
        "kx": kx,
        "ky": ky,
        "axis_order": axis_order,
        "axis_mapping_version": mapping_version,
    }


def max_abs_diff(a, b):
    import numpy as np

    left = np.asarray(a)
    right = np.asarray(b)
    if left.shape != right.shape:
        return None
    return float(np.max(np.abs(left.astype(np.float64) - right.astype(np.float64))))


def run_numeric(args) -> int:
    import numpy as np
    from scipy.ndimage import gaussian_filter

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = args.data.resolve()
    checks: List[Dict[str, Any]] = []
    report: Dict[str, Any] = {
        "mode": "numeric",
        "data_path": str(data_path),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }

    def check(name: str, passed: bool, detail: Any = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})
        suffix = f" -- {detail}" if detail and not passed else ""
        print(f"[{'PASS' if passed else 'FAIL'}] {name}{suffix}", flush=True)

    if not data_path.is_file():
        print(f"data file not found: {data_path}")
        return 2

    paths = prepare_isolation(out_dir, "offscreen")
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication

    setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])

    from bandscope.contracts.data import DataKind
    from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
    from bandscope.kernel.lifecycle import KernelRuntime

    runtime = None
    try:
        started = time.time()
        ref = load_reference(data_path)
        sample = ref["sample"]
        report["reference_load_seconds"] = round(time.time() - started, 2)
        report["npz"] = {
            "keys": ref["keys"],
            "shape": list(sample.shape),
            "dtype": str(sample.dtype),
            "min": float(np.min(sample)),
            "max": float(np.max(sample)),
            "time": ref["time"].tolist(),
            "kx_range": [float(ref["kx"].min()), float(ref["kx"].max())],
            "ky_range": [float(ref["ky"].min()), float(ref["ky"].max())],
            "axis_order": ref["axis_order"],
            "axis_mapping_version": ref["axis_mapping_version"],
        }
        check(
            "真实数据文件结构：sample 150x150x200x25 float32 + kx/ky/time",
            sample.shape == EXPECTED_SHAPE
            and sample.dtype == np.float32
            and ref["kx"].shape == (150,)
            and ref["ky"].shape == (150,)
            and ref["time"].shape == (25,)
            and ref["axis_order"] == ["X", "Y", "E", "T"],
            report["npz"],
        )

        runtime = KernelRuntime(data_root=paths["data_root"])
        receipt = runtime.boot()
        check(
            "离屏内核启动 ok/healthy/safe_mode=false/15 随附插件激活",
            bool(receipt.ok and receipt.healthy and not receipt.safe_mode)
            and len(receipt.activated) == 15,
            receipt.to_dict(),
        )
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        check(
            "核心服务 shell/workspace/data/canvas 可用",
            all(item is not None for item in (shell, workspace, data, canvas)),
        )

        started = time.time()
        loaded = data.load_source(str(data_path), display_name="WSe₂ 真实数据")
        report["load_source_seconds"] = round(time.time() - started, 2)
        check("core.data.load_source 加载 WSe₂ 真实数据成功", bool(loaded.ok), loaded.to_dict())
        source_id = loaded.source_id
        report["source_id"] = source_id

        axes = tuple(data.list_axes(source_id))
        by_role = {str(getattr(axis, "role", "")).upper(): axis for axis in axes}
        report["axes"] = [
            {
                "role": str(axis.role),
                "label": str(axis.label),
                "unit": str(axis.unit),
                "size": int(axis.values.size),
                "is_monotonic": bool(axis.is_monotonic),
                "is_uniform": bool(axis.is_uniform),
            }
            for axis in axes
        ]
        x_axis = by_role.get("X")
        y_axis = by_role.get("Y")
        e_axis = by_role.get("E")
        index_axis = np.arange(EXPECTED_SHAPE[2], dtype=np.float64)
        check(
            "X/Y 为物理轴（与 kx/ky 完全一致），E 为索引坐标 0..199 且不虚构单位",
            x_axis is not None
            and y_axis is not None
            and e_axis is not None
            and np.array_equal(np.asarray(x_axis.values, dtype=np.float64), ref["kx"])
            and np.array_equal(np.asarray(y_axis.values, dtype=np.float64), ref["ky"])
            and np.array_equal(np.asarray(e_axis.values, dtype=np.float64), index_axis)
            and str(e_axis.unit) == "",
            report["axes"],
        )

        scan = data.scan_axis(source_id)
        report["scan"] = None if scan is None else {
            "scan_type": str(scan.scan_type),
            "label": str(scan.label),
            "unit": str(scan.unit),
            "frame_count": int(scan.frame_count),
            "values_head_tail": [float(scan.values[0]), float(scan.values[-1])],
        }
        check(
            "扫描轴 time 25 帧、缺省单位 fs、值与文件响应 time 完全一致",
            scan is not None
            and str(scan.scan_type) == "time"
            and str(scan.unit) == "fs"
            and int(scan.frame_count) == 25
            and np.array_equal(np.asarray(scan.values, dtype=np.float64), ref["time"]),
            report["scan"],
        )

        raw_snap = data.capture_view_data(scope="source_raw")
        check(
            "source_raw 只读 4D 原始体与 NPZ sample 逐元素完全一致",
            raw_snap.kind is DataKind.VOLUME_4D
            and tuple(raw_snap.array.shape) == EXPECTED_SHAPE
            and bool(raw_snap.is_read_only)
            and np.array_equal(np.asarray(raw_snap.array), sample),
            {
                "kind": str(raw_snap.kind),
                "shape": list(raw_snap.array.shape),
                "read_only": bool(raw_snap.is_read_only),
            },
        )

        blocks = list(raw_snap.blocks("E", size=50))
        block_summary = [
            {"axis": b.axis, "start": int(b.start), "stop": int(b.stop), "shape": list(b.array.shape)}
            for b in blocks
        ]
        rebuilt = np.concatenate([np.asarray(b.array) for b in blocks], axis=2) if blocks else None
        check(
            "source_raw 分块读取：E 轴 4 块、每块保留全 T=25、拼接与原始体一致且只读",
            len(blocks) == 4
            and all(
                b.axis == "E" and int(b.array.shape[3]) == 25 and not b.array.flags.writeable
                for b in blocks
            )
            and rebuilt is not None
            and rebuilt.shape == sample.shape
            and np.array_equal(rebuilt, sample),
            block_summary,
        )
        t_rejected = False
        t_error = ""
        try:
            raw_snap.blocks("T", size=10)
        except Exception as exc:  # noqa: BLE001
            t_rejected = True
            t_error = f"{type(exc).__name__}: {getattr(exc, 'code', '')}"
        check("分块严格拒绝沿扫描轴 T 切分", t_rejected, t_error)
        del rebuilt
        del blocks

        def make_page(params, title, *, open_view=True):
            created = workspace.create_page(
                "builtin:home",
                source_id=source_id,
                params=params,
                title=title,
                open_view=open_view,
                activate=open_view,
            )
            if not created.ok:
                raise RuntimeError(f"create_page failed: {created.code} {created.message}")
            return created

        ref12 = sample[:, :, :, 12]
        page12 = make_page({"frame_index": 12}, "WSe₂ 帧 12 (t=400 fs)")
        snap12 = data.capture_view_data(page_id=page12.page_id, scope="displayed_current")
        diff12 = max_abs_diff(snap12.array, ref12)
        check(
            "displayed_current 单帧 index=12 与原始切片逐元素一致且只读",
            snap12.kind is DataKind.VOLUME_3D
            and tuple(snap12.array.shape) == (150, 150, 200)
            and bool(snap12.is_read_only)
            and diff12 == 0.0
            and snap12.metadata.get("aggregation") == "single_frame"
            and int(snap12.frame_index) == 12,
            {
                "max_abs_diff": diff12,
                "aggregation": snap12.metadata.get("aggregation"),
                "frame_index": snap12.frame_index,
            },
        )
        snap12_raw = data.capture_view_data(page_id=page12.page_id, scope="page_raw")
        check(
            "page_raw 口径与单帧数值一致并显式标记剥离显示映射",
            max_abs_diff(snap12_raw.array, ref12) == 0.0
            and snap12_raw.metadata.get("display_mapping_stripped") is True,
            {"metadata": dict(snap12_raw.metadata)},
        )

        deadline = time.time() + 60.0
        view_snap = None
        while time.time() < deadline:
            app.processEvents()
            view_snap = canvas.capture_view_snapshot(page12.view_id)
            if view_snap is not None:
                break
            time.sleep(0.1)
        attached = getattr(canvas, "_views", {}).get(page12.view_id)
        render_error = getattr(attached, "render_error", None) if attached is not None else None
        check(
            "离屏画布视图渲染快照存在、无 render_error 且数值等于帧 12",
            view_snap is not None
            and not render_error
            and tuple(view_snap.array.shape) == (150, 150, 200)
            and max_abs_diff(view_snap.array, ref12) == 0.0,
            {"render_error": None if render_error is None else str(render_error), "snapshot_present": view_snap is not None},
        )

        ref_sum = np.sum(sample[..., 0:5], axis=3, dtype=np.float32)
        page_sum = make_page({"time_range": [0, 4]}, "时间区间 [-300, 0] fs")
        snap_sum = data.capture_view_data(page_id=page_sum.page_id, scope="displayed_current")
        diff_sum = max_abs_diff(snap_sum.array, ref_sum)
        check(
            "时间区间求和 [0..4]（-300..0 fs）与独立 float32 求和逐元素一致",
            snap_sum.metadata.get("aggregation") == "time_interval_sum"
            and list(snap_sum.metadata.get("time_range") or []) == [0, 4]
            and tuple(snap_sum.time_interval or ()) == (-300.0, 0.0)
            and tuple(snap_sum.array.shape) == (150, 150, 200)
            and bool(snap_sum.is_read_only)
            and diff_sum == 0.0,
            {
                "max_abs_diff": diff_sum,
                "aggregation": snap_sum.metadata.get("aggregation"),
                "time_range": snap_sum.metadata.get("time_range"),
                "time_interval": list(snap_sum.time_interval or ()),
            },
        )

        ref_full = np.sum(sample, axis=3, dtype=np.float32)
        page_full = make_page({"time_range": [0, 24]}, "全时间求和 [-300, 1000] fs")
        snap_full = data.capture_view_data(page_id=page_full.page_id, scope="displayed_current")
        diff_full = max_abs_diff(snap_full.array, ref_full)
        check(
            "全时间区间求和 [0..24] 与独立求和一致，且与单帧/子区间可区分",
            snap_full.metadata.get("aggregation") == "time_interval_sum"
            and list(snap_full.metadata.get("time_range") or []) == [0, 24]
            and diff_full == 0.0
            and not np.array_equal(np.asarray(snap_full.array), ref12)
            and not np.array_equal(np.asarray(snap_full.array), ref_sum),
            {"max_abs_diff": diff_full},
        )
        report["numeric_summaries"] = {
            "frame12_minmax": [float(ref12.min()), float(ref12.max())],
            "sum_0_4_minmax": [float(ref_sum.min()), float(ref_sum.max())],
            "sum_full_minmax": [float(ref_full.min()), float(ref_full.max())],
            "sum_full_total": float(np.sum(ref_full, dtype=np.float64)),
        }

        ref_slice = sample[:, :, 97, 12]
        page_slice = make_page(
            {"frame_index": 12, "slice_info": {"axis": "E", "index": 97}},
            "E=97 切片（帧 12）",
            open_view=False,
        )
        snap_slice = data.capture_view_data(page_id=page_slice.page_id, scope="displayed_current")
        diff_slice = max_abs_diff(snap_slice.array, ref_slice)
        check(
            "E 索引 97（帧 12）切片：2D 形状 150x150 与独立切片逐元素一致",
            snap_slice.kind is DataKind.MAP_2D
            and tuple(snap_slice.array.shape) == (150, 150)
            and bool(snap_slice.is_read_only)
            and diff_slice == 0.0
            and [str(axis.role) for axis in snap_slice.axes] == ["X", "Y"],
            {
                "kind": str(snap_slice.kind),
                "shape": list(snap_slice.array.shape),
                "max_abs_diff": diff_slice,
                "axes": [str(axis.role) for axis in snap_slice.axes],
            },
        )

        from bandscope.processing.denoise_engines import DenoiseEngines
        from bandscope.processing.edc import integrate_edc

        frame12 = np.asarray(sample[:, :, :, 12])
        x0, x1, y0, y1 = 60, 90, 70, 100
        curve = integrate_edc(frame12, np.arange(200, dtype=np.float64), (x0, x1, y0, y1, 0, 199))
        ref_edc = frame12[x0 : x1 + 1, y0 : y1 + 1, :].sum(axis=(0, 1), dtype=np.float64)
        edc_diff = None if curve is None else float(np.max(np.abs(np.asarray(curve.intensity) - ref_edc)))
        check(
            "EDC ROI (X 60..90, Y 70..100, 帧12) 与独立 numpy float64 求和一致",
            curve is not None
            and curve.intensity.shape == (200,)
            and edc_diff is not None
            and edc_diff <= 1e-6
            and np.array_equal(np.asarray(curve.energy), np.arange(200, dtype=np.float64)),
            {"max_abs_diff": edc_diff, "total_intensity": float(np.sum(ref_edc, dtype=np.float64))},
        )
        filtered = DenoiseEngines.gaussian_filter_3d(
            frame12, sigma_kx=1.0, sigma_ky=1.0, sigma_e=0.5
        )
        ref_filtered = gaussian_filter(
            frame12, sigma=(1.0, 1.0, 0.5), mode="reflect"
        ).astype(np.float32)
        filter_diff = max_abs_diff(filtered, ref_filtered)
        check(
            "高斯去噪 3D (1.0,1.0,0.5) 与独立 scipy.ndimage.gaussian_filter 参考一致",
            tuple(filtered.shape) == frame12.shape
            and filtered.dtype == np.float32
            and filter_diff == 0.0,
            {"max_abs_diff": filter_diff},
        )
        report["analysis"] = {
            "edc_roi": [x0, x1, y0, y1, 0, 199],
            "edc_max_abs_diff": edc_diff,
            "gaussian_max_abs_diff": filter_diff,
        }
        report["page_ids"] = {
            "frame12": page12.page_id,
            "time_sum_0_4": page_sum.page_id,
            "time_sum_full": page_full.page_id,
            "e_slice_97": page_slice.page_id,
        }
        report["render_error"] = None if render_error is None else str(render_error)
    except Exception:
        error_text = traceback.format_exc()
        report["error"] = error_text
        check("数值验收脚本执行未抛异常", False, error_text[-400:])
    finally:
        if runtime is not None:
            try:
                runtime.shutdown()
            except Exception:
                pass
            pump(app, 0.3)

    passed = all(item["passed"] for item in checks)
    report.update(
        {
            "checks": checks,
            "passed": passed,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "out_dir": str(out_dir),
        }
    )
    write_report(out_dir, "report.json", report)
    print("RESULT:", "PASS" if passed else "FAIL")
    return 0 if passed else 1


def run_native(args) -> int:
    import numpy as np

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    data_path = args.data.resolve()
    checks: List[Dict[str, Any]] = []
    report: Dict[str, Any] = {
        "mode": "native",
        "data_path": str(data_path),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "screenshots": {},
    }

    def check(name: str, passed: bool, detail: Any = "") -> None:
        checks.append({"name": name, "passed": bool(passed), "detail": detail})
        suffix = f" -- {detail}" if detail and not passed else ""
        print(f"[{'PASS' if passed else 'FAIL'}] {name}{suffix}", flush=True)

    if not data_path.is_file():
        print(f"data file not found: {data_path}")
        return 2

    paths = prepare_isolation(out_dir, "windows")
    from PyQt5.QtCore import QSettings
    from PyQt5.QtWidgets import QApplication

    setup_qt_isolation(paths, QSettings)
    app = QApplication.instance() or QApplication(sys.argv[:1])
    report["qt_platform"] = app.platformName()
    check("Qt 平台为 windows（原生窗口，非 offscreen）", app.platformName() == "windows", app.platformName())

    from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
    from bandscope.kernel.lifecycle import KernelRuntime

    runtime = None
    window = None
    try:
        ref = load_reference(data_path)
        sample = ref["sample"]

        runtime = KernelRuntime(data_root=paths["data_root"])
        receipt = runtime.boot()
        check(
            "原生窗口模式内核启动 ok/healthy/safe_mode=false/15 插件",
            bool(receipt.ok and receipt.healthy and not receipt.safe_mode)
            and len(receipt.activated) == 15,
            receipt.to_dict(),
        )
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)

        window = shell._ensure_window_raw()
        if window is None:
            raise RuntimeError("shell window not created")
        window.showMaximized()
        pump(app, 2.0)
        report["window"] = {
            "title": str(window.windowTitle()),
            "visible": bool(window.isVisible()),
            "width": int(window.width()),
            "height": int(window.height()),
            "winId": int(window.winId()),
        }
        check(
            "真实主窗口可见、标题 BandScope、尺寸合理",
            window.isVisible()
            and window.windowTitle() == "BandScope"
            and window.width() >= 600
            and window.height() >= 400,
            report["window"],
        )

        started = time.time()
        command = shell.execute_command(
            "builtin.data.load_source", path=str(data_path), display_name="WSe₂ 真实数据"
        )
        load_seconds = round(time.time() - started, 2)
        command_ok = bool(getattr(command, "ok", False))
        result_obj = getattr(command, "result", None)
        source_id = getattr(result_obj, "source_id", None) if result_obj is not None else None
        result_dict = result_obj.to_dict() if hasattr(result_obj, "to_dict") else str(result_obj)
        check(
            "外壳 load_source 命令经真实窗口加载 WSe₂ 成功",
            command_ok and result_obj is not None and bool(result_obj.ok) and bool(source_id),
            {"ok": command_ok, "result": result_dict, "seconds": load_seconds},
        )
        report["load_source_seconds"] = load_seconds
        report["source_id"] = source_id
        if not (command_ok and source_id):
            raise RuntimeError("load_source failed in native mode")

        def surface_for(view_id):
            attached = getattr(canvas, "_views", {}).get(view_id)
            if attached is None:
                return None, None
            surface = getattr(attached, "surface", None)
            if surface is None:
                surface = getattr(getattr(attached, "controller", None), "surface", None)
            return attached, surface

        def save_screenshots(tag, view_id):
            entries = {}
            try:
                path = out_dir / f"{tag}_window_widget.png"
                pix = window.grab()
                if pix is not None and not pix.isNull():
                    ok = pix.save(str(path))
                    entries["window_widget"] = {
                        "path": str(path),
                        "ok": bool(ok),
                        "bytes": path.stat().st_size if path.is_file() else 0,
                    }
            except Exception as exc:  # noqa: BLE001
                entries["window_widget_error"] = f"{type(exc).__name__}: {exc}"
            try:
                screen = window.screen()
                if screen is not None:
                    path = out_dir / f"{tag}_window_native.png"
                    pix = screen.grabWindow(int(window.winId()))
                    if pix is not None and not pix.isNull():
                        ok = pix.save(str(path))
                        entries["window_native"] = {
                            "path": str(path),
                            "ok": bool(ok),
                            "bytes": path.stat().st_size if path.is_file() else 0,
                        }
                    else:
                        entries["window_native_error"] = "null pixmap"
            except Exception as exc:  # noqa: BLE001
                entries["window_native_error"] = f"{type(exc).__name__}: {exc}"
            _attached, surface = surface_for(view_id)
            plotter = getattr(surface, "plotter", None) if surface is not None else None
            if plotter is not None:
                try:
                    path = out_dir / f"{tag}_vtk_plotter.png"
                    plotter.screenshot(str(path))
                    entries["vtk_plotter"] = {
                        "path": str(path),
                        "exists": path.is_file(),
                        "bytes": path.stat().st_size if path.is_file() else 0,
                    }
                except Exception as exc:  # noqa: BLE001
                    entries["vtk_plotter_error"] = f"{type(exc).__name__}: {exc}"
            report["screenshots"][tag] = entries
            return entries

        def wait_view_snapshot(view_id, timeout=120.0):
            deadline = time.time() + timeout
            while time.time() < deadline:
                app.processEvents()
                snap = canvas.capture_view_snapshot(view_id)
                if snap is not None:
                    return snap
                attached, _surface = surface_for(view_id)
                err = getattr(attached, "render_error", None) if attached is not None else None
                if err:
                    report["render_error"] = str(err)
                    return None
                time.sleep(0.1)
            return None

        ref12 = sample[:, :, :, 12]
        r1 = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"frame_index": 12},
            title="WSe₂ 帧 12 (t=400 fs)",
            open_view=True,
            activate=True,
        )
        check(
            "创建主页单帧 12 页面并打开视图",
            r1.ok,
            {"code": getattr(r1, "code", ""), "message": getattr(r1, "message", "")},
        )
        if not r1.ok:
            raise RuntimeError(f"create page frame12 failed: {getattr(r1, 'message', '')}")
        snap1 = wait_view_snapshot(r1.view_id)
        attached1, surface1 = surface_for(r1.view_id)
        render_error1 = getattr(attached1, "render_error", None) if attached1 is not None else None
        native_backend = bool(getattr(surface1, "native_backend", False)) if surface1 is not None else False
        report["surface1"] = {
            "type": type(surface1).__name__ if surface1 is not None else None,
            "native_backend": native_backend,
            "has_plotter": getattr(surface1, "plotter", None) is not None if surface1 is not None else False,
            "render_error": None if render_error1 is None else str(render_error1),
        }
        diff1 = None
        if snap1 is not None and tuple(snap1.array.shape) == ref12.shape:
            diff1 = max_abs_diff(snap1.array, ref12)
        check(
            "真实 3D 窗口渲染帧 12：快照与原始帧一致、无 render_error、使用原生 VTK 后端",
            snap1 is not None and render_error1 is None and native_backend and diff1 == 0.0,
            {
                "native_backend": native_backend,
                "render_error": None if render_error1 is None else str(render_error1),
                "max_abs_diff": diff1,
                "snapshot_present": snap1 is not None,
            },
        )
        pump(app, 6.0)
        save_screenshots("frame12", r1.view_id)

        ref_sum = np.sum(sample[..., 0:5], axis=3, dtype=np.float32)
        r2 = workspace.create_page(
            "builtin:home",
            source_id=source_id,
            params={"time_range": [0, 4]},
            title="WSe₂ 时间求和 [-300,0] fs",
            open_view=True,
            activate=True,
        )
        check(
            "创建时间区间求和 [0..4] 页面并打开视图",
            r2.ok,
            {"code": getattr(r2, "code", ""), "message": getattr(r2, "message", "")},
        )
        snap2 = None
        diff2 = None
        if r2.ok:
            snap2 = wait_view_snapshot(r2.view_id)
            if snap2 is not None and tuple(snap2.array.shape) == ref_sum.shape:
                diff2 = max_abs_diff(snap2.array, ref_sum)
        check(
            "真实窗口时间区间求和页面快照与独立 float32 求和一致",
            snap2 is not None and diff2 == 0.0,
            {"max_abs_diff": diff2, "snapshot_present": snap2 is not None},
        )
        pump(app, 4.0)
        save_screenshots("timesum", r2.view_id)

        pages = list(workspace.list_pages())
        views = list(canvas.attached_views())
        report["pages"] = [
            {
                "page_id": getattr(page, "page_id", ""),
                "page_kind": getattr(page, "page_kind", ""),
                "title": getattr(page, "title", ""),
            }
            for page in pages
        ]
        report["views"] = [str(view) for view in views]
        check(
            "WSe₂ 两个页面与两个视图均成功挂载",
            len(pages) >= 2 and len(views) >= 2,
            {"pages": len(pages), "views": len(views)},
        )
        shot_files = []
        for tag_entries in report["screenshots"].values():
            for entry in tag_entries.values():
                if isinstance(entry, dict) and entry.get("path"):
                    path = Path(entry["path"])
                    if path.is_file() and path.stat().st_size > 0:
                        shot_files.append(str(path))
        check(
            "实窗截图留证（窗口截图 / VTK plotter 渲染图）已生成",
            len(shot_files) >= 2,
            {"files": shot_files},
        )
    except Exception:
        error_text = traceback.format_exc()
        report["error"] = error_text
        check("原生窗口验收脚本执行未抛异常", False, error_text[-400:])
    finally:
        try:
            if window is not None:
                window.close()
                pump(app, 1.0)
        except Exception:
            pass
        if runtime is not None:
            try:
                runtime.shutdown()
            except Exception:
                pass
            pump(app, 0.5)

    passed = all(item["passed"] for item in checks)
    report.update(
        {
            "checks": checks,
            "passed": passed,
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "out_dir": str(out_dir),
        }
    )
    write_report(out_dir, "report.json", report)
    print("RESULT:", "PASS" if passed else "FAIL")
    return 0 if passed else 1


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("numeric", "native"))
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA)
    parser.add_argument("--out-dir", type=Path, default=None)
    args = parser.parse_args(argv)
    if args.out_dir is None:
        args.out_dir = REPO_ROOT / ".local" / "outputs" / "wave6-c" / f"wse2-{args.mode}"
    if args.mode == "numeric":
        return run_numeric(args)
    return run_native(args)


if __name__ == "__main__":
    raise SystemExit(main())
