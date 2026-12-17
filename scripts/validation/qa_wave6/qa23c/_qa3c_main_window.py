# -*- coding: utf-8 -*-
"""R11E QA-3 main-window (native Qt platform) live run + hot reload probes."""
from __future__ import annotations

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
from PyQt5.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QTextEdit,
    QToolButton,
    QWidget,
)

from _qa3c_common import (
    CASES,
    OUT_ROOT,
    Checks,
    activate_plugin_tool,
    boot_env,
    camera_lock_flags,
    camera_state,
    cameras_close,
    change_control_value,
    click_button,
    focus_view,
    collect_plugin_ui,
    collect_state_points,
    create_2d_view,
    create_3d_view,
    find_button_by_keywords,
    find_viewport_point,
    inspect_result_page,
    jsonable,
    keys_containing,
    load_fixture_source,
    observable_state,
    open_result_page,
    overlay_items_owned,
    overlay_semantic_equal,
    overlay_semantic_signature,
    overlay_summary,
    overlay_types,
    page_params,
    perform_hot_reload,
    perform_unload_cleanup,
    plugin_export_state,
    pretty,
    pump,
    send_escape,
    send_mouse_2d,
    states_differ,
    summarize_ui,
    text_contains_any,
    write_json,
)


def _controls_in_widgets(widgets: Sequence[Any]) -> list[Any]:
    controls: list[Any] = []
    seen: set[int] = set()
    for widget in widgets:
        candidates = [widget]
        try:
            candidates.extend(widget.findChildren(QWidget))
        except Exception:  # noqa: BLE001
            pass
        for child in candidates:
            if isinstance(
                child, (QAbstractSpinBox, QComboBox, QLineEdit, QSlider, QCheckBox)
            ) and id(child) not in seen:
                seen.add(id(child))
                controls.append(child)
    return controls


def _buttons_in_widgets(widgets: Sequence[Any]) -> list[Any]:
    buttons: list[Any] = []
    seen: set[int] = set()
    for widget in widgets:
        candidates = [widget]
        try:
            candidates.extend(widget.findChildren(QWidget))
        except Exception:  # noqa: BLE001
            pass
        for child in candidates:
            if isinstance(child, (QPushButton, QToolButton)) and id(child) not in seen:
                seen.add(id(child))
                buttons.append(child)
    return buttons


def _widget_texts(widget: Any) -> list[str]:
    texts: list[str] = []
    if not isinstance(widget, QWidget):
        return texts
    try:
        texts.append(str(widget.objectName() or ""))
        texts.append(str(widget.toolTip() or ""))
        for child in widget.findChildren(QWidget):
            name = str(child.objectName() or "")
            if name:
                texts.append(name)
            if isinstance(child, QLabel):
                texts.append(str(child.text() or ""))
            elif isinstance(child, QTextEdit):
                texts.append(str(child.toPlainText() or ""))
            elif isinstance(child, QPlainTextEdit):
                texts.append(str(child.toPlainText() or ""))
            elif isinstance(child, (QPushButton, QToolButton)):
                texts.append(str(child.text() or ""))
    except Exception:  # noqa: BLE001
        pass
    return [text for text in texts if text]


def _viewport_center(surface: Any) -> tuple[float, float]:
    return find_viewport_point(surface, 0.5, 0.5)


def _viewport_fraction(surface: Any, fx: float, fy: float) -> tuple[float, float]:
    return find_viewport_point(surface, fx, fy)


def _has_3d_primitive(items: Sequence[Any]) -> bool:
    types = overlay_types(items)
    return any(
        name in types
        for name in (
            "Point3D",
            "Polyline3D",
            "Label3D",
            "Handle3D",
            "Box3D",
            "Plane3D",
            "ParticleCloud3D",
        )
    )


def _norm_scope_labels(payload: Any) -> dict[str, Any]:
    """Find paired displayed_current / time_interval_sum payloads in plugin output."""
    displayed: list[Any] = []
    summed: list[Any] = []

    def walk(value: Any, depth: int = 0) -> None:
        if depth > 8:
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                lower = str(key).lower()
                if any(token in lower for token in ("displayed_current", "single_frame", "displayedcurrent")):
                    if isinstance(item, Mapping) and item:
                        displayed.append(item)
                if any(
                    token in lower
                    for token in ("time_interval_sum", "interval_sum", "timeintervalsum", "summed")
                ):
                    if isinstance(item, Mapping) and item:
                        summed.append(item)
                walk(item, depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in list(value)[:100]:
                walk(item, depth + 1)

    walk(payload)
    return {"displayed": displayed, "summed": summed}


_SCOPE_META_KEYS = {
    "scope",
    "source",
    "frame_index",
    "time_interval",
    "time_range",
    "time_range_indices",
    "label",
    "mode",
    "requested",
    "returned",
    "reasons",
    "valid",
    "ok",
    "samples",
    "sample_count",
    "comparison",
    "created_at",
    "page_id",
    "view_id",
    "ray",
    "camera_arbitration",
    "overlay_item_ids",
    "overlay_count",
    "plugin_id",
    "source_id",
}


def _scope_payload_core(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(key): jsonable(value)
        for key, value in payload.items()
        if str(key).lower() not in _SCOPE_META_KEYS
    }


def _compare_dual_scope_payload(payloads: Sequence[Any]) -> dict[str, Any]:
    for source_index, payload in enumerate(payloads):
        found = _norm_scope_labels(payload)
        if found["displayed"] and found["summed"]:
            left = found["displayed"][-1]
            right = found["summed"][-1]
            left_core = _scope_payload_core(left)
            right_core = _scope_payload_core(right)
            differs = pretty(left_core) != pretty(right_core)
            return {
                "found": True,
                "source_index": source_index,
                "differs": bool(differs),
                "displayed_keys": list(left.keys())[:25],
                "summed_keys": list(right.keys())[:25],
                "displayed_core_excerpt": pretty(left_core)[:500],
                "summed_core_excerpt": pretty(right_core)[:500],
            }
        if found["displayed"] or found["summed"]:
            return {
                "found": False,
                "partial": {
                    "displayed_count": len(found["displayed"]),
                    "summed_count": len(found["summed"]),
                },
            }
    return {"found": False}


def _scenario_2d(env: Mapping[str, Any], app: QApplication, checks: Checks) -> dict[str, Any]:
    plugin_id = env["plugin_id"]
    runtime = env["runtime"]
    workspace = env["workspace"]
    canvas = env["canvas"]
    shell = env["shell"]
    window = env["window"]

    view_info = create_2d_view(env, app, checks)
    if view_info is None:
        return {}
    page_id = view_info["page_id"]
    view_id = view_info["view_id"]
    surface = view_info["surface"]
    widget = surface.widget() if surface is not None and hasattr(surface, "widget") else None

    focus2 = focus_view(env, app, view_id)
    checks.check(
        "two_d_view_active_before_interaction",
        bool(focus2.get("active")),
        focus2,
    )
    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
    pump(app, 4)

    ui = collect_plugin_ui(window, runtime, plugin_id)
    card_items = [item for item in ui["slot_items"] if item["slot_id"] == "sidebar.right.cards"]
    card_widgets = [w for item in card_items for w in item["widgets"]]
    mounted_card_items = [
        item for item in card_items if item["ordered_present"] and item["widgets"]
    ]
    checks.check(
        "param_card_contributed_to_sidebar_right_cards",
        bool(card_items),
        summarize_ui(ui),
    )
    checks.check(
        "param_card_mounted_in_slot",
        bool(mounted_card_items),
        [
            {
                "slot_id": item["slot_id"],
                "item_id": item["item_id"],
                "ordered_present": item["ordered_present"],
                "widget_count": len(item["widgets"]),
            }
            for item in card_items
        ],
    )
    card_controls = _controls_in_widgets(card_widgets)
    card_buttons = _buttons_in_widgets(card_widgets)
    checks.check(
        "param_card_has_parameter_controls",
        len(card_controls) >= 1,
        {
            "controls": [
                {"type": type(c).__name__, "objectName": str(c.objectName() or "")}
                for c in card_controls
            ],
            "buttons": [
                {
                    "objectName": str(b.objectName() or ""),
                    "text": str(b.text() or ""),
                    "enabled": bool(b.isEnabled()),
                }
                for b in card_buttons
            ],
        },
    )
    # Parameter card apply -> page params / plugin state write-back.
    before_params = page_params(workspace, page_id)
    before_state = plugin_export_state(runtime, plugin_id)
    control_change = {"changed": False}
    if card_controls:
        changed, detail = change_control_value(card_controls[0])
        control_change = {"changed": bool(changed), **detail}
        pump(app, 2)
    apply_button = find_button_by_keywords(
        ui,
        ("apply", "应用", "写入", "更新", "拟合", "fit", "确认", "确定"),
        exclude_keywords=(
            "reset",
            "重置",
            "clear",
            "清空",
            "open",
            "结果",
            "result",
            "activate",
            "启用",
            "激活",
        ),
    )
    apply_clicked = click_button(app, apply_button) if apply_button is not None else False
    pump(app, 3)
    after_params = page_params(workspace, page_id)
    after_state = plugin_export_state(runtime, plugin_id)
    params_changed = pretty(before_params) != pretty(after_params)
    state_changed = pretty(before_state.get("state")) != pretty(after_state.get("state"))
    plugin_keys = keys_containing({"params": after_params, "state": after_state.get("state")}, ())
    checks.check(
        "param_card_apply_writes_or_refreshes",
        bool(params_changed or state_changed or (apply_clicked and after_params)),
        {
            "control_change": control_change,
            "apply_button": apply_button.get("label") if apply_button else "",
            "apply_clicked": apply_clicked,
            "params_changed": params_changed,
            "state_changed": state_changed,
            "before_param_keys": list(before_params.keys())[:30],
            "after_param_keys": list(after_params.keys())[:30],
        },
    )

    tool_info = activate_plugin_tool(app, env, plugin_id, view_id, checks)
    if not tool_info.get("active"):
        return {"view_id": view_id, "page_id": page_id, "tool_activated": False}

    snapshot = None
    try:
        snapshot = canvas.capture_view_snapshot(view_id)
    except Exception:  # noqa: BLE001
        snapshot = None
    if snapshot is None:
        checks.check("two_d_drag_scene_snapshot", False, "no displayed snapshot")
        return {"view_id": view_id, "page_id": page_id, "tool_activated": True}
    axes = tuple(getattr(snapshot, "axes", ()) or ())
    x_vals = np.asarray(axes[0].values, dtype=np.float64)
    y_vals = np.asarray(axes[1].values, dtype=np.float64)
    x_lo, x_hi = float(np.min(x_vals)), float(np.max(x_vals))
    y_lo, y_hi = float(np.min(y_vals)), float(np.max(y_vals))
    span_x = max(1e-9, x_hi - x_lo)
    span_y = max(1e-9, y_hi - y_lo)
    targets = [
        (x_lo + 0.20 * span_x, y_lo + 0.30 * span_y),
        (x_lo + 0.50 * span_x, y_lo + 0.55 * span_y),
        (x_lo + 0.80 * span_x, y_lo + 0.75 * span_y),
    ]
    initial_items = overlay_items_owned(canvas, view_id, plugin_id)
    handles: list[tuple[float, float]] = []
    for item in initial_items:
        if type(item).__name__ in ("Handle2D", "Point2D"):
            data_xy = getattr(item, "data_xy", None)
            if data_xy is not None and len(data_xy) >= 2:
                try:
                    handles.append((float(data_xy[0]), float(data_xy[1])))
                except Exception:  # noqa: BLE001
                    pass

    steps: list[dict[str, Any]] = []
    move_updated = False
    change_count = 0
    for index in range(3):
        target = targets[index]
        start = handles[index] if index < len(handles) else target
        from_vp = None
        to_vp = None
        try:
            from_vp = canvas.map_2d_data_to_viewport(view_id, float(start[0]), float(start[1]))
        except Exception:  # noqa: BLE001
            from_vp = None
        try:
            to_vp = canvas.map_2d_data_to_viewport(view_id, float(target[0]), float(target[1]))
        except Exception:  # noqa: BLE001
            to_vp = None
        step: dict[str, Any] = {
            "index": index,
            "start_data": [float(start[0]), float(start[1])],
            "target_data": [float(target[0]), float(target[1])],
            "start_viewport": jsonable(from_vp),
            "target_viewport": jsonable(to_vp),
        }
        if from_vp is None or to_vp is None or widget is None:
            step["error"] = "viewport mapping or widget unavailable"
            steps.append(step)
            continue
        before = observable_state(env, [view_id], [page_id])
        mid_vp = (
            (float(from_vp[0]) + float(to_vp[0])) * 0.5,
            (float(from_vp[1]) + float(to_vp[1])) * 0.5,
        )
        send_mouse_2d(app, widget, (float(from_vp[0]), float(from_vp[1])), "press")
        pump(app, 2)
        after_press = observable_state(env, [view_id], [page_id])
        send_mouse_2d(app, widget, mid_vp, "move")
        pump(app, 2)
        after_mid = observable_state(env, [view_id], [page_id])
        send_mouse_2d(app, widget, (float(to_vp[0]), float(to_vp[1])), "move")
        pump(app, 2)
        after_move = observable_state(env, [view_id], [page_id])
        send_mouse_2d(app, widget, (float(to_vp[0]), float(to_vp[1])), "release")
        pump(app, 3)
        after_release = observable_state(env, [view_id], [page_id])
        changed_press = states_differ(before, after_press)
        changed_mid = states_differ(after_press, after_mid)
        changed_move = states_differ(after_mid, after_move)
        changed_move_from_start = states_differ(before, after_move)
        changed_release = states_differ(after_move, after_release)
        if changed_move_from_start:
            move_updated = True
        if changed_press or changed_mid or changed_move or changed_release:
            change_count += 1
        step.update(
            {
                "changed_on_press": changed_press,
                "changed_on_mid_move": changed_mid,
                "changed_on_move": changed_move,
                "changed_on_move_from_start": changed_move_from_start,
                "changed_on_release": changed_release,
                "overlay_types_after": overlay_types(
                    overlay_items_owned(canvas, view_id, plugin_id)
                ),
            }
        )
        steps.append(step)

    final_items = overlay_items_owned(canvas, view_id, plugin_id)
    final_types = overlay_types(final_items)
    final_state = observable_state(env, [view_id], [page_id])
    final_params = page_params(workspace, page_id)
    state_payload = {
        "page_params": final_params,
        "plugin_state": (final_state.get("plugin_state") or {}).get("state"),
    }
    checks.check(
        "three_control_point_drags_sent",
        len(steps) == 3 and all(step.get("start_viewport") and step.get("target_viewport") for step in steps),
        steps,
    )
    candidate_points: list[tuple[float, float]] = []
    for item in final_items:
        if type(item).__name__ in ("Handle2D", "Point2D"):
            data_xy = getattr(item, "data_xy", None)
            if data_xy is not None and len(data_xy) >= 2:
                try:
                    candidate_points.append((float(data_xy[0]), float(data_xy[1])))
                except Exception:  # noqa: BLE001
                    pass
    candidate_points.extend(collect_state_points(state_payload))
    tolerance = max(span_x, span_y) * 0.12
    matches: list[dict[str, Any]] = []
    matched_count = 0
    for target in targets:
        nearest = None
        for point in candidate_points:
            distance = max(abs(point[0] - target[0]) / span_x, abs(point[1] - target[1]) / span_y)
            if nearest is None or distance < nearest:
                nearest = distance
        ok = nearest is not None and nearest <= 0.12
        if ok:
            matched_count += 1
        matches.append({"target": list(target), "nearest_normalized_distance": nearest, "matched": bool(ok)})
    checks.check(
        "control_points_reflect_physical_mapping",
        matched_count >= 2,
        {"tolerance_normalized": 0.12, "matches": matches, "candidate_count": len(candidate_points)},
    )
    curve_types = {"Polyline2D", "CurveOverlay2D", "Line2D", "Polygon2D"}
    curve_present = any(name in final_types for name in curve_types)
    fit_keys = keys_containing(
        state_payload,
        ("fit", "residual", "rms", "coefficient", "parabola", "dispersion", "拟合", "残差"),
    )
    point_keys = keys_containing(state_payload, ("point", "control", "handle", "点"))
    checks.check(
        "fit_overlay_or_state_evidence_present",
        bool(curve_present or fit_keys),
        {
            "overlay_types": final_types,
            "overlay_count": len(final_items),
            "curve_types_present": curve_present,
            "fit_keys": fit_keys[:20],
            "point_keys": point_keys[:20],
        },
    )
    checks.check(
        "fit_updates_during_move_realtime",
        bool(move_updated),
        {
            "move_updated": bool(move_updated),
            "steps": [
                {
                    "index": step.get("index"),
                    "changed_on_press": step.get("changed_on_press"),
                    "changed_on_mid_move": step.get("changed_on_mid_move"),
                    "changed_on_move": step.get("changed_on_move"),
                    "changed_on_release": step.get("changed_on_release"),
                }
                for step in steps
            ],
        },
    )
    checks.check(
        "fit_updates_across_three_drags",
        change_count >= 2,
        {"change_count": change_count, "steps_considered": len(steps)},
    )
    checks.check(
        "overlays_owned_by_plugin",
        bool(final_items),
        {
            "count": len(final_items),
            "types": final_types,
            "surface_overlay_count": len(overlay_summary(final_items)),
        },
    )
    result = open_result_page(app, env, plugin_id, checks)
    result_details = inspect_result_page(
        app,
        env,
        plugin_id,
        result,
        checks,
        evidence_keywords=("residual", "残差", "rms"),
    )
    widget_texts = _widget_texts(result_details.get("widget"))
    if widget_texts:
        checks.check(
            "result_page_widget_has_custom_content",
            len([name for name in result_details.get("widget_names", []) if name]) >= 1,
            {"widget_names": result_details.get("widget_names", [])[:30], "texts": widget_texts[:20]},
        )
    hot = perform_hot_reload(
        app,
        env,
        plugin_id,
        checks,
        overlay_view_ids=[view_id],
        result_info=result,
    )
    baseline_prepare: dict[str, Any] = {
        "attempted": False,
        "owned_before": len(overlay_items_owned(canvas, view_id, plugin_id)),
    }
    if not overlay_items_owned(canvas, view_id, plugin_id):
        baseline_prepare["attempted"] = True
        focus_view(env, app, view_id)
        providers = tool_providers_for(runtime, plugin_id)
        if providers:
            tool_id = str(getattr(providers[0], "tool_id", "") or "")
            if tool_id:
                try:
                    canvas.activate_tool(view_id, tool_id)
                    pump(app, 4)
                    baseline_prepare["reactivate_tool"] = True
                except Exception as exc:  # noqa: BLE001
                    baseline_prepare["reactivate_error"] = f"{type(exc).__name__}: {exc}"
        if not overlay_items_owned(canvas, view_id, plugin_id) and widget is not None:
            try:
                start_vp = canvas.map_2d_data_to_viewport(
                    view_id, float(targets[0][0]), float(targets[0][1])
                )
                end_vp = canvas.map_2d_data_to_viewport(
                    view_id, float(targets[1][0]), float(targets[1][1])
                )
                if start_vp is not None and end_vp is not None:
                    send_mouse_2d(app, widget, (float(start_vp[0]), float(start_vp[1])), "press")
                    pump(app, 2)
                    send_mouse_2d(
                        app,
                        widget,
                        ((float(start_vp[0]) + float(end_vp[0])) * 0.5, (float(start_vp[1]) + float(end_vp[1])) * 0.5),
                        "move",
                    )
                    pump(app, 2)
                    send_mouse_2d(app, widget, (float(end_vp[0]), float(end_vp[1])), "move")
                    pump(app, 2)
                    send_mouse_2d(app, widget, (float(end_vp[0]), float(end_vp[1])), "release")
                    pump(app, 3)
                    baseline_prepare["fallback_drag"] = True
            except Exception as exc:  # noqa: BLE001
                baseline_prepare["fallback_drag_error"] = f"{type(exc).__name__}: {exc}"
    baseline_prepare["owned_after"] = len(overlay_items_owned(canvas, view_id, plugin_id))
    unload = perform_unload_cleanup(
        app,
        env,
        plugin_id,
        checks,
        result_info=result,
    )
    return {
        "view_id": view_id,
        "page_id": page_id,
        "targets": [list(t) for t in targets],
        "steps": steps,
        "result": result,
        "result_details": {
            "widget_names": result_details.get("widget_names"),
            "controller_api": result_details.get("controller_api"),
        },
        "hot_reload": hot,
        "unload_baseline_prepare": baseline_prepare,
        "unload": unload,
    }


def _scenario_3d(env: Mapping[str, Any], app: QApplication, checks: Checks) -> dict[str, Any]:
    plugin_id = env["plugin_id"]
    runtime = env["runtime"]
    workspace = env["workspace"]
    canvas = env["canvas"]
    shell = env["shell"]
    window = env["window"]

    view_a = create_3d_view(
        env,
        app,
        checks,
        params={"frame_index": 1},
        suffix="single",
        expected_aggregation="single_frame",
    )
    view_b = create_3d_view(
        env,
        app,
        checks,
        params={"time_range": [0, 3]},
        suffix="interval",
        expected_aggregation="time_interval_sum",
    )
    if view_a is None or view_b is None:
        return {}
    view_a_id = view_a["view_id"]
    view_b_id = view_b["view_id"]
    page_a_id = view_a["page_id"]
    page_b_id = view_b["page_id"]
    surface_a = view_a["surface"]
    surface_b = view_b["surface"]
    widget_a = surface_a.widget() if surface_a is not None and hasattr(surface_a, "widget") else None
    widget_b = surface_b.widget() if surface_b is not None and hasattr(surface_b, "widget") else None

    if shell is not None:
        try:
            shell.refresh_slots()
        except Exception:  # noqa: BLE001
            pass
    pump(app, 4)
    ui = collect_plugin_ui(window, runtime, plugin_id)
    checks.check(
        "plugin_ui_contributions_mounted",
        any(item["ordered_present"] and item["widgets"] for item in ui["slot_items"]),
        summarize_ui(ui),
    )

    focus_a = focus_view(env, app, view_a_id)
    checks.check("three_d_single_view_active_before_interaction", bool(focus_a.get("active")), focus_a)
    tool_a = activate_plugin_tool(app, env, plugin_id, view_a_id, checks, prefix="single_")
    if not tool_a.get("active"):
        return {"view_a": view_a_id, "view_b": view_b_id}
    vp_a = _viewport_center(surface_a)
    camera_before = camera_state(surface_a)
    before_pick_a = observable_state(env, [view_a_id], [page_a_id])
    send_mouse_2d(app, widget_a, vp_a, "press")
    pump(app, 3)
    flags_press_a = camera_lock_flags(canvas, view_a_id)
    after_press_a = observable_state(env, [view_a_id], [page_a_id])
    send_mouse_2d(app, widget_a, (vp_a[0] + 40.0, vp_a[1] + 15.0), "move")
    pump(app, 2)
    send_mouse_2d(app, widget_a, (vp_a[0] + 80.0, vp_a[1] + 30.0), "move")
    pump(app, 2)
    send_mouse_2d(app, widget_a, (vp_a[0] + 80.0, vp_a[1] + 30.0), "release")
    pump(app, 4)
    flags_after_a = camera_lock_flags(canvas, view_a_id)
    camera_after = camera_state(surface_a)
    overlays_a = overlay_items_owned(canvas, view_a_id, plugin_id)
    types_a = overlay_types(overlays_a)
    state_after_a = observable_state(env, [view_a_id], [page_a_id])
    checks.check(
        "single_ray_overlay_3d_present",
        _has_3d_primitive(overlays_a),
        {
            "count": len(overlays_a),
            "types": types_a,
            "sample_items": overlay_summary(overlays_a)[:12],
        },
    )
    checks.check(
        "single_ray_peak_produced_observable_change",
        bool(overlays_a) or states_differ(before_pick_a, state_after_a),
        {
            "overlay_count": len(overlays_a),
            "state_changed": states_differ(before_pick_a, state_after_a),
        },
    )
    drag_consumed = bool(
        flags_press_a.get("router_camera_locked")
        or flags_press_a.get("camera_enabled") is False
        or states_differ(after_press_a, before_pick_a)
    )
    checks.check(
        "drag_consumes_events_or_locks_camera",
        drag_consumed,
        {
            "flags_during": flags_press_a,
            "flags_after": flags_after_a,
            "changed_on_press": states_differ(after_press_a, before_pick_a),
        },
    )
    checks.check(
        "drag_does_not_move_camera",
        cameras_close(camera_before, camera_after),
        {"before": camera_before, "after": camera_after},
    )
    checks.check(
        "camera_unlocked_after_drag_release",
        bool(
            flags_after_a.get("camera_enabled") is not False
            and not flags_after_a.get("router_camera_locked")
        ),
        {"flags_after": flags_after_a},
    )
    tool_active_a = None
    try:
        tool_active_a = canvas.active_tool(view_a_id)
    except Exception:  # noqa: BLE001
        tool_active_a = None
    checks.check(
        "tool_remains_active_after_drag",
        tool_active_a is not None,
        {"active": tool_active_a is not None},
    )

    # Time-interval-sum view ray pick for cross-scope comparison.
    focus_b = focus_view(env, app, view_b_id)
    checks.check("three_d_interval_view_active_before_interaction", bool(focus_b.get("active")), focus_b)
    tool_b = activate_plugin_tool(app, env, plugin_id, view_b_id, checks, prefix="interval_")
    vp_b = _viewport_center(surface_b)
    if tool_b.get("active"):
        before_pick_b = observable_state(env, [view_b_id], [page_b_id])
        send_mouse_2d(app, widget_b, vp_b, "press")
        pump(app, 3)
        send_mouse_2d(app, widget_b, (vp_b[0] + 40.0, vp_b[1] + 15.0), "move")
        pump(app, 2)
        send_mouse_2d(app, widget_b, (vp_b[0] + 80.0, vp_b[1] + 30.0), "move")
        pump(app, 2)
        send_mouse_2d(app, widget_b, (vp_b[0] + 80.0, vp_b[1] + 30.0), "release")
        pump(app, 4)
        overlays_b = overlay_items_owned(canvas, view_b_id, plugin_id)
        types_b = overlay_types(overlays_b)
        state_after_b = observable_state(env, [view_b_id], [page_b_id])
        checks.check(
            "interval_ray_overlay_3d_present",
            _has_3d_primitive(overlays_b),
            {"count": len(overlays_b), "types": types_b, "sample_items": overlay_summary(overlays_b)[:12]},
        )
    else:
        overlays_b = []
        types_b = {}
        state_after_b = before_pick_b if "before_pick_b" in locals() else observable_state(env, [view_b_id], [page_b_id])
        checks.check("interval_ray_overlay_3d_present", False, "tool not active on interval view")

    # Host ground truth: sampled profiles must differ between page scopes.
    try:
        ray_a = canvas.pick_3d_ray(view_a_id, vp_a[0], vp_a[1])
        ray_b = canvas.pick_3d_ray(view_b_id, vp_b[0], vp_b[1])
        profile_a = canvas.sample_volume_along_ray(view_a_id, ray_a, samples=64, scope="displayed_current")
        profile_b = canvas.sample_volume_along_ray(view_b_id, ray_b, samples=64, scope="displayed_current")
        inten_a = np.asarray(profile_a.intensity, dtype=np.float64)
        inten_b = np.asarray(profile_b.intensity, dtype=np.float64)
        host_differs = bool(
            inten_a.shape == inten_b.shape
            and (not np.allclose(inten_a, inten_b) or int(np.argmax(inten_a)) != int(np.argmax(inten_b)))
        )
        checks.check(
            "host_profiles_differ_single_vs_interval",
            host_differs,
            {
                "profile_a_shape": list(inten_a.shape),
                "profile_b_shape": list(inten_b.shape),
                "max_abs_diff": float(np.max(np.abs(inten_a - inten_b))) if inten_a.shape == inten_b.shape and inten_a.size else None,
                "argmax_a": int(np.argmax(inten_a)) if inten_a.size else None,
                "argmax_b": int(np.argmax(inten_b)) if inten_b.size else None,
                "scope_a": str(getattr(profile_a, "scope", "")),
                "scope_b": str(getattr(profile_b, "scope", "")),
            },
        )
    except Exception as exc:  # noqa: BLE001
        checks.check(
            "host_profiles_differ_single_vs_interval",
            False,
            f"{type(exc).__name__}: {exc}",
        )

    # Esc cleanup: press + move (no release) then Esc must cancel tool and clear temporary overlay.
    esc_info: dict[str, Any] = {}
    try:
        focus_view(env, app, view_b_id)
        if canvas.active_tool(view_b_id) is None:
            providers = [p for p in tool_providers_for(runtime, plugin_id)]
            if providers:
                tool_id = str(getattr(providers[0], "tool_id", "") or "")
                if tool_id:
                    canvas.activate_tool(view_b_id, tool_id)
                    pump(app, 2)
        before_esc_items = overlay_items_owned(canvas, view_b_id, plugin_id)
        draft_vp = _viewport_fraction(surface_b, 0.35, 0.40)
        send_mouse_2d(app, widget_b, draft_vp, "press")
        pump(app, 2)
        send_mouse_2d(app, widget_b, (draft_vp[0] + 25.0, draft_vp[1] + 10.0), "move")
        pump(app, 2)
        during_items = overlay_items_owned(canvas, view_b_id, plugin_id)
        draft_changed = overlay_semantic_signature(before_esc_items) != overlay_semantic_signature(during_items)
        send_escape(app, widget_b)
        pump(app, 5)
        after_esc_items = overlay_items_owned(canvas, view_b_id, plugin_id)
        active_after_esc = None
        try:
            active_after_esc = canvas.active_tool(view_b_id)
        except Exception:  # noqa: BLE001
            active_after_esc = None
        flags_after_esc = camera_lock_flags(canvas, view_b_id)
        draft_only_cleared = overlay_semantic_equal(before_esc_items, after_esc_items)
        if draft_changed and not draft_only_cleared:
            # A tool may legitimately commit/replace its persistent result on press,
            # but Esc must strip any temporary draft primitives: the overlay shape
            # after Esc must not exceed the pre-press baseline.
            before_types_esc = overlay_types(before_esc_items)
            after_types_esc = overlay_types(after_esc_items)
            draft_only_cleared = bool(
                after_types_esc == before_types_esc
                and len(after_esc_items) <= len(before_esc_items)
                and len(after_esc_items) < len(during_items)
            )
        checks.check(
            "esc_deactivates_active_tool",
            active_after_esc is None,
            {"active_tool_after_esc": type(active_after_esc).__name__ if active_after_esc else None},
        )
        checks.check(
            "esc_cleans_temporary_overlays",
            bool(draft_only_cleared),
            {
                "draft_changed_during_press_move": draft_changed,
                "before_count": len(before_esc_items),
                "during_count": len(during_items),
                "after_count": len(after_esc_items),
                "before_types": overlay_types(before_esc_items),
                "during_types": overlay_types(during_items),
                "after_types": overlay_types(after_esc_items),
                "after_equals_before": overlay_semantic_equal(before_esc_items, after_esc_items),
            },
        )
        checks.check(
            "esc_restores_camera_input",
            bool(
                flags_after_esc.get("camera_enabled") is not False
                and not flags_after_esc.get("router_camera_locked")
            ),
            flags_after_esc,
        )
        esc_info = {
            "draft_changed": draft_changed,
            "before_count": len(before_esc_items),
            "during_count": len(during_items),
            "after_count": len(after_esc_items),
            "flags_after": flags_after_esc,
        }
    except Exception as exc:  # noqa: BLE001
        checks.check("esc_deactivates_active_tool", False, f"{type(exc).__name__}: {exc}")
        checks.check("esc_cleans_temporary_overlays", False, f"{type(exc).__name__}: {exc}")
        checks.check("esc_restores_camera_input", False, f"{type(exc).__name__}: {exc}")
        esc_info = {"error": f"{type(exc).__name__}: {exc}"}

    # Result page + scope distinction evidence.
    result = open_result_page(app, env, plugin_id, checks)
    result_details = inspect_result_page(
        app,
        env,
        plugin_id,
        result,
        checks,
        evidence_keywords=(
            "peak",
            "峰",
            "curve",
            "曲线",
            "displayed_current",
            "time_interval_sum",
            "ray",
            "射线",
            "trajectory",
            "轨迹",
        ),
    )
    result_payloads: list[Any] = []
    if result.get("page_id"):
        result_payloads.append(page_params(workspace, str(result["page_id"])))
        try:
            result_payloads.append(result_details.get("controller_state"))
        except Exception:  # noqa: BLE001
            pass
    result_payloads.append(state_after_a.get("plugin_state", {}).get("state"))
    if "state_after_b" in locals():
        result_payloads.append(state_after_b.get("plugin_state", {}).get("state"))
    try:
        pages = list(workspace.list_pages() or ())
    except Exception:  # noqa: BLE001
        pages = []
    for page in pages:
        if str(getattr(page, "page_kind", "") or "").startswith(plugin_id + ":"):
            result_payloads.append(page_params(workspace, str(getattr(page, "page_id", "") or "")))
    dual = _compare_dual_scope_payload(result_payloads)
    cross_view_differs = overlay_semantic_signature(overlays_a) != overlay_semantic_signature(overlays_b)
    widget_texts = _widget_texts(result_details.get("widget"))
    widget_text_blob = " ".join(widget_texts)
    labels_in_payload = text_contains_any(
        {"payloads": result_payloads, "texts": widget_texts},
        (
            "displayed_current",
            "single_frame",
            "单帧",
            "当前显示页",
            "time_interval_sum",
            "区间求和",
            "时间区间求和",
        ),
    )
    lowercase_labels = {str(item).lower() for item in labels_in_payload}
    displayed_label = any(
        token in lowercase_labels
        for token in ("displayed_current", "single_frame", "单帧", "当前显示页")
    )
    summed_label = any(
        token in lowercase_labels
        for token in ("time_interval_sum", "区间求和", "时间区间求和")
    )
    checks.check(
        "ray_peak_results_differ_between_scopes",
        bool(dual.get("differs") or cross_view_differs),
        {
            "dual_scope_payload": dual,
            "cross_view_overlay_differs": bool(cross_view_differs),
            "overlays_a_types": types_a,
            "overlays_b_types": types_b,
            "overlays_a_sample": overlay_summary(overlays_a)[:6],
            "overlays_b_sample": overlay_summary(overlays_b)[:6],
        },
    )
    checks.check(
        "scope_modes_explicitly_present",
        bool(displayed_label and summed_label),
        {
            "labels_found": labels_in_payload,
            "widget_texts_excerpt": widget_texts[:20],
            "widget_text_blob_excerpt": widget_text_blob[:300],
        },
    )
    result_widget = result_details.get("widget")
    if isinstance(result_widget, QWidget):
        checks.check(
            "result_page_widget_has_custom_content",
            len([name for name in result_details.get("widget_names", []) if name]) >= 1,
            {"widget_names": result_details.get("widget_names", [])[:30]},
        )
    reload_view_id = view_b_id if overlays_b else view_a_id
    hot = perform_hot_reload(
        app,
        env,
        plugin_id,
        checks,
        overlay_view_ids=[reload_view_id],
        result_info=result,
    )
    baseline_prepare: dict[str, Any] = {
        "attempted": False,
        "owned_before": sum(
            len(overlay_items_owned(canvas, str(v), plugin_id))
            for v in (canvas.attached_views() or ())
        ),
    }
    if baseline_prepare["owned_before"] == 0:
        baseline_prepare["attempted"] = True
        focus_view(env, app, reload_view_id)
        providers = tool_providers_for(runtime, plugin_id)
        if providers:
            tool_id = str(getattr(providers[0], "tool_id", "") or "")
            if tool_id:
                try:
                    canvas.activate_tool(reload_view_id, tool_id)
                    pump(app, 4)
                    baseline_prepare["reactivate_tool"] = True
                except Exception as exc:  # noqa: BLE001
                    baseline_prepare["reactivate_error"] = f"{type(exc).__name__}: {exc}"
        owned_now = sum(
            len(overlay_items_owned(canvas, str(v), plugin_id))
            for v in (canvas.attached_views() or ())
        )
        if owned_now == 0:
            try:
                target_surface = (
                    surface_b if reload_view_id == view_b_id else surface_a
                )
                target_widget = (
                    widget_b if reload_view_id == view_b_id else widget_a
                )
                target_view = reload_view_id
                if target_surface is not None and target_widget is not None:
                    vp = _viewport_center(target_surface)
                    send_mouse_2d(app, target_widget, vp, "press")
                    pump(app, 3)
                    send_mouse_2d(app, target_widget, (vp[0] + 30.0, vp[1] + 12.0), "move")
                    pump(app, 2)
                    send_mouse_2d(app, target_widget, (vp[0] + 30.0, vp[1] + 12.0), "release")
                    pump(app, 4)
                    baseline_prepare["fallback_ray_pick"] = True
                    baseline_prepare["fallback_view"] = target_view
            except Exception as exc:  # noqa: BLE001
                baseline_prepare["fallback_ray_error"] = f"{type(exc).__name__}: {exc}"
    baseline_prepare["owned_after"] = sum(
        len(overlay_items_owned(canvas, str(v), plugin_id))
        for v in (canvas.attached_views() or ())
    )
    unload = perform_unload_cleanup(
        app,
        env,
        plugin_id,
        checks,
        result_info=result,
    )
    return {
        "view_a": view_a_id,
        "view_b": view_b_id,
        "page_a": page_a_id,
        "page_b": page_b_id,
        "overlays_a_types": types_a,
        "overlays_b_types": types_b,
        "esc": esc_info,
        "dual_scope": dual,
        "result": result,
        "result_details": {
            "widget_names": result_details.get("widget_names"),
            "controller_api": result_details.get("controller_api"),
        },
        "hot_reload": hot,
        "unload_baseline_prepare": baseline_prepare,
        "unload": unload,
    }


def tool_providers_for(runtime: Any, plugin_id: str) -> list[Any]:
    from _qa3c_common import plugin_tool_providers

    return plugin_tool_providers(runtime, plugin_id)


def run_main_window_case(case_key: str, project_dir: str, result_path: str) -> int:
    info = CASES[case_key]
    plugin_id = info["plugin_id"]
    checks = Checks(f"main_window_{case_key}")
    result: dict[str, Any] = {
        "case": case_key,
        "plugin_id": plugin_id,
        "project_dir": str(project_dir),
        "qt_platform_env": os.environ.get("QT_QPA_PLATFORM", ""),
        "platform_name": "",
        "started_at": time.time(),
        "checks": [],
        "scenario": {},
        "error": None,
    }
    app = QApplication.instance() or QApplication(sys.argv[:1])
    result["platform_name"] = str(app.platformName() or "")
    checks.check(
        "native_window_platform_windows",
        result["platform_name"].lower() == "windows",
        {"platform_name": result["platform_name"], "env": result["qt_platform_env"]},
    )
    env = None
    try:
        env = boot_env(
            app, OUT_ROOT, f"{case_key}-main", project_dir, plugin_id, include_plugin=True
        )
        receipt = env["receipt"]
        checks.check("kernel_boot_ok", bool(getattr(receipt, "ok", False)), jsonable(receipt))
        checks.check(
            "plugin_activated",
            plugin_id in tuple(getattr(receipt, "activated", ()) or ()),
            {
                "activated_has_plugin": plugin_id in tuple(getattr(receipt, "activated", ()) or ()),
                "quarantined": jsonable(getattr(receipt, "quarantined", ())),
            },
        )
        checks.check(
            "plugin_active_instance_present",
            env["runtime"].active_instance(plugin_id) is not None,
            None,
        )
        checks.check(
            "main_window_available",
            env["window"] is not None,
            {"window_type": type(env["window"]).__name__ if env["window"] is not None else None},
        )
        loaded = load_fixture_source(env)
        checks.check(
            "synthetic_4d_source_loaded",
            bool(getattr(loaded, "ok", False)),
            {"ok": getattr(loaded, "ok", None), "source_id": getattr(loaded, "source_id", "")},
        )
        if not bool(getattr(loaded, "ok", False)):
            raise RuntimeError("synthetic source load failed")
        env["source_id"] = str(getattr(loaded, "source_id", "") or "")
        if case_key == "2d":
            result["scenario"] = _scenario_2d(env, app, checks)
        else:
            result["scenario"] = _scenario_3d(env, app, checks)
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
        if env is not None:
            try:
                env["runtime"].shutdown()
            except Exception:  # noqa: BLE001
                pass
            try:
                pump(app, 4)
            except Exception:  # noqa: BLE001
                pass
            try:
                if env.get("window") is not None:
                    env["window"].close()
            except Exception:  # noqa: BLE001
                pass
            try:
                pump(app, 2)
            except Exception:  # noqa: BLE001
                pass
    return 0 if result.get("passed") else 1
