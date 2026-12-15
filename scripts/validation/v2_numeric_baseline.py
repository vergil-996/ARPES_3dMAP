# -*- coding: utf-8 -*-
"""Gate 0 科学分析合成数值基线。

在固定合成数据上跑当前公开数值分析路径，把结果数组与 SHA-256 摘要写入
``--output-dir``（默认 ``.local/outputs/v2-baseline/``，不提交），供 Wave 3 与
Wave 6 做数值等价核对。

用法（仓库根目录）：

    .\\.venv\\Scripts\\python.exe scripts/validation/v2_numeric_baseline.py
    .\\.venv\\Scripts\\python.exe scripts/validation/v2_numeric_baseline.py --compare .local/outputs/v2-baseline

``--compare`` 读取一份既有基线，逐项比较数组形状、dtype 与最大绝对偏差；
超出容差时退出码为 1。基线只使用 Wave 5 之后仍然存在的纯库入口
（``bandscope.processing`` / ``bandscope.core``），不依赖 ``refactored_app.py``。

摘要口径：``shape + dtype + SHA256(C 连续字节)``。含 uuid 的元数据不进摘要。

口径说明：``fixture.raw4`` / ``fixture.raw3`` 是输入自摘要，``axis_integral.sum`` 由本脚本按
``np.sum(..., dtype=np.float32)`` 直接计算（与应用内整页求和分支同式），这三项不是生产入口的
输出，只用于固定输入与对照公式；其余 23 项全部来自 ``bandscope.processing`` / ``bandscope.core``
的公开数值入口。``--compare`` 会校验存储数组与清单摘要一致、逐项比较 ``meta``、并报告基线里
未登记的多余数组。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

NX, NY, NE, NT = 6, 7, 8, 3
FIXTURE_NAME = "raw4-6x7x8x3-float32"


def build_fixture() -> Dict[str, Any]:
    """固定合成四维数据：解析构造、无随机数、能量轴降序。"""
    X = np.linspace(-1.0, 1.0, NX, dtype=np.float64)
    Y = np.linspace(-2.0, 2.0, NY, dtype=np.float64)
    E = np.linspace(1.0, -1.0, NE, dtype=np.float64)
    T = np.array([-5.0, 0.0, 3.0], dtype=np.float64)
    coords = {"X": X, "Y": Y, "E": E, "delay": T}

    xx = X[:, None, None]
    yy = Y[None, :, None]
    ee = E[None, None, :]
    base = 10.0 + 5.0 * np.exp(
        -(((xx - 0.2) ** 2) / 0.15 + ((yy + 0.4) ** 2) / 0.4 + ((ee - 0.1) ** 2) / 0.2)
    )
    raw4 = (base[..., None] * (1.0 + 0.25 * np.arange(NT)[None, None, None, :])).astype(np.float32)
    raw3 = np.sum(raw4[..., 0:2], axis=3, dtype=np.float32)
    return {"X": X, "Y": Y, "E": E, "T": T, "coords": coords, "raw4": raw4, "raw3": raw3}


def digest(array: np.ndarray) -> str:
    contiguous = np.ascontiguousarray(array)
    return hashlib.sha256(contiguous.tobytes()).hexdigest()


class Collector:
    """收集命名数组与标量元数据。"""

    def __init__(self) -> None:
        self.arrays: Dict[str, np.ndarray] = {}
        self.meta: Dict[str, Any] = {}

    def add(self, name: str, array: Any, **meta: Any) -> None:
        values = np.asarray(array)
        self.arrays[name] = values
        self.meta[name] = dict(meta)

    def note(self, name: str, **meta: Any) -> None:
        self.meta.setdefault(name, {}).update(meta)


def _case_edc(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.processing.edc import integrate_edc

    curve = integrate_edc(fx["raw3"], fx["E"], (1, 3, 1, 4, 0, 7))
    out.add("edc.energy", curve.energy, index_bounds=list(curve.index_bounds))
    out.add("edc.intensity", curve.intensity, index_bounds=list(curve.index_bounds))


def _case_dos(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.processing.scientific_analysis import Snapshot, measure

    source = Snapshot(fx["raw4"], fx["coords"], (0, 1), True)
    energy_dos = measure(
        source,
        {
            "operation": "profile",
            "axis": "E",
            "ranges": {"X": [0, NX - 1], "Y": [0, NY - 1]},
            "units": "index",
        },
    )
    out.add("energy_dos.values", energy_dos.values, frames=[0, 1], ranges={"X": [0, NX - 1], "Y": [0, NY - 1]})
    out.add("energy_dos.coordinates", energy_dos.coordinates, frames=[0, 1])

    scan_source = Snapshot(fx["raw4"], fx["coords"], (0, 0), True)
    slice_dos = measure(
        scan_source,
        {
            "operation": "scan",
            "roi_axes": ["X", "Y"],
            "boxes": [[1, 3, 1, 4]],
            "ranges": {"E": [0, NE - 1]},
            "units": "index",
        },
    )
    out.add("slice_dos.values", slice_dos.values, frames=[0, 0], boxes=[[1, 3, 1, 4]], ranges={"E": [0, NE - 1]})
    out.add("slice_dos.coordinates", slice_dos.coordinates, frames=[0, 0])
    counts = getattr(slice_dos, "counts", None)
    if counts is not None:
        out.add("slice_dos.counts", counts, frames=[0, 0])


def _case_second_derivative(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.processing.compute_backends import CpuComputeBackend

    result = CpuComputeBackend.second_derivative(fx["raw3"], axis=2, coordinates=fx["E"], threshold=0.1)
    out.add("second_derivative", result, axis=2, threshold=0.1)


def _case_path_slice(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.core.path_slice import PathNode, PathSegmentStyle, PathSliceModel
    from bandscope.processing.path_slice import MomentumCalibration, PathSliceSampler

    calibration = MomentumCalibration.create(
        fx["X"], fx["Y"], x_source="file", y_source="file", x_unit="Å⁻¹", y_unit="Å⁻¹"
    )
    model = PathSliceModel(
        [PathNode(0.0, 1.0, "P1"), PathNode(3.0, 4.0, "P2"), PathNode(5.0, 1.0, "P3")],
        [PathSegmentStyle(thickness=0.5), PathSegmentStyle(thickness=1.0)],
    )
    sample = PathSliceSampler().sample(fx["raw3"], fx["E"], model, calibration, source_key="fixed")
    out.add("path_slice.k", sample.k, nodes=3, thickness=[0.5, 1.0])
    out.add("path_slice.intensity", sample.intensity, nodes=3, thickness=[0.5, 1.0])
    node_k = getattr(sample, "node_k", None)
    if node_k is not None:
        out.add("path_slice.node_k", node_k, nodes=3)


def _case_calibration(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.processing.energy_calibration import calibrate_energy_axis
    from bandscope.processing.momentum_calibration import calibrate_momentum_axes

    momentum = calibrate_momentum_axes(
        fx["X"], fx["Y"], (1.0, 1.0), (4.0, 5.0), 2.0, unit="Å⁻¹", zero_point=(2.0, 3.0)
    )
    out.add("momentum_calibration.x", momentum.x, point_a=[1.0, 1.0], point_b=[4.0, 5.0], target=2.0)
    out.add("momentum_calibration.y", momentum.y, zero_point=[2.0, 3.0])

    energy = calibrate_energy_axis(fx["E"], 1, 6, 0.1, unit="eV", zero_index=4)
    out.add("energy_calibration.energy", energy.energy, reference_index=1, second_index=6, target=0.1)


def _case_crop(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.core.axis_interval import AxisInterval
    from bandscope.core.crop_model import CropSelection, apply_crop_regions, selection_grid_mask

    interval = AxisInterval(float(fx["X"].min()), float(fx["X"].max()), low=-0.2, up=0.55, locked=True, axis_key="X")
    low, high = interval.to_indices(fx["X"])
    out.add("crop.axis_interval_indices", np.array([low, high], dtype=np.int64), low=-0.2, up=0.55)

    selection = CropSelection(
        "3d",
        ("X", "Y", "E"),
        (-0.5, 0.6, -1.0, 1.2, -1.0, 1.0),
        rotation_angle=25.0,
        logical_bounds=(1, 4, 1, 5, 0, NE - 1),
    )
    mask = selection_grid_mask(selection, fx["coords"], fx["raw3"].shape, rotation_angle=0.0)
    out.add("crop.selection_grid_mask", mask, creation_angle=25.0, current_angle=0.0)

    context = {
        "view": "3d",
        "data": fx["raw3"].copy(),
        "coords": fx["coords"],
        "full_shape": fx["raw3"].shape,
        "rotation_angle": 0.0,
    }
    applied = apply_crop_regions(context, [selection.to_dict()], rotation_angle=0.0)
    out.add("crop.applied_data", applied["data"], data_bounds=list(applied["data_bounds"]))
    out.add("crop.applied_bounds", np.array(applied["data_bounds"], dtype=np.int64))

    axis_sum = np.sum(fx["raw3"][low : high + 1], axis=0, dtype=np.float32)
    out.add("axis_integral.sum", axis_sum, x_index_range=[int(low), int(high)])


def _case_local_enhancement(fx: Dict[str, Any], out: Collector) -> None:
    import copy

    from bandscope.core.local_enhancement import DEFAULT_STYLE
    from bandscope.processing.local_enhancement import clear_range_cache, resolve_display

    clear_range_cache()
    context = {
        "view": "2d",
        "data": np.arange(36, dtype=np.float32).reshape(6, 6),
        "coords": {"X": np.arange(6.0), "Y": np.arange(6.0), "E": np.arange(6.0)},
        "slice_info": {"axis": 2, "index": 0},
    }
    state = {
        "regions": [
            {
                "region_id": "1",
                "name": "ROI",
                "view": "2d",
                "axes": ("X", "Y"),
                "bounds": (0.0, 1.0, 0.0, 5.0),
                "enabled": True,
                "style": copy.deepcopy(DEFAULT_STYLE),
                "label": "R1",
            }
        ],
        "background": copy.deepcopy(DEFAULT_STYLE),
        "revision": 1,
        "common": False,
    }
    result = resolve_display(context, state)
    out.add("local_enhancement.color", result["color"], regions=1)
    out.add("local_enhancement.alpha", result["alpha"], regions=1)
    background_range = result.get("background_range")
    if background_range is not None:
        out.add("local_enhancement.background_range", np.asarray(background_range, dtype=np.float64))


def _case_denoise(fx: Dict[str, Any], out: Collector) -> None:
    from bandscope.processing.denoise_engines import DenoiseEngines

    gaussian = DenoiseEngines.gaussian_filter_3d(fx["raw3"], sigma_kx=1.0, sigma_ky=1.0, sigma_e=0.5)
    out.add("denoise.gaussian_3d", gaussian, sigma_kx=1.0, sigma_ky=1.0, sigma_e=0.5)

    methods = [
        {
            "id": "g",
            "label": DenoiseEngines.GAUSSIAN_METHOD_NAME,
            "params": {"sigma_kx": 1.0, "sigma_ky": 1.0, "sigma_e": 0.5},
            "enabled": True,
        }
    ]
    pipeline = DenoiseEngines.apply_pipeline(fx["raw4"], methods, max_workers=1)
    out.add("denoise.pipeline_4d", pipeline, methods=1, max_workers=1)

    repeat = DenoiseEngines.gaussian_filter_3d(fx["raw3"], sigma_kx=1.0, sigma_ky=1.0, sigma_e=0.5)
    out.note("denoise.gaussian_3d", repeat_identical=bool(np.array_equal(gaussian, repeat)))


CASES: Tuple[Tuple[str, Callable[[Dict[str, Any], Collector], None]], ...] = (
    ("edc", _case_edc),
    ("dos", _case_dos),
    ("second_derivative", _case_second_derivative),
    ("path_slice", _case_path_slice),
    ("calibration", _case_calibration),
    ("crop", _case_crop),
    ("local_enhancement", _case_local_enhancement),
    ("denoise", _case_denoise),
)


def _app_version() -> str:
    path = REPO_ROOT / "bandscope" / "app_metadata.py"
    if not path.exists():
        return ""
    match = re.search(r"APP_VERSION\s*=\s*[\"']([^\"']+)[\"']", path.read_text(encoding="utf-8"))
    return match.group(1) if match else ""


def _git_head() -> str:
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=60
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def capture(output_dir: Path) -> Dict[str, Any]:
    fixture = build_fixture()
    collector = Collector()
    collector.add("fixture.raw4", fixture["raw4"], shape=list(fixture["raw4"].shape))
    collector.add("fixture.raw3", fixture["raw3"], frames=[0, 1])
    for name, case in CASES:
        case(fixture, collector)
        print(f"[baseline] case ok: {name}")

    entries = []
    for name in sorted(collector.arrays):
        array = collector.arrays[name]
        entries.append(
            {
                "name": name,
                "shape": list(array.shape),
                "dtype": str(array.dtype),
                "sha256": digest(array),
                "meta": collector.meta.get(name, {}),
            }
        )
    manifest = {
        "schema": 1,
        "fixture": FIXTURE_NAME,
        "app_version": _app_version(),
        "git_head": _git_head(),
        "python": sys.version.split()[0],
        "numpy": np.__version__,
        "entries": entries,
    }
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "baseline.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    np.savez(output_dir / "arrays.npz", **collector.arrays)
    print(f"[baseline] wrote {len(entries)} entries to {output_dir}")
    return manifest


def compare(baseline_dir: Path, rtol: float, atol: float) -> int:
    manifest_path = baseline_dir / "baseline.json"
    arrays_path = baseline_dir / "arrays.npz"
    if not manifest_path.exists() or not arrays_path.exists():
        print(f"[compare] 缺少基线文件：{baseline_dir}")
        return 2
    reference = json.loads(manifest_path.read_text(encoding="utf-8"))
    stored = np.load(arrays_path)
    fixture = build_fixture()
    collector = Collector()
    collector.add("fixture.raw4", fixture["raw4"], shape=list(fixture["raw4"].shape))
    collector.add("fixture.raw3", fixture["raw3"], frames=[0, 1])
    for _, case in CASES:
        case(fixture, collector)

    expected = {entry["name"]: entry for entry in reference["entries"]}
    failures: List[str] = []

    # 基线文件自检：存储数组的摘要必须与清单一致，且不得含未登记数组。
    for entry in reference["entries"]:
        name = entry["name"]
        if name in stored.files and digest(stored[name]) != entry["sha256"]:
            failures.append(f"{name}: 存储数组与清单摘要不一致（基线文件已损坏）")
    extra_stored = sorted(set(stored.files) - set(expected))
    if extra_stored:
        failures.append(f"基线含未登记数组：{extra_stored}")
    for name in sorted(collector.arrays):
        current = collector.arrays[name]
        if name not in expected or name not in stored.files:
            failures.append(f"{name}: 基线中缺失")
            continue
        previous = stored[name]
        if tuple(previous.shape) != tuple(current.shape):
            failures.append(f"{name}: 形状 {tuple(previous.shape)} -> {tuple(current.shape)}")
            continue
        if previous.dtype != current.dtype:
            failures.append(f"{name}: dtype {previous.dtype} -> {current.dtype}")
        if not np.allclose(
            previous.astype(np.float64), current.astype(np.float64), rtol=rtol, atol=atol, equal_nan=False
        ):
            diff = float(np.nanmax(np.abs(previous.astype(np.float64) - current.astype(np.float64))))
            failures.append(f"{name}: 数值超出容差，最大绝对偏差 {diff:.6g}")
        elif digest(previous) != digest(current):
            diff = float(np.nanmax(np.abs(previous.astype(np.float64) - current.astype(np.float64))))
            print(f"[compare] {name}: 摘要变化但在容差内，最大绝对偏差 {diff:.6g}")
        stored_meta = expected[name].get("meta", {})
        current_meta = collector.meta.get(name, {})
        if stored_meta != current_meta:
            failures.append(f"{name}: 元数据变化 {stored_meta} -> {current_meta}")
    for name in expected:
        if name not in collector.arrays:
            failures.append(f"{name}: 当前实现不再产出该结果")

    for line in failures:
        print(f"[compare] FAIL {line}")
    print(f"[compare] {'FAILED' if failures else 'OK'}（{len(collector.arrays)} 项，rtol={rtol}, atol={atol}）")
    return 1 if failures else 0


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Gate 0 科学分析合成数值基线")
    parser.add_argument(
        "--output-dir",
        default=str(REPO_ROOT / ".local" / "outputs" / "v2-baseline"),
        help="基线输出目录（默认 .local/outputs/v2-baseline）",
    )
    parser.add_argument("--compare", metavar="DIR", help="与既有基线比较而不是重新生成")
    parser.add_argument("--rtol", type=float, default=1e-5)
    parser.add_argument("--atol", type=float, default=1e-6)
    args = parser.parse_args(argv)

    if args.compare:
        return compare(Path(args.compare), args.rtol, args.atol)
    capture(Path(args.output_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
