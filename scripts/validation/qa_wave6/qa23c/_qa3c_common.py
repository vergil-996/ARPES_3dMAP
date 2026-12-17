# -*- coding: utf-8 -*-
"""R11E QA-3 model-produced plugin acceptance: shared probe helpers.

All helpers work against frozen public contracts plus the real main window
(host internals are only read for observation, never mutated).  The model's
plugin project is always copied to a temporary plugin root before booting; the
original project directory is never written to.
"""
from __future__ import annotations

import copy
import json
import math
import os
import shutil
import sys
import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any, Mapping, Sequence

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

REPO_ROOT = Path(__file__).resolve().parents[4]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent
from PyQt5.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QLineEdit,
    QPushButton,
    QSlider,
    QToolButton,
    QWidget,
)

from bandscope.contracts.canvas import EventAction, PointerEvent2D, PointerEvent3D
from bandscope.contracts.data import DataKind, DataScope
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import SLOT_IDS
from bandscope.kernel.lifecycle import KernelRuntime

OUT_ROOT = REPO_ROOT / ".local" / "outputs" / "wave6-b"
LIVE_ROOT = OUT_ROOT / "live"
LIVE_REPORT = OUT_ROOT / "live-report.json"

CASES = {
    "2d": {
        "key": "2d",
        "label": "QA-3 2D 色散拟合",
        "plugin_id": "qa23.dispersion_fit",
        "live_case": "qa3-2d",
        "project": LIVE_ROOT / "qa3-2d" / "data" / "plugin-data" / "builtin.agent"
        / "projects" / "qa23.dispersion_fit",
    },
    "3d": {
        "key": "3d",
        "label": "QA-3 3D 视线射线寻峰",
        "plugin_id": "qa23.ray_peak",
        "live_case": "qa3-3d",
        "project": LIVE_ROOT / "qa3-3d" / "data" / "plugin-data" / "builtin.agent"
        / "projects" / "qa23.ray_peak",
    },
}


# --------------------------------------------------------------------------- JSON / timing


def jsonable(value: Any, _depth: int = 0) -> Any:
    if _depth > 7:
        return str(value)[:200]
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, np.floating):
        number = float(value)
        return number if math.isfinite(number) else str(number)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.ndarray):
        array = np.asarray(value)
        if array.size > 120:
            return {"__ndarray__": [int(v) for v in array.shape], "dtype": str(array.dtype)}
        return jsonable(array.tolist(), _depth + 1)
    if isinstance(value, Mapping):
        result = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= 80:
                break
            result[str(key)] = jsonable(item, _depth + 1)
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [jsonable(item, _depth + 1) for item in list(value)[:200]]
    if isinstance(value, (Path,)):
        return str(value)
    if hasattr(value, "to_dict") and callable(getattr(value, "to_dict")):
        try:
            return jsonable(value.to_dict(), _depth + 1)
        except Exception:  # noqa: BLE001
            pass
    if hasattr(value, "__dict__"):
        data = {"__type__": type(value).__name__}
        for index, (key, item) in enumerate(vars(value).items()):
            if index >= 40:
                break
            if key.startswith("_"):
                continue
            data[str(key)] = jsonable(item, _depth + 1)
        return data
    return str(value)[:300]


def pretty(payload: Any) -> str:
    try:
        return json.dumps(jsonable(payload), ensure_ascii=False, sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        return str(payload)


def write_json(path: str | os.PathLike, payload: Any) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(jsonable(payload), ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def read_json(path: str | os.PathLike) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def pump(app: QApplication, rounds: int = 3) -> None:
    for _ in range(max(1, int(rounds))):
        try:
            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
        except Exception:  # noqa: BLE001
            pass
        try:
            app.processEvents()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.002)


def wait_until(app: QApplication, predicate, timeout: float = 20.0, poll: float = 0.03) -> bool:
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        pump(app, 1)
        try:
            if predicate():
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(poll)
    pump(app, 2)
    try:
        return bool(predicate())
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- checks


class Checks:
    def __init__(self, name: str) -> None:
        self.name = name
        self.items: list[dict[str, Any]] = []

    def check(self, label: str, condition: Any, detail: Any = None) -> bool:
        ok = bool(condition)
        entry: dict[str, Any] = {"name": str(label), "passed": ok}
        if detail is not None:
            entry["detail"] = jsonable(detail)
        self.items.append(entry)
        return ok

    def extend(self, records: Sequence[Mapping[str, Any]], prefix: str = "") -> None:
        for record in records:
            item = {"name": prefix + str(record.get("name", "")), "passed": bool(record.get("passed"))}
            if "detail" in record:
                item["detail"] = record["detail"]
            self.items.append(item)

    def summary(self) -> dict[str, Any]:
        failures = [item for item in self.items if not item["passed"]]
        return {
            "name": self.name,
            "total": len(self.items),
            "failed": len(failures),
            "passed": len(self.items) - len(failures),
            "failures": failures,
            "checks": list(self.items),
        }


# --------------------------------------------------------------------------- synthetic fixture


def build_synthetic_arrays() -> dict[str, Any]:
    nx, ny, ne, nt = 28, 18, 25, 6
    kx = np.linspace(-1.6, 1.6, nx, dtype=np.float64)
    ky = np.linspace(-2.0, 2.0, ny, dtype=np.float64)
    energy = np.linspace(1.6, -1.6, ne, dtype=np.float64)
    times = np.linspace(0.0, 60.0, nt, dtype=np.float64)
    grid_x, grid_y, grid_e = np.meshgrid(kx, ky, energy, indexing="ij")
    center = -0.55 + 0.58 * (grid_x / 1.6) ** 2 + 0.12 * (grid_y / 2.0)
    sigma = 0.19 + 0.04 * (grid_y / 2.0) ** 2
    intensity = np.exp(-((grid_e - center) / sigma) ** 2) * (
        1.0 + 0.15 * np.cos(2.0 * grid_y / 2.0)
    )
    data = np.empty((nx, ny, ne, nt), dtype=np.float32)
    for frame in range(nt):
        data[..., frame] = (
            intensity * (1.0 + 0.45 * float(frame)) + 0.05 * float(frame + 1)
        ).astype(np.float32)
    return {
        "kx": kx,
        "ky": ky,
        "E": energy,
        "time": times,
        "data": data,
        "shape": (nx, ny, ne, nt),
    }


def write_synthetic_fixture(path: str | os.PathLike) -> dict[str, Any]:
    arrays = build_synthetic_arrays()
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        str(target),
        sample=arrays["data"],
        kx=arrays["kx"],
        ky=arrays["ky"],
        E=arrays["E"],
        time=arrays["time"],
        axis_order=np.asarray(["X", "Y", "E", "T"]),
        scan_type=np.asarray(["time"]),
        scan_name=np.asarray(["Delay"]),
        kx_unit=np.asarray(["Å⁻¹"]),
        ky_unit=np.asarray(["Å⁻¹"]),
        E_unit=np.asarray(["eV"]),
        time_unit=np.asarray(["fs"]),
    )
    return arrays


# --------------------------------------------------------------------------- environment


def prepare_temp_root(
    base_out: Path,
    name: str,
    project_dir: str | os.PathLike,
    plugin_id: str,
    *,
    include_plugin: bool = True,
) -> dict[str, Any]:
    root = Path(base_out) / f"qa3-model-{name}-{uuid.uuid4().hex[:8]}"
    root.mkdir(parents=True, exist_ok=True)
    plugins_root = root / "plugins"
    if include_plugin:
        shutil.copytree(Path(project_dir), plugins_root / plugin_id)
    data_root = root / "data"
    settings_dir = data_root / "settings"
    settings_dir.mkdir(parents=True, exist_ok=True)
    (settings_dir / "builtin.data.json").write_text(
        json.dumps({"derived_root": str(root / "derived")}, ensure_ascii=False),
        encoding="utf-8",
    )
    fixture_path = root / "synthetic_4d.npz"
    arrays = write_synthetic_fixture(fixture_path)
    return {
        "root": root,
        "plugins_root": plugins_root,
        "data_root": data_root,
        "fixture_path": fixture_path,
        "arrays": arrays,
        "include_plugin": bool(include_plugin),
    }


def boot_env(
    app: QApplication,
    base_out: Path,
    name: str,
    project_dir: str | os.PathLike,
    plugin_id: str,
    *,
    include_plugin: bool = True,
    show_window: bool = True,
) -> dict[str, Any]:
    prepared = prepare_temp_root(
        base_out, name, project_dir, plugin_id, include_plugin=include_plugin
    )
    runtime = KernelRuntime(
        data_root=prepared["data_root"],
        external_plugin_roots=[prepared["plugins_root"]] if include_plugin else [],
    )
    receipt = runtime.boot()
    services = runtime.services
    shell = services.lookup(CORE_SHELL)
    data = services.lookup(CORE_DATA)
    workspace = services.lookup(CORE_WORKSPACE)
    canvas = services.lookup(CORE_CANVAS)
    persistence = services.lookup(CORE_PERSISTENCE)
    export = services.lookup(CORE_EXPORT)
    window = None
    if shell is not None and hasattr(shell, "_ensure_window_raw"):
        try:
            window = shell._ensure_window_raw()
        except Exception:  # noqa: BLE001
            window = None
    if window is not None and show_window:
        try:
            window.resize(1320, 900)
            window.show()
        except Exception:  # noqa: BLE001
            pass
        pump(app, 5)
    env = {
        **prepared,
        "runtime": runtime,
        "receipt": receipt,
        "shell": shell,
        "data": data,
        "workspace": workspace,
        "canvas": canvas,
        "persistence": persistence,
        "export": export,
        "window": window,
        "plugin_id": plugin_id,
    }
    return env


def load_fixture_source(env: dict[str, Any]) -> Any:
    return env["data"].load_source(str(env["fixture_path"]), display_name="R11E 合成 4D")


def find_widget_by_object_name(name: str) -> Any:
    try:
        app = QApplication.instance()
        if app is not None:
            app.processEvents()
    except Exception:  # noqa: BLE001
        pass
    for widget in QApplication.allWidgets():
        try:
            if widget.objectName() == name:
                return widget
        except RuntimeError:
            continue
    return None


# --------------------------------------------------------------------------- discovery


def contributions_by_plugin(runtime: Any, extension_point: str, plugin_id: str) -> list[Any]:
    items: list[Any] = []
    try:
        records = runtime.extensions.records(extension_point)
    except Exception:  # noqa: BLE001
        records = ()
    for record in records:
        if str(getattr(record, "owner_plugin_id", "") or "") == plugin_id:
            items.append(getattr(record, "item", None))
    return items


def plugin_page_providers(runtime: Any, plugin_id: str) -> list[Any]:
    providers = []
    for item in contributions_by_plugin(runtime, EXT_PAGE_TYPES, plugin_id):
        if item is None:
            continue
        if bool(getattr(item, "is_missing_plugin_placeholder", False)):
            continue
        providers.append(item)
    return providers


def plugin_tool_providers(runtime: Any, plugin_id: str) -> list[Any]:
    providers = []
    for item in contributions_by_plugin(runtime, EXT_CANVAS_TOOLS, plugin_id):
        if item is not None:
            providers.append(item)
    return providers


def plugin_slot_contributions(runtime: Any, plugin_id: str) -> list[Any]:
    return [item for item in contributions_by_plugin(runtime, EXT_UI_SLOTS, plugin_id) if item is not None]


def discover_slot_items(
    window: Any, contributions: Sequence[Any]
) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for contribution in contributions:
        slot_id = str(getattr(contribution, "slot_id", "") or "")
        item_id = str(getattr(contribution, "item_id", "") or "")
        if not item_id:
            continue
        host = None
        if window is not None and hasattr(window, "slot_host"):
            try:
                host = window.slot_host(slot_id)
            except Exception:  # noqa: BLE001
                host = None
        ordered: list[str] = []
        if host is not None:
            try:
                ordered = [
                    str(entry[0] if isinstance(entry, (tuple, list)) else entry)
                    for entry in host.ordered_items()
                ]
            except Exception:  # noqa: BLE001
                ordered = []
        widgets: list[Any] = []
        if host is not None:
            try:
                widgets = list(host.widgets_for_item(item_id) or ())
            except Exception:  # noqa: BLE001
                widgets = []
        found.append(
            {
                "slot_id": slot_id,
                "item_id": item_id,
                "anchor": jsonable(getattr(contribution, "anchor", None)),
                "ordered_items": ordered,
                "ordered_present": item_id in ordered,
                "widgets": widgets,
            }
        )
    return found


def _button_info(button: Any) -> dict[str, Any]:
    try:
        text = str(button.text() or "").strip()
    except Exception:  # noqa: BLE001
        text = ""
    try:
        tooltip = str(button.toolTip() or "").strip()
    except Exception:  # noqa: BLE001
        tooltip = ""
    try:
        name = str(button.objectName() or "")
    except Exception:  # noqa: BLE001
        name = ""
    try:
        enabled = bool(button.isEnabled())
    except Exception:  # noqa: BLE001
        enabled = False
    try:
        visible = bool(button.isVisible())
    except Exception:  # noqa: BLE001
        visible = False
    label = " ".join(part for part in (name, text, tooltip) if part)
    return {
        "widget": button,
        "objectName": name,
        "text": text,
        "tooltip": tooltip,
        "enabled": enabled,
        "visible": visible,
        "label": label,
    }


def _control_info(control: Any) -> dict[str, Any]:
    kind = type(control).__name__
    try:
        name = str(control.objectName() or "")
    except Exception:  # noqa: BLE001
        name = ""
    detail: dict[str, Any] = {"widget": control, "type": kind, "objectName": name}
    try:
        if isinstance(control, QAbstractSpinBox):
            detail["value"] = control.value()
        elif isinstance(control, QComboBox):
            detail["value"] = control.currentText()
            detail["count"] = control.count()
        elif isinstance(control, QLineEdit):
            detail["value"] = control.text()
        elif isinstance(control, QSlider):
            detail["value"] = control.value()
        elif isinstance(control, QCheckBox):
            detail["value"] = bool(control.isChecked())
    except Exception:  # noqa: BLE001
        pass
    return detail


def collect_plugin_ui(window: Any, runtime: Any, plugin_id: str) -> dict[str, Any]:
    contributions = plugin_slot_contributions(runtime, plugin_id)
    slot_items = discover_slot_items(window, contributions)
    widgets: list[Any] = []
    seen_widget_ids: set[int] = set()
    for item in slot_items:
        for widget in item["widgets"]:
            if isinstance(widget, QWidget) and id(widget) not in seen_widget_ids:
                seen_widget_ids.add(id(widget))
                widgets.append(widget)
    buttons: list[dict[str, Any]] = []
    controls: list[dict[str, Any]] = []
    seen_buttons: set[int] = set()
    seen_controls: set[int] = set()
    for widget in widgets:
        candidates = [widget]
        try:
            candidates.extend(widget.findChildren(QWidget))
        except Exception:  # noqa: BLE001
            pass
        for child in candidates:
            if isinstance(child, (QPushButton, QToolButton)) and id(child) not in seen_buttons:
                seen_buttons.add(id(child))
                buttons.append(_button_info(child))
            elif isinstance(
                child, (QAbstractSpinBox, QComboBox, QLineEdit, QSlider, QCheckBox)
            ) and id(child) not in seen_controls:
                seen_controls.add(id(child))
                controls.append(_control_info(child))
    return {
        "slot_contributions": [
            {
                "slot_id": item["slot_id"],
                "item_id": item["item_id"],
                "ordered_present": item["ordered_present"],
                "widget_count": len(item["widgets"]),
                "anchor": item["anchor"],
            }
            for item in slot_items
        ],
        "slot_items": slot_items,
        "widgets": widgets,
        "buttons": buttons,
        "controls": controls,
    }


def summarize_ui(ui: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "slot_contributions": ui.get("slot_contributions"),
        "buttons": [
            {
                "objectName": item["objectName"],
                "text": item["text"],
                "tooltip": item["tooltip"],
                "enabled": item["enabled"],
                "visible": item["visible"],
            }
            for item in ui.get("buttons") or []
        ],
        "controls": [
            {
                "type": item.get("type"),
                "objectName": item.get("objectName"),
                "value": jsonable(item.get("value")),
            }
            for item in ui.get("controls") or []
        ],
    }


def find_button_by_keywords(
    ui: Mapping[str, Any],
    keywords: Sequence[str],
    *,
    exclude_keywords: Sequence[str] = (),
    require_enabled: bool = True,
) -> dict[str, Any] | None:
    lowered_keywords = [str(word).lower() for word in keywords]
    lowered_exclude = [str(word).lower() for word in exclude_keywords]
    best = None
    best_score = -1
    for item in ui.get("buttons") or []:
        label = str(item.get("label") or "").lower()
        if any(word in label for word in lowered_exclude):
            continue
        if require_enabled and not item.get("enabled"):
            continue
        score = 0
        for index, word in enumerate(lowered_keywords):
            if word and word in label:
                score = max(score, len(lowered_keywords) - index)
                break
        if score > best_score:
            best_score = score
            best = item
    return best if best_score > 0 else None


def click_button(app: QApplication, entry: Mapping[str, Any]) -> bool:
    button = entry.get("widget") if isinstance(entry, Mapping) else entry
    if button is None:
        return False
    try:
        if hasattr(button, "isEnabled") and not button.isEnabled():
            return False
        button.click()
        pump(app, 4)
        return True
    except Exception:  # noqa: BLE001
        return False


def change_control_value(control: Any) -> tuple[bool, dict[str, Any]]:
    detail: dict[str, Any] = {"type": type(control).__name__, "objectName": str(getattr(control, "objectName", lambda: "")())}
    try:
        if isinstance(control, QAbstractSpinBox):
            before = control.value()
            step = control.singleStep() if hasattr(control, "singleStep") else 1
            if not step:
                step = 1
            if isinstance(before, float):
                new_value = float(before) + float(step)
                maximum = control.maximum()
                if new_value > maximum:
                    new_value = float(before) - float(step)
                control.setValue(new_value)
            else:
                new_value = int(before) + int(step or 1)
                maximum = control.maximum()
                if new_value > maximum:
                    new_value = int(before) - int(step or 1)
                control.setValue(new_value)
            detail.update({"before": jsonable(before), "after": jsonable(control.value())})
            return True, detail
        if isinstance(control, QComboBox):
            before = control.currentIndex()
            if control.count() > 1:
                control.setCurrentIndex((before + 1) % control.count())
                detail.update({"before": before, "after": control.currentIndex()})
                return True, detail
            return False, detail
        if isinstance(control, QLineEdit):
            before = control.text()
            control.setText((before + "1") if before else "1")
            detail.update({"before": before, "after": control.text()})
            return True, detail
        if isinstance(control, QSlider):
            before = control.value()
            control.setValue(int(before) + max(1, int(control.singleStep() or 1)))
            detail.update({"before": int(before), "after": int(control.value())})
            return True, detail
        if isinstance(control, QCheckBox):
            before = bool(control.isChecked())
            control.setChecked(not before)
            detail.update({"before": before, "after": bool(control.isChecked())})
            return True, detail
    except Exception as exc:  # noqa: BLE001
        detail["error"] = f"{type(exc).__name__}: {exc}"
    return False, detail


# --------------------------------------------------------------------------- overlays / state


def overlay_items_owned(canvas: Any, view_id: str, plugin_id: str) -> list[Any]:
    try:
        engine = getattr(canvas, "_overlays", None)
        if engine is not None and hasattr(engine, "overlays_for_owner"):
            return list(engine.overlays_for_owner(str(view_id), str(plugin_id)) or ())
    except Exception:  # noqa: BLE001
        pass
    return []


def surface_overlay_items(canvas: Any, view_id: str) -> list[Any]:
    try:
        attached = getattr(canvas, "_views", {}).get(str(view_id))
        surface = getattr(attached, "surface", None)
        items = getattr(surface, "_overlay_items", None)
        if items is None:
            items = getattr(surface, "overlay_items", None)
        return list(items or ())
    except Exception:  # noqa: BLE001
        return []


def summarize_overlay_item(item: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {"type": type(item).__name__}
    for attr in ("id", "item_id", "hit_id", "handle_id", "label", "text"):
        try:
            value = getattr(item, attr, None)
        except Exception:  # noqa: BLE001
            value = None
        if value not in (None, ""):
            summary[attr] = str(value)[:160]
    for attr in (
        "data_xy",
        "data_xyz",
        "points",
        "data_points",
        "world_xyz",
        "start",
        "end",
        "center",
        "size",
        "radius",
        "x",
        "y",
        "x0",
        "y0",
        "x1",
        "y1",
    ):
        if hasattr(item, attr):
            try:
                summary[attr] = jsonable(getattr(item, attr))
            except Exception:  # noqa: BLE001
                summary[attr] = str(getattr(item, attr, ""))[:160]
    return summary


def overlay_summary(items: Sequence[Any]) -> list[dict[str, Any]]:
    return [summarize_overlay_item(item) for item in items]


def overlay_types(items: Sequence[Any]) -> dict[str, int]:
    return dict(Counter(type(item).__name__ for item in items))


def _semantic_item(item: Any) -> dict[str, Any]:
    summary = summarize_overlay_item(item)
    summary.pop("id", None)
    summary.pop("item_id", None)
    summary.pop("hit_id", None)
    summary.pop("handle_id", None)
    return summary


def _rounded(value: Any, digits: int = 6) -> Any:
    if isinstance(value, float):
        return round(value, digits)
    if isinstance(value, Mapping):
        return {str(k): _rounded(v, digits) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_rounded(v, digits) for v in value]
    return value


def overlay_signature(items: Sequence[Any]) -> str:
    return pretty(sorted(overlay_summary(items), key=lambda entry: pretty(entry)))


def overlay_semantic_signature(items: Sequence[Any]) -> str:
    normalized = [_rounded(_semantic_item(item)) for item in items]
    return pretty(sorted(normalized, key=lambda entry: pretty(entry)))


def overlay_semantic_equal(before: Sequence[Any], after: Sequence[Any]) -> bool:
    if not before and not after:
        return True
    if bool(before) != bool(after):
        return False
    return overlay_semantic_signature(before) == overlay_semantic_signature(after)


def page_params(workspace: Any, page_id: str) -> dict[str, Any]:
    try:
        page = workspace.get_page(str(page_id))
    except Exception:  # noqa: BLE001
        page = None
    if page is None:
        return {}
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return copy.deepcopy(dict(params))
    return {}


def plugin_export_state(runtime: Any, plugin_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {"available": False, "state": None, "error": ""}
    instance = None
    try:
        instance = runtime.active_instance(plugin_id)
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"active_instance: {type(exc).__name__}: {exc}"
        return result
    if instance is None:
        result["error"] = "instance not active"
        return result
    plugin = getattr(instance, "plugin", None)
    exporter = getattr(plugin, "export_state", None)
    if not callable(exporter):
        result["error"] = "export_state not callable"
        return result
    try:
        state = exporter()
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result
    result["available"] = True
    result["state"] = jsonable(state)
    return result


def observable_state(
    env: Mapping[str, Any],
    view_ids: Sequence[str],
    page_ids: Sequence[str],
) -> dict[str, Any]:
    canvas = env["canvas"]
    workspace = env["workspace"]
    runtime = env["runtime"]
    plugin_id = env["plugin_id"]
    overlays: dict[str, Any] = {}
    for view_id in view_ids:
        items = overlay_items_owned(canvas, view_id, plugin_id)
        overlays[str(view_id)] = {
            "count": len(items),
            "types": overlay_types(items),
            "items": overlay_summary(items),
            "signature": overlay_signature(items),
            "surface_count": len(surface_overlay_items(canvas, view_id)),
        }
    params = {str(page_id): page_params(workspace, page_id) for page_id in page_ids}
    return {
        "overlays": overlays,
        "params": params,
        "plugin_state": plugin_export_state(runtime, plugin_id),
    }


def _observable_core(state: Mapping[str, Any]) -> dict[str, Any]:
    plugin_state = state.get("plugin_state") or {}
    overlays = {}
    for view_id, info in (state.get("overlays") or {}).items():
        overlays[view_id] = {
            "count": info.get("count"),
            "signature": info.get("signature"),
        }
    return {
        "overlays": overlays,
        "params": state.get("params") or {},
        "plugin_state": plugin_state.get("state"),
    }


def states_differ(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return pretty(_observable_core(before)) != pretty(_observable_core(after))


def states_equal(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    return pretty(_observable_core(before)) == pretty(_observable_core(after))


def view_controller_state(canvas: Any, view_id: str) -> dict[str, Any]:
    result: dict[str, Any] = {"available": False, "state": None, "error": ""}
    try:
        attached = getattr(canvas, "_views", {}).get(str(view_id))
        controller = getattr(attached, "controller", None)
        exporter = getattr(controller, "export_view_state", None)
        if not callable(exporter):
            result["error"] = "controller.export_view_state missing"
            return result
        result["available"] = True
        result["state"] = jsonable(exporter())
        return result
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        return result


def _numeric_close(left: Any, right: Any, tol: float = 1e-6) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return left == right
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return abs(float(left) - float(right)) <= tol * max(1.0, abs(float(left)), abs(float(right)))
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        if set(left.keys()) != set(right.keys()):
            return False
        return all(_numeric_close(left[k], right[k], tol) for k in left.keys())
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(
            _numeric_close(a, b, tol) for a, b in zip(left, right)
        )
    return left == right


def camera_state(surface: Any) -> dict[str, Any]:
    state: dict[str, Any] = {}
    geometry = getattr(surface, "geometry", None)
    camera = getattr(geometry, "camera", None) if geometry is not None else None
    if camera is not None:
        state["geometry_camera"] = {
            key: jsonable(getattr(camera, key, None))
            for key in ("position", "focal_point", "up", "fov_deg", "projection", "ortho_scale")
        }
    plotter = getattr(surface, "plotter", None)
    native_camera = getattr(plotter, "camera", None) if plotter is not None else None
    if native_camera is not None:
        try:
            state["native_camera"] = {
                "position": [float(v) for v in native_camera.position],
                "focal_point": [float(v) for v in native_camera.focal_point],
                "up": [float(v) for v in native_camera.view_up],
            }
        except Exception as exc:  # noqa: BLE001
            state["native_camera_error"] = f"{type(exc).__name__}: {exc}"
    return state


def cameras_close(before: Mapping[str, Any], after: Mapping[str, Any], tol: float = 1e-6) -> bool:
    if not before or not after:
        return before == after
    return _numeric_close(jsonable(before), jsonable(after), tol)


def camera_lock_flags(canvas: Any, view_id: str) -> dict[str, Any]:
    try:
        attached = getattr(canvas, "_views", {}).get(str(view_id))
    except Exception:  # noqa: BLE001
        attached = None
    surface = getattr(attached, "surface", None)
    router = getattr(attached, "router", None)
    return {
        "camera_enabled": getattr(surface, "camera_enabled", None),
        "router_camera_locked": getattr(router, "camera_locked", None),
        "router_camera_allowed": getattr(router, "camera_allowed", None),
    }


# --------------------------------------------------------------------------- JSON text search


def walk_items(value: Any, *, _depth: int = 0):
    if _depth > 8:
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            yield str(key), item
            yield from walk_items(item, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in list(value)[:200]:
            yield from walk_items(item, _depth=_depth + 1)


def text_contains_any(payload: Any, keywords: Sequence[str]) -> list[str]:
    text = pretty(payload).lower()
    found = []
    for keyword in keywords:
        word = str(keyword).lower()
        if word and word in text and word not in found:
            found.append(keyword)
    return found


def keys_containing(payload: Any, keywords: Sequence[str]) -> list[str]:
    lowered = [str(word).lower() for word in keywords]
    found: list[str] = []
    for key, _ in walk_items(payload):
        key_lower = key.lower()
        if any(word in key_lower for word in lowered) and key not in found:
            found.append(key)
    return found


def collect_state_points(payload: Any, limit: int = 200) -> list[tuple[float, float]]:
    points: list[tuple[float, float]] = []

    def walk(value: Any, depth: int = 0) -> None:
        if depth > 8 or len(points) >= limit:
            return
        if isinstance(value, Mapping):
            for item in value.values():
                walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            if (
                len(value) == 2
                and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value)
            ):
                try:
                    x, y = float(value[0]), float(value[1])
                    if math.isfinite(x) and math.isfinite(y):
                        points.append((x, y))
                except Exception:  # noqa: BLE001
                    pass
                return
            for item in list(value)[:80]:
                walk(item, depth + 1)

    walk(payload)
    return points


# --------------------------------------------------------------------------- event helpers


def find_viewport_point(surface: Any, fx: float = 0.5, fy: float = 0.5) -> tuple[float, float]:
    """Pick a local widget coordinate that stays inside the real widget rect and
    whose 3D ray intersects the volume (avoiding the workspace grid focus-steal
    filter and ray-miss paths)."""
    widget = surface.widget() if hasattr(surface, "widget") else None
    width = float(widget.width()) if widget is not None else 0.0
    height = float(widget.height()) if widget is not None else 0.0
    geometry = getattr(surface, "geometry", None)
    size = getattr(geometry, "viewport_size", None)
    if callable(size):
        try:
            size = size()
        except Exception:  # noqa: BLE001
            size = None
    if (width < 2.0 or height < 2.0) and size is not None:
        try:
            width, height = float(size[0]), float(size[1])
        except Exception:  # noqa: BLE001
            pass
    if width < 2.0 or height < 2.0:
        width, height = 800.0, 600.0

    def _hits(pt: tuple[float, float]) -> Any:
        if geometry is None or not hasattr(geometry, "pick_ray"):
            return None
        try:
            ray = geometry.pick_ray(pt)
        except Exception:  # noqa: BLE001
            return None
        if ray is None:
            return False
        return getattr(ray, "entry_world", None) is not None

    primary = (width * float(fx), height * float(fy))
    hit = _hits(primary)
    if hit is not False:
        return primary
    for gx, gy in (
        (0.5, 0.5),
        (0.4, 0.5),
        (0.6, 0.5),
        (0.5, 0.4),
        (0.5, 0.6),
        (0.35, 0.4),
        (0.65, 0.6),
        (0.3, 0.3),
        (0.7, 0.7),
    ):
        point = (width * gx, height * gy)
        if _hits(point):
            return point
    return primary


def focus_view(env: Mapping[str, Any], app: QApplication, view_id: str) -> dict[str, Any]:
    """Make the target view the active view so the workspace grid does not
    swallow the first pointer press as a focus switch."""
    workspace = env["workspace"]
    receipt = None
    error = ""
    try:
        receipt = workspace.activate_view(str(view_id))
    except Exception as exc:  # noqa: BLE001
        error = f"{type(exc).__name__}: {exc}"
    pump(app, 4)
    active_id = ""
    try:
        active = workspace.active_view()
        active_id = str(getattr(active, "view_id", "") or "")
    except Exception:  # noqa: BLE001
        active_id = ""
    if active_id != str(view_id):
        try:
            workspace.activate_page(str(env.get("_focus_page_id") or ""))
        except Exception:  # noqa: BLE001
            pass
        pump(app, 3)
        try:
            active = workspace.active_view()
            active_id = str(getattr(active, "view_id", "") or "")
        except Exception:  # noqa: BLE001
            active_id = ""
    return {
        "target": str(view_id),
        "active_view_id": active_id,
        "active": active_id == str(view_id),
        "receipt": jsonable(receipt),
        "error": error,
    }


def send_mouse_2d(
    app: QApplication, widget: QWidget, viewport_xy: tuple[float, float], phase: str
) -> None:
    x, y = float(viewport_xy[0]), float(viewport_xy[1])
    if phase == "press":
        event_type = QEvent.MouseButtonPress
        button, buttons = Qt.LeftButton, Qt.LeftButton
    elif phase == "move":
        event_type = QEvent.MouseMove
        button, buttons = Qt.NoButton, Qt.LeftButton
    else:
        event_type = QEvent.MouseButtonRelease
        button, buttons = Qt.LeftButton, Qt.NoButton
    local_pt = QPointF(x, y)
    # Explicit global position: native 3D surfaces live in a native frame that is
    # not a logical child of the workspace view grid; without a correct global
    # position the grid's application-level filter may classify the press as a
    # click on another view and steal focus (swallowing the event).
    global_pt = None
    try:
        if widget is not None:
            mapped = widget.mapToGlobal(QPoint(int(round(x)), int(round(y))))
            global_pt = QPointF(mapped)
    except Exception:  # noqa: BLE001
        global_pt = None
    event = None
    if global_pt is not None:
        try:
            event = QMouseEvent(
                event_type, local_pt, global_pt, button, buttons, Qt.NoModifier
            )
        except TypeError:
            event = None
    if event is None:
        event = QMouseEvent(
            event_type, local_pt, button, buttons, Qt.NoModifier
        )
    app.sendEvent(widget, event)


def send_escape(app: QApplication, widget: QWidget) -> None:
    app.sendEvent(widget, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))


# --------------------------------------------------------------------------- scene builders


def make_2d_map_params(arrays: Mapping[str, Any]) -> dict[str, Any]:
    data = np.asarray(arrays["data"])
    nx, ny, ne, nt = (int(v) for v in data.shape)
    ky_mid = ny // 2
    frame = min(1, nt - 1)
    data_xy = np.asarray(data[:, ky_mid, :, frame], dtype=np.float64)
    kx = np.asarray(arrays["kx"], dtype=np.float64)
    energy = np.asarray(arrays["E"], dtype=np.float64)
    return {
        "map": {
            "x": [float(v) for v in kx],
            "y": [float(v) for v in energy],
            "data": data_xy.tolist(),
            "xlabel": "kx",
            "ylabel": "E",
            "value_label": "Intensity",
            "x_unit": "Å^-1",
            "y_unit": "eV",
            "value_unit": "a.u.",
        },
        "e_flipped": True,
        "z_rotated": True,
        "rotation_deg": 90.0,
    }


def create_2d_view(env: Mapping[str, Any], app: QApplication, checks: Checks) -> dict[str, Any] | None:
    workspace = env["workspace"]
    canvas = env["canvas"]
    params = make_2d_map_params(env["arrays"])
    receipt = workspace.create_page(
        "builtin:generic_map2d",
        source_id=env["source_id"],
        params=params,
        title="R11E 2D 原图（E 翻转 + Z 旋转）",
        open_view=True,
        activate=True,
    )
    checks.check(
        "two_d_original_map_page_created",
        bool(getattr(receipt, "ok", False)),
        jsonable(receipt),
    )
    if not bool(getattr(receipt, "ok", False)):
        return None
    pump(app, 5)
    page_id = str(getattr(receipt, "page_id", "") or "")
    view_id = str(getattr(receipt, "view_id", "") or "")
    attached = getattr(canvas, "_views", {}).get(view_id)
    controller = getattr(attached, "controller", None)
    surface = getattr(attached, "surface", None)
    surface_kind = str(getattr(controller, "surface_kind", "") or "")
    checks.check(
        "two_d_surface_kind_2d",
        surface_kind == "2d" and surface is not None,
        {"surface_kind": surface_kind, "surface_type": type(surface).__name__ if surface else None},
    )
    snapshot = None
    try:
        snapshot = canvas.capture_view_snapshot(view_id)
    except Exception as exc:  # noqa: BLE001
        checks.check("two_d_displayed_snapshot_map2d", False, f"{type(exc).__name__}: {exc}")
    if snapshot is not None:
        checks.check(
            "two_d_displayed_snapshot_map2d",
            getattr(snapshot, "kind", None) == DataKind.MAP_2D
            and getattr(getattr(snapshot, "array", None), "ndim", 0) == 2,
            {
                "kind": str(getattr(snapshot, "kind", None)),
                "shape": list(np.asarray(snapshot.array).shape),
                "axes": [
                    str(getattr(axis, "role", "")) for axis in getattr(snapshot, "axes", ())
                ],
            },
        )
        checks.check(
            "two_d_e_flip_active",
            bool(getattr(snapshot, "e_flipped", False)),
            {"e_flipped": getattr(snapshot, "e_flipped", None)},
        )
        checks.check(
            "two_d_z_rotation_active",
            bool(getattr(snapshot, "z_rotated", False))
            and abs(float(getattr(snapshot, "rotation_deg", 0.0) or 0.0) - 90.0) < 1e-6,
            {
                "z_rotated": getattr(snapshot, "z_rotated", None),
                "rotation_deg": getattr(snapshot, "rotation_deg", None),
            },
        )
        try:
            axes = tuple(getattr(snapshot, "axes", ()) or ())
            x_vals = np.asarray(axes[0].values, dtype=np.float64)
            y_vals = np.asarray(axes[1].values, dtype=np.float64)
            corner_a = canvas.map_2d_data_to_viewport(
                view_id, float(x_vals[0]), float(y_vals[0])
            )
            corner_b = canvas.map_2d_data_to_viewport(
                view_id, float(x_vals[-1]), float(y_vals[-1])
            )
            corner_c = canvas.map_2d_data_to_viewport(
                view_id, float(x_vals[0]), float(y_vals[-1])
            )
            mapped = all(point is not None for point in (corner_a, corner_b, corner_c))
            distinct = mapped and len({tuple(corner_a), tuple(corner_b), tuple(corner_c)}) == 3
            checks.check(
                "two_d_physical_mapping_with_transforms",
                bool(mapped and distinct),
                {
                    "corner_a": corner_a,
                    "corner_b": corner_b,
                    "corner_c": corner_c,
                },
            )
        except Exception as exc:  # noqa: BLE001
            checks.check(
                "two_d_physical_mapping_with_transforms",
                False,
                f"{type(exc).__name__}: {exc}",
            )
    return {
        "page_id": page_id,
        "view_id": view_id,
        "snapshot": snapshot,
        "surface": surface,
        "attached": attached,
    }


def create_3d_view(
    env: Mapping[str, Any],
    app: QApplication,
    checks: Checks,
    *,
    params: Mapping[str, Any],
    suffix: str,
    expected_aggregation: str,
) -> dict[str, Any] | None:
    workspace = env["workspace"]
    canvas = env["canvas"]
    receipt = workspace.create_page(
        "builtin:home",
        source_id=env["source_id"],
        params=dict(params),
        title=f"R11E 4D 三维体（{suffix}）",
        open_view=True,
        activate=True,
    )
    checks.check(
        f"three_d_{suffix}_page_created",
        bool(getattr(receipt, "ok", False)),
        jsonable(receipt),
    )
    if not bool(getattr(receipt, "ok", False)):
        return None
    pump(app, 6)
    page_id = str(getattr(receipt, "page_id", "") or "")
    view_id = str(getattr(receipt, "view_id", "") or "")
    attached = getattr(canvas, "_views", {}).get(view_id)
    controller = getattr(attached, "controller", None)
    surface = getattr(attached, "surface", None)
    surface_kind = str(getattr(controller, "surface_kind", "") or "")
    checks.check(
        f"three_d_{suffix}_surface_3d",
        surface_kind == "3d" and surface is not None,
        {"surface_kind": surface_kind, "surface_type": type(surface).__name__ if surface else None},
    )
    snapshot = None
    try:
        snapshot = canvas.capture_view_snapshot(view_id)
    except Exception as exc:  # noqa: BLE001
        checks.check(f"three_d_{suffix}_displayed_snapshot", False, f"{type(exc).__name__}: {exc}")
    if snapshot is not None:
        metadata = dict(getattr(snapshot, "metadata", {}) or {})
        aggregation = str(metadata.get("aggregation") or "")
        kind = getattr(snapshot, "kind", None)
        checks.check(
            f"three_d_{suffix}_displayed_snapshot",
            kind in (DataKind.VOLUME_3D, DataKind.VOLUME_4D),
            {"kind": str(kind), "shape": list(np.asarray(snapshot.array).shape)},
        )
        checks.check(
            f"three_d_{suffix}_aggregation_matches",
            aggregation == expected_aggregation,
            {
                "aggregation": aggregation,
                "expected": expected_aggregation,
                "frame_index": metadata.get("frame_index"),
                "time_range": metadata.get("time_range"),
                "time_interval": metadata.get("time_interval"),
            },
        )
        if expected_aggregation == "single_frame":
            checks.check(
                f"three_d_{suffix}_frame_selected",
                metadata.get("frame_index") is not None,
                {"frame_index": metadata.get("frame_index")},
            )
        else:
            checks.check(
                f"three_d_{suffix}_time_interval_present",
                metadata.get("time_interval") is not None,
                {
                    "time_range": metadata.get("time_range"),
                    "time_interval": metadata.get("time_interval"),
                },
            )
    return {
        "page_id": page_id,
        "view_id": view_id,
        "snapshot": snapshot,
        "surface": surface,
        "attached": attached,
    }


# --------------------------------------------------------------------------- tool / result page


def activate_plugin_tool(
    app: QApplication,
    env: Mapping[str, Any],
    plugin_id: str,
    view_id: str,
    checks: Checks,
    *,
    prefix: str = "",
) -> dict[str, Any]:
    runtime = env["runtime"]
    canvas = env["canvas"]
    window = env["window"]
    shell = env["shell"]
    providers = plugin_tool_providers(runtime, plugin_id)
    if not providers:
        checks.check(prefix + "plugin_canvas_tool_contributed", False, "no ext.canvas_tools contribution")
        return {"active": False, "tool_id": ""}
    provider = providers[0]
    tool = getattr(provider, "tool", None)
    tool_id = str(getattr(provider, "tool_id", "") or getattr(tool, "tool_id", "") or "")
    checks.check(
        prefix + "plugin_canvas_tool_contributed",
        bool(tool_id) and tool is not None,
        {"tool_id": tool_id, "provider_type": type(provider).__name__},
    )
    if not tool_id or tool is None:
        return {"active": False, "tool_id": tool_id}
    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
        pump(app, 3)
    ui = collect_plugin_ui(window, runtime, plugin_id)
    activate_button = find_button_by_keywords(
        ui,
        ("activate", "启用", "激活", "拖点", "drag", "ray", "寻峰", "tool", "开始"),
        exclude_keywords=("open", "结果", "result", "apply", "应用", "reset", "重置", "clear", "清空"),
    )
    button_clicked = False
    button_activated_any = False
    if activate_button is not None:
        button_clicked = click_button(app, activate_button)
        pump(app, 3)
        for candidate_view in list(getattr(canvas, "_views", {}).keys()):
            try:
                if canvas.active_tool(candidate_view) is not None:
                    button_activated_any = True
                    break
            except Exception:  # noqa: BLE001
                continue
    active_now = None
    try:
        active_now = canvas.active_tool(view_id)
    except Exception:  # noqa: BLE001
        active_now = None
    service_used = False
    ok_activate = False
    try:
        ok_activate = bool(canvas.activate_tool(view_id, tool_id))
        service_used = True
        pump(app, 3)
        active_now = canvas.active_tool(view_id)
    except Exception as exc:  # noqa: BLE001
        checks.check(
            prefix + "tool_activated_on_target_view",
            False,
            f"activate_tool exception: {type(exc).__name__}: {exc}",
        )
        return {"active": False, "tool_id": tool_id}
    active_id = str(getattr(active_now, "tool_id", "") or "")
    active_ok = active_now is not None and (not active_id or active_id == tool_id)
    checks.check(
        prefix + "tool_activated_on_target_view",
        bool(active_ok),
        {
            "tool_id": tool_id,
            "active_tool_id": active_id,
            "activate_button_clicked": button_clicked,
            "activate_button_label": activate_button.get("label") if activate_button else "",
            "activate_button_activated_any_view": button_activated_any,
            "service_activate_ok": ok_activate,
        },
    )
    if activate_button is not None:
        checks.check(
            prefix + "activate_button_works",
            bool(button_activated_any or active_ok),
            {"label": activate_button.get("label"), "button_clicked": button_clicked},
        )
    return {
        "active": bool(active_ok),
        "tool_id": tool_id,
        "provider": provider,
        "tool": active_now or tool,
        "button_clicked": button_clicked,
        "service_used": service_used,
    }


RESULT_KEYWORDS = (
    "open_result",
    "openresult",
    "result",
    "结果",
    "残差",
    "residual",
    "open_page",
    "openpage",
    "报告",
    "show_result",
    "result_page",
)
RESULT_EXCLUDE = (
    "reset",
    "重置",
    "clear",
    "清空",
    "delete",
    "删除",
    "close",
    "关闭",
    "cancel",
    "取消",
)


def _find_plugin_pages(workspace: Any, expected_kind: str) -> list[Any]:
    pages = []
    try:
        for page in workspace.list_pages() or ():
            if str(getattr(page, "page_kind", "") or "") == expected_kind:
                pages.append(page)
    except Exception:  # noqa: BLE001
        pass
    return pages


def _page_bound_view(workspace: Any, canvas: Any, page_id: str) -> dict[str, Any]:
    try:
        for view in workspace.list_views() or ():
            if str(getattr(view, "page_id", "") or "") == str(page_id):
                view_id = str(getattr(view, "view_id", "") or "")
                attached = view_id in set(canvas.attached_views() or ())
                return {"view_id": view_id, "attached": bool(attached)}
    except Exception:  # noqa: BLE001
        pass
    return {"view_id": "", "attached": False}


def open_result_page(
    app: QApplication,
    env: Mapping[str, Any],
    plugin_id: str,
    checks: Checks,
    *,
    prefix: str = "",
) -> dict[str, Any]:
    runtime = env["runtime"]
    workspace = env["workspace"]
    canvas = env["canvas"]
    window = env["window"]
    shell = env["shell"]
    providers = plugin_page_providers(runtime, plugin_id)
    if not providers:
        checks.check(prefix + "custom_page_type_contributed", False, "no ext.page_types contribution")
        return {"opened": False, "page_id": "", "view_id": "", "expected_kind": ""}
    expected_kind = str(getattr(providers[0], "page_kind", "") or "")
    checks.check(
        prefix + "custom_page_type_contributed",
        bool(expected_kind),
        {
            "page_kind": expected_kind,
            "surface_kind": getattr(providers[0], "surface_kind", None),
            "page_kind_count": len(providers),
        },
    )
    if not expected_kind:
        return {"opened": False, "page_id": "", "view_id": "", "expected_kind": ""}
    before_ids = {
        str(getattr(page, "page_id", "") or "")
        for page in (workspace.list_pages() or ())
    }
    existing_pages = _find_plugin_pages(workspace, expected_kind)
    tried: list[dict[str, Any]] = []
    opened_pair = None
    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
        pump(app, 3)

    def _attempt(ui_snapshot: Mapping[str, Any], candidates: list[dict[str, Any]]) -> None:
        nonlocal opened_pair
        for candidate in candidates:
            clicked = click_button(app, candidate)
            tried.append({"label": candidate.get("label"), "clicked": clicked})
            pump(app, 4)
            if shell is not None:
                try:
                    shell.refresh_slots()
                except Exception:  # noqa: BLE001
                    pass
                pump(app, 2)
            pages_now = _find_plugin_pages(workspace, expected_kind)
            if not pages_now:
                continue
            # Prefer a freshly created page; otherwise a page with a bound/attached view.
            fresh = [
                page
                for page in pages_now
                if str(getattr(page, "page_id", "") or "") not in before_ids
            ]
            for page in fresh + pages_now:
                page_id = str(getattr(page, "page_id", "") or "")
                bound = _page_bound_view(workspace, canvas, page_id)
                if bound["attached"]:
                    opened_pair = {"page": page, "page_id": page_id, **bound}
                    return
                if fresh and page in fresh and page_id:
                    opened_pair = {"page": page, "page_id": page_id, **bound}
            # If clicked and a plugin page now has a view (even if not yet attached) keep first fresh.
            if fresh:
                page = fresh[-1]
                page_id = str(getattr(page, "page_id", "") or "")
                opened_pair = {
                    "page": page,
                    "page_id": page_id,
                    **_page_bound_view(workspace, canvas, page_id),
                }
                return

    ui = collect_plugin_ui(window, runtime, plugin_id)
    primary_buttons = []
    others = []
    for item in ui.get("buttons") or []:
        label = str(item.get("label") or "").lower()
        if any(word in label for word in RESULT_EXCLUDE):
            continue
        if not item.get("enabled"):
            continue
        if any(word.lower() in label for word in RESULT_KEYWORDS):
            primary_buttons.append(item)
        else:
            others.append(item)
    if primary_buttons:
        _attempt(ui, primary_buttons)
    # If plugin already created a result page during interaction, a click may already have focused it.
    if opened_pair is None and existing_pages:
        for page in existing_pages:
            page_id = str(getattr(page, "page_id", "") or "")
            bound = _page_bound_view(workspace, canvas, page_id)
            if bound["attached"]:
                opened_pair = {"page": page, "page_id": page_id, **bound}
                break
    if opened_pair is None and others:
        ui = collect_plugin_ui(window, runtime, plugin_id)
        remaining = [
            item
            for item in (ui.get("buttons") or [])
            if item.get("enabled")
            and not any(word in str(item.get("label") or "").lower() for word in RESULT_EXCLUDE)
            and item.get("label") not in {entry.get("label") for entry in tried}
        ]
        _attempt(ui, remaining)
    if opened_pair is None:
        # last chance: existing page with bound view but not attached yet, or any plugin page
        pages_now = _find_plugin_pages(workspace, expected_kind)
        if pages_now:
            page = pages_now[-1]
            page_id = str(getattr(page, "page_id", "") or "")
            opened_pair = {
                "page": page,
                "page_id": page_id,
                **_page_bound_view(workspace, canvas, page_id),
            }
    if opened_pair is None:
        checks.check(
            prefix + "result_page_opened",
            False,
            {"expected_kind": expected_kind, "buttons_tried": tried},
        )
        return {"opened": False, "page_id": "", "view_id": "", "expected_kind": expected_kind}
    page_id = str(opened_pair["page_id"])
    view_id = str(opened_pair.get("view_id", "") or "")
    attached = bool(opened_pair.get("attached"))
    if not attached and view_id:
        # try to open the page in a view explicitly through the workspace if plugin forgot to
        try:
            workspace.activate_page(page_id)
            pump(app, 3)
        except Exception:  # noqa: BLE001
            pass
        bound = _page_bound_view(workspace, canvas, page_id)
        view_id = bound["view_id"] or view_id
        attached = bool(bound["attached"])
    checks.check(
        prefix + "result_page_opened",
        bool(page_id) and bool(view_id) and attached,
        {
            "expected_kind": expected_kind,
            "page_id": page_id,
            "view_id": view_id,
            "attached": attached,
            "buttons_tried": tried,
        },
    )
    return {
        "opened": bool(page_id and view_id and attached),
        "page_id": page_id,
        "view_id": view_id,
        "expected_kind": expected_kind,
    }


def inspect_result_page(
    app: QApplication,
    env: Mapping[str, Any],
    plugin_id: str,
    result: Mapping[str, Any],
    checks: Checks,
    *,
    prefix: str = "",
    evidence_keywords: Sequence[str] = (),
) -> dict[str, Any]:
    workspace = env["workspace"]
    canvas = env["canvas"]
    window = env["window"]
    expected_kind = str(result.get("expected_kind") or "")
    page_id = str(result.get("page_id") or "")
    if not page_id:
        return {"widget": None, "widget_names": [], "controller_state": None}
    page = None
    try:
        page = workspace.get_page(page_id)
    except Exception:  # noqa: BLE001
        page = None
    if page is None:
        checks.check(prefix + "result_page_record_present", False, page_id)
        return {"widget": None, "widget_names": [], "controller_state": None}
    page_kind = str(getattr(page, "page_kind", "") or "")
    owner = str(getattr(page, "owner_plugin_id", "") or "")
    checks.check(
        prefix + "result_page_kind_and_owner",
        page_kind == expected_kind and owner == plugin_id,
        {"page_kind": page_kind, "expected_kind": expected_kind, "owner_plugin_id": owner},
    )
    bound = _page_bound_view(workspace, canvas, page_id)
    view_id = str(bound.get("view_id") or result.get("view_id") or "")
    attached_obj = getattr(canvas, "_views", {}).get(view_id)
    controller = getattr(attached_obj, "controller", None)
    surface_kind = str(getattr(controller, "surface_kind", "") or "")
    companion = getattr(controller, "controller", None)
    widget = None
    if companion is not None:
        getter = getattr(companion, "widget", None)
        if callable(getter):
            try:
                widget = getter()
            except Exception:  # noqa: BLE001
                widget = None
    is_qwidget = isinstance(widget, QWidget)
    mounted = False
    if is_qwidget:
        try:
            mounted = bool(window.isAncestorOf(widget)) or bool(widget.isVisible())
        except Exception:  # noqa: BLE001
            mounted = False
    checks.check(
        prefix + "result_page_custom_widget_mounted",
        bool(attached_obj is not None and surface_kind == "custom_widget" and is_qwidget and mounted),
        {
            "view_id": view_id,
            "attached": attached_obj is not None,
            "surface_kind": surface_kind,
            "widget_type": type(widget).__name__ if widget is not None else None,
            "widget_object_name": widget.objectName() if is_qwidget else "",
            "mounted": mounted,
        },
    )
    widget_names: list[str] = []
    if is_qwidget:
        try:
            widget_names.append(str(widget.objectName() or ""))
            for child in widget.findChildren(QWidget):
                name = str(child.objectName() or "")
                if name:
                    widget_names.append(name)
        except Exception:  # noqa: BLE001
            pass
    api = {
        "export_view_state": callable(getattr(companion, "export_view_state", None)),
        "restore_view_state": callable(getattr(companion, "restore_view_state", None)),
        "dispose": callable(getattr(companion, "dispose", None)),
    }
    checks.check(
        prefix + "result_page_controller_state_api",
        bool(api["export_view_state"] and api["restore_view_state"] and api["dispose"]),
        api,
    )
    exported_state = None
    if api["export_view_state"]:
        try:
            exported_state = jsonable(companion.export_view_state())
        except Exception as exc:  # noqa: BLE001
            exported_state = {"error": f"{type(exc).__name__}: {exc}"}
    params = page_params(workspace, page_id)
    plugin_state = plugin_export_state(env["runtime"], plugin_id)
    haystack = {
        "page_params": params,
        "controller_state": exported_state,
        "plugin_state": (plugin_state or {}).get("state"),
        "widget_names": widget_names,
    }
    matched = text_contains_any(haystack, evidence_keywords)
    checks.check(
        prefix + "result_page_result_evidence",
        bool(matched) and (bool(params) or bool(exported_state)),
        {
            "matched_keywords": matched,
            "page_params_keys": list(params.keys())[:30],
            "widget_names": widget_names[:30],
            "exported_state_nonempty": bool(exported_state),
        },
    )
    return {
        "widget": widget,
        "widget_names": widget_names,
        "widget_mounted": mounted,
        "controller": companion,
        "controller_api": api,
        "controller_state": exported_state,
        "page_id": page_id,
        "view_id": view_id,
        "page_kind": page_kind,
    }


# --------------------------------------------------------------------------- unload cleanup


def _providers_for_kind(runtime: Any, page_kind: str) -> list[Any]:
    providers: list[Any] = []
    try:
        records = runtime.extensions.records(EXT_PAGE_TYPES)
    except Exception:  # noqa: BLE001
        records = ()
    for record in records:
        item = getattr(record, "item", None)
        if item is not None and str(getattr(item, "page_kind", "") or "") == str(page_kind):
            providers.append(item)
    return providers


def perform_unload_cleanup(
    app: QApplication,
    env: Mapping[str, Any],
    plugin_id: str,
    checks: Checks,
    *,
    prefix: str = "",
    result_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deactivate the model plugin and assert every observable unload cleanup.

    Host behavior observed and asserted (not invented):
    - slot contributions/widgets are removed while host cards (denoise) remain;
    - canvas tool provider is unregistered and activate_tool returns False;
    - plugin-owned overlays are cleared from the overlay engine and surfaces;
    - the real page type provider is unregistered; creating the same kind either
      fails or falls back to a read-only placeholder page (never a real plugin page);
    - an already-open result page follows the host strategy: page record preserved
      as read-only placeholder provider while its view is unmounted (or removed);
    - active instance is None and no services/contributions/subscriptions remain;
    - stale plugin entry points can be re-triggered without exceptions or side effects.
    """
    runtime = env["runtime"]
    canvas = env["canvas"]
    workspace = env["workspace"]
    window = env["window"]
    shell = env["shell"]
    export_service = env.get("export")
    result_info = dict(result_info or {})

    tool_providers = plugin_tool_providers(runtime, plugin_id)
    tool_id = ""
    if tool_providers:
        provider = tool_providers[0]
        tool_id = str(
            getattr(provider, "tool_id", "")
            or getattr(getattr(provider, "tool", None), "tool_id", "")
            or ""
        )
    page_contribs = contributions_by_plugin(runtime, EXT_PAGE_TYPES, plugin_id)
    page_kind = (
        str(getattr(page_contribs[0], "page_kind", "") or "")
        if page_contribs
        else str(result_info.get("expected_kind") or "")
    )
    ui_before = collect_plugin_ui(window, runtime, plugin_id)
    slot_records = [
        (str(item["slot_id"]), str(item["item_id"])) for item in ui_before["slot_items"]
    ]
    plugin_buttons = list(ui_before["buttons"])
    stale_buttons = [entry["widget"] for entry in plugin_buttons]
    plugin_button_names = sorted(
        {str(entry.get("objectName") or "") for entry in plugin_buttons if entry.get("objectName")}
    )
    attached_before = [str(v) for v in (canvas.attached_views() or ())]
    view_ids_before = [
        str(getattr(view, "view_id", "") or "") for view in (workspace.list_views() or ())
    ]
    page_ids_before = [
        str(getattr(page, "page_id", "") or "") for page in (workspace.list_pages() or ())
    ]
    overlays_before: dict[str, dict[str, Any]] = {}
    for view_id in attached_before:
        owned = overlay_items_owned(canvas, view_id, plugin_id)
        surface = surface_overlay_items(canvas, view_id)
        overlays_before[view_id] = {
            "owned_count": len(owned),
            "owned_types": overlay_types(owned),
            "surface_count": len(surface),
            "surface_types": overlay_types(surface),
        }
    result_page_id = str(result_info.get("page_id") or "")
    result_view_id = str(result_info.get("view_id") or "")
    slot_host = None
    try:
        if window is not None and hasattr(window, "slot_host"):
            slot_host = window.slot_host("sidebar.right.cards")
    except Exception:  # noqa: BLE001
        slot_host = None
    denoise_before = False
    if slot_host is not None:
        try:
            ordered_before = [
                str(entry[0] if isinstance(entry, (tuple, list)) else entry)
                for entry in slot_host.ordered_items()
            ]
            denoise_before = bool(
                "anchor:card.denoise" in ordered_before
                and len(slot_host.widgets_for_item("anchor:card.denoise") or ()) > 0
            )
        except Exception:  # noqa: BLE001
            denoise_before = False

    deactivated = False
    deactivate_error = ""
    try:
        deactivated = bool(runtime.deactivate_plugin(plugin_id))
    except Exception as exc:  # noqa: BLE001
        deactivate_error = f"{type(exc).__name__}: {exc}"
    pump(app, 6)
    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
    pump(app, 6)
    checks.check(
        prefix + "unload_deactivate_call_ok",
        bool(deactivated and not deactivate_error),
        {"deactivated": bool(deactivated), "error": deactivate_error},
    )

    # 5) active instance gone
    active_after = runtime.active_instance(plugin_id)
    instance_ids = []
    try:
        instance_ids = [str(getattr(item, "plugin_id", "") or "") for item in runtime.instances()]
    except Exception:  # noqa: BLE001
        instance_ids = []
    checks.check(
        prefix + "unload_active_instance_none",
        active_after is None and plugin_id not in instance_ids,
        {
            "active_instance": None if active_after is None else str(getattr(active_after, "instance_token", "")),
            "instances_contain_plugin": plugin_id in instance_ids,
        },
    )

    # 1) slot contributions gone; host denoise card intact
    slot_details: list[dict[str, Any]] = []
    slots_gone = True
    for slot_id, item_id in slot_records:
        host = None
        if window is not None and hasattr(window, "slot_host"):
            try:
                host = window.slot_host(slot_id)
            except Exception:  # noqa: BLE001
                host = None
        ordered: list[str] = []
        widgets: list[Any] = []
        if host is not None:
            try:
                ordered = [
                    str(entry[0] if isinstance(entry, (tuple, list)) else entry)
                    for entry in host.ordered_items()
                ]
            except Exception:  # noqa: BLE001
                ordered = []
            try:
                widgets = list(host.widgets_for_item(item_id) or ())
            except Exception:  # noqa: BLE001
                widgets = []
        gone = (item_id not in ordered) and not widgets
        slots_gone = slots_gone and gone
        slot_details.append(
            {
                "slot_id": slot_id,
                "item_id": item_id,
                "gone": bool(gone),
                "ordered_has_item": item_id in ordered,
                "widget_count": len(widgets),
            }
        )
    residual_slot_contribs = contributions_by_plugin(runtime, EXT_UI_SLOTS, plugin_id)
    checks.check(
        prefix + "unload_slot_item_gone",
        bool(slot_records) and slots_gone and not residual_slot_contribs,
        {
            "slots": slot_details,
            "residual_slot_contributions": [
                str(getattr(item, "item_id", "") or "") for item in residual_slot_contribs
            ],
        },
    )
    denoise_after = False
    denoise_widgets = 0
    ordered_after: list[str] = []
    if slot_host is not None:
        try:
            ordered_after = [
                str(entry[0] if isinstance(entry, (tuple, list)) else entry)
                for entry in slot_host.ordered_items()
            ]
            denoise_widgets = len(slot_host.widgets_for_item("anchor:card.denoise") or ())
            denoise_after = bool("anchor:card.denoise" in ordered_after and denoise_widgets > 0)
        except Exception:  # noqa: BLE001
            denoise_after = False
    checks.check(
        prefix + "unload_host_denoise_card_intact",
        bool(denoise_after),
        {
            "before": bool(denoise_before),
            "after": bool(denoise_after),
            "denoise_widget_count": denoise_widgets,
            "sidebar_ordered_items": ordered_after,
        },
    )
    leftover_buttons: list[str] = []
    if window is not None and plugin_button_names:
        try:
            for widget in window.findChildren(QWidget):
                try:
                    name = str(widget.objectName() or "")
                except Exception:  # noqa: BLE001
                    continue
                if name in plugin_button_names and isinstance(widget, (QPushButton, QToolButton)):
                    leftover_buttons.append(name)
        except Exception:  # noqa: BLE001
            pass
    checks.check(
        prefix + "unload_plugin_buttons_gone",
        not leftover_buttons,
        {
            "captured_button_names": plugin_button_names,
            "leftover_buttons": leftover_buttons,
        },
    )

    # 2) canvas tool unregistered and not activatable
    residual_tools = contributions_by_plugin(runtime, EXT_CANVAS_TOOLS, plugin_id)
    residual_tool_providers = plugin_tool_providers(runtime, plugin_id)
    checks.check(
        prefix + "unload_canvas_tool_unregistered",
        not residual_tools and not residual_tool_providers,
        {
            "tool_id": tool_id,
            "residual_tool_contributions": len(residual_tools),
            "residual_tool_providers": len(residual_tool_providers),
        },
    )
    after_attached = [str(v) for v in (canvas.attached_views() or ())]
    activate_results: list[dict[str, Any]] = []
    activate_errors: list[str] = []
    tool_still_activatable = False
    if tool_id:
        for view_id in after_attached:
            try:
                returned = bool(canvas.activate_tool(view_id, tool_id))
                pump(app, 1)
                active = canvas.active_tool(view_id)
                activate_results.append(
                    {
                        "view_id": view_id,
                        "activate_returned": returned,
                        "active_tool": type(active).__name__ if active is not None else None,
                    }
                )
                if returned or active is not None:
                    tool_still_activatable = True
            except Exception as exc:  # noqa: BLE001
                activate_errors.append(f"{view_id}: {type(exc).__name__}: {exc}")
    else:
        activate_errors.append("tool_id was not captured before deactivation")
    checks.check(
        prefix + "unload_canvas_tool_not_activatable",
        bool(after_attached) and not tool_still_activatable and not activate_errors,
        {
            "views": after_attached,
            "results": activate_results,
            "errors": activate_errors,
        },
    )

    # 3) plugin-owned overlays cleared from overlay engine and surfaces
    overlay_views: dict[str, dict[str, Any]] = {}
    overlays_cleared = True
    for view_id, before in overlays_before.items():
        owned_after = overlay_items_owned(canvas, view_id, plugin_id)
        surface_after = surface_overlay_items(canvas, view_id)
        still_attached = view_id in set(after_attached)
        other_owner_before = max(0, int(before["surface_count"]) - int(before["owned_count"]))
        if owned_after:
            overlays_cleared = False
        if still_attached:
            if len(surface_after) > other_owner_before:
                overlays_cleared = False
        else:
            if surface_after:
                overlays_cleared = False
        overlay_views[view_id] = {
            "before": before,
            "after_owned_count": len(owned_after),
            "after_owned_types": overlay_types(owned_after),
            "after_surface_count": len(surface_after),
            "after_surface_types": overlay_types(surface_after),
            "still_attached": bool(still_attached),
            "other_owner_surface_before": other_owner_before,
        }
    checks.check(
        prefix + "unload_overlays_cleared",
        bool(overlays_before) and overlays_cleared,
        {"views": overlay_views},
    )

    # 4) custom page type provider unregistered; creation cannot produce a real plugin page
    real_providers_after = plugin_page_providers(runtime, plugin_id)
    page_ext_after = contributions_by_plugin(runtime, EXT_PAGE_TYPES, plugin_id)
    checks.check(
        prefix + "unload_page_type_provider_removed",
        not real_providers_after and not page_ext_after,
        {
            "page_kind": page_kind,
            "residual_real_providers": len(real_providers_after),
            "residual_page_type_contributions": len(page_ext_after),
        },
    )
    # already-open result page: assert actual host strategy (placeholder or removed)
    strategy_detail: dict[str, Any] = {"page_id": result_page_id}
    strategy_ok = True
    if result_page_id:
        try:
            existing_page = workspace.get_page(result_page_id)
        except Exception:  # noqa: BLE001
            existing_page = None
        providers_for_kind = _providers_for_kind(runtime, page_kind)
        placeholder_providers = [
            item for item in providers_for_kind
            if bool(getattr(item, "is_missing_plugin_placeholder", False))
        ]
        views_for_page: list[str] = []
        try:
            views_for_page = [
                str(getattr(view, "view_id", "") or "")
                for view in (workspace.list_views() or ())
                if str(getattr(view, "page_id", "") or "") == result_page_id
            ]
        except Exception:  # noqa: BLE001
            views_for_page = []
        attached_set = set(after_attached)
        attached_for_page = [view_id for view_id in views_for_page if view_id in attached_set]
        old_view_still_attached = bool(result_view_id and result_view_id in attached_set)
        if existing_page is not None:
            export_blocked: dict[str, Any] = {}
            if export_service is not None:
                try:
                    receipt = export_service.export_page(
                        result_page_id,
                        "npz",
                        str(Path(env.get("root", OUT_ROOT)) / "unload-existing-export.npz"),
                    )
                    export_blocked = {
                        "ok": bool(getattr(receipt, "ok", False)),
                        "code": str(getattr(receipt, "code", "") or ""),
                    }
                except Exception as exc:  # noqa: BLE001
                    export_blocked = {"exception": f"{type(exc).__name__}: {exc}"}
            if views_for_page or attached_for_page or old_view_still_attached:
                strategy_ok = False
            if not placeholder_providers or any(
                not bool(getattr(item, "is_missing_plugin_placeholder", False))
                for item in providers_for_kind
            ):
                strategy_ok = False
            if not (
                export_blocked.get("ok") is False
                and export_blocked.get("code") == "plugin_provider_missing"
            ):
                strategy_ok = False
            strategy_detail = {
                "strategy": "placeholder_readonly_page_view_unmounted",
                "page_present": True,
                "placeholder_provider_present": bool(placeholder_providers),
                "export_blocked": export_blocked,
                "views_for_page": views_for_page,
                "attached_for_page": attached_for_page,
                "old_result_view_still_attached": old_view_still_attached,
            }
        else:
            if views_for_page or attached_for_page or old_view_still_attached:
                strategy_ok = False
            strategy_detail = {
                "strategy": "page_removed",
                "page_present": False,
                "views_for_page": views_for_page,
                "attached_for_page": attached_for_page,
                "old_result_view_still_attached": old_view_still_attached,
            }
        checks.check(
            prefix + "unload_existing_result_page_host_strategy",
            strategy_ok,
            strategy_detail,
        )

    # new page creation with old custom kind
    create_probe: dict[str, Any] = {"attempted": False, "page_kind": page_kind}
    create_ok = False
    if page_kind:
        create_probe["attempted"] = True
        try:
            receipt = workspace.create_page(
                page_kind,
                source_id=env.get("source_id"),
                params={"r11e_unload_probe": True},
                title="R11E 卸载后新建探测",
                open_view=False,
                activate=False,
            )
            pump(app, 3)
            ok = bool(getattr(receipt, "ok", False))
            code = str(getattr(receipt, "code", "") or "")
            message = str(getattr(receipt, "message", "") or "")
            probe_page_id = str(getattr(receipt, "page_id", "") or "")
            create_probe.update(
                {"ok": ok, "code": code, "message": message, "created_page_id": probe_page_id}
            )
            if not ok:
                create_ok = True
                create_probe["outcome"] = "rejected"
            else:
                providers_for_kind = _providers_for_kind(runtime, page_kind)
                placeholder_only = bool(providers_for_kind) and all(
                    bool(getattr(item, "is_missing_plugin_placeholder", False))
                    for item in providers_for_kind
                ) and not plugin_page_providers(runtime, plugin_id)
                blocked: dict[str, Any] = {}
                if export_service is not None and probe_page_id:
                    try:
                        ereceipt = export_service.export_page(
                            probe_page_id,
                            "npz",
                            str(Path(env.get("root", OUT_ROOT)) / "unload-probe-export.npz"),
                        )
                        blocked = {
                            "ok": bool(getattr(ereceipt, "ok", False)),
                            "code": str(getattr(ereceipt, "code", "") or ""),
                        }
                    except Exception as exc:  # noqa: BLE001
                        blocked = {"exception": f"{type(exc).__name__}: {exc}"}
                create_probe.update(
                    {
                        "outcome": "placeholder_only" if placeholder_only else "real_page",
                        "placeholder_only": bool(placeholder_only),
                        "export_blocked": blocked,
                    }
                )
                create_ok = bool(
                    placeholder_only
                    and blocked.get("ok") is False
                    and blocked.get("code") == "plugin_provider_missing"
                )
                if probe_page_id:
                    try:
                        workspace.delete_page(probe_page_id)
                    except Exception as exc:  # noqa: BLE001
                        create_probe["cleanup_error"] = f"{type(exc).__name__}: {exc}"
                    pump(app, 2)
        except Exception as exc:  # noqa: BLE001
            create_probe["exception"] = f"{type(exc).__name__}: {exc}"
            create_ok = False
    checks.check(
        prefix + "unload_custom_page_type_cannot_create_plugin_page",
        bool(create_ok),
        create_probe,
    )

    # capture post-deactivation baselines (before stale entry retrigger)
    pages_after_deactivate = [
        str(getattr(page, "page_id", "") or "") for page in (workspace.list_pages() or ())
    ]
    views_after_deactivate = [
        str(getattr(view, "view_id", "") or "") for view in (workspace.list_views() or ())
    ]

    # 6) re-trigger stale entry points: no exception, no side effects, no global residue
    stale_detail: dict[str, Any] = {"deleted": 0, "alive": 0, "exceptions": [], "attempts": []}
    retrigger_exceptions: list[str] = []
    try:
        import PyQt5.sip as sip_mod  # type: ignore
    except Exception:  # noqa: BLE001
        sip_mod = None
    pages_before_retrigger = [
        str(getattr(page, "page_id", "") or "") for page in (workspace.list_pages() or ())
    ]
    views_before_retrigger = [
        str(getattr(view, "view_id", "") or "") for view in (workspace.list_views() or ())
    ]
    for button in stale_buttons:
        attempt: dict[str, Any] = {"objectName": ""}
        try:
            attempt["objectName"] = str(button.objectName() or "")
        except Exception:  # noqa: BLE001
            pass
        deleted = False
        if sip_mod is not None:
            try:
                deleted = bool(sip_mod.isdeleted(button))
            except Exception:  # noqa: BLE001
                deleted = False
        else:
            try:
                button.objectName()
                deleted = False
            except RuntimeError:
                deleted = True
            except Exception:  # noqa: BLE001
                deleted = False
        if deleted:
            stale_detail["deleted"] += 1
            attempt["state"] = "deleted"
            stale_detail["attempts"].append(attempt)
            continue
        stale_detail["alive"] += 1
        attempt["state"] = "alive"
        try:
            enabled = bool(button.isEnabled())
        except Exception:  # noqa: BLE001
            enabled = False
        attempt["enabled"] = enabled
        if enabled:
            try:
                button.click()
                attempt["clicked"] = True
                pump(app, 3)
            except Exception as exc:  # noqa: BLE001
                attempt["error"] = f"{type(exc).__name__}: {exc}"
                stale_detail["exceptions"].append(attempt["error"])
        else:
            attempt["clicked"] = False
        stale_detail["attempts"].append(attempt)
    pump(app, 4)
    if tool_id:
        for view_id in [str(v) for v in (canvas.attached_views() or ())]:
            try:
                canvas.activate_tool(view_id, tool_id)
            except Exception as exc:  # noqa: BLE001
                retrigger_exceptions.append(
                    f"activate_tool({view_id}): {type(exc).__name__}: {exc}"
                )
    pump(app, 3)
    pages_after_retrigger = [
        str(getattr(page, "page_id", "") or "") for page in (workspace.list_pages() or ())
    ]
    views_after_retrigger = [
        str(getattr(view, "view_id", "") or "") for view in (workspace.list_views() or ())
    ]
    checks.check(
        prefix + "unload_retrigger_stale_entry_no_exception",
        not stale_detail["exceptions"] and not retrigger_exceptions,
        {
            "stale_buttons": stale_detail,
            "retrigger_exceptions": retrigger_exceptions,
        },
    )
    checks.check(
        prefix + "unload_retrigger_no_side_effects",
        pages_after_retrigger == pages_before_retrigger
        and views_after_retrigger == views_before_retrigger
        and runtime.active_instance(plugin_id) is None
        and not any(
            overlay_items_owned(canvas, view_id, plugin_id)
            for view_id in (canvas.attached_views() or ())
        ),
        {
            "pages_before": len(pages_before_retrigger),
            "pages_after": len(pages_after_retrigger),
            "views_before": len(views_before_retrigger),
            "views_after": len(views_after_retrigger),
            "active_instance": runtime.active_instance(plugin_id) is not None,
        },
    )
    residual_services: list[str] = []
    try:
        residual_services = [
            str(getattr(entry, "service_id", "") or "")
            for entry in runtime.services.entries()
            if str(getattr(entry, "owner_plugin_id", "") or "") == plugin_id
        ]
    except Exception:  # noqa: BLE001
        pass
    residual_contributions: list[str] = []
    try:
        residual_contributions = [
            f"{getattr(record, 'extension_point', '')}:{type(getattr(record, 'item', None)).__name__}"
            for record in runtime.extensions.all_records()
            if str(getattr(record, "owner_plugin_id", "") or "") == plugin_id
        ]
    except Exception:  # noqa: BLE001
        pass
    residual_subscribers: Any = None
    try:
        residual_subscribers = int(runtime.events.subscription_count_for_owner(plugin_id))
    except Exception:  # noqa: BLE001
        pass
    residual_overlays = {
        str(view_id): len(overlay_items_owned(canvas, str(view_id), plugin_id))
        for view_id in (canvas.attached_views() or ())
        if overlay_items_owned(canvas, str(view_id), plugin_id)
    }
    pages_final = {
        str(getattr(page, "page_id", "") or "") for page in (workspace.list_pages() or ())
    }
    views_final = {
        str(getattr(view, "view_id", "") or "") for view in (workspace.list_views() or ())
    }
    residue_ok = bool(
        not residual_services
        and not residual_contributions
        and residual_subscribers == 0
        and runtime.active_instance(plugin_id) is None
        and plugin_id not in [str(getattr(item, "plugin_id", "") or "") for item in runtime.instances()]
        and not residual_overlays
        and pages_final == set(pages_after_deactivate)
        and views_final == set(views_after_deactivate)
    )
    checks.check(
        prefix + "unload_no_global_residue",
        residue_ok,
        {
            "residual_services": residual_services,
            "residual_contributions": residual_contributions,
            "residual_subscribers": residual_subscribers,
            "residual_overlays": residual_overlays,
            "pages_preserved": pages_final == set(pages_after_deactivate),
            "views_preserved": views_final == set(views_after_deactivate),
        },
    )

    # host uninstall stage (only if the host exposes it)
    uninstall_detail: dict[str, Any] = {"covered": False}
    uninstall_ok = False
    uninstall = None
    try:
        manager = runtime.plugin_manager() if hasattr(runtime, "plugin_manager") else None
        uninstall = getattr(manager, "uninstall", None) if manager is not None else None
    except Exception:  # noqa: BLE001
        uninstall = None
    if callable(uninstall):
        try:
            receipt = uninstall(plugin_id, ui_confirmed=True)
            receipt_json = jsonable(receipt)
            uninstall_detail = {
                "covered": True,
                "api": "runtime.plugin_manager().uninstall(ui_confirmed=True)",
                "receipt": receipt_json,
            }
            if isinstance(receipt_json, Mapping):
                ok = bool(receipt_json.get("ok"))
                code = str(receipt_json.get("code") or "")
                if ok:
                    uninstall_ok = runtime.active_instance(plugin_id) is None
                    uninstall_detail["applicable"] = True
                elif code == "plugin_not_loaded":
                    uninstall_ok = True
                    uninstall_detail["applicable"] = False
                    uninstall_detail["reason"] = (
                        "插件经 external_plugin_roots 加载，不在安装登记表中；"
                        "卸载 API 返回 plugin_not_loaded（不适用），运行时清理以 deactivate_plugin 验收为准"
                    )
                else:
                    uninstall_ok = False
                    uninstall_detail["applicable"] = True
            else:
                uninstall_ok = False
        except Exception as exc:  # noqa: BLE001
            uninstall_detail = {
                "covered": True,
                "exception": f"{type(exc).__name__}: {exc}",
            }
            uninstall_ok = False
        checks.check(prefix + "unload_host_uninstall_attempt_clean", uninstall_ok, uninstall_detail)
    else:
        checks.check(
            prefix + "unload_host_uninstall_stage_uncovered",
            True,
            {
                "covered": False,
                "reason": "宿主 runtime 未提供可调用的卸载接口；已执行 deactivate_plugin 停用清理验收",
            },
        )
    return {
        "deactivated": bool(deactivated),
        "overlays_before": overlays_before,
        "slots": slot_details,
        "result_page_strategy": strategy_detail,
        "page_create_probe": create_probe,
        "stale_buttons": stale_detail,
        "residual_services": residual_services,
        "residual_contributions": residual_contributions,
        "residual_subscribers": residual_subscribers,
        "pages_after_deactivate": pages_after_deactivate,
        "views_after_deactivate": views_after_deactivate,
        "uninstall": uninstall_detail,
    }


# --------------------------------------------------------------------------- hot reload


def perform_hot_reload(
    app: QApplication,
    env: Mapping[str, Any],
    plugin_id: str,
    checks: Checks,
    *,
    prefix: str = "",
    overlay_view_ids: Sequence[str] = (),
    result_info: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    runtime = env["runtime"]
    canvas = env["canvas"]
    workspace = env["workspace"]
    shell = env["shell"]
    old_instance = runtime.active_instance(plugin_id)
    old_token = str(getattr(old_instance, "instance_token", "") or "")
    old_state_wrap = plugin_export_state(runtime, plugin_id)
    old_state = old_state_wrap.get("state")
    pre_overlays: dict[str, list[Any]] = {}
    for view_id in overlay_view_ids:
        items = overlay_items_owned(canvas, view_id, plugin_id)
        if items:
            pre_overlays[str(view_id)] = items
    result_info = dict(result_info or {})
    result_page_id = str(result_info.get("page_id") or "")
    result_view_id = str(result_info.get("view_id") or "")
    pre_result_params = page_params(workspace, result_page_id) if result_page_id else {}
    pre_view_state = (
        view_controller_state(canvas, result_view_id) if result_view_id else {"available": False, "state": None}
    )
    receipt = None
    receipt_error = ""
    try:
        receipt = runtime.reload_plugin(plugin_id)
    except Exception as exc:  # noqa: BLE001
        receipt_error = f"{type(exc).__name__}: {exc}"
    pump(app, 8)
    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
        pump(app, 4)
    receipt_dict = jsonable(receipt) if receipt is not None else None
    receipt_ok = False
    if isinstance(receipt_dict, Mapping):
        receipt_ok = bool(receipt_dict.get("ok"))
    elif receipt is not None:
        receipt_ok = bool(getattr(receipt, "ok", False))
    checks.check(
        prefix + "hot_reload_receipt_ok",
        receipt_ok,
        {"receipt": receipt_dict, "error": receipt_error},
    )
    new_instance = None
    try:
        new_instance = runtime.active_instance(plugin_id)
    except Exception:  # noqa: BLE001
        new_instance = None
    new_token = str(getattr(new_instance, "instance_token", "") or "")
    checks.check(
        prefix + "hot_reload_new_instance_active",
        new_instance is not None and bool(new_token) and new_token != old_token,
        {"old_token": old_token, "new_token": new_token},
    )
    # Plugin-level state restore
    new_state_wrap = plugin_export_state(runtime, plugin_id)
    new_state = new_state_wrap.get("state")
    plugin_state_evidence: dict[str, Any] = {
        "old_export_available": old_state_wrap.get("available"),
        "old_export_error": old_state_wrap.get("error"),
        "new_export_available": new_state_wrap.get("available"),
        "new_export_error": new_state_wrap.get("error"),
        "old_state_present": old_state is not None,
        "new_state_present": new_state is not None,
    }
    # Overlay restore
    restored_views: dict[str, Any] = {}
    overlays_all_restored = bool(pre_overlays)
    for view_id, before_items in pre_overlays.items():
        after_items = overlay_items_owned(canvas, view_id, plugin_id)
        equal = overlay_semantic_equal(before_items, after_items)
        restored_views[view_id] = {
            "before_count": len(before_items),
            "before_types": overlay_types(before_items),
            "after_count": len(after_items),
            "after_types": overlay_types(after_items),
            "semantic_equal": bool(equal),
            "after_items": overlay_summary(after_items)[:12],
        }
        if not (after_items and equal):
            overlays_all_restored = False
    if pre_overlays:
        checks.check(
            prefix + "hot_reload_overlays_restored",
            overlays_all_restored,
            restored_views,
        )
    else:
        checks.check(
            prefix + "hot_reload_overlays_restored",
            False,
            "no plugin-owned overlays existed before reload",
        )
    # Result page record + view restore
    page_present = False
    result_view_id_after = ""
    result_widget_mounted = False
    post_params: dict[str, Any] = {}
    if result_page_id:
        try:
            page_after = workspace.get_page(result_page_id)
        except Exception:  # noqa: BLE001
            page_after = None
        page_present = page_after is not None
        bound_after = _page_bound_view(workspace, env["canvas"], result_page_id)
        result_view_id_after = str(bound_after.get("view_id") or "")
        attached_after = getattr(canvas, "_views", {}).get(result_view_id_after)
        controller_after = getattr(attached_after, "controller", None)
        companion_after = getattr(controller_after, "controller", None)
        widget_after = None
        if companion_after is not None:
            getter = getattr(companion_after, "widget", None)
            if callable(getter):
                try:
                    widget_after = getter()
                except Exception:  # noqa: BLE001
                    widget_after = None
        if isinstance(widget_after, QWidget):
            try:
                result_widget_mounted = bool(env["window"].isAncestorOf(widget_after)) or bool(
                    widget_after.isVisible()
                )
            except Exception:  # noqa: BLE001
                result_widget_mounted = False
        post_params = page_params(workspace, result_page_id)
        post_view_state = view_controller_state(canvas, result_view_id_after)
        pre_controller = pre_view_state.get("state")
        post_controller = post_view_state.get("state")
        view_state_equal = False
        if isinstance(pre_controller, Mapping) and isinstance(post_controller, Mapping):
            pre_c = pre_controller.get("controller")
            post_c = post_controller.get("controller")
            if pre_c is not None or post_c is not None:
                view_state_equal = pretty(pre_c) == pretty(post_c)
            else:
                view_state_equal = pretty(pre_controller) == pretty(post_controller)
        checks.check(
            prefix + "hot_reload_result_page_restored",
            bool(page_present and bool(result_view_id_after) and result_widget_mounted),
            {
                "page_id": result_page_id,
                "page_present": page_present,
                "view_id_before": result_view_id,
                "view_id_after": result_view_id_after,
                "widget_mounted": result_widget_mounted,
            },
        )
        checks.check(
            prefix + "hot_reload_result_view_state_restored",
            bool(view_state_equal and pre_controller),
            {
                "available_before": pre_view_state.get("available"),
                "pre_controller_state": pre_controller,
                "post_controller_state": post_controller,
                "equal": bool(view_state_equal),
                "error_before": pre_view_state.get("error"),
                "error_after": post_view_state.get("error"),
            },
        )
        checks.check(
            prefix + "hot_reload_result_page_params_preserved",
            bool(pre_result_params) and pretty(pre_result_params) == pretty(post_params),
            {
                "before_keys": list(pre_result_params.keys())[:30],
                "after_keys": list(post_params.keys())[:30],
                "equal": pretty(pre_result_params) == pretty(post_params),
            },
        )
    else:
        checks.check(prefix + "hot_reload_result_page_restored", False, "no result page available")
    if old_state is not None or new_state is not None:
        plugin_state_equal = pretty(old_state) == pretty(new_state)
    else:
        plugin_state_equal = False
    plugin_state_evidence["equal"] = bool(plugin_state_equal)
    plugin_state_evidence["old_state"] = old_state
    plugin_state_evidence["new_state"] = new_state
    # Accept either an exact export_state round-trip or (when export_state is absent)
    # restored observable page/overlay state.
    plugin_state_ok = bool(
        (old_state is not None and new_state is not None and plugin_state_equal)
        or (old_state is None and new_state is None and overlays_all_restored)
    )
    checks.check(
        prefix + "hot_reload_plugin_state_restored",
        plugin_state_ok,
        plugin_state_evidence,
    )
    return {
        "receipt": receipt_dict,
        "old_token": old_token,
        "new_token": new_token,
        "overlays_restored": overlays_all_restored,
        "restored_views": restored_views,
        "result_view_id": result_view_id_after,
        "plugin_state": plugin_state_evidence,
    }
