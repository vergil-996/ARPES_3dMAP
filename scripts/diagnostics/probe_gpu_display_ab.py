# -*- coding: utf-8 -*-
"""A/B 计时：CUDA 显示映射与 CPU 参考路径（真实数据，同时核对逐体素一致性）。

背景：``bandscope.processing.gpu_display`` 过去只在显式切换计算后端时才被启用，正常
启动不会打开。本脚本直接开关这条路径，量化 GPU 在「逐体素颜色/透明度映射」上的实际
收益，并核对两条路径结果一致（GPU 必须与 CPU 参考逐体素等价）。

只测映射路径，不含 VTK 绘制：离屏 ``Plotter.render()`` 在本机是空操作，真实窗口计时
需要前台窗口，另有探针负责。

用法：
  .venv\\Scripts\\python.exe scripts/diagnostics/probe_gpu_display_ab.py \
      --data .local/data/NiHITP_calibrated_2.npz --repeat 7

输出：标准输出 Markdown 表格，以及 .local/outputs/gpu-display-ab/ 下的 CSV 与 JSON。
退出码：0 正常；2 GPU 路径不可用（表格里的 GPU 数字无效）；3 逐体素差超过容差。
"""
from __future__ import annotations

import argparse
import csv
import json
import statistics
import sys
import time
from pathlib import Path

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from bandscope.core.display_style import new_display_style  # noqa: E402
from bandscope.core.local_enhancement import DEFAULT_STYLE, EnhancementRegion  # noqa: E402
from bandscope.processing import gpu_display  # noqa: E402
from bandscope.processing.display_transfer import (  # noqa: E402
    channels,
    display_level_info,
    level_info,
)
from bandscope.processing.local_enhancement import (  # noqa: E402
    clear_range_cache,
    finite_range,
    resolve_display,
)

DEFAULT_DATA = ".local/data/WSe2_step.npz"
PARITY_TOLERANCE = 1.0e-6


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return 0.0
    index = min(len(ordered) - 1, max(0, int(round(fraction * (len(ordered) - 1)))))
    return ordered[index]


def load_volume(path, frame=0):
    """读取 npz 的 ``sample``；4D 取一帧，3D 原样返回。"""
    with np.load(Path(path)) as payload:
        volume = np.asarray(payload["sample"], dtype=np.float32)
    if volume.ndim == 4:
        volume = volume[..., int(frame)]
    if volume.ndim != 3:
        raise SystemExit(f"需要 3D 或 4D 体数据，实际形状 {volume.shape}")
    return np.ascontiguousarray(volume)


def context_3d(volume):
    return {
        "view": "3d",
        "data": volume,
        "coords": {
            key: np.arange(size, dtype=float)
            for key, size in zip(("X", "Y", "E"), volume.shape)
        },
    }


def region(number, shape, low, high):
    bounds = []
    for size in shape:
        bounds.extend((low * size, high * size))
    entry = EnhancementRegion(
        str(number), f"R{number}", "3d", ("X", "Y", "E"), tuple(bounds)
    ).to_dict()
    entry.update(style=dict(DEFAULT_STYLE), label=f"R{number}")
    return entry


def state_for(count, shape, levels):
    regions = []
    for index in range(count):
        low = 0.20 + 0.15 * index
        regions.append(region(index + 1, shape, low, low + 0.30))
    style = {"levels": tuple(float(value) for value in levels), "opacity_mode": "线性"}
    for entry in regions:
        entry["style"] = dict(style)
    return {
        "regions": regions,
        "background": dict(style),
        "revision": 1,
        "next_label": count + 1,
        "common": False,
        "selected_id": regions[0]["region_id"] if regions else None,
    }


def time_calls(call, repeat, warmup=1):
    for _ in range(warmup):
        call()
    samples = []
    for _ in range(repeat):
        started = time.perf_counter()
        call()
        samples.append((time.perf_counter() - started) * 1000.0)
    return samples


def max_abs_diff(left, right):
    left = np.asarray(left, dtype=np.float64)
    right = np.asarray(right, dtype=np.float64)
    if left.shape != right.shape:
        return float("inf")
    finite = np.isfinite(left) & np.isfinite(right)
    if not finite.any():
        return 0.0
    return float(np.max(np.abs(left[finite] - right[finite])))


def environment_report():
    report = {"gpu_display_failure": gpu_display.failure_reason()}
    try:
        import cupy as cp

        report["cupy"] = cp.__version__
        report["devices"] = int(cp.cuda.runtime.getDeviceCount())
        free, total = cp.cuda.runtime.memGetInfo()
        report["vram_free_gib"] = round(free / 1024 ** 3, 2)
        report["vram_total_gib"] = round(total / 1024 ** 3, 2)
    except Exception as exc:  # pragma: no cover - 取决于宿主机
        report["cupy_error"] = f"{type(exc).__name__}: {exc}"
    try:
        from bandscope.processing.compute_backends import CupyComputeBackend

        backend = CupyComputeBackend()
        report["compute_backend_available"] = bool(backend.available)
        report["compute_backend_budget_gib"] = round(backend.memory_budget / 1024 ** 3, 2)
        if backend.error is not None:
            report["compute_backend_error"] = f"{type(backend.error).__name__}: {backend.error}"
    except Exception as exc:  # pragma: no cover
        report["compute_backend_error"] = f"{type(exc).__name__}: {exc}"
    return report


def build_cases(volume, gamma, regions):
    """返回 [(名称, 可调用, 取值函数)]；取值函数把结果规约成可比较的数组元组。"""
    levels = (0, gamma, 100)
    data_range = finite_range(volume)
    legacy_info = level_info(data_range, levels)
    style = new_display_style(levels=levels)
    independent_info = display_level_info(volume, style)
    unit_distance = 1.0
    reference_color, reference_alpha = channels(
        volume, independent_info, "linear", style=style, unit_distance=unit_distance
    )
    context = context_3d(volume)
    state = state_for(regions, volume.shape, levels)
    return [
        (
            "channels 颜色+透明度（非独立）",
            lambda: channels(volume, legacy_info, "linear"),
            lambda result: tuple(result),
        ),
        (
            "channels 颜色+透明度（独立）",
            lambda: channels(volume, independent_info, "linear", style=style,
                             unit_distance=unit_distance),
            lambda result: tuple(result),
        ),
        (
            "channels 仅颜色（独立）",
            lambda: channels(volume, independent_info, "linear", style=style,
                             unit_distance=unit_distance, alpha=reference_alpha),
            lambda result: tuple(result),
        ),
        (
            "channels 仅透明度（独立）",
            lambda: channels(volume, independent_info, "linear", style=style,
                             unit_distance=unit_distance, color=reference_color),
            lambda result: tuple(result),
        ),
        (
            f"resolve_display（{regions} 区域）",
            lambda: resolve_display(context, state),
            lambda result: (result["color"], result["alpha"]),
        ),
    ]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default=DEFAULT_DATA)
    parser.add_argument("--frame", type=int, default=0)
    parser.add_argument("--gamma", type=int, default=50)
    parser.add_argument("--regions", type=int, default=1)
    parser.add_argument("--repeat", type=int, default=7)
    parser.add_argument("--out", default=".local/outputs/gpu-display-ab")
    args = parser.parse_args()

    gpu_display.set_enabled(False)
    gpu_display.reset()
    clear_range_cache()

    volume = load_volume(args.data, args.frame)
    voxels = int(volume.size)
    print(f"data={args.data} shape={volume.shape} voxels={voxels / 1e6:.2f}M "
          f"bytes={volume.nbytes / 1e6:.1f}MB", flush=True)
    report = environment_report()
    print(f"environment: {json.dumps(report, ensure_ascii=False)}", flush=True)

    cases = build_cases(volume, args.gamma, args.regions)
    measured = {}
    captured = {}
    for config in ("CPU", "GPU"):
        gpu_display.reset()
        clear_range_cache()
        enabled = bool(gpu_display.set_enabled(config == "GPU"))
        measured[config] = {"enabled": enabled, "failure": gpu_display.failure_reason()}
        print(f"[{config}] gpu_display.enabled={enabled} reason={gpu_display.failure_reason()}",
              flush=True)
        captured[config] = []
        for name, call, extract in cases:
            samples = time_calls(call, args.repeat)
            measured[config][name] = {
                "p50_ms": round(statistics.median(samples), 2),
                "p95_ms": round(percentile(samples, 0.95), 2),
                "min_ms": round(min(samples), 2),
                "samples": len(samples),
            }
            captured[config].append(extract(call()))
            print(f"  {name}: p50={measured[config][name]['p50_ms']} ms "
                  f"p95={measured[config][name]['p95_ms']} ms", flush=True)

    gpu_display.set_enabled(False)
    gpu_display.reset()
    clear_range_cache()

    parity = {}
    worst = 0.0
    for index, (name, _call, _extract) in enumerate(cases):
        cpu_values = captured["CPU"][index]
        gpu_values = captured["GPU"][index]
        diffs = [max_abs_diff(cpu, gpu) for cpu, gpu in zip(cpu_values, gpu_values)]
        worst = max([worst, *diffs])
        parity[name] = [round(diff, 9) for diff in diffs]

    print()
    print("| 用例 | CPU p50 ms | GPU p50 ms | 加速比 | 最大逐体素差 |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for name, _call, _extract in cases:
        cpu_ms = measured["CPU"][name]["p50_ms"]
        gpu_ms = measured["GPU"][name]["p50_ms"]
        speedup = round(cpu_ms / gpu_ms, 2) if gpu_ms > 0 else float("inf")
        diff = max(parity[name]) if parity[name] else 0.0
        print(f"| {name} | {cpu_ms} | {gpu_ms} | {speedup} | {diff} |")

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    csv_path = out_dir / f"ab-{stamp}.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["case", "config", "p50_ms", "p95_ms", "min_ms", "samples",
                         "data", "shape", "voxels", "gamma", "regions", "repeat"])
        for config in ("CPU", "GPU"):
            for name, _call, _extract in cases:
                row = measured[config][name]
                writer.writerow([name, config, row["p50_ms"], row["p95_ms"], row["min_ms"],
                                 row["samples"], str(args.data),
                                 "x".join(str(size) for size in volume.shape), voxels,
                                 args.gamma, args.regions, args.repeat])
    summary = {
        "data": str(args.data),
        "shape": list(volume.shape),
        "voxels": voxels,
        "gamma": args.gamma,
        "regions": args.regions,
        "repeat": args.repeat,
        "environment": report,
        "gpu_enabled": {config: measured[config]["enabled"] for config in ("CPU", "GPU")},
        "gpu_failure": {config: measured[config]["failure"] for config in ("CPU", "GPU")},
        "timings": {config: {name: measured[config][name] for name, _c, _e in cases}
                    for config in ("CPU", "GPU")},
        "parity_max_abs_diff": parity,
        "parity_tolerance": PARITY_TOLERANCE,
    }
    json_path = out_dir / f"ab-{stamp}.json"
    json_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nCSV: {csv_path}\nJSON: {json_path}", flush=True)

    if not measured["GPU"]["enabled"]:
        print("GPU 路径不可用：上表 GPU 列无效。", flush=True)
        return 2
    if worst > PARITY_TOLERANCE:
        print(f"逐体素差 {worst} 超过容差 {PARITY_TOLERANCE}。", flush=True)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
