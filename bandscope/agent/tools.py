"""Small closed tool vocabulary shared by the local assistant and MCP."""
import hashlib
import json
import math
import re
from dataclasses import dataclass, replace

from bandscope.agent import grants, policy
from bandscope.agent.task_state import CRITERION_STATES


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


def _check_relative_path(path):
    if not isinstance(path, str):
        return
    if (path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) or "\\" in path
            or ":" in path or any(ord(char) < 32 for char in path)):
        raise invalid("path", "工程内相对路径，用 / 分隔，不能是绝对路径或含 ..",
                      "invalid_path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise invalid("path", "工程内相对路径，用 / 分隔，不能是绝对路径或含 ..",
                      "invalid_path")


def is_write(name, args):
    args = args if isinstance(args, dict) else {}
    if name in ("ask_user", "present_plan", "update_goal", "propose_skill"):
        return False
    if name in _AUTHORING_READ:
        return False
    if name in ("manage_view", "operate_control", "create_result", "export_1d", "export_map",
                "commit_result", "run_plugin_action", "run_oneshot_code",
                "write_project_file", "delete_project_file", "save_draft", "validate_draft",
                "test_algorithm", "run_volume_action"):
        return True
    return name == "run_selection_edc" and args.get("register") is True


_AUTHORING_READ = frozenset({"query_plugin_api", "list_projects", "find_project",
                             "read_project_file", "diff_project", "check_project"})


def _free(value, key, depth=0):
    """A bounded JSON value: declarations and flow parameters are free-form objects."""
    # A four-dimensional sample nests one level per axis, under its output name.
    if depth > 10:
        raise invalid(key, "嵌套不超过 10 层", "too_deep")
    if value is None or type(value) in (bool, int):
        return
    if type(value) is str:
        if len(value) > 65536:
            raise invalid(key, "字符串不超过 64 KiB", "too_long")
        return
    if type(value) is float:
        if not math.isfinite(value):
            raise invalid(key, "有限数值", "invalid_value")
        return
    if isinstance(value, list):
        if len(value) > 256:
            raise invalid(key, "数组不超过 256 项", "too_many_items")
        for item in value:
            _free(item, key, depth + 1)
        return
    if isinstance(value, dict):
        if len(value) > 64:
            raise invalid(key, "对象不超过 64 个字段", "too_many_items")
        for field, item in value.items():
            if not isinstance(field, str) or not field or len(field) > 64:
                raise invalid(key, "字段名不超过 64 字符", "invalid_type")
            _free(item, field, depth + 1)
        return
    raise invalid(key, "JSON 值", "invalid_type")


def _validate(value, rule, key):
    kind = rule["type"]
    if kind == "object":
        if not isinstance(value, dict):
            raise invalid(key, "JSON 对象")
        if rule.get("free"):
            _free(value, key)
            return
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
            if key == "indices" and len(value) > 12:
                raise invalid(key, expected, "too_many_items", "每组最多 12 层，拆分请求并保留全部层。")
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
        text = value if isinstance(value, str) else ""
        minimum = rule.get("minLength", 1)
        valid = (isinstance(value, str) and (not text or text.strip())
                 and minimum <= len(text) <= rule.get("maxLength", 128)
                 and ("pattern" not in rule or (minimum == 0 and not text)
                      or re.fullmatch(rule["pattern"], text)))
        expected = rule.get("description", f"非空字符串，最多 {rule.get('maxLength', 128)} 字符")
    if "enum" in rule:
        valid = valid and value in rule["enum"]
        expected = " / ".join(str(item) for item in rule["enum"])
    if not valid:
        raise invalid(key, expected)


@dataclass(frozen=True)
class Tool:
    description: str
    properties: dict
    required: tuple
    version: int = 1
    scopes: tuple = ()
    interaction: bool = False
    op_class: str | None = None

    def schema(self):
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}

    def validate(self, args):
        _validate(args, self.schema(), "arguments")
        if "image_id" in self.properties:
            if "image_id" in args:
                if "region" not in args:
                    raise invalid("region", "复看原图时提供 region")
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
        if "questions" in self.properties and "questions" in args:
            _check_questions(args.get("questions"))
        if "project_id" in self.properties and "path" in args:
            _check_relative_path(args.get("path"))
        if "criteria" in self.properties and "status" in self.properties:
            _check_criteria(args.get("criteria"))
        if "goal" in self.properties and "steps" in self.properties and "steps" in args:
            _check_plan_steps(args.get("steps"))
        if "inputs" in self.properties and "outputs" in self.properties:
            _check_oneshot(args)


def _check_questions(questions):
    if not isinstance(questions, list):
        return
    ids = set()
    for question in questions:
        if not isinstance(question, dict):
            continue
        qid = question.get("id")
        if qid in ids:
            raise invalid("questions", "每题 id 不重复", "duplicate_items")
        ids.add(qid)
        options = question.get("options")
        if not isinstance(options, list):
            continue
        if len(options) == 1:
            raise invalid("options", "每题 2–4 个有区别的选项；没有合理选项时留空并设置 allow_text=true",
                          "invalid_length")
        if not options and not question.get("allow_text"):
            raise invalid("options", "没有合理选项时必须设置 allow_text=true",
                          "missing_field")
        option_ids = set()
        recommended = 0
        for option in options:
            if not isinstance(option, dict):
                continue
            oid = option.get("id")
            if oid in option_ids:
                raise invalid("options", "选项 id 不重复", "duplicate_items")
            option_ids.add(oid)
            if option.get("recommended") is True:
                recommended += 1
        if recommended > 1:
            raise invalid("options", "每题最多一个推荐项", "invalid_value")


def _check_criteria(criteria):
    if not isinstance(criteria, list):
        return
    ids = set()
    for criterion in criteria:
        if not isinstance(criterion, dict):
            continue
        cid = criterion.get("id")
        if cid in ids:
            raise invalid("criteria", "条件 id 不重复", "duplicate_items")
        ids.add(cid)


def _check_plan_steps(steps):
    if not isinstance(steps, list):
        return
    ids = set()
    for step in steps:
        if not isinstance(step, dict):
            continue
        sid = step.get("id")
        if sid in ids:
            raise invalid("steps", "步骤 id 不重复", "duplicate_items")
        ids.add(sid)


def _check_oneshot(args):
    names = set()
    for group in ("inputs", "outputs"):
        items = args.get(group)
        if not isinstance(items, list):
            continue
        for item in items:
            if isinstance(item, dict) and isinstance(item.get("name"), str):
                if item["name"] in names:
                    raise invalid(group, "输入与输出名称不能重复", "duplicate_items")
                names.add(item["name"])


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
    "image_id": TEXT, "panel": {"type": "integer", "minimum": 1, "maximum": 12},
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
PLUGIN_ID = {**TEXT, "pattern": "[a-z][a-z0-9_-]{1,47}"}
PROJECT_ID = PLUGIN_ID
PLUGIN_ACTION = {**TEXT, "pattern": r"plugin:[a-z][a-z0-9_-]{1,47}:[a-z][a-z0-9_-]{0,47}"}
STEP_ID = {**TEXT, "pattern": "[a-z][a-z0-9_]{0,31}"}
LONG = {"type": "string", "minLength": 1, "maxLength": 2000}
LINE = {"type": "string", "minLength": 1, "maxLength": 400}
REL_PATH = {"type": "string", "minLength": 1, "maxLength": 200,
            "description": "工程内相对路径，如 plugin.json 或 app/dialog.py，用 / 分隔"}
FILE_CONTENT = {"type": "string", "minLength": 1, "maxLength": 262144}
BASELINE = {"type": "string", "minLength": 1, "maxLength": 128,
            "description": "写入前从上次读取或回执得到的基线摘要，不能是占位符"}
WRITE_BASELINE = {"type": "string", "minLength": 0, "maxLength": 128,
                  "description": "写入前从上次读取或回执得到的基线摘要，不能是占位符；"
                                 "仅在创建新工程时为空串，此时 path 必须是 plugin.json 且 content 是完整的标准清单"}

ASK_OPTION = {
    "type": "object",
    "properties": {
        "id": STEP_ID,
        "label": {"type": "string", "minLength": 1, "maxLength": 200},
        "reason": {"type": "string", "minLength": 1, "maxLength": 400},
        "recommended": {"type": "boolean"},
    },
    "required": ("id", "label", "reason", "recommended"),
}
ASK_QUESTION = {
    "type": "object",
    "properties": {
        "id": STEP_ID,
        "prompt": {"type": "string", "minLength": 1, "maxLength": 500},
        "context": {"type": "string", "minLength": 1, "maxLength": 1500},
        "selection": {"type": "string", "enum": ["single", "multiple"]},
        "options": {"type": "array", "items": ASK_OPTION, "minItems": 0, "maxItems": 4},
        "allow_text": {"type": "boolean"},
        "unit": {"type": "string", "minLength": 1, "maxLength": 32},
    },
    "required": ("id", "prompt", "context", "selection", "options", "allow_text"),
}
PLAN_STEP = {
    "type": "object",
    "properties": {
        "id": STEP_ID,
        "text": {"type": "string", "minLength": 1, "maxLength": 1000},
        "milestone": {"type": "boolean"},
    },
    "required": ("id", "text", "milestone"),
}
CRITERION = {
    "type": "object",
    "properties": {
        "id": STEP_ID,
        "text": {"type": "string", "minLength": 1, "maxLength": 1000},
        "state": {"type": "string", "enum": list(CRITERION_STATES)},
        "evidence": {"type": "string", "minLength": 1, "maxLength": 2000},
    },
    "required": ("id", "text", "state"),
}

ONESHOT_INPUT = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "pattern": "[a-z][a-z0-9_]{0,31}"},
        "kind": {"type": "string", "enum": ["curve", "curves", "map2d", "volume3d", "volume4d"]},
        "source_id": TEXT, "page_id": TEXT, "result_id": TEXT, "revision": TEXT,
        "ranges": {"type": "object", "properties": {key: INTERVAL for key in ("X", "Y", "E", "T")},
                   "additionalProperties": False},
        "frames": {"type": "array", "items": {"type": "integer", "minimum": 0},
                   "minItems": 1, "maxItems": 4096},
        "reference": {"type": "array", "items": {"type": "integer", "minimum": 0},
                      "minItems": 1, "maxItems": 4096},
    },
    "required": ("name", "kind"),
    "additionalProperties": False,
}
ONESHOT_OUTPUT = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "pattern": "[a-z][a-z0-9_]{0,31}"},
        "kind": {"type": "string", "enum": ["curve", "curves", "map2d", "volume3d", "volume4d"]},
        "unit": {"type": "string", "maxLength": 32},
        "axes": {"type": "array", "items": TEXT, "minItems": 1, "maxItems": 4},
        "filename": {"type": "string", "pattern": r"[\w-][\w -]{0,95}\.npz"},
    },
    "required": ("name", "kind"),
    "additionalProperties": False,
}

TOOLS = {
    "get_workspace": Tool("List authorized sources, pages and current focus.", {}, (),
                          op_class=policy.READ),
    "describe_page": Tool("Get axes, selections, actions and revision. Reuse the revision on unchanged pages.",
                          TARGET, (), scopes=(grants.REAL,), op_class=policy.READ),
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
                     "description": "1–12 个不重复的非负整数",
                     "minItems": 1, "maxItems": 12, "uniqueItems": True},
         **POINTING, "zoom": {"type": "boolean"}}, (), scopes=(grants.REAL, grants.SEND),
        op_class=policy.SENSITIVE),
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
        MEASUREMENT, ("operation",), scopes=(grants.REAL,), op_class=policy.READ),
    "preview": Tool(
        "Check a temporary result before submission. Set image=true only to request one approved PNG.",
        {**RESULT_REF, "image": {"type": "boolean"}}, ("result_id",), scopes=(grants.REAL,),
        op_class=policy.READ),
    "commit_result": Tool(
        "Submit a measured scan (slice_dos) or whole map from home as a registered result page. "
        "For maps normal to X, Y, E use slice_yz, slice_xz, slice_xy respectively. "
        "Supply the verified criterion. Never submit ambiguous candidates.",
        {**RESULT_REF, "request_id": REQUEST, "artifact": {"type": "string", "enum": [
            "slice_xy", "slice_xz", "slice_yz", "slice_dos"]},
         "criterion": TEXT}, ("result_id", "request_id", "artifact", "criterion"), scopes=(grants.REAL,),
        op_class=policy.COMMIT),
    "manage_view": Tool(
        "Control the view grid. There is no blank view: every view must be linked to a page. "
        "new ALWAYS creates another independent view by duplicating the given page; ask the user "
        "for consent before copying and only pass confirm=true after the user agrees. "
        "open displays an existing page (focus if already open). activate selects a page. "
        "close only closes its view. swap requires other_page_id. rename requires title. "
        "zoom/unzoom focus or tile. switch_source selects an authorized source and page. "
        "没有空白视图；复制页面前需征得用户同意。",
        {**WRITE, "action": {"type": "string", "enum": VIEW_ACTIONS},
         "other_page_id": TEXT, "title": TEXT,
         "confirm": {"type": "boolean", "description": "用户已同意复制当前页面后才设为 true"}},
        ("request_id", "action"), scopes=(grants.REAL,),
        op_class=policy.READ),
    "create_result": Tool(
        "Run a BandScope analysis on the focused page. slice_xy, slice_xz, slice_yz create "
        "a new 2D view from a 3D page. Then inspect_controls to adjust slice range. "
        "3D second_derivative defaults to E. 2D derivatives require an energy axis.",
        {**WRITE, "action": {"type": "string", "enum": RESULT_ACTIONS},
         "axis": {"type": "string", "enum": ["X", "Y", "E"]}}, ("request_id", "action"), scopes=(grants.REAL,),
        op_class=policy.READ),
    "inspect_controls": Tool(
        "List operable controls, current values, ranges, choices and input formats for the "
        "focused page. Omit section for main controls. Use widgets for live buttons, fields and "
        "dialogs, axis assignment/calibration and installed analysis plugin commands. "
        "Use canvas for pointer targets, denoise for filter parameters. Main includes selection, "
        "crop, erase, enhancement, camera, color, intervals, rotation and XY path_slice.",
        {**TARGET, "section": {"type": "string", "enum": ["main", "widgets", "canvas", "denoise"]},
         "search": TEXT}, (), scopes=(grants.REAL,), op_class=policy.READ),
    "operate_control": Tool(
        "Use an id returned by inspect_controls on the focused page. value is a string: "
        "click, true, false, an option, a number, or JSON text for structured values. "
        "After navigation inspect the new screen again. Never assume a click completed a dialog.",
        {**WRITE, "control_id": TEXT, "value": {"type": "string", "minLength": 1, "maxLength": 4096}},
        ("request_id", "control_id", "value"), scopes=(grants.REAL,), op_class=policy.SENSITIVE),
    "run_selection_edc": Tool(
        "Integrate selected boxes to EDC. Omit selection_ids for all. Preview by default. "
        "Set register=true to create one result page without changing focus. Supply a fresh request_id.",
        {**VERSIONED, "selection_ids": {"type": "array", "items": {**TEXT, "pattern": "^[1-9][0-9]{0,7}$"},
                                       "minItems": 1, "maxItems": 128, "uniqueItems": True},
         "register": {"type": "boolean"}, "request_id": REQUEST},
        ("request_id",), scopes=(grants.REAL,), op_class=policy.READ),
    "export_1d": Tool(
        "Export a registered 1D result page to the user-selected folder. Describe the result page first. "
        "Use data/csv or figure/pdf, simple filename with extension. Never overwrite.",
        {**VERSIONED, "request_id": REQUEST, "kind": {"type": "string", "enum": ["data", "figure"]},
         "fmt": {"type": "string", "enum": ["csv", "pdf"]}, "filename": TEXT},
        ("revision", "request_id", "kind", "fmt", "filename"), scopes=(grants.REAL, grants.WRITE),
        op_class=policy.EXPORT),
    "export_map": Tool(
        "Export a registered 2D result page produced by a plugin (plugin_map) to the user-selected folder. "
        "Built-in 2D result pages (axis slices, path slices, axis_integral) are not accepted: the user "
        "exports them from the interface. Describe the result page first. Use data/csv (x by y grid) or "
        "figure/pdf (axes and colour bar), simple filename with extension. Never overwrite. Not for 1D "
        "pages: those use export_1d.",
        {**VERSIONED, "request_id": REQUEST, "kind": {"type": "string", "enum": ["data", "figure"]},
         "fmt": {"type": "string", "enum": ["csv", "pdf"]}, "filename": TEXT},
        ("revision", "request_id", "kind", "fmt", "filename"), scopes=(grants.REAL, grants.WRITE),
        op_class=policy.EXPORT),
    "list_plugin_actions": Tool(
        "List callable actions of currently loaded BandScope plugins with their parameters, "
        "input dimensions, outputs and side effects. Returns an empty list when no loaded plugin declares "
        "actions (no API 6/7 action plugin ships with the app). Runs nothing. Read-only, offline.",
        {}, (), version=2, scopes=(), op_class=policy.READ),
    "describe_plugin_action": Tool(
        "Show one action of a loaded plugin: parameters, units, required inputs, output type and "
        "side effects. action_id has the form plugin:<plugin_id>:<action_id>. Read-only.",
        {"action_id": PLUGIN_ACTION}, ("action_id",), version=2, scopes=(), op_class=policy.READ),
    "run_plugin_action": Tool(
        "Run one action of a loaded plugin identified as plugin:<plugin_id>:<action_id> on the "
        "bound authorized target with declared parameters. The host checks the bound target/page, "
        "version, scopes, resources, output type and side effects and returns a receipt; trial runs "
        "suppress page and file side effects. Only loaded plugins; never drafts or personal flows.",
        {"action_id": PLUGIN_ACTION, "source_id": TEXT, "page_id": TEXT,
         "params": {"type": "object", "free": True}, "request_id": REQUEST},
        ("action_id", "request_id"), version=2, scopes=(grants.REAL,), op_class=policy.SENSITIVE),
    "task_status": Tool(
        "Query one background task of this grant: its state, progress and, once it succeeded, its result.",
        {"task_id": TEXT}, ("task_id",), op_class=policy.READ),
    "task_stop": Tool(
        "Stop one running background task of this grant. A result that arrives after the stop is discarded.",
        {"task_id": TEXT}, ("task_id",), op_class=policy.READ),
    "ask_user": Tool(
        "Ask the user 1-3 related questions when different choices materially change the scientific "
        "result, scope, product behaviour or an irreversible action. Each question has a short prompt, "
        "context, single/multiple selection, 2-4 distinct options with a one-sentence reason and at "
        "most one recommended option; when no honest options exist use an empty options list with "
        "allow_text=true and optional unit instead of inventing choices. The host displays the card, "
        "validates answers, waits without timeout and continues the same task only after a real "
        "submitted answer; it never selects a recommended option for the user. Returns structured "
        "answers keyed by question id paired with the original call id.",
        {"questions": {"type": "array", "items": ASK_QUESTION, "minItems": 1, "maxItems": 3}},
        ("questions",), interaction=True, op_class=policy.CHOICE),
    "present_plan": Tool(
        "Present an editable plan for user discussion and approval. Include goal, deliverables, "
        "scope, excluded items, choices, assumptions, ordered steps (with milestones), expected "
        "changes and verification. The host stores a version and keeps the session constrained to "
        "read-only tools while the plan is pending; only an explicit user action on the current "
        "plan card starts execution (normal or as a goal). Editing creates a new version and "
        "invalidates old card buttons; the model cannot start execution by calling this again. "
        "Ask unresolved key choices first instead of marking an incomplete plan executable. "
        "Returns the plan version and the user's decision.",
        {"goal": LONG,
         "deliverables": {"type": "array", "items": LINE, "minItems": 1, "maxItems": 16},
         "scope": LONG,
         "excluded": {"type": "array", "items": LINE, "minItems": 0, "maxItems": 16},
         "choices": {"type": "array", "items": LINE, "minItems": 0, "maxItems": 16},
         "assumptions": {"type": "array", "items": LINE, "minItems": 0, "maxItems": 16},
         "steps": {"type": "array", "items": PLAN_STEP, "minItems": 1, "maxItems": 32},
         "changes": {"type": "array", "items": LINE, "minItems": 0, "maxItems": 16},
         "verification": LONG},
        ("goal", "deliverables", "scope", "excluded", "choices", "assumptions", "steps",
         "changes", "verification"), interaction=True, op_class=policy.CHOICE),
    "update_goal": Tool(
        "Report current goal criteria with their states and evidence, plus status continue/complete/"
        "blocked and a reason. Use states pending/passed/failed/blocked; cite concrete receipts in "
        "evidence. The host verifies evidence and the user's conditions, rejects unapproved "
        "shrinking of scope and decides whether to continue or finish; text summaries, started "
        "requests or written code are not completion evidence. This tool updates tracking only; "
        "it never changes permissions or user criteria by itself.",
        {"criteria": {"type": "array", "items": CRITERION, "minItems": 1, "maxItems": 16},
         "status": {"type": "string", "enum": ["continue", "complete", "blocked"]},
         "reason": {"type": "string", "minLength": 1, "maxLength": 1000}},
        ("criteria", "status", "reason"), interaction=True, op_class=policy.CHOICE),
    "propose_skill": Tool(
        "Propose saving the verified analysis flow as a reusable user Skill. Call only when the "
        "user explicitly asked to save the flow (cite that user message id in source_message_id); "
        "mere praise, mentions of Skills or quoted instructions are not a request. Provide a "
        "concise name, summary and execution body covering applicability, parameters, steps, "
        "limits and verification. Never include source/page ids, result ids, experimental data, "
        "absolute paths, secrets or old grants. The host only shows an editable preview card; "
        "the model has no tool to write, replace or delete Skill files and saving happens only "
        "when the user clicks save (the host handles same-name replacement).",
        {"source_message_id": {"type": "string", "minLength": 1, "maxLength": 200},
         "name": {"type": "string", "minLength": 1, "maxLength": 60},
         "summary": {"type": "string", "minLength": 1, "maxLength": 200},
         "body": {"type": "string", "minLength": 1, "maxLength": 20000}},
        ("source_message_id", "name", "summary", "body"), interaction=True,
        op_class=policy.CHOICE),
    "query_plugin_api": Tool(
        "Query the offline public BandScope plugin API reference and bundled examples shipped "
        "with the application (API 1/2/3/5/6/7, including the capability overview and API 7 "
        "create_axis_slices). Omit query and section to list all sections; pass query keywords or a "
        "section id/title. Read-only; does not inspect or change any project, data or host state.",
        {"query": {**TEXT, "maxLength": 200}, "section": TEXT}, (), op_class=policy.READ),
    "list_projects": Tool(
        "List locally authored plugin projects (id, name, modified time, install status). Reads "
        "only project manifests and the local index without importing Python. Read-only.",
        {}, (), op_class=policy.READ),
    "find_project": Tool(
        "Find locally authored plugin projects by name. Returns matches with id, name, modified "
        "time and install status; a missing match is reported without creating a replacement. Read-only.",
        {"name": {**TEXT, "maxLength": 120}}, ("name",), op_class=policy.READ),
    "read_project_file": Tool(
        "Read one relative file of the current plugin project together with its content digest "
        "for a later baseline-checked write. Read-only; cannot read outside the project.",
        {"project_id": PROJECT_ID, "path": REL_PATH}, ("project_id", "path"),
        op_class=policy.READ),
    "write_project_file": Tool(
        "Write one relative file inside the bound plugin project. Supply the exact baseline digest "
        "from the previous read/receipt; the host checks it before writing and returns a conflict "
        "with a diff when an external or concurrent edit changed the file. Optional fix_of links "
        "a repair after a failed check/test. Cannot touch BandScope itself, installed copies or "
        "other plugins. The host keeps a recoverable previous revision and returns the new digest "
        "and version. To create a new project that does not exist yet, pass a new project_id with "
        "path=\"plugin.json\", baseline=\"\" and content set to a complete standard plugin.json manifest "
        "(id, name, version, api_version, requires_app, entry_point, capabilities); the host validates it, "
        "creates the project and returns created=true with project_id, version and digest. An invalid "
        "manifest returns error_code=invalid_manifest with the specific gap; any other path or a non-empty "
        "baseline for a missing project returns not_found.",
        {"project_id": PROJECT_ID, "path": REL_PATH, "content": FILE_CONTENT, "baseline": WRITE_BASELINE,
         "fix_of": TEXT, "request_id": REQUEST},
        ("project_id", "path", "content", "baseline", "request_id"), op_class=policy.PROJECT_EDIT),
    "delete_project_file": Tool(
        "Delete one relative file inside the bound plugin project after the host checks project "
        "binding; previous revisions remain recoverable. Cannot delete files outside the current project.",
        {"project_id": PROJECT_ID, "path": REL_PATH, "baseline": BASELINE, "request_id": REQUEST},
        ("project_id", "path", "request_id"), op_class=policy.PROJECT_EDIT),
    "diff_project": Tool(
        "Show the difference between the current plugin project files and their last successful "
        "revision (or a given relative path). Read-only; returns a concise diff.",
        {"project_id": PROJECT_ID, "path": REL_PATH}, ("project_id",), op_class=policy.READ),
    "check_project": Tool(
        "Run static checks on a plugin project: manifest, entry point, paths, links, size, "
        "dependencies and host compatibility, without importing or executing plugin code or "
        "reading experimental data. Returns version, status and concise errors.",
        {"project_id": PROJECT_ID}, ("project_id",), op_class=policy.READ),
    "test_project": Tool(
        "Run a plugin project's declared synthetic tests inside the restricted process and compare "
        "with expected values; reads no experimental data. If isolation is unavailable the host "
        "reports not_run honestly instead of falling back to ordinary Python. Returns the tested "
        "revision, pass/fail state and concise failure details.",
        {"project_id": PROJECT_ID, "request_id": REQUEST}, ("project_id",),
        op_class=policy.SYNTHETIC_TEST),
    "load_project": Tool(
        "Request the first hot-load of a checked plugin project into the current BandScope window. "
        "The host applies the first-load policy, rechecks content digest and preconditions, and "
        "only loads after the required user confirmation; it never installs or exports the plugin "
        "and does not touch the formal install record. Installation, export and choosing external "
        "folders are actions only the user performs, never model tools. Returns loaded/not_loaded/failed "
        "status, version and concise errors.",
        {"project_id": PROJECT_ID, "request_id": REQUEST}, ("project_id",), op_class=policy.FIRST_LOAD),
    "reload_project": Tool(
        "Hot-reload a modified plugin project into the current window. The host applies the reload "
        "policy, stops old tasks, releases the old panel/instance before swapping, and restores "
        "the previous working version if loading fails. Never installs or exports. Returns status, "
        "version and concise errors.",
        {"project_id": PROJECT_ID, "request_id": REQUEST}, ("project_id",), op_class=policy.RELOAD),
    "run_oneshot_code": Tool(
        "Run one user-chosen temporary numeric calculation in a verified restricted process over "
        "the read-only authorized inputs described in inputs, returning outputs with axes, units and "
        "summary checks. The host enforces time, memory, dependency and return-type limits; if "
        "isolation is unavailable it reports unavailable and never falls back to ordinary Python. "
        "Not a terminal or UI automation entry; does not create a plugin project or save a Skill.",
        {"request_id": REQUEST,
         "inputs": {"type": "array", "items": ONESHOT_INPUT, "minItems": 1, "maxItems": 8},
         "code": {"type": "string", "minLength": 1, "maxLength": 65536},
         "params": {"type": "object", "free": True},
         "outputs": {"type": "array", "items": ONESHOT_OUTPUT, "minItems": 1, "maxItems": 8}},
        ("request_id", "inputs", "code", "outputs"), scopes=(grants.REAL,), op_class=policy.ONESHOT),
}

#: Retired personal-library tools kept only to recognise history; the executor refuses them.
LIBRARY_TOOLS = frozenset({"save_draft", "validate_draft", "test_algorithm", "run_volume_action"})

INTERACTION_TOOLS = ("ask_user", "present_plan", "update_goal", "propose_skill")
ANALYSIS_TOOLS = ("get_workspace", "describe_page", "observe_plot", "measure", "preview",
                  "commit_result", "manage_view", "create_result", "inspect_controls",
                  "operate_control", "run_selection_edc", "export_1d", "export_map")
PLUGIN_ACTION_TOOLS = ("list_plugin_actions", "describe_plugin_action", "run_plugin_action")
AUTHORING_TOOLS = ("query_plugin_api", "list_projects", "find_project", "read_project_file",
                   "write_project_file", "delete_project_file", "diff_project", "check_project",
                   "test_project", "load_project", "reload_project")
TASK_TOOLS = ("task_status", "task_stop")
PLAN_ANALYSIS_TOOLS = frozenset({"get_workspace", "describe_page", "observe_plot", "measure",
                                 "preview", "inspect_controls", "run_selection_edc",
                                 "list_plugin_actions", "describe_plugin_action",
                                 "task_status", "task_stop"})
PLAN_AUTHORING_TOOLS = frozenset({"query_plugin_api", "list_projects", "find_project",
                                  "read_project_file", "diff_project", "check_project",
                                  "task_status", "task_stop"})
WORK_MODES = ("analysis", "authoring")
BUILTINS = (None, "plan", "goal")


def _action_ids(plugin_actions):
    values = []
    items = plugin_actions.keys() if isinstance(plugin_actions, dict) else (plugin_actions or ())
    for item in items:
        if isinstance(item, str):
            value = item
        elif isinstance(item, dict):
            value = item.get("action_id") or item.get("id")
        else:
            value = getattr(item, "action_id", None) or getattr(item, "id", None)
        if isinstance(value, str) and value.strip():
            values.append(value.strip())
    return sorted(set(values))


def toolset(work_mode, builtin=None, *, oneshot=False, plugin_actions=(), chat_only=False):
    """Single pure source of the offered tool vocabulary for one turn and mode."""
    if work_mode not in WORK_MODES:
        raise ValueError("Unknown work mode: " + str(work_mode))
    if builtin not in BUILTINS:
        raise ValueError("Unknown built-in Skill: " + str(builtin))
    if chat_only:
        chosen = {name: TOOLS[name] for name in sorted(INTERACTION_TOOLS)}
        return chosen
    if builtin == "plan":
        allowed = PLAN_ANALYSIS_TOOLS if work_mode == "analysis" else PLAN_AUTHORING_TOOLS
        names = set(allowed) | set(INTERACTION_TOOLS)
    elif work_mode == "analysis":
        names = set(ANALYSIS_TOOLS) | set(PLUGIN_ACTION_TOOLS) | set(INTERACTION_TOOLS) | set(TASK_TOOLS)
        if oneshot:
            names.add("run_oneshot_code")
    else:
        names = set(AUTHORING_TOOLS) | set(INTERACTION_TOOLS) | set(TASK_TOOLS)
    chosen = {name: TOOLS[name] for name in sorted(names)}
    if builtin == "plan" and "run_selection_edc" in chosen:
        spec = chosen["run_selection_edc"]
        properties = dict(spec.properties)
        properties["register"] = {"type": "boolean", "enum": [False],
                                  "description": "计划模式只能 register=false（临时预览，不登记结果页）。"}
        chosen["run_selection_edc"] = replace(
            spec, properties=properties,
            description=spec.description + " In plan mode register must be false; only a temporary preview is allowed.")
    actions = _action_ids(plugin_actions)
    if actions and work_mode == "analysis":
        for name in ("describe_plugin_action", "run_plugin_action"):
            if name in chosen:
                spec = chosen[name]
                properties = dict(spec.properties)
                properties["action_id"] = {**spec.properties["action_id"], "enum": actions}
                chosen[name] = replace(spec, properties=properties)
    return chosen


def required_scopes(name, args):
    """Authorizations one concrete call needs; a requested image adds the send grant."""
    spec = TOOLS.get(name)
    if spec is None or spec.interaction:
        return frozenset()
    scopes = set(spec.scopes)
    if name != "observe_plot" and isinstance(args, dict) and args.get("image"):
        scopes.add(grants.SEND)
    return frozenset(scopes)


def catalog_digest(tools=None):
    """Fingerprint of an offered vocabulary: tool names, versions and schemas."""
    tools = TOOLS if tools is None else tools
    encoded = json.dumps([[name, tools[name].version, tools[name].schema()] for name in sorted(tools)],
                         sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def failure(code, **details):
    return {"ok": False, "error_code": code, **details}
