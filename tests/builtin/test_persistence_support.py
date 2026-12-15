# -*- coding: utf-8 -*-
"""R8 持久化/导出测试的合成数据与外部探针页型插件（仅临时目录，不读真实数据）。"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np


def write_synthetic_4d(path: str | Path, *, shape: Sequence[int] = (4, 3, 5, 4)) -> Dict[str, Any]:
    nx, ny, ne, nt = (int(item) for item in shape)
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    kx = np.linspace(-1.6, 1.6, nx, dtype=np.float64)
    ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.linspace(1.6, -1.6, ne, dtype=np.float64)
    scan = np.linspace(0.0, 60.0, nt, dtype=np.float64)
    target = Path(path)
    np.savez(
        str(target),
        sample=data,
        kx=kx,
        ky=ky,
        E=energy,
        time=scan,
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return {"path": target, "data": data, "kx": kx, "ky": ky, "E": energy, "scan": scan}


def prepare_runtime_data_root(tmp_root: Path, name: str = "data") -> Path:
    data_root = tmp_root / name
    settings = data_root / "settings"
    settings.mkdir(parents=True, exist_ok=True)
    derived = tmp_root / (name + "_derived")
    (settings / "builtin.data.json").write_text(
        '{"derived_root": "' + str(derived).replace("\\", "/") + '"}',
        encoding="utf-8",
    )
    return data_root
