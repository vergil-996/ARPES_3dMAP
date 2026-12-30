# -*- coding: utf-8 -*-
"""官方外部插件 2.0 测试支持：真实内核引导、合成数据、打包与临时目录。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.app_metadata import APP_VERSION


REPO_ROOT = Path(__file__).resolve().parents[2]
PLUGIN_IDS = ("flat_band_opacity", "integral_demo", "edc_waterfall", "voxel_swarm_intro")


def plugin_manifest(plugin_id: str) -> dict:
    """读取仓库内官方插件清单，供断言使用当前维护的版本号。"""
    return json.loads((REPO_ROOT / "plugins" / plugin_id / "plugin.json").read_text(encoding="utf-8"))


def plugin_version(plugin_id: str) -> str:
    return str(plugin_manifest(plugin_id)["version"])


def ensure_app():
    from PyQt5.QtWidgets import QApplication

    return QApplication.instance() or QApplication([])


def process_events(app=None, rounds: int = 3) -> None:
    from PyQt5.QtCore import QCoreApplication, QEvent

    application = app or ensure_app()
    for _ in range(rounds):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        application.processEvents()


def find_widget_by_object_name(name: str):
    from PyQt5.QtWidgets import QApplication

    ensure_app()
    for widget in QApplication.allWidgets():
        try:
            if widget.objectName() == name:
                return widget
        except RuntimeError:
            continue
    return None


def write_synthetic_4d(path: str | os.PathLike, *, shape=(4, 3, 5, 4)) -> Path:
    nx, ny, ne, nt = (int(v) for v in shape)
    base = (np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0).astype(np.float32)
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = base * float(frame + 1) + 50.0 * float(frame)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        str(target),
        sample=data,
        kx=np.array([-1.6, -0.4, 0.4, 1.6], dtype=np.float64)[:nx],
        ky=np.array([-2.0, 0.0, 2.0], dtype=np.float64)[:ny],
        E=np.array([1.6, 0.8, 0.0, -0.8, -1.6], dtype=np.float64)[:ne],
        time=np.array([0.0, 10.0, 25.0, 60.0], dtype=np.float64)[:nt],
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return target


def prepare_data_root(tmp_root: Path) -> Path:
    data_root = Path(tmp_root) / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    derived_dir = Path(tmp_root) / "derived"
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(derived_dir)}, ensure_ascii=False),
        encoding="utf-8",
    )
    return data_root


def boot_runtime(tmp_root: Path, *, external_roots: Iterable[str | os.PathLike] = (), name: str = "runtime"):
    from bandscope.kernel.lifecycle import KernelRuntime

    data_root = prepare_data_root(Path(tmp_root) / name)
    runtime = KernelRuntime(
        data_root=data_root,
        external_plugin_roots=[Path(item) for item in external_roots],
    )
    receipt = runtime.boot()
    return runtime, receipt


def load_source_via_shell(
    runtime,
    npz_path: str | os.PathLike,
    *,
    display_name: str = "合成 4D",
    auto_open: bool = True,
) -> str:
    """经外壳命令加载数据源。

    ``auto_open`` 默认保持 1.x 行为（加载后自动建主页）；需要自己建页并逐条断言的
    用例请传 ``auto_open=False``，避免多出一个主页视图。
    """
    shell = runtime.services.lookup("core.shell")
    receipt = shell.execute_command(
        "builtin.data.load_source",
        path=str(npz_path),
        display_name=display_name,
        auto_open=auto_open,
    )
    if not getattr(receipt, "ok", False):
        raise AssertionError(f"load_source command failed: {receipt}")
    result = getattr(receipt, "result", None)
    if not getattr(result, "ok", False):
        raise AssertionError(f"load_source result failed: {result}")
    return str(result.source_id)


def activate_plugin_dir(runtime, plugin_dir: str | os.PathLike):
    from bandscope.contracts.plugin import PluginOrigin
    from bandscope.kernel import discovery, manifest

    directory = Path(plugin_dir)
    loaded = manifest.load_manifest_dir(directory, origin=PluginOrigin.LOCAL_UNSIGNED)
    if not loaded.ok or loaded.manifest is None:
        raise AssertionError(f"manifest invalid: {loaded.message}")
    runtime.register_catalog_entry(
        discovery.DiscoveredPlugin(manifest=loaded.manifest, directory=directory, origin=PluginOrigin.LOCAL_UNSIGNED)
    )
    return runtime.activate_manifest(loaded.manifest, directory, origin=PluginOrigin.LOCAL_UNSIGNED)


def build_plugin_package(plugin_id: str, out_dir: str | os.PathLike, *, app_version: str = APP_VERSION):
    from bandscope.kernel import packaging

    return packaging.build_package(REPO_ROOT / "plugins" / plugin_id, Path(out_dir), app_version=app_version)
