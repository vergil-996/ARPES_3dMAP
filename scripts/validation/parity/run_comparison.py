# -*- coding: utf-8 -*-
"""Run the parity measurement harnesses and build a three-way comparison report.

Usage (from the repo root, with the project virtualenv):
    .\\.venv\\Scripts\\python.exe scripts\\validation\\parity\\run_comparison.py \\
        --out-dir .local\\outputs\\parity\\measurements\\<stamp> \\
        [--v128-tree .local\\refs\\v1.28.0] \\
        [--before-tree .local\\iso\\before-parity-20261217] \\
        [--after-tree .] \\
        [--only op1,op2]

The three runs must be sequential: a native window must never be opened by two
harnesses at once, and timings are only meaningful when the BandScope window is in
the foreground (an occluded window stops repainting on Windows).
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[2]


def run_harness(script: Path, tree: Path, out_dir: Path, only: str, timeout_s: float,
                 data: Path | None = None) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, str(script), '--out-dir', str(out_dir), '--tree', str(tree)]
    if data is not None:
        # 三个树共用同一份真实数据；改动前快照等树里没有 .local/data。
        cmd += ['--data', str(data)]
    if only:
        cmd += ['--only', only]
    started = time.time()
    timed_out = False
    try:
        proc = subprocess.run(cmd, cwd=str(REPO_ROOT), capture_output=True, text=True,
                              encoding='utf-8', errors='replace', timeout=timeout_s)
        returncode = proc.returncode
        stdout, stderr = proc.stdout or '', proc.stderr or ''
    except subprocess.TimeoutExpired as exc:
        # A modal dialog inside the harness blocks its own wait loops; never wait forever.
        timed_out = True
        returncode = None
        stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b'').decode('utf-8', 'replace')
        stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b'').decode('utf-8', 'replace')
    elapsed = round(time.time() - started, 1)
    report_path = out_dir / 'report.json'
    report = None
    if report_path.is_file():
        try:
            report = json.loads(report_path.read_text(encoding='utf-8'))
        except Exception:  # noqa: BLE001
            report = None
    return {
        'tree': str(tree),
        'out_dir': str(out_dir),
        'exit_code': returncode,
        'timed_out': timed_out,
        'seconds': elapsed,
        'tail': stdout[-2000:] + stderr[-2000:],
        'report': report,
    }


def op_index(report):
    if not isinstance(report, dict):
        return {}
    return {str(item.get('id')): item for item in report.get('operations', []) if isinstance(item, dict)}


def fmt(value):
    if value is None:
        return '—'
    if isinstance(value, float):
        return f'{value:.1f}'
    return str(value)


def build_markdown(runs: dict) -> str:
    lines = ['# 对照测量结果', '']
    lines.append('| 操作 | 版本 | 样本 | p50 ms | p95 ms | max ms | ≤50ms 比例 | 漏反馈 | 备注 |')
    lines.append('| --- | --- | --- | --- | --- | --- | --- | --- | --- |')
    op_ids = []
    for name in ('v128', 'before', 'after'):
        for op_id in op_index(runs.get(name, {}).get('report')).keys():
            if op_id not in op_ids:
                op_ids.append(op_id)
    for op_id in op_ids:
        for name, label in (('v128', 'v1.28.0'), ('before', '2.0 改动前'), ('after', '2.0 当前')):
            item = op_index(runs.get(name, {}).get('report')).get(op_id)
            if item is None:
                continue
            if item.get('skipped'):
                lines.append(f"| {op_id} | {label} | — | — | — | — | — | — | 跳过：{item.get('reason', '')} |")
                continue
            fb = item.get('feedback_ms') or {}
            lines.append(
                f"| {op_id} | {label} | {item.get('samples', 0)} | {fmt(fb.get('p50'))} | {fmt(fb.get('p95'))} | "
                f"{fmt(fb.get('max'))} | {fmt(fb.get('within_50ms_ratio'))} | {fb.get('missing_feedback', 0)} | "
                f"{(item.get('notes') or '')[:60]} |"
            )
    lines.append('')
    lines.append('## 运行环境')
    for name, label in (('v128', 'v1.28.0'), ('before', '2.0 改动前'), ('after', '2.0 当前')):
        run = runs.get(name) or {}
        env = (run.get('report') or {}).get('environment') or {}
        lines.append(f"- **{label}**：tree={run.get('tree')} exit={run.get('exit_code')} "
                     f"seconds={run.get('seconds')} window={env.get('window')} dpr={env.get('device_pixel_ratio')} "
                     f"platform={env.get('qt_platform')}")
    return '\n'.join(lines) + '\n'


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--v128-tree', type=Path, default=REPO_ROOT / '.local' / 'refs' / 'v1.28.0')
    parser.add_argument('--before-tree', type=Path, default=REPO_ROOT / '.local' / 'iso' / 'before-parity-20261217')
    parser.add_argument('--after-tree', type=Path, default=REPO_ROOT)
    parser.add_argument('--only', default='')
    parser.add_argument('--skip', default='', help='逗号分隔：v128,before,after')
    parser.add_argument('--harness-timeout', type=float, default=1800.0,
                        help='单个测量脚本的硬超时（秒）；超时即终止并记入报告')
    parser.add_argument('--data', type=Path,
                        default=REPO_ROOT / '.local' / 'data' / 'WSe2_step.npz',
                        help='三个树共用的真实数据文件')
    args = parser.parse_args(argv)

    out_dir = args.out_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    skip = {item.strip() for item in args.skip.split(',') if item.strip()}

    runs = {}
    plan = (
        ('v128', SCRIPT_DIR / 'v128_harness.py', args.v128_tree),
        ('before', SCRIPT_DIR / 'v2_harness.py', args.before_tree),
        ('after', SCRIPT_DIR / 'v2_harness.py', args.after_tree),
    )
    for name, script, tree in plan:
        if name in skip:
            continue
        if not script.is_file():
            print(f'[skip] {name}: 脚本不存在 {script}')
            continue
        print(f'[run] {name} tree={tree}', flush=True)
        runs[name] = run_harness(script, Path(tree).resolve(), out_dir / name, args.only,
                                  args.harness_timeout, args.data.resolve())
        print(f"[done] {name} exit={runs[name]['exit_code']} timed_out={runs[name]['timed_out']} "
              f"seconds={runs[name]['seconds']}", flush=True)
        if runs[name]['timed_out']:
            print(f"[timeout] {name}: 超过 {args.harness_timeout:.0f}s，尾部输出：\n{runs[name]['tail'][-1200:]}",
                  flush=True)

    (out_dir / 'comparison.json').write_text(
        json.dumps(runs, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    (out_dir / 'comparison.md').write_text(build_markdown(runs), encoding='utf-8')
    print('REPORT:', out_dir / 'comparison.md')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
