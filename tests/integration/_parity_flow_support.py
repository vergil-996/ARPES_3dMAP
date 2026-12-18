# -*- coding: utf-8 -*-
"""Shared helpers for the Phase 6 cross-plugin parity flow tests.

Offscreen only; synthetic data in temporary directories; never touches the
user's experiment files, registry or installed plugins.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_IDS = ("flat_band_opacity", "integral_demo", "edc_waterfall", "voxel_swarm_intro")

_ISOLATED = False


def isolate_once() -> None:
    global _ISOLATED
    if _ISOLATED:
        return
    _ISOLATED = True
    try:
        from tests.support.environment import isolate_runtime

        isolate_runtime()
    except Exception:
        pass


isolate_once()


def ensure_app():
    isolate_once()
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication(sys.argv[:1])


def process_events(app=None, rounds: int = 3) -> None:
    from PyQt5.QtCore import QCoreApplication, QEvent

    application = app or ensure_app()
    for _ in range(int(rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        application.processEvents()


def wait_until(predicate: Callable[[], bool], *, timeout: float = 10.0, interval: float = 0.01, app=None) -> bool:
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if predicate():
            return True
        if app is not None:
            process_events(app, rounds=1)
        time.sleep(interval)
    if app is not None:
        process_events(app, rounds=2)
    return bool(predicate())


def write_npz(
    path: str | os.PathLike,
    *,
    data,
    kx=None,
    ky=None,
    energy=None,
    time_values=None,
    scan_type: str = "time",
    scan_name: str = "Delay",
    kx_unit: str = "Å⁻¹",
    ky_unit: str = "Å⁻¹",
    energy_unit: str = "eV",
    time_unit: str = "fs",
    extra: Optional[Mapping[str, Any]] = None,
) -> Path:
    import numpy as np

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    array = np.asarray(data, dtype=np.float32)
    if array.ndim == 4:
        nx, ny, ne, nt = array.shape
    elif array.ndim == 3:
        nx, ny, ne = array.shape
        nt = 0
    else:
        raise ValueError("synthetic fixture requires a 3D or 4D array")
    kx_values = np.asarray(kx if kx is not None else np.linspace(-1.6, 1.6, nx), dtype=np.float64)
    ky_values = np.asarray(ky if ky is not None else np.linspace(-2.0, 2.0, ny), dtype=np.float64)
    energy_values = np.asarray(
        energy if energy is not None else np.linspace(1.6, -1.6, ne), dtype=np.float64
    )
    payload: dict[str, Any] = {
        "sample": array,
        "kx": kx_values,
        "ky": ky_values,
        "E": energy_values,
        "kx_unit": np.asarray([kx_unit]),
        "ky_unit": np.asarray([ky_unit]),
        "E_unit": np.asarray([energy_unit]),
    }
    if array.ndim == 4:
        scan = np.asarray(
            time_values if time_values is not None else np.linspace(0.0, 60.0, nt),
            dtype=np.float64,
        )
        payload.update(
            {
                "time": scan,
                "axis_order": np.asarray(["X", "Y", "E", "T"]),
                "scan_type": np.asarray([scan_type]),
                "scan_name": np.asarray([scan_name]),
                "time_unit": np.asarray([time_unit]),
            }
        )
    else:
        payload["axis_order"] = np.asarray(["X", "Y", "E"])
    if extra:
        payload.update(dict(extra))
    np.savez(str(target), **payload)
    return target


def synthetic_4d(
    path: str | os.PathLike,
    *,
    shape: Sequence[int] = (4, 3, 5, 4),
    kx=None,
    ky=None,
    energy=None,
    time_values=None,
) -> dict:
    import numpy as np

    nx, ny, ne, nt = (int(v) for v in shape)
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    kx_values = np.asarray(kx if kx is not None else np.linspace(-1.6, 1.6, nx), dtype=np.float64)
    ky_values = np.asarray(ky if ky is not None else np.linspace(-2.0, 2.0, ny), dtype=np.float64)
    energy_values = np.asarray(
        energy if energy is not None else np.linspace(1.6, -1.6, ne), dtype=np.float64
    )
    scan = np.asarray(
        time_values if time_values is not None else np.linspace(0.0, 60.0, nt), dtype=np.float64
    )
    target = write_npz(
        path,
        data=data,
        kx=kx_values,
        ky=ky_values,
        energy=energy_values,
        time_values=scan,
    )
    return {
        "path": target,
        "data": data,
        "kx": kx_values,
        "ky": ky_values,
        "E": energy_values,
        "scan": scan,
        "shape": tuple(shape),
    }


def synthetic_3d(
    path: str | os.PathLike,
    *,
    shape: Sequence[int] = (4, 3, 5),
    kx=None,
    ky=None,
    energy=None,
    data=None,
) -> dict:
    import numpy as np

    nx, ny, ne = (int(v) for v in shape)
    array = (
        np.asarray(data, dtype=np.float32)
        if data is not None
        else (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) / 7.0).astype(np.float32)
    )
    kx_values = np.asarray(kx if kx is not None else np.linspace(-1.6, 1.6, nx), dtype=np.float64)
    ky_values = np.asarray(ky if ky is not None else np.linspace(-2.0, 2.0, ny), dtype=np.float64)
    energy_values = np.asarray(
        energy if energy is not None else np.linspace(1.6, -1.6, ne), dtype=np.float64
    )
    target = write_npz(
        path,
        data=array,
        kx=kx_values,
        ky=ky_values,
        energy=energy_values,
    )
    return {
        "path": target,
        "data": array,
        "kx": kx_values,
        "ky": ky_values,
        "E": energy_values,
        "shape": tuple(shape),
    }


def prepare_data_root(tmp_root: Path, name: str = "runtime") -> Path:
    data_root = Path(tmp_root) / name / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    derived = Path(tmp_root) / name / "derived"
    (settings_dir / "builtin.data.json").write_text(
        __import__("json").dumps({"derived_root": str(derived)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return data_root


def boot_flow_runtime(tmp_root: Path, *, external_roots: Iterable[str | os.PathLike] = (), name: str = "runtime"):
    from bandscope.kernel.lifecycle import KernelRuntime

    data_root = prepare_data_root(Path(tmp_root), name)
    runtime = KernelRuntime(
        data_root=data_root,
        external_plugin_roots=[Path(item) for item in external_roots],
    )
    receipt = runtime.boot()
    return runtime, receipt


def show_window(runtime, *, width: int = 1280, height: int = 800):
    app = ensure_app()
    shell = runtime.services.lookup("core.shell")
    window = shell._ensure_window_raw()
    window.resize(width, height)
    window.show()
    process_events(app, rounds=3)
    return window


def load_source_via_command(runtime, path, *, display_name: str = "合成 4D", auto_open: bool = True) -> str:
    shell = runtime.services.lookup("core.shell")
    receipt = shell.execute_command(
        "builtin.data.load_source",
        path=str(path),
        display_name=display_name,
        auto_open=bool(auto_open),
    )
    if not getattr(receipt, "ok", False):
        raise AssertionError(f"load_source command failed: {receipt}")
    result = getattr(receipt, "result", None)
    if not getattr(result, "ok", False):
        raise AssertionError(f"load_source result failed: {result}")
    return str(result.source_id)


def find_widget(object_name: str):
    from PyQt5.QtWidgets import QApplication

    ensure_app()
    for widget in QApplication.allWidgets():
        try:
            if widget.objectName() == object_name:
                return widget
        except RuntimeError:
            continue
    return None


def view_snapshot(canvas, view_id: str):
    attached = getattr(canvas, "_views", {}).get(str(view_id))
    if attached is None:
        return None, None
    surface = getattr(attached, "surface", None)
    if surface is None:
        controller = getattr(attached, "controller", None)
        surface = getattr(controller, "surface", None)
    snapshot = getattr(surface, "_snapshot", None) if surface is not None else None
    return snapshot, surface


def view_snapshot_page(canvas, page_id: str):
    for view in getattr(canvas, "_views", {}).values():
        page = getattr(view, "page", None)
        if str(getattr(page, "page_id", "")) == str(page_id):
            surface = getattr(view, "surface", None)
            if surface is None:
                controller = getattr(view, "controller", None)
                surface = getattr(controller, "surface", None)
            return getattr(surface, "_snapshot", None), surface, view.view_id
    return None, None, None


def wait_view_snapshot(canvas, page_id: str, *, timeout: float = 10.0, app=None):
    box: dict[str, Any] = {}

    def ready() -> bool:
        snapshot, surface, view_id = view_snapshot_page(canvas, page_id)
        box.update(snapshot=snapshot, surface=surface, view_id=view_id)
        return snapshot is not None

    if not wait_until(ready, timeout=timeout, app=app):
        process_events(app, rounds=3)
        ready()
    return box.get("snapshot"), box.get("surface"), box.get("view_id")


def page_view(workspace, page_id: str):
    for view in workspace.list_views():
        if str(getattr(view, "page_id", "")) == str(page_id):
            return view
    return None


def make_home(workspace, source_id: str, *, params: Optional[Mapping[str, Any]] = None,
              title: str = "主页", open_view: bool = True, activate: bool = True):
    receipt = workspace.create_page(
        "builtin:home",
        source_id=source_id,
        params=dict(params if params is not None else {"frame_index": 0}),
        title=title,
        open_view=open_view,
        activate=activate,
    )
    if not getattr(receipt, "ok", False):
        raise AssertionError(f"create home failed: {receipt}")
    return receipt


def max_abs_diff(a, b) -> float:
    import numpy as np

    left = np.asarray(a, dtype=np.float64)
    right = np.asarray(b, dtype=np.float64)
    if left.shape != right.shape:
        raise AssertionError(f"shape mismatch: {left.shape} != {right.shape}")
    return float(np.max(np.abs(left - right))) if left.size else 0.0
