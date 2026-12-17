# -*- coding: utf-8 -*-
"""R11E QA-3 placeholder round-trip probe (plugin missing after recipe save)."""
from __future__ import annotations

import copy
import json
import os
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Mapping, Sequence

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parents[3]
for entry in (str(REPO_ROOT), str(SCRIPT_DIR)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from _qa3c_common import (
    CASES,
    EXT_PAGE_TYPES,
    OUT_ROOT,
    Checks,
    activate_plugin_tool,
    boot_env,
    create_2d_view,
    create_3d_view,
    find_viewport_point,
    find_widget_by_object_name,
    focus_view,
    jsonable,
    load_fixture_source,
    open_result_page,
    overlay_items_owned,
    page_params,
    plugin_page_providers,
    pump,
    read_json,
    send_mouse_2d,
    write_json,
)


def _drag_2d_points(env: Mapping[str, Any], app: QApplication, view_id: str, page_id: str) -> None:
    canvas = env["canvas"]
    attached = getattr(canvas, "_views", {}).get(view_id)
    surface = getattr(attached, "surface", None)
    widget = surface.widget() if surface is not None and hasattr(surface, "widget") else None
    if widget is None:
        return
    try:
        snapshot = canvas.capture_view_snapshot(view_id)
    except Exception:  # noqa: BLE001
        snapshot = None
    if snapshot is None:
        return
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    if len(axes) < 2:
        return
    x_vals = np.asarray(axes[0].values, dtype=np.float64)
    y_vals = np.asarray(axes[1].values, dtype=np.float64)
    x_lo, x_hi = float(np.min(x_vals)), float(np.max(x_vals))
    y_lo, y_hi = float(np.min(y_vals)), float(np.max(y_vals))
    span_x, span_y = max(1e-9, x_hi - x_lo), max(1e-9, y_hi - y_lo)
    targets = [
        (x_lo + 0.25 * span_x, y_lo + 0.30 * span_y),
        (x_lo + 0.50 * span_x, y_lo + 0.50 * span_y),
        (x_lo + 0.75 * span_x, y_lo + 0.70 * span_y),
    ]
    items = overlay_items_owned(canvas, view_id, env["plugin_id"])
    handles: list[tuple[float, float]] = []
    for item in items:
        if type(item).__name__ in ("Handle2D", "Point2D"):
            data_xy = getattr(item, "data_xy", None)
            if data_xy is not None and len(data_xy) >= 2:
                try:
                    handles.append((float(data_xy[0]), float(data_xy[1])))
                except Exception:  # noqa: BLE001
                    pass
    for index, target in enumerate(targets):
        start = handles[index] if index < len(handles) else target
        try:
            from_vp = canvas.map_2d_data_to_viewport(view_id, float(start[0]), float(start[1]))
            to_vp = canvas.map_2d_data_to_viewport(view_id, float(target[0]), float(target[1]))
        except Exception:  # noqa: BLE001
            continue
        if from_vp is None or to_vp is None:
            continue
        send_mouse_2d(app, widget, (float(from_vp[0]), float(from_vp[1])), "press")
        pump(app, 2)
        send_mouse_2d(
            app,
            widget,
            ((float(from_vp[0]) + float(to_vp[0])) * 0.5, (float(from_vp[1]) + float(to_vp[1])) * 0.5),
            "move",
        )
        pump(app, 2)
        send_mouse_2d(app, widget, (float(to_vp[0]), float(to_vp[1])), "move")
        pump(app, 2)
        send_mouse_2d(app, widget, (float(to_vp[0]), float(to_vp[1])), "release")
        pump(app, 3)


def _ray_pick(env: Mapping[str, Any], app: QApplication, view_id: str) -> None:
    canvas = env["canvas"]
    attached = getattr(canvas, "_views", {}).get(view_id)
    surface = getattr(attached, "surface", None)
    widget = surface.widget() if surface is not None and hasattr(surface, "widget") else None
    if widget is None:
        return
    vp = find_viewport_point(surface, 0.5, 0.5)
    send_mouse_2d(app, widget, vp, "press")
    pump(app, 3)
    send_mouse_2d(app, widget, (vp[0] + 30.0, vp[1] + 12.0), "move")
    pump(app, 2)
    send_mouse_2d(app, widget, (vp[0] + 30.0, vp[1] + 12.0), "release")
    pump(app, 4)


def _make_plugin_page(
    env: Mapping[str, Any],
    app: QApplication,
    checks: Checks,
    case_key: str,
) -> dict[str, Any]:
    plugin_id = env["plugin_id"]
    workspace = env["workspace"]
    if case_key == "2d":
        view_info = create_2d_view(env, app, checks)
        if view_info is None:
            return {}
        focus_view(env, app, view_info["view_id"])
        tool = activate_plugin_tool(app, env, plugin_id, view_info["view_id"], checks, prefix="setup_")
        if tool.get("active"):
            _drag_2d_points(env, app, view_info["view_id"], view_info["page_id"])
        return open_result_page(app, env, plugin_id, checks, prefix="setup_")
    view_info = create_3d_view(
        env,
        app,
        checks,
        params={"frame_index": 1},
        suffix="single",
        expected_aggregation="single_frame",
    )
    if view_info is None:
        return {}
    focus_view(env, app, view_info["view_id"])
    tool = activate_plugin_tool(app, env, plugin_id, view_info["view_id"], checks, prefix="setup_")
    if tool.get("active"):
        _ray_pick(env, app, view_info["view_id"])
    return open_result_page(app, env, plugin_id, checks, prefix="setup_")


_LOSSLESS_FIELDS = (
    "page_id",
    "parent_page_id",
    "page_kind",
    "owner_plugin_id",
    "plugin_version",
    "plugin_schema_version",
    "title",
    "payload",
    "display_state",
    "provenance",
)


def run_placeholder_case(case_key: str, project_dir: str, result_path: str) -> int:
    info = CASES[case_key]
    plugin_id = info["plugin_id"]
    checks = Checks(f"placeholder_{case_key}")
    result: dict[str, Any] = {
        "case": case_key,
        "plugin_id": plugin_id,
        "started_at": time.time(),
        "checks": [],
        "error": None,
        "details": {},
    }
    app = QApplication.instance() or QApplication(sys.argv[:1])
    env1 = None
    env2 = None
    recipe1_path = OUT_ROOT / f"qa3c-placeholder-{case_key}-{os.getpid()}.bsview.json"
    recipe2_path = OUT_ROOT / f"qa3c-placeholder-{case_key}-{os.getpid()}-resaved.bsview.json"
    try:
        env1 = boot_env(
            app, OUT_ROOT, f"{case_key}-placeholder-run1", project_dir, plugin_id, include_plugin=True
        )
        receipt1 = env1["receipt"]
        checks.check("run1_kernel_boot_ok", bool(getattr(receipt1, "ok", False)), jsonable(receipt1))
        checks.check(
            "run1_plugin_active",
            env1["runtime"].active_instance(plugin_id) is not None,
            None,
        )
        loaded = load_fixture_source(env1)
        checks.check("run1_fixture_loaded", bool(getattr(loaded, "ok", False)), None)
        env1["source_id"] = str(getattr(loaded, "source_id", "") or "")
        providers = plugin_page_providers(env1["runtime"], plugin_id)
        if not providers:
            checks.check("plugin_page_type_contributed", False, "no ext.page_types contribution")
            raise RuntimeError("plugin page type missing")
        expected_kind = str(getattr(providers[0], "page_kind", "") or "")
        checks.check(
            "plugin_page_type_contributed",
            bool(expected_kind),
            {"page_kind": expected_kind},
        )
        result_page = _make_plugin_page(env1, app, checks, case_key)
        checks.check(
            "run1_plugin_result_page_created",
            bool(result_page.get("opened") and result_page.get("page_id")),
            result_page,
        )
        persistence1 = env1["persistence"]
        saved1 = persistence1.save_recipe(str(recipe1_path))
        checks.check(
            "run1_recipe_saved",
            bool(getattr(saved1, "ok", False)) and recipe1_path.is_file(),
            {"receipt": jsonable(saved1), "path": str(recipe1_path)},
        )
        document1 = read_json(recipe1_path) if recipe1_path.is_file() else {}
        pages1 = list(document1.get("pages") or ())
        entries1 = [
            entry for entry in pages1 if str(entry.get("page_kind", "") or "") == expected_kind
        ]
        checks.check(
            "run1_recipe_contains_plugin_page",
            len(entries1) >= 1,
            {
                "page_kinds": [str(entry.get("page_kind", "")) for entry in pages1],
                "plugin_entries": len(entries1),
            },
        )
        if not entries1:
            raise RuntimeError("recipe has no plugin page entry")
        original_entry = copy.deepcopy(entries1[0])
        checks.check(
            "run1_recipe_entry_owner_and_payload",
            str(original_entry.get("owner_plugin_id", "") or "") == plugin_id
            and isinstance(original_entry.get("payload"), dict),
            {
                "page_id": original_entry.get("page_id"),
                "owner_plugin_id": original_entry.get("owner_plugin_id"),
                "plugin_version": original_entry.get("plugin_version"),
                "payload_keys": list((original_entry.get("payload") or {}).keys())[:20]
                if isinstance(original_entry.get("payload"), dict)
                else None,
            },
        )
        result["details"]["page_id"] = original_entry.get("page_id")
        result["details"]["expected_kind"] = expected_kind
        try:
            env1["runtime"].shutdown()
        except Exception:  # noqa: BLE001
            pass
        pump(app, 5)
        env1 = None

        # ---- second run: plugin absent; load recipe -> read-only placeholder ----
        env2 = boot_env(
            app, OUT_ROOT, f"{case_key}-placeholder-run2", project_dir, plugin_id, include_plugin=False
        )
        receipt2 = env2["receipt"]
        checks.check("run2_kernel_boot_ok", bool(getattr(receipt2, "ok", False)), jsonable(receipt2))
        checks.check(
            "run2_plugin_absent",
            env2["runtime"].active_instance(plugin_id) is None,
            None,
        )
        persistence2 = env2["persistence"]
        workspace2 = env2["workspace"]
        loaded_recipe = persistence2.load_recipe(str(recipe1_path))
        loaded_ok = bool(getattr(loaded_recipe, "ok", False))
        checks.check(
            "run2_recipe_loaded",
            loaded_ok,
            {"receipt": jsonable(loaded_recipe)},
        )
        placeholder_ids = [str(v) for v in (getattr(loaded_recipe, "placeholder_page_ids", ()) or ())]
        placeholder_pages = []
        for page in workspace2.list_pages() or ():
            if str(getattr(page, "page_kind", "") or "") == expected_kind:
                placeholder_pages.append(page)
        checks.check(
            "run2_placeholder_page_present",
            len(placeholder_pages) == 1,
            {
                "count": len(placeholder_pages),
                "placeholder_page_ids": placeholder_ids,
                "page_kinds": [
                    str(getattr(page, "page_kind", "")) for page in (workspace2.list_pages() or ())
                ],
            },
        )
        if not placeholder_pages:
            raise RuntimeError("placeholder page missing after load_recipe")
        placeholder_page = placeholder_pages[0]
        placeholder_page_id = str(getattr(placeholder_page, "page_id", "") or "")
        original_doc_id = str(original_entry.get("page_id", "") or "")
        checks.check(
            "run2_receipt_lists_placeholder_id",
            bool(original_doc_id) and original_doc_id in placeholder_ids,
            {
                "original_doc_page_id": original_doc_id,
                "runtime_placeholder_page_id": placeholder_page_id,
                "placeholder_page_ids": placeholder_ids,
            },
        )
        placeholder_provider_found = False
        try:
            for record in env2["runtime"].extensions.records(EXT_PAGE_TYPES):
                item = getattr(record, "item", None)
                if (
                    str(getattr(item, "page_kind", "") or "") == expected_kind
                    and bool(getattr(item, "is_missing_plugin_placeholder", False))
                ):
                    placeholder_provider_found = True
                    break
        except Exception:  # noqa: BLE001
            placeholder_provider_found = False
        checks.check(
            "run2_placeholder_provider_active",
            bool(placeholder_provider_found),
            {"page_kind": expected_kind},
        )
        export_service = env2["export"]
        blocked = None
        try:
            blocked = export_service.export_page(
                placeholder_page_id, "npz", str(recipe1_path.parent / f"qa3c-placeholder-blocked-{case_key}.npz")
            )
        except Exception as exc:  # noqa: BLE001
            blocked = exc
        blocked_ok = bool(getattr(blocked, "ok", False)) if blocked is not None and not isinstance(blocked, Exception) else False
        blocked_code = str(getattr(blocked, "code", "") or "")
        checks.check(
            "run2_placeholder_export_rejected",
            (not blocked_ok) and blocked_code == "plugin_provider_missing",
            {"receipt": jsonable(blocked) if not isinstance(blocked, Exception) else f"{type(blocked).__name__}: {blocked}"},
        )
        pump(app, 4)
        placeholder_widget = find_widget_by_object_name("missing_plugin_placeholder_widget")
        checks.check(
            "run2_placeholder_widget_present",
            placeholder_widget is not None,
            {"widget_type": type(placeholder_widget).__name__ if placeholder_widget is not None else None},
        )
        saved2 = persistence2.save_recipe(str(recipe2_path))
        checks.check(
            "run2_recipe_resaved",
            bool(getattr(saved2, "ok", False)) and recipe2_path.is_file(),
            {"receipt": jsonable(saved2), "path": str(recipe2_path)},
        )
        saved2_placeholder_ids = [
            str(v) for v in (getattr(saved2, "placeholder_page_ids", ()) or ())
        ]
        checks.check(
            "run2_resaved_lists_placeholder",
            bool(original_doc_id) and original_doc_id in saved2_placeholder_ids,
            {
                "original_doc_page_id": original_doc_id,
                "runtime_placeholder_page_id": placeholder_page_id,
                "saved_placeholder_ids": saved2_placeholder_ids,
            },
        )
        document2 = read_json(recipe2_path) if recipe2_path.is_file() else {}
        entries2 = [
            entry
            for entry in (document2.get("pages") or ())
            if str(entry.get("page_kind", "") or "") == expected_kind
        ]
        resaved_entry = entries2[0] if entries2 else {}
        field_diffs: dict[str, Any] = {}
        for field in _LOSSLESS_FIELDS:
            before_value = jsonable(original_entry.get(field))
            after_value = jsonable(resaved_entry.get(field))
            if before_value != after_value:
                field_diffs[field] = {"before": before_value, "after": after_value}
        checks.check(
            "run2_recipe_lossless_roundtrip",
            bool(entries2) and not field_diffs,
            {
                "entry_count": len(entries2),
                "field_diffs": {
                    key: {
                        "before_excerpt": str(value.get("before"))[:160],
                        "after_excerpt": str(value.get("after"))[:160],
                    }
                    for key, value in field_diffs.items()
                },
            },
        )
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["traceback"] = traceback.format_exc()
    finally:
        summary = checks.summary()
        result["checks"] = summary["checks"]
        result["total"] = summary["total"]
        result["failed"] = summary["failed"]
        result["passed"] = summary["failed"] == 0 and result["error"] is None
        result["finished_at"] = time.time()
        write_json(result_path, result)
        for env in (env1, env2):
            if env is not None:
                try:
                    env["runtime"].shutdown()
                except Exception:  # noqa: BLE001
                    pass
        try:
            pump(app, 3)
        except Exception:  # noqa: BLE001
            pass
        for path in (recipe1_path, recipe2_path):
            try:
                if path.is_file():
                    # keep recipe artifacts under OUT_ROOT for auditability; do not delete
                    pass
            except Exception:  # noqa: BLE001
                pass
    return 0 if result.get("passed") else 1
