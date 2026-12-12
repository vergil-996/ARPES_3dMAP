"""Discover and operate the current page's scientific controls via their Qt bindings."""
from dataclasses import asdict, replace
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
