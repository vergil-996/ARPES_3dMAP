# -*- coding: utf-8 -*-
"""R6A 显示控制/去噪测试的合成数据、测试替身与最小内核运行时辅助。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.plugin2_harness import HarnessKernel

REPO_ROOT = Path(__file__).resolve().parents[2]
DISPLAY_DIR = REPO_ROOT / "bandscope" / "builtin" / "display_controls"
DENOISE_DIR = REPO_ROOT / "bandscope" / "builtin" / "denoise"

#: 测试最小运行时只加载 Wave 1 五个插件、R6A 两个插件与必需的核心服务提供者，
#: 避免受同波次其他目录影响，同时满足启动时对必需核心服务的检查。
WAVE2_ACTIVE_PLUGIN_IDS = frozenset(
    {
        "builtin.shell",
        "builtin.workspace",
        "builtin.data",
        "builtin.canvas",
        "builtin.updates",
        "builtin.display_controls",
        "builtin.denoise",
        "builtin.persistence",
        "builtin.export",
    }
)


def ensure_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])
    return app


class _HarnessExtensionOwnersPlugin(BandScopePlugin):
    def __init__(self, kernel: HarnessKernel) -> None:
        self._kernel = kernel

    def activate(self, ctx: Any) -> None:
        kernel = self._kernel

        class _Owners:
            def health_check(self) -> bool:
                return True

            def contribution_owner(self, extension_point: str, item: Any) -> str:
                for entry_item, owner in kernel._contributions.get(str(extension_point), []):
                    if entry_item is item:
                        return str(getattr(owner, "plugin_id", "") or "")
                return ""

            def contribution_context(self, extension_point: str, item: Any) -> Any:
                for entry_item, owner in kernel._contributions.get(str(extension_point), []):
                    if entry_item is item and getattr(owner, "active", False):
                        return owner.context
                return None

        ctx.register_service("kernel.extension_owners", _Owners(), version="2.0")


def make_harness_kernel() -> HarnessKernel:
    kernel = HarnessKernel()
    kernel.activate(
        _HarnessExtensionOwnersPlugin(kernel),
        plugin_id="harness.extension_owners",
        version="2.0.0",
    )
    return kernel


def write_synthetic_4d(path: str | Path, *, shape: Sequence[int] = (4, 3, 5, 4)) -> dict:
    """写出合成 4D NPZ：帧间强度不同，便于验证单帧 / 时间区间求和 / 原始全帧。"""

    nx, ny, ne, nt = (int(item) for item in shape)
    base = (
        np.arange(nx * ny * ne, dtype=np.float32).reshape(nx, ny, ne) * 0.1 + 1.0
    ).astype(np.float32)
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
    return {
        "path": target,
        "data": data,
        "kx": kx,
        "ky": ky,
        "E": energy,
        "scan": scan,
        "shape": tuple(shape),
    }


def write_wave2_product_manifest(tmp_path: str | Path) -> Path:
    """复制正式随附清单，只把 Wave 1 与 R6A 条目保持可加载，其余降为 planned。"""

    source = REPO_ROOT / "bandscope" / "builtin" / "product_manifest.json"
    payload = json.loads(source.read_text(encoding="utf-8"))
    for entry in payload.get("bundled_plugins", []):
        if entry.get("id") not in WAVE2_ACTIVE_PLUGIN_IDS:
            entry["status"] = "planned"
    target = Path(tmp_path) / "wave2_product_manifest.json"
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return target


def boot_wave2_runtime(tmp_path: str | Path, *, plugin_dirs: Iterable[str | Path] = ()):
    """在临时目录引导真实 KernelRuntime（默认关闭未加载的同波次其他目录）。"""

    root = Path(tmp_path)
    data_root = root / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    derived_dir = root / "derived"
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(derived_dir)}, ensure_ascii=False),
        encoding="utf-8",
    )
    manifest_path = write_wave2_product_manifest(root)
    runtime = KernelRuntime(
        data_root=data_root,
        product_manifest_path=manifest_path,
        external_plugin_roots=[Path(item) for item in plugin_dirs],
    )
    receipt = runtime.boot()
    return runtime, receipt


def write_external_plugin(
    root: str | Path,
    plugin_id: str,
    entry_source: str,
    *,
    name: Optional[str] = None,
    contributes: Optional[Mapping[str, Sequence[str]]] = None,
) -> Path:
    """写一个合规 2.0 外部插件目录（plugin.json + entry.py）。"""

    base = Path(root)
    plugin_dir = base / plugin_id.replace(".", "_")
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "entry.py").write_text(entry_source, encoding="utf-8", newline="\n")
    payload = {
        "manifest_version": 2,
        "id": plugin_id,
        "name": name or plugin_id,
        "version": "2.0.0",
        "api_version": "2.0",
        "requires_app": ">=2.0.0,<3.0.0",
        "entry_point": "entry:Plugin",
        "description": "synthetic R6A test probe plugin",
        "author": "tests",
        "provides_services": [],
        "consumes_services": [],
        "contributes": {str(key): list(value) for key, value in (contributes or {}).items()},
        "permissions": ["workspace_read"],
        "selftest": {},
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return plugin_dir


def wait_until(predicate: Callable[[], bool], *, timeout: float = 5.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + float(timeout)
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def process_events(app: Optional[QApplication] = None, rounds: int = 3) -> None:
    app = app or ensure_app()
    from PyQt5.QtCore import QCoreApplication, QEvent

    for _ in range(int(rounds)):
        QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()
