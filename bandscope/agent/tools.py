"""Small closed tool vocabulary shared by the local assistant and MCP."""
import math
import re
from dataclasses import dataclass


class Rejected(Exception):
    def __init__(self, code, **details):
        self.code = code
        self.details = details
        super().__init__(code)

    def receipt(self):
        return failure(self.code, **self.details)


def invalid(field, expected, reason="invalid_value", action="按字段约束修正后只重试该步。"):
    return Rejected("invalid_arguments", field=field, expected=expected, reason=reason,
                    next_action=action, executed=False)


def is_write(name, args):
    return name in {"manage_view", "operate_control", "create_result", "export_1d", "commit_result"} or (
        name == "run_selection_edc" and args.get("register") is True)


def _validate(value, rule, key):
    kind = rule["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise invalid(key, "JSON 对象")
        for field in rule.get("required", ()):
            if field not in value:
                raise invalid(field, "必填字段", "missing_field")
        if value.keys() - rule["properties"].keys():
            # An untrusted property name can itself be a path, credential or payload.
            raise invalid(key, "只允许工具声明的字段", "unexpected_field")
        for field, item in value.items():
            _validate(item, rule["properties"][field], field)
        return
    expected = rule.get("description", kind)
    if kind == "array":
        if not isinstance(value, list):
            raise invalid(key, expected, "invalid_type")
        if not rule["minItems"] <= len(value) <= rule["maxItems"]:
            if key == "indices" and len(value) > 6:
                raise invalid(key, expected, "too_many_items", "每组最多 6 层，拆分请求并保留全部层。")
            raise invalid(key, expected, "invalid_length")
        for item in value:
            _validate(item, rule["items"], key)
        if rule.get("uniqueItems") and len(set(value)) != len(value):
            raise invalid(key, expected, "duplicate_items")
        if key == "region" and not (len(value) == 2 or (
                len(value) == 4 and value[0] < value[2] and value[1] < value[3])):
            raise invalid(key, expected)
        return
    if kind == "boolean":
        valid = type(value) is bool
    elif kind in ("integer", "number"):
        valid = (type(value) is int or (kind == "number" and type(value) is float and math.isfinite(value)))
        valid = valid and rule.get("minimum", -1e308) <= value <= rule.get("maximum", 1e308)
        expected = f"{kind} [{rule.get('minimum', '-∞')}, {rule.get('maximum', '∞')}]"
    else:
        valid = (isinstance(value, str) and value.strip() and
                 rule.get("minLength", 1) <= len(value) <= rule.get("maxLength", 128)
                 and ("pattern" not in rule or re.fullmatch(rule["pattern"], value)))
        expected = rule.get("description", f"非空字符串，最多 {rule.get('maxLength', 128)} 字符")
    if "enum" in rule:
        valid = valid and value in rule["enum"]
        expected = " / ".join(rule["enum"])
    if not valid:
        raise invalid(key, expected)


@dataclass(frozen=True)
class Tool:
    description: str
    properties: dict
    required: tuple

    def schema(self):
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}

    def validate(self, args):
        _validate(args, self.schema(), "arguments")
        if "image_id" in self.properties:
            if "image_id" in args:
                if "region" not in args or "plane" in args or "indices" in args:
                    raise invalid("region", "复看时提供 region，省略 plane 和 indices")
                if "revision" not in args:
                    raise invalid("revision", "原图回执中的 revision", "missing_field")
            elif args.keys() & {"region", "panel", "zoom"}:
                raise invalid("image_id", "标点、指定面板或放大时必须引用原图")
        if args.get("action") in ("swap", "rename"):
            field = "title" if args["action"] == "rename" else "other_page_id"
            if field not in args:
                raise invalid(field, "必填字段", "missing_field")
        if "operation" in args:
            op = args["operation"]
            if args.keys() & {"layers", "extrema"} and op != "peaks":
                raise invalid("operation", "layers 和 extrema 只用于 peaks")
            if "axis" in args and op in ("stats", "scan"):
                raise invalid("axis", "stats 和 scan 请省略 axis")
            if "border" in args and op == "scan":
                raise invalid("border", "背景对照请另用 stats 试算")
            if "image_id" in args and (args.get("units", "index") != "index" or "boxes" in args):
                raise invalid("image_id", "图上标记不能与物理坐标或 boxes 混用")


TEXT = {"type": "string", "minLength": 1, "maxLength": 128}
TARGET = {"source_id": TEXT, "page_id": TEXT}
VERSIONED = {**TARGET, "revision": {**TEXT, "description": "Use the exact previous receipt. Never a placeholder."}}
REQUEST = {**TEXT, "description": "Unique operation ID. Reuse only to retry the identical call."}
WRITE = {**TARGET, "request_id": REQUEST}
VIEW_ACTIONS = ["new", "open", "activate", "switch_source", "close", "swap", "zoom",
                "unzoom", "rename", "delete_page", "refresh"]
RESULT_ACTIONS = ["slice_xy", "slice_xz", "slice_yz", "energy_dos", "second_derivative",
                  "slice_dos", "log", "copy_curve", "paste_curve"]
INTERVAL = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
            "description": "[下限,上限]，包含两端"}
POINTING = {
    "image_id": TEXT, "panel": {"type": "integer", "minimum": 1, "maximum": 6},
    "region": {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1},
               "description": "归一化点 [u,v] 或矩形 [左,上,右,下]，范围 0–1",
               "minItems": 2, "maxItems": 4},
}
MEASUREMENT = {
    **VERSIONED, **POINTING,
    "operation": {"type": "string", "enum": ["stats", "profile", "peaks", "map", "scan"]},
    "axis": {"type": "string", "enum": ["X", "Y", "E"], "description": "Only profile, map, peaks. Omit for scan/stats."},
    "units": {"type": "string", "enum": ["index", "physical"]},
    "ranges": {"type": "object", "properties": {key: INTERVAL for key in ("X", "Y", "E")},
               "additionalProperties": False},
    "roi_axes": {"type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]},
                 "minItems": 2, "maxItems": 2, "uniqueItems": True,
                 "description": "Ordered axes [A,B] for boxes and background border. Default [X,Y]."},
    "boxes": {"type": "array", "minItems": 1, "maxItems": 16,
              "items": {**INTERVAL, "minItems": 4, "maxItems": 4,
                        "description": "[A下限,A上限,B下限,B上限]，按 roi_axes 顺序"}},
    "layers": {"type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
               "items": {"type": "integer", "minimum": 0}},
    "extrema": {"type": "string", "enum": ["max", "min"]},
    "border": {"type": "integer", "minimum": 1, "maximum": 16},
}
RESULT_REF = {**VERSIONED, "result_id": TEXT}
TOOLS = {
    "get_workspace": Tool("List authorized sources, pages and current focus.", {}, ()),
    "describe_page": Tool("Get axes, selections, actions and revision. Reuse the revision on unchanged pages.",
                          TARGET, tuple(TARGET)),
    "observe_plot": Tool(
        "Visually inspect authorized data as a PNG, without changing pages or selections. "
        "3D home: plane xy (default), xz or yz; indices are 1-6 absolute zero-based E, Y or X "
        "layer indices respectively; omit for an overview. On 2D slices or 1D curves omit both. "
        "To check a point or box on a previous map, use the same target and revision plus image_id, "
        "panel (1-based), region=[u,v] or [left,top,right,bottom] in 0..1 relative to the plot "
        "interior. Read u on TOP, v on RIGHT (downward); dotted grid step 0.1. "
        "Do not include margins. Optional zoom=true. Returns annotated "
        "image and sampled physical bounds. Recheck the overlay before using the bounds.",
        {**VERSIONED, "plane": {"type": "string", "enum": ["xy", "xz", "yz"]},
         "indices": {"type": "array", "items": {"type": "integer", "minimum": 0},
                     "description": "1–6 个不重复的非负整数",
                     "minItems": 1, "maxItems": 6, "uniqueItems": True},
         **POINTING, "zoom": {"type": "boolean"}}, tuple(VERSIONED)),
    "measure": Tool(
        "Read-only temporary measurement on home or an axis slice. Inclusive ranges {X,Y,E} "
        "in absolute indices (default) or physical units. Optional union of boxes [a0,a1,b0,b1] "
        "replaces ranges on roi_axes [A,B]. Or image_id + panel + region from observe_plot. "
        "stats: sum/mean/count, border for surrounding background in the ROI plane. "
        "profile: sum except along axis (default E), report peak, half-max positions and trace peak range. "
        "peaks: local extrema of projected maps normal to axis "
        "(default E), optional layers of absolute indices. map: project a window along axis, "
        "use an explicit normal interval for publication. scan: sum valid samples per frame over explicit X,Y,E "
        "bounds, retaining the scan axis. Omit axis on scan. "
        "Never identifies a physical label by itself.",
        MEASUREMENT, (*VERSIONED, "operation")),
    "preview": Tool(
        "Check a temporary result before submission. Set image=true only to request one approved PNG.",
        {**RESULT_REF, "image": {"type": "boolean"}}, tuple(RESULT_REF)),
    "commit_result": Tool(
        "Submit one previewed scan (slice_dos) or whole map from home after explicit confirmation. "
        "For maps normal to X, Y, E use slice_yz, slice_xz, slice_xy respectively. "
        "Supply the verified criterion. Never submit ambiguous candidates. Check the result page afterwards.",
        {**RESULT_REF, "request_id": REQUEST, "artifact": {"type": "string", "enum": [
            "slice_xy", "slice_xz", "slice_yz", "slice_dos"]},
         "criterion": TEXT}, (*RESULT_REF, "request_id", "artifact", "criterion")),
    "manage_view": Tool(
        "Control the view grid. new ALWAYS creates another independent view by duplicating the given "
        "page. open displays an existing page (focus if already open). activate selects a page. "
        "close only closes its view. swap requires other_page_id. rename requires title. "
        "zoom/unzoom focus or tile. switch_source selects an authorized source and page.",
        {**WRITE, "action": {"type": "string", "enum": VIEW_ACTIONS},
         "other_page_id": TEXT, "title": TEXT}, (*WRITE, "action")),
    "create_result": Tool(
        "Run a BandScope analysis on the focused page. slice_xy, slice_xz, slice_yz create "
        "a new 2D view from a 3D page. Then inspect_controls to adjust slice range. "
        "3D second_derivative defaults to E. 2D derivatives require an energy axis.",
        {**WRITE, "action": {"type": "string", "enum": RESULT_ACTIONS},
         "axis": {"type": "string", "enum": ["X", "Y", "E"]}}, (*WRITE, "action")),
    "inspect_controls": Tool(
        "List operable controls, current values, ranges, choices and input formats for the "
        "focused page. Omit section for main controls. Use widgets for live buttons, fields and "
        "dialogs, axis assignment/calibration and installed analysis plugin commands. "
        "Use canvas for pointer targets, denoise for filter parameters. Main includes selection, "
        "crop, erase, enhancement, camera, color, intervals, rotation and XY path_slice.",
        {**TARGET, "section": {"type": "string", "enum": ["main", "widgets", "canvas", "denoise"]},
         "search": TEXT}, tuple(TARGET)),
    "operate_control": Tool(
        "Use an id returned by inspect_controls on the focused page. value is a string: "
        "click, true, false, an option, a number, or JSON text for structured values. "
        "After navigation inspect the new screen again. Never assume a click completed a dialog.",
        {**WRITE, "control_id": TEXT, "value": {"type": "string", "minLength": 1, "maxLength": 4096}},
        (*WRITE, "control_id", "value")),
    "run_selection_edc": Tool(
        "Integrate selected boxes to EDC. Omit selection_ids for all. Preview by default. "
        "Set register=true to create one result page without changing focus. Supply a fresh request_id.",
        {**VERSIONED, "selection_ids": {"type": "array", "items": {**TEXT, "pattern": "^[1-9][0-9]{0,7}$"},
                                       "minItems": 1, "maxItems": 128, "uniqueItems": True},
         "register": {"type": "boolean"}, "request_id": REQUEST},
        (*VERSIONED, "request_id")),
    "export_1d": Tool(
        "Export a registered 1D result page to the user-selected folder. Describe the result page first. "
        "Use data/csv or figure/pdf, simple filename with extension. Never overwrite.",
        {**VERSIONED, "request_id": REQUEST, "kind": {"type": "string", "enum": ["data", "figure"]},
         "fmt": {"type": "string", "enum": ["csv", "pdf"]}, "filename": TEXT},
        (*VERSIONED, "request_id", "kind", "fmt", "filename")),
}


def failure(code, **details):
    return {"ok": False, "error_code": code, **details}
