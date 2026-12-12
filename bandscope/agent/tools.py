"""Small closed tool vocabulary shared by the local assistant and MCP."""
import re
from dataclasses import dataclass


class Rejected(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class Tool:
    description: str
    properties: dict
    required: tuple

    def schema(self):
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}

    def validate(self, args):
        if (not isinstance(args, dict) or args.keys() - self.properties.keys()
                or set(self.required) - args.keys()):
            raise Rejected("invalid_arguments")
        for key, value in args.items():
            rule = self.properties[key]
            if rule["type"] == "boolean":
                valid = type(value) is bool
            elif rule["type"] == "array":
                valid = (isinstance(value, list) and 1 <= len(value) <= 128
                         and all(isinstance(i, str) and re.fullmatch(r"[1-9][0-9]{0,7}", i)
                                 for i in value) and len(set(value)) == len(value))
            else:
                valid = (isinstance(value, str) and rule.get("minLength", 1) <= len(value) <= rule.get("maxLength", 128)
                         and value in rule.get("enum", (value,)))
            if not valid:
                raise Rejected("invalid_arguments")


TEXT = {"type": "string", "minLength": 1, "maxLength": 128}
TARGET = {"source_id": TEXT, "page_id": TEXT}
VERSIONED = {**TARGET, "revision": TEXT}
REQUEST = {**TEXT, "description": "Unique operation ID. Reuse only to retry the identical call."}
WRITE = {**TARGET, "request_id": REQUEST}
VIEW_ACTIONS = ["new", "open", "activate", "switch_source", "close", "swap", "zoom",
                "unzoom", "rename", "delete_page", "refresh"]
RESULT_ACTIONS = ["slice_xy", "slice_xz", "slice_yz", "energy_dos", "second_derivative",
                  "slice_dos", "log", "copy_curve", "paste_curve"]
TOOLS = {
    "get_workspace": Tool("List authorized sources, pages and current focus.", {}, ()),
    "describe_page": Tool("Get axes, selected boxes, supported actions and revision before each operation.",
                          TARGET, tuple(TARGET)),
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
        {**VERSIONED, "selection_ids": {"type": "array", "items": TEXT,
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


def failure(code):
    return {"ok": False, "error_code": code}
