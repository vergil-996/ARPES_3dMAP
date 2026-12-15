"""Discover and operate the current page's scientific controls via their Qt bindings."""
from dataclasses import asdict, replace
import copy
import json
import math

from bandscope.agent.tools import Rejected
from bandscope.core.crop_model import selection_for_context
from bandscope.core.drawing_ratio import RATIO_MIN, RATIO_MAX
from bandscope.core.path_slice import PathNode, write_draft
from bandscope.processing import denoise_config as filters
from bandscope.ui.denoise_pipeline import _parameter_specs
from bandscope.ui.view_grid import MAX_VIEWS


def require(condition):
    if not condition:
        raise Rejected("invalid_value")


def number(value, low, high):
    require(type(value) in (int, float) and low <= value <= high and math.isfinite(value))
    return value


def _methods():
    return {name: {s["key"]: {k: v for k, v in s.items() if k in
                   ("kind", "min", "max", "odd", "options")} for s in _parameter_specs(name)}
            for name in filters.DENOISE_METHODS if name != "None"}


def _pipeline(nodes):
    require(isinstance(nodes, list) and len(nodes) <= 32)
    methods = _methods()
    output = []
    for node in nodes:
        require(isinstance(node, dict) and not node.keys() - {"id", "label", "params", "enabled"})
        label, params = node.get("label"), node.get("params", {})
        require(isinstance(label, str) and label in methods and isinstance(params, dict))
        enabled = node.get("enabled", True)
        require(type(enabled) is bool and params.keys() <= methods[label].keys())
        for key, value in params.items():
            spec = methods[label][key]
            if spec["kind"] == "choice":
                require(value in [v for _, v in spec["options"]])
            else:
                number(value, spec["min"], spec["max"])
                require(spec["kind"] != "int" or type(value) is int)
                require(not spec.get("odd") or value % 2)
        result = filters.make_denoise_node(label, params, enabled=enabled)
        if label == filters.SG_METHOD_NAME:
            require(result["params"]["polyorder"] < result["params"]["window_length"])
        output.append(result)
    return output


def _range(controller, value):
    interval = controller.interval
    require(isinstance(value, list) and len(value) == 2)
    low, up = [number(x, interval.minimum, interval.maximum) for x in value]
    require(low <= up)
    locked = interval.locked
    interval.set_locked(False)
    interval.set_up(interval.maximum)
    interval.set_low(low)
    interval.set_up(up)
    interval.set_locked(locked)
    controller.sync_widgets()
    controller.intervalChanged.emit()
    controller.intervalCommitted.emit()


def _box(w, template, action, value):
    ctrl = w.selection_controller
    require(isinstance(value, dict))
    sid = value.get("id")
    require(sid is None or type(sid) is int and ctrl.entry(sid) is not None)
    name = value.get("name")
    require(name is None or isinstance(name, str) and len(name) <= 80)
    bounds = value.get("bounds")
    if bounds is not None:
        require(isinstance(bounds, list) and len(bounds) == len(template.bounds))
        for i in range(0, len(bounds), 2):
            low, high = template.bounds[i:i+2]
            require(number(bounds[i], low, high) <= number(bounds[i+1], low, high))
        selection = replace(template, bounds=tuple(bounds))
    if action == "selection":
        require(not value.keys() - {"id", "name", "bounds"} and (sid or bounds))
        if sid is None:
            sid = ctrl.add_selection(w.current_render_context, e_flip=template.e_flip)
            if sid is None:
                raise Rejected("selection_unavailable")
        ctrl.activate_selection(sid)
        if bounds:
            ctrl.set_selection(selection)
        if name is not None:
            ctrl.set_name(sid, name)
        w._set_canvas_box_mode("box_select")
    else:
        require(value.keys() == {"bounds"})
        if not w._render_exact_ready:
            raise Rejected("render_pending")
        if len(w.left_workspace.view_order) >= MAX_VIEWS:
            raise Rejected("view_limit")
        pid = w.left_workspace.current_page_id
        w._set_canvas_box_mode("crop")
        w.crop_controller.set_selection(selection)
        w.on_cut(action)
        if pid == w.left_workspace.current_page_id:
            raise Rejected("result_unavailable")


def _opacity(editor, key, value):
    if key == "opacity":
        require(isinstance(value, list) and 2 <= len(value) <= 128)
        for point in value:
            require(isinstance(point, list) and len(point) == 2)
            for v in point:
                number(v, 0, 1)
        require(value[0][0] == 0 and value[-1][0] == 1 and
                all(a[0] < b[0] for a, b in zip(value, value[1:])))
        editor.set_points(value)
    else:
        editor.set_interpolation(value)
    editor.valueChanged.emit()
    editor.valueCommitted.emit()


def _camera(w, value):
    limits = dict(azimuth=(-360, 360), elevation=(-90, 90), roll=(-360, 360),
                  distance=(1e-6, 1e9))
    require(isinstance(value, dict) and value and value.keys() <= limits.keys())
    for key, v in value.items():
        number(v, *limits[key])
    w.on_camera_view_pose_committed(replace(w._current_camera_view_pose(), **value))


def _ratio(w, changes):
    ratio = w._active_drawing_ratio().as_mapping()
    require(isinstance(changes, dict) and changes and changes.keys() <= ratio.keys())
    for v in changes.values():
        number(v, RATIO_MIN, RATIO_MAX)
    require(w.on_drawing_ratio_changed({**ratio, **changes}))


def _path(w, points, limits):
    require(isinstance(points, list) and 2 <= len(points) <= 64)
    ctrl = w._path_slices()
    nodes = []
    for i, point in enumerate(points):
        require(isinstance(point, list) and len(point) == 2)
        x = number(point[0], *limits[:2])
        y = number(point[1], *limits[2:4])
        nodes.append(PathNode(*ctrl._logical_point(x, y), f"P{i+1}"))
    require(ctrl._valid_draft(nodes))
    if len(w.left_workspace.view_order) >= MAX_VIEWS:
        raise Rejected("view_limit")
    write_draft(w.left_workspace.current_spec().params, nodes)
    if not ctrl.generate_page():
        raise Rejected("result_unavailable")


def _regions(w, regions, value):
    if value == "add":
        if not w._render_exact_ready:
            raise Rejected("render_pending")
        w._add_enhancement_region()
    elif value == "background":
        w._select_enhancement_target(None)
    elif value == "all":
        require(regions)
        w._set_enhancement_show_all(True)
    else:
        require(isinstance(value, dict) and len(value) == 1)
        action, rid = next(iter(value.items()))
        require(rid in [r["region_id"] for r in regions] and action in ("select", "delete"))
        if action == "select":
            w._select_enhancement_target(rid)
        else:
            w._delete_enhancement_region(rid)


def _bindings(w):
    """Build a fresh inventory for every call. No arbitrary attribute dispatch."""
    p, overlay = w.page_render, w.canvas_tool_overlay
    items = {}

    def bind(key, fn, **info):
        items[key] = (info, fn)

    def slider(s, v):
        require(type(v) is int)
        s.setValue(number(v, s.minimum(), s.maximum()))
        s.sliderReleased.emit()

    def toggle(button, v):
        require(type(v) is bool)
        if button.isChecked() != v:
            button.click()

    for key, s in (("black_level", p.s_low), ("gamma", p.s_gamma), ("white_level", p.s_up),
                   ("colormap_low", p.s_cmap_low), ("colormap_high", p.s_cmap_high)):
        if s.isEnabled():
            bind(key, lambda v, s=s: slider(s, v), value=s.value(), min=s.minimum(), max=s.maximum())
    cmap = p.colormap_selector
    bind("colormap", lambda v: cmap.set_colormap(v, notify=True),
         value=cmap.current_colormap(), choices=cmap.options())
    for key, btn in (("level_lock", p.btn_lock), ("axes", overlay.switch_axes),
                     ("flip_energy", overlay.switch_flip), ("path", overlay.path_button),
                     ("rotation_panel", overlay.rotation_button), ("theme", w.theme_switch),
                     ("reset", overlay.reset_button)):
        if btn.isEnabled() and btn.isVisibleTo(overlay if overlay.isAncestorOf(btn) else w):
            if btn.isCheckable():
                bind(key, lambda v, b=btn: toggle(b, v), value=btn.isChecked(), type="boolean")
            else:
                bind(key, lambda v, b=btn: b.click(), choices=["click"])
    if w._rotation_allowed():
        bind("rotation", lambda v: w.on_rotation_angle_changed(number(v, -360, 360)),
             value=float(w.rotation_angle or 0), min=-360, max=360)
    bind("drawing_ratio", lambda v: _ratio(w, v), value=w._active_drawing_ratio().as_mapping(),
         min=RATIO_MIN, max=RATIO_MAX, input="partial JSON object; affects all views of the active source")
    for key, controller in (("time", w.time_interval_controller), ("axis", w.axis_interval_controller)):
        if controller.interval is not None:
            interval = controller.interval
            bind(key + "_interval", lambda v, c=controller: _range(c, v),
                 value=interval.as_dict(), input="[low,up]")
            bind(key + "_lock", controller.set_locked, type="boolean", value=interval.locked)
    if w._camera_view_active():
        pose = w._current_camera_view_pose()
        if pose is not None:
            bind("camera", lambda v: _camera(w, v), value=asdict(pose), input="partial JSON object")
            bind("camera_preset", w._set_camera_view_preset, choices=["3d", "xy", "xz", "yz"])
        ed = p.opacity_editor
        bind("opacity", lambda v: _opacity(ed, "opacity", v), value=ed.points(), input="[[0,y],...,[1,y]]")
        bind("opacity_interpolation", lambda v: _opacity(ed, "mode", v),
             value=ed.interpolation(), choices=["linear", "smooth"])
    ctrl = w.selection_controller
    template = selection_for_context(w.current_render_context, e_flip=overlay.switch_flip.isChecked())
    if template and template.view in ("2d", "3d"):
        state = w._enhancement_state() or {}
        regions = state.get("regions", [])
        bind("enhancement", lambda v: _regions(w, regions, v),
             input='add, background, all, {"select":"id"} or {"delete":"id"}',
             value=dict(selected=state.get("selected_id"), all=bool(state.get("show_all_regions")),
                        regions=[r["region_id"] for r in regions]))
        path = w._path_slices()
        if path and path.can_use_source(w.left_workspace.current_spec()):
            bind("path_slice", lambda v: _path(w, v, template.bounds), limits=template.bounds,
                 input="[[X,Y],[X,Y],...] physical XY points, creates E-k path view")
    if template and ctrl.page_id == w.left_workspace.current_page_id:
        bind("box_mode", w._set_canvas_box_mode, value=w._box_mode(), choices=["none", "box_select", "crop"])
        geometry = dict(axes=template.axes if template.view in ("2d", "3d") else ("horizontal", "vertical"),
                        limits=template.bounds)
        bind("selection", lambda v: _box(w, template, "selection", v), **geometry,
             input='{"bounds":[min,max,...],"name":"optional","id":1} omit id to add, id alone activates',
             value=[dict(id=e.selection_id, bounds=e.selection.bounds, active=e.selection_id == ctrl.active_selection_id)
                    for e in ctrl.entries_for_page()])
        if ctrl.entries_for_page():
            bind("remove_selection", lambda v: require(type(v) is int and ctrl.remove_selection(v)),
                 input="integer id")
        for action in ("crop", "erase"):
            bind(action, lambda v, a=action: _box(w, template, a, v), **geometry,
                 input='{"bounds":[min,max,...]}')
    pipeline = p.denoise_pipeline
    bind("denoise", lambda v: pipeline.restore_state({"nodes": _pipeline(v)}, block_signals=False),
         input='replace pipeline with [{"label":"高斯平滑","params":{}}] or [] to clear. Inspect section denoise.',
         value=pipeline.export_state()["nodes"])
    return items


def parse(value):
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


DATA_CONTROLS = frozenset({"denoise"})
CREATE_CONTROLS = frozenset({"crop", "erase", "path_slice"})
DISPLAY_CONTROLS = frozenset({
    "black_level", "gamma", "white_level", "colormap_low", "colormap_high", "colormap",
    "level_lock", "axes", "flip_energy", "path", "rotation_panel", "theme", "reset",
    "opacity", "opacity_interpolation", "camera", "camera_preset", "rotation",
    "drawing_ratio", "enhancement", "time_interval", "time_lock", "axis_interval", "axis_lock",
    "box_mode", "selection", "remove_selection",
})


def control_effect(control_id):
    """冲突协调用的控件效果分类：data / create / display / ""。"""
    key = str(control_id or "")
    if not key:
        return ""
    if key in DATA_CONTROLS:
        return "data"
    if key in CREATE_CONTROLS:
        return "create"
    return "display"


def canonical_denoise_payload(raw_value):
    """把去噪控件值归一成可比较的节点列表（去掉随机 id）。"""
    value = parse(raw_value) if isinstance(raw_value, str) else raw_value
    nodes = _pipeline(value)
    payload = []
    for node in nodes:
        payload.append({"label": node.get("label"), "params": dict(node.get("params") or {}),
                        "enabled": bool(node.get("enabled", True))})
    return payload


def _spec_control_state(window, spec):
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    spec.params = params
    state = params.get("control_state")
    if not isinstance(state, dict):
        capture = getattr(window, "_capture_control_state", None)
        state = copy.deepcopy(capture()) if callable(capture) else {}
    params["control_state"] = state
    render = state.get("render")
    if not isinstance(render, dict):
        render = {}
        state["render"] = render
    image = state.get("image")
    if not isinstance(image, dict):
        image = {}
        state["image"] = image
    return params, state, render, image


def _render_display_style(render):
    from bandscope.core.display_style import (
        is_independent, new_display_style, resolved_display_style,
    )
    style = render.get("display_style")
    if is_independent(style):
        return resolved_display_style(style)

    def slider(name, default):
        entry = render.get(name)
        if isinstance(entry, dict):
            try:
                return float(entry.get("value", default))
            except (TypeError, ValueError):
                return float(default)
        return float(default)

    old = style if isinstance(style, dict) else {}
    opacity = old.get("opacity") if isinstance(old.get("opacity"), dict) else {}
    return new_display_style(
        (slider("s_low", 0), slider("s_gamma", 50), slider("s_up", 100)),
        str(old.get("opacity_mode") or "线性"),
        (slider("s_cmap_low", 0) / 1000.0, slider("s_cmap_high", 1000) / 1000.0),
        opacity.get("points"),
        opacity_interpolation=opacity.get("interpolation", "linear"),
        opacity_segments=opacity.get("segments"),
    )


def _sync_render_sliders(render, style):
    levels = list(style.get("levels") or (0, 50, 100))
    for name, value in zip(("s_low", "s_gamma", "s_up"), levels):
        entry = render.get(name) if isinstance(render.get(name), dict) else {}
        entry = dict(entry)
        entry.setdefault("minimum", 0)
        entry.setdefault("maximum", 100)
        entry["value"] = int(round(float(value)))
        render[name] = entry
    cmap_range = list(style.get("colormap_range") or (0.0, 1.0))
    for name, value in zip(("s_cmap_low", "s_cmap_high"), cmap_range):
        entry = render.get(name) if isinstance(render.get(name), dict) else {}
        entry = dict(entry)
        entry.setdefault("minimum", 0)
        entry.setdefault("maximum", 1000)
        entry["value"] = int(round(float(value) * 1000.0))
        render[name] = entry
    render["display_style"] = style


def apply_control_to_spec(window, spec, control_id, raw_value):
    """把一次显示控件写入应用到独立页面参数，不切换或改动当前画面。"""
    key = str(control_id or "")
    items = _bindings(window)
    if key not in items:
        raise Rejected("unknown_control")
    info, _apply = items[key]
    value = parse(raw_value) if isinstance(raw_value, str) else raw_value
    if "choices" in info:
        require(value in info["choices"])
    if info.get("type") == "boolean":
        require(type(value) is bool)
    params, state, render, image = _spec_control_state(window, spec)

    def number_in(name, low, high):
        allow_int = name in ("black_level", "gamma", "white_level", "colormap_low", "colormap_high")
        bounds = (info.get("min"), info.get("max")) if "min" in info else (low, high)
        if allow_int:
            require(type(value) is int and bounds[0] <= value <= bounds[1])
        else:
            require(type(value) in (int, float) and math.isfinite(value) and low <= value <= high)

    if key in ("black_level", "gamma", "white_level"):
        number_in(key, 0, 100)
        style = _render_display_style(render)
        levels = list(style.get("levels") or (0, 50, 100))
        index = ("black_level", "gamma", "white_level").index(key)
        levels[index] = float(value)
        style["levels"] = tuple(levels)
        _sync_render_sliders(render, style)
        return int(value)
    if key in ("colormap_low", "colormap_high"):
        number_in(key, 0, 1000)
        style = _render_display_style(render)
        _sync_render_sliders(render, style)
        current_low = int((render.get("s_cmap_low") or {}).get("value", 0))
        current_high = int((render.get("s_cmap_high") or {}).get("value", 1000))
        low, high = (value, current_high) if key == "colormap_low" else (current_low, value)
        require(0 <= low <= high <= 1000)
        render["s_cmap_low"]["value"] = int(low)
        render["s_cmap_high"]["value"] = int(high)
        style["colormap_range"] = (low / 1000.0, high / 1000.0)
        render["display_style"] = style
        return int(value)
    if key == "colormap":
        require(isinstance(value, str) and value)
        render["combo_cmap"] = str(value)
        return str(value)
    if key == "opacity":
        require(isinstance(value, list) and 2 <= len(value) <= 128)
        for point in value:
            require(isinstance(point, list) and len(point) == 2)
            for v in point:
                number(v, 0, 1)
        require(value[0][0] == 0 and value[-1][0] == 1
                and all(a[0] < b[0] for a, b in zip(value, value[1:])))
        style = _render_display_style(render)
        opacity = dict(style.get("opacity") or {})
        opacity["points"] = [[float(p[0]), float(p[1])] for p in value]
        opacity.pop("segments", None)
        style["opacity"] = opacity
        render["display_style"] = style
        return [[p[0], p[1]] for p in value]
    if key == "opacity_interpolation":
        require(value in ("linear", "smooth"))
        style = _render_display_style(render)
        opacity = dict(style.get("opacity") or {})
        opacity["interpolation"] = str(value)
        style["opacity"] = opacity
        render["display_style"] = style
        return str(value)
    if key in ("axes", "flip_energy"):
        image["switch_axes" if key == "axes" else "switch_flip"] = bool(value)
        return bool(value)
    if key == "rotation":
        require(type(value) in (int, float) and -360 <= value <= 360
                and math.isfinite(value))
        image["rotation_angle"] = float(value)
        return value
    if key == "camera":
        limits = dict(azimuth=(-360, 360), elevation=(-90, 90), roll=(-360, 360),
                      distance=(1e-6, 1e9))
        require(isinstance(value, dict) and value and value.keys() <= limits.keys())
        for name, v in value.items():
            number(v, *limits[name])
        base = params.get("camera") if isinstance(params.get("camera"), dict) else {}
        merged = {**base, **value}
        params["camera"] = merged
        state["camera"] = merged
        return dict(merged)
    if key == "camera_preset":
        params["camera_preset"] = value
        return value
    if key in ("time_interval", "axis_interval"):
        require(isinstance(value, list) and len(value) == 2)
        low = number(value[0], -math.inf, math.inf)
        up = number(value[1], -math.inf, math.inf)
        require(low <= up)
        current = params.get(key) if isinstance(params.get(key), dict) else {}
        current = dict(current)
        current["low"] = low
        current["up"] = up
        params[key] = current
        return [low, up]
    if key in ("time_lock", "axis_lock"):
        target_key = "time_interval" if key == "time_lock" else "axis_interval"
        current = params.get(target_key) if isinstance(params.get(target_key), dict) else {}
        current = dict(current)
        current["locked"] = bool(value)
        params[target_key] = current
        return bool(value)
    if key == "rotation_panel":
        require(value in (True, False))
        return value
    if key == "drawing_ratio":
        ratio = w_ratio = None
        try:
            ratio = window._active_drawing_ratio().as_mapping()
        except Exception:
            ratio = {"x": 1.0, "y": 1.0, "e": 1.0}
        w_ratio = params.get("drawing_ratio") if isinstance(params.get("drawing_ratio"), dict) else ratio
        require(isinstance(value, dict) and value and value.keys() <= w_ratio.keys())
        for v in value.values():
            number(v, RATIO_MIN, RATIO_MAX)
        merged = {**w_ratio, **value}
        params["drawing_ratio"] = merged
        return merged
    if key == "theme":
        if info.get("type") == "boolean":
            require(type(value) is bool)
        params.setdefault("display_ui", {})["theme"] = value
        return value
    require(
        key not in ("selection", "remove_selection", "box_mode", "enhancement", "path_slice",
                    "crop", "erase", "reset", "path", "level_lock"),
        )
    return value


def controls(session, name, args):
    from bandscope.app.agent_widgets import widgets
    w = session.window
    key, section = args.get("control_id", ""), args.get("section", "main")
    if section in ("widgets", "canvas") or key.startswith(("widget.", "canvas.")):
        return widgets(session, args)
    items = _bindings(w)
    if name == "inspect_controls":
        search = args.get("search", "").casefold()
        entries = {k: info for k, (info, _) in items.items() if search in k.casefold()}
        if section == "denoise":
            entries = {"denoise": dict(items["denoise"][0], methods=_methods())}
        return dict(ok=True, controls=entries, summary=f"已读取 {len(entries)} 个控件")
    if key not in items:
        raise Rejected("unknown_control")
    info, apply = items[key]
    value = parse(args["value"])
    if "choices" in info:
        require(value in info["choices"])
    if info.get("type") == "boolean":
        require(type(value) is bool)
    apply(value)
    current = _bindings(w).get(key)
    return dict(ok=True, summary="已操作 " + key, page_id=w.left_workspace.current_page_id,
                control_id=key, value=current[0].get("value") if current else None)
