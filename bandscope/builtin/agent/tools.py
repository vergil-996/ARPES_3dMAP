# -*- coding: utf-8 -*-
"""Agent 2.0 工具词汇表：参数校验 + 静态内置工具规格 + 动态扩展点合并。

旧 `bandscope/agent/tools.py` 的静态工具表升级为：
- 内置工具规格（本模块）只描述通用能力，经 core.* 服务执行，不硬编码业务页型；
- 其他插件经 `agent.tools` 扩展点贡献的 `AgentToolContribution` 在运行时动态合并，
  聊天工具集、离线参考与 MCP 工具列表全部读同一份实时目录。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.agent import AuthorizationClass


class Rejected(Exception):
    """参数或执行校验被拒绝；回执含稳定错误码与可读细节。"""

    def __init__(self, code: str, **details: Any) -> None:
        self.code = code
        self.details = details
        super().__init__(code)

    def receipt(self) -> Dict[str, Any]:
        return failure(self.code, **self.details)


def invalid(field: str, expected: Any, reason: str = "invalid_value", action: str = "按字段约束修正后只重试该步。"):
    return Rejected("invalid_arguments", field=field, expected=expected, reason=reason,
                    next_action=action, executed=False)


def failure(code: str, **details: Any) -> Dict[str, Any]:
    return {"ok": False, "error_code": code, **details}


def _free(value: Any, key: str, depth: int = 0) -> None:
    """A bounded JSON value: declarations and flow parameters are free-form objects."""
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


def _validate(value: Any, rule: Mapping[str, Any], key: str) -> None:
    kind = rule.get("type")
    # Plugin schemas may declare a nullable scalar. Keep numeric bounds and
    # enum checks on the non-null branch, including the bool/int distinction.
    if isinstance(kind, list):
        if (len(kind) != 2 or "null" not in kind
                or not any(k in ("number", "integer", "string", "boolean") for k in kind)):
            raise invalid(key, "可空标量声明", "invalid_type")
        kind = "null" if value is None else next(k for k in kind if k != "null")
    if kind == "object":
        if not isinstance(value, dict):
            raise invalid(key, "JSON 对象")
        if rule.get("free"):
            _free(value, key)
            return
        for field in rule.get("required", ()):
            if field not in value:
                raise invalid(field, "必填字段", "missing_field")
        properties = rule.get("properties", {})
        if value.keys() - properties.keys():
            raise invalid(key, "只允许工具声明的字段", "unexpected_field")
        for field, item in value.items():
            _validate(item, properties[field], field)
        return
    expected = rule.get("description", kind)
    if kind == "array":
        if not isinstance(value, list):
            raise invalid(key, expected, "invalid_type")
        if not rule.get("minItems", 0) <= len(value) <= rule.get("maxItems", 10 ** 9):
            raise invalid(key, expected, "invalid_length")
        if "items" not in rule or rule["items"] == {}:
            _free(value, key)
        elif isinstance(rule["items"], Mapping):
            for item in value:
                _validate(item, rule["items"], key)
        else:
            raise invalid(key, "数组元素声明", "invalid_type")
        if rule.get("uniqueItems") and len(set(map(repr, value))) != len(value):
            raise invalid(key, expected, "duplicate_items")
        return
    if kind == "null":
        valid = value is None
    elif kind == "boolean":
        valid = type(value) is bool
    elif kind in ("integer", "number"):
        valid = type(value) is int or (kind == "number" and type(value) is float and math.isfinite(value))
        valid = valid and rule.get("minimum", -1e308) <= value <= rule.get("maximum", 1e308)
        expected = f"{kind} [{rule.get('minimum', '-∞')}, {rule.get('maximum', '∞')}]"
    else:
        text = value if isinstance(value, str) else ""
        minimum = rule.get("minLength", 1)
        allow_blank = (minimum == 0 and key == "new_text")
        valid = (isinstance(value, str) and (allow_blank or not text or text.strip())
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
    properties: Dict[str, Any]
    required: tuple
    version: int = 1
    scopes: tuple = ()
    interaction: bool = False
    op_class: Optional[AuthorizationClass] = None
    builtin_name: str = ""

    def schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": self.properties,
                "required": list(self.required), "additionalProperties": False}

    def validate(self, args: Any) -> None:
        _validate(args, self.schema(), "arguments")
        if self.builtin_name in {"read_project_file", "write_project_file", "edit_project_file",
                                 "delete_project_file", "diff_project", "search_project_files"} and "path" in args:
            _check_relative_path(args.get("path"))
        if self.builtin_name == "search_project_files" and "query" in args:
            query = args.get("query")
            if isinstance(query, str) and ("\n" in query or "\r" in query):
                raise invalid("query", "1–256 个字符的非空白单行文本", "invalid_value")
        if self.builtin_name == "edit_project_file" and ("edits" in args) == ("append_lines" in args):
            raise invalid("edits", "edits 与 append_lines 必须且只能提供一个", "invalid_combination")
        if self.builtin_name == "read_project_file":
            has_start = "start_line" in args
            has_end = "end_line" in args
            if has_start != has_end:
                missing_key = "end_line" if has_start else "start_line"
                raise invalid(missing_key, "分段读取须同时提供 start_line 与 end_line", "missing_field")
            if has_start and has_end:
                start_line = args.get("start_line")
                end_line = args.get("end_line")
                if start_line > end_line:
                    raise invalid("end_line", "须满足 1 ≤ start_line ≤ end_line", "invalid_value")
                if end_line - start_line + 1 > 200:
                    raise invalid("end_line", "单次最多请求 200 行", "invalid_value")
        if self.builtin_name == "ask_user" and "questions" in args:
            _check_questions(args.get("questions"))
        if self.builtin_name == "update_goal":
            _check_criteria(args.get("criteria"))
        if self.builtin_name == "present_plan" and "steps" in args:
            _check_plan_steps(args.get("steps"))
        if self.builtin_name == "run_oneshot_code":
            _check_oneshot(args)
        if self.builtin_name in ("observe_plot", "measure") and "image_id" in self.properties:
            if "image_id" in args and "region" not in args:
                raise invalid("region", "复看原图时提供 region")
            if "image_id" not in args and args.keys() & {"region", "panel", "zoom"}:
                raise invalid("image_id", "标点、指定面板或放大时必须引用原图")
        if self.builtin_name == "measure" and "operation" in args:
            op = args.get("operation")
            if op != "scan_peaks" and args.keys() & {"difference", "drift"}:
                raise invalid("operation", "difference 和 drift 仅用于 scan_peaks")
            if op != "scan_quantile" and (args.keys() & {"quantile", "frame_range"}
                                          or any("background" in r for r in args.get("regions", []))):
                raise invalid("operation", "quantile、frame_range、区域背景仅用于 scan_quantile")
            if op == "scan_quantile":
                if "quantile" not in args:
                    raise invalid("quantile", "提供 0 到 1 的分位数", "missing_field")
                if args.get("axis", "E") != "E" or set(args.get("ranges", {})) - {"E"}:
                    raise invalid("ranges", "按 E 轴求分位数，X/Y 信号和背景范围分别写入 regions")
                if not args.get("regions") or any(
                    not {"X", "Y"} <= r["ranges"].keys() or not r.get("background")
                    for r in args["regions"]
                ):
                    raise invalid("regions", "每区必须有 id、含 X/Y 的 ranges 和含 X/Y 的等面积 background")
            if op in ("scan_peaks", "scan_quantile"):
                if "difference" in args and "drift" in args:
                    raise invalid("drift", "区域间差值 difference 与各区域峰位漂移 drift 请分别测量")
                if not args.get("regions"):
                    raise invalid("regions", '逐帧取峰至少一个区域，全范围传 [{"id":"all","ranges":{}}]', "missing_field")
                if args.keys() & {"image_id", "boxes", "roi_axes", "border"}:
                    raise invalid("regions", "原源逐帧分析请使用 regions 和 ranges")
            elif "regions" in args:
                raise invalid("operation", "regions 仅用于 scan_peaks 或 scan_quantile")
            if args.keys() & {"layers", "extrema", "grouped", "min_distance"} and op != "peaks":
                raise invalid("operation", "layers、grouped、min_distance 和 extrema 只用于 peaks")
            if "axis" in args and op in ("stats", "scan"):
                raise invalid("axis", "stats 和 scan 请省略 axis")
            if "border" in args and op == "scan":
                raise invalid("border", "背景对照请另用 stats 试算")
            if "image_id" in args and (args.get("units", "index") != "index" or "boxes" in args):
                raise invalid("image_id", "图上标记不能与物理坐标或 boxes 混用")


def _check_relative_path(path: Any) -> None:
    if not isinstance(path, str):
        return
    if (path.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", path) or "\\" in path
            or ":" in path or any(ord(char) < 32 for char in path)):
        raise invalid("path", "工程内相对路径，用 / 分隔，不能是绝对路径或含 ..", "invalid_path")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise invalid("path", "工程内相对路径，用 / 分隔，不能是绝对路径或含 ..", "invalid_path")


def _check_questions(questions: Any) -> None:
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
            raise invalid("options", "没有合理选项时必须设置 allow_text=true", "missing_field")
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


def _check_criteria(criteria: Any) -> None:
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


def _check_plan_steps(steps: Any) -> None:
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


def _check_oneshot(args: Mapping[str, Any]) -> None:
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


# --------------------------------------------------------------------------- 操作分类

_AUTHORING_READ = frozenset({
    "query_plugin_api", "inspect_plugin_contracts", "list_projects", "find_project",
    "search_project_files", "read_project_file", "diff_project", "check_project",
})
_MUTATING = frozenset({
    "manage_view", "create_result", "export_1d", "export_map", "run_plugin_action",
    "run_oneshot_code", "write_project_file", "edit_project_file", "delete_project_file",
    "test_project", "load_project", "reload_project", "rollback_project", "operate_control",
    "commit_result",
})
_INTERACTION_TOOLS = ("ask_user", "present_plan", "update_goal", "propose_skill")


def is_write(name: str, args: Any) -> bool:
    args = args if isinstance(args, dict) else {}
    if name in _INTERACTION_TOOLS or name == "request_install_project":
        return False
    if name in _AUTHORING_READ:
        return False
    if name in _MUTATING:
        return True
    return name == "run_selection_edc" and args.get("register") is True


def classify_op_class(name: str, args: Any = None) -> AuthorizationClass:
    """Map a concrete tool call to a frozen AuthorizationClass (contract matrix)."""
    args = args if isinstance(args, dict) else {}
    spec = TOOLS.get(name)
    if spec is not None:
        if spec.interaction:
            return AuthorizationClass.CHOICE
        return spec.op_class or AuthorizationClass.READ
    return AuthorizationClass.SENSITIVE


# --------------------------------------------------------------------------- Schema 常量

TEXT = {"type": "string", "minLength": 1, "maxLength": 128}
TARGET = {"source_id": TEXT, "page_id": TEXT}
VERSIONED = {**TARGET, "revision": {**TEXT, "description": "Use the exact previous receipt. Never a placeholder."}}
REQUEST = {**TEXT, "description": "Unique operation ID. Reuse only to retry the identical call."}
WRITE = {**TARGET, "request_id": REQUEST}
VIEW_ACTIONS = ["new", "new_blank", "duplicate", "open", "activate_page", "activate_view",
                "bind", "switch_source", "close", "swap", "zoom", "unzoom", "rename",
                "delete_page", "refresh"]
INTERVAL = {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
            "description": "[下限,上限]，包含两端"}
LONG = {"type": "string", "minLength": 1, "maxLength": 2000}
LINE = {"type": "string", "minLength": 1, "maxLength": 400}
REL_PATH = {"type": "string", "minLength": 1, "maxLength": 200,
            "description": "工程内相对路径，如 plugin.json 或 tests/ui_selftest.py，用 / 分隔"}
FILE_CONTENT = {"type": "string", "minLength": 1, "maxLength": 262144}
BASELINE = {"type": "string", "minLength": 0, "maxLength": 128,
            "description": "写入前从上次读取或回执得到的基线摘要，不能是占位符；创建新工程时可为空串"}
PLUGIN_ID = {**TEXT, "pattern": "[a-z][a-z0-9_.-]{1,63}"}
PROJECT_ID = PLUGIN_ID
PLUGIN_ACTION = {**TEXT, "pattern": r"plugin:[a-z][a-z0-9_-]{1,47}:[a-z][a-z0-9_-]{0,47}"}
STEP_ID = {**TEXT, "pattern": "[a-z][a-z0-9_]{0,31}"}
FORMAT_ID = {"type": "string", "minLength": 1, "maxLength": 32}
POINTING = {
    "image_id": TEXT,
    "panel": {"type": "integer", "minimum": 1, "maximum": 12},
    "region": {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1},
               "description": "归一化点 [u,v] 或矩形 [左,上,右,下]，范围 0–1",
               "minItems": 2, "maxItems": 4},
}
SCAN_PEAK_HELP = (
    'scan_peaks 在未变换四维原源上按必填 regions（全范围 [{"id":"all","ranges":{}}]）逐帧求平均谱的唯一最强峰，'
    "默认沿 E，missing 全缺测、flat 平谱、tied 并列均保留空值。"
    "峰位漂移用 drift，按真实时间排序，重复时间先平均有效峰位，再减去 baseline_before 之前的基准，"
    "statistic 选 median 或 mean，time_unit 和 unit 可分别换算延迟及能量单位。"
    "peak_indices 保留零起算的原始峰位索引，定标不可用时 drift.unit 可指定 index，勿按旧定标反推。"
    "可选 difference 按 left 减 right，baseline_before 取此前有效帧均值归零，unit 可指定 eV 或 meV。"
    "scan_quantile 按原始扫描帧计算扣背景后的能量分位数。每区填 id、ranges（X/Y 信号框）和 background"
    "（X/Y 等采样面积背景框）。区间含两端，背景不能与信号共享采样点。已有选区先读取边界。"
    "同图比较的区域一次列全。各能层积分相减后负值截零，按 E 升序求归一化累计强度"
    "首次达到 quantile 的能量，零总量或缺测留空。答复、图表和后续工程沿用 measured.quantity_name。"
    "0.5 对应中位能量 E50，区别于按峰高取值的半高位置。用 scan_curve 登记各区随扫描轴的曲线。"
)
AXIS_RANGES = {"type": "object", "properties": {key: INTERVAL for key in ("X", "Y", "E")},
               "additionalProperties": False}
MEASUREMENT = {
    **VERSIONED, **POINTING,
    "operation": {"type": "string", "enum": ["stats", "profile", "peaks", "map", "scan", "scan_peaks", "scan_quantile"]},
    "axis": {"type": "string", "enum": ["X", "Y", "E"], "description": "profile/map/peaks/scan_peaks 使用"},
    "units": {"type": "string", "enum": ["index", "physical"]},
    "ranges": AXIS_RANGES,
    "regions": {"type": "array", "minItems": 1, "maxItems": 16,
                "items": {"type": "object", "properties": {"id": TEXT, "ranges": AXIS_RANGES,
                          "background": {"type": "object", "properties": {"X": INTERVAL, "Y": INTERVAL},
                                         "required": ["X", "Y"], "additionalProperties": False}},
                          "required": ["id", "ranges"], "additionalProperties": False}},
    "quantile": {"type": "number", "minimum": 0, "maximum": 1, "description": "scan_quantile 的归一化累计阈值"},
    "frame_range": {"type": "array", "items": {"type": "integer", "minimum": 0}, "minItems": 2, "maxItems": 2,
                    "description": "scan_quantile 原始帧索引闭区间，从 0 开始，省略取全部帧"},
    "difference": {"type": "object", "properties": {"left": TEXT, "right": TEXT, "unit": TEXT,
                                                     "baseline_before": {"type": "number"}},
                   "required": ["left", "right"], "additionalProperties": False},
    "drift": {"type": "object", "properties": {
        "baseline_before": {"type": "number", "description": "严格早于此延迟，单位为输出 time_unit（默认原单位）"},
        "statistic": {"type": "string", "enum": ["median", "mean"]},
        "time_unit": {"type": "string", "enum": ["fs", "ps"]},
        "unit": {"type": "string", "enum": ["eV", "meV", "index"]}},
        "required": ["baseline_before", "statistic"], "additionalProperties": False},
    "roi_axes": {"type": "array", "items": {"type": "string", "enum": ["X", "Y", "E"]},
                 "minItems": 2, "maxItems": 2, "uniqueItems": True,
                 "description": "盒框与背景对照的有序两轴，默认 [X,Y]"},
    "boxes": {"type": "array", "minItems": 1, "maxItems": 16,
              "items": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4}},
    "layers": {"type": "array", "minItems": 1, "maxItems": 16, "uniqueItems": True,
               "items": {"type": "integer", "minimum": 0}},
    "min_distance": {"type": "integer", "minimum": 1, "maximum": 4096,
                     "description": "peaks 投影网格中两峰最小欧氏距离（索引），默认 1，按强度优先保留"},
    "grouped": {"type": "boolean", "description": "peaks 按每个框及各指定层分别寻峰，最多 64 组"},
    "extrema": {"type": "string", "enum": ["max", "min"]},
    "border": {"type": "integer", "minimum": 1, "maximum": 16},
}
RESULT_REF = {**VERSIONED, "result_id": TEXT}
REVIEW_SPEC = {
    "type": "object",
    "properties": {
        "signal_id": {**TEXT, "description": "候选区域 measure(operation='stats') 成功回执中的 result_id，不能填选区编号。"},
        "control": {"type": "string", "enum": ["border", "region", "layer"]},
        "control_id": {**TEXT, "description": "region 或 layer 填对照区域 stats 的 result_id。border 不填。"},
        "expected": {"type": "string", "enum": ["higher", "lower"]},
    },
    "required": ("signal_id", "control", "expected"),
    "additionalProperties": False,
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
    "properties_free": True,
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
}

ASK_OPTION = {
    "type": "object",
    "properties": {
        "id": STEP_ID,
        "label": {"type": "string", "minLength": 1, "maxLength": 200},
        "reason": {"type": "string", "minLength": 1, "maxLength": 400},
        "recommended": {"type": "boolean"},
    },
    "required": ("id", "label", "reason"),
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
    "required": ("id", "prompt", "context", "selection", "options"),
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
        "state": {"type": "string", "enum": ["pending", "passed", "failed", "blocked"]},
        "evidence": {"type": "string", "minLength": 1, "maxLength": 2000},
        "deliverable_ids": {"type": "array", "items": STEP_ID, "maxItems": 16},
        "kind": {"type": "string", "maxLength": 64},
    },
    "required": ("id", "text", "state"),
}

FILE_SHA256 = {"type": "string", "pattern": "^[0-9a-f]{64}$", "minLength": 64, "maxLength": 64,
                "description": "目标文件完整原始字节的小写 SHA-256（来自最近一次 read_project_file 或 search_project_files 的 file_digest），不能是片段摘要、工程摘要或空串"}
EDIT_ITEM = {
    "type": "object",
    "properties": {
        "old_text": {"type": "string", "minLength": 1, "maxLength": 8192,
                     "description": "精确字面匹配的旧文本（含非空白字符，区分大小写、缩进与行尾）"},
        "new_text": {"type": "string", "minLength": 0, "maxLength": 8192,
                     "description": "替换后的新文本（可为空串表示删除；插入时把唯一锚点保留在新文本中）"},
    },
    "required": ("old_text", "new_text"),
    "additionalProperties": False,
}
PROJECT_SCHEMA = {
    "type": "object",
    "properties": {
        "project_id": PROJECT_ID,
        "path": REL_PATH,
        "content": FILE_CONTENT,
        "baseline": BASELINE,
        "fix_of": TEXT,
        "request_id": REQUEST,
    },
    "required": ("project_id", "path", "content", "baseline", "request_id"),
}

# --------------------------------------------------------------------------- 内置工具规格

_TOOL_DICT: Dict[str, Tool] = {
    "get_workspace": Tool(
        "只读列出本会话可见的数据源、页面树、视图网格与当前焦点。空列表只反映本会话的可见范围。",
        {}, (), op_class=AuthorizationClass.READ,
    ),
    "describe_page": Tool(
        "按 page_id 只读核对目标页的类型、标题、参数版本、绑定视图、数据快照轴与形状。已登记的页面无需先打开视图。",
        TARGET, (), op_class=AuthorizationClass.READ,
    ),
    "observe_plot": Tool(
        "只读观察已授权页面并生成 PNG（不改页面与选区）。builtin:generic_scene3d 仅支持整图预览，传 page_id 和可选 revision。"
        "体数据页可选 xy/xz/yz 切面与层号，或 plane='ortho' 一次查看俯视+侧视三向切面；"
        "传 show_selections=true / include_draft_selections=true 可叠加当前全部正式与临时选区框。"
        "2D/1D 页省略 plane/indices。复看原图或圈选时传同一目标与 revision，并给出 image_id、panel（1 起）、"
        "region=[u,v] 或 [左,上,右,下]（0–1 归一化，u 在顶部向右、v 在右侧向下）；可选 zoom=true。",
        {**VERSIONED, "plane": {"type": "string", "enum": ["xy", "xz", "yz", "ortho"]},
         "indices": {"type": "array", "items": {"type": "integer", "minimum": 0},
                     "minItems": 1, "maxItems": 12, "uniqueItems": True},
         "ortho_indices": {"type": "object", "properties": {
             "X": {"type": "integer", "minimum": 0},
             "Y": {"type": "integer", "minimum": 0},
             "E": {"type": "integer", "minimum": 0},
         }, "additionalProperties": False},
         "show_selections": {"type": "boolean"},
         "include_draft_selections": {"type": "boolean"},
         **POINTING, "zoom": {"type": "boolean"}},
        (), op_class=AuthorizationClass.SENSITIVE,
    ),
    "measure": Tool(
        "在页面快照上做只读临时测量（不登记页面、不改页面状态）。operation：stats（求和/均值/计数，可选 border 背景对照）、"
        "profile（沿 axis 求和并报告峰值与半高位置）、peaks（投影找极值，可给 layers/extrema）、map（沿 axis 投影二维图）、"
        "scan（逐帧求空间积分，保留扫描轴，需要 4D 扫描数据）。ranges 以绝对索引或物理单位包含两端；boxes 为 roi_axes 顺序的"
        "并集盒框（按索引，grouped=true 时逐框逐层返回峰位及轴坐标范围）[A下限,A上限,B下限,B上限]；也可用 observe_plot 返回的 image_id+panel+region 定位。"
        + SCAN_PEAK_HELP,
        MEASUREMENT, ("operation",), op_class=AuthorizationClass.READ,
    ),
    "preview": Tool(
        "查看临时测量结果及证据摘要，image=true 时生成预览 PNG。仅在需要核对候选与对照均值方向时提供 review。"
        "signal_id 和 control_id 分别来自同页候选和对照的 stats 测量回执，不能用框号、峰号或页面 ID 代替。",
        {**RESULT_REF, "image": {"type": "boolean"}, "review": REVIEW_SPEC}, ("result_id",),
        op_class=AuthorizationClass.READ,
    ),
    "commit_result": Tool(
        "把临时测量结果登记为结果页：scan 曲线提交为 slice_dos，X/Y/E 法向二维投影提交为 slice_yz/slice_xz/slice_xy。"
        "profile 也可提交为 slice_dos。scan_peaks 和 scan_quantile 用整组 result_id 一次提交为 scan_curve，"
        "同一张图包含本次全部区域，保存实际扫描坐标、单位、断点和条件。"
        "必须给出判据 criterion，可选附带 review_id，复核与分歧信息随结果保存。按返回的 result_page_id 核对新页，不改变当前焦点视图。",
        {**RESULT_REF, "request_id": REQUEST,
          "artifact": {"type": "string", "enum": ["slice_xy", "slice_xz", "slice_yz", "slice_dos", "scan_curve"]},
         "criterion": TEXT,
         "review_id": TEXT},
        ("result_id", "request_id", "artifact", "criterion"),
        op_class=AuthorizationClass.SENSITIVE,
    ),
    "inspect_controls": Tool(
        "列出目标页面当前可操作的控件与当前值：main 为页面参数控件与页面动作，widgets 为插件工具，canvas 为画布 2D/3D 工具，"
        "denoise 为去噪相关参数。只读；不遍历宿主控件树。",
        {**TARGET, "section": {"type": "string", "enum": ["main", "widgets", "canvas", "denoise"]},
         "search": TEXT},
        (), op_class=AuthorizationClass.READ,
    ),
    "operate_control": Tool(
        "操作 inspect_controls 返回的控件 id：param:<键> 经 workspace.update_page_params 写回页面参数；"
        "action:* 执行页面动作；canvas_tool:* 激活画布工具；tool:* 调用插件工具。value 为字符串："
        "click、true、false、数字或 JSON 文本。",
        {**WRITE, "control_id": TEXT,
         "value": {"type": "string", "minLength": 1, "maxLength": 4096}},
        ("request_id", "control_id", "value"),
        op_class=AuthorizationClass.SENSITIVE,
    ),
    "run_selection_edc": Tool(
        "把页面选区框（默认全部）积分成 EDC 曲线。默认只预览不登记；register=true 时登记一张 EDC 结果页（不改焦点），"
        "需提供新的 request_id。",
        {**VERSIONED,
         "selection_ids": {"type": "array",
                           "items": {**TEXT, "pattern": "^[1-9][0-9]{0,7}$"},
                           "minItems": 1, "maxItems": 128, "uniqueItems": True},
         "register": {"type": "boolean"}, "request_id": REQUEST},
        ("request_id",), op_class=AuthorizationClass.SENSITIVE,
    ),
    "manage_view": Tool(
        "视图网格按需扩容。new/open 在新视图打开目标页，new_blank 新增 Level 1 空白视图槽（不进页面树）。"
        "duplicate 复制目标页参数与显示状态，默认请求打开，可用 open_view/activate 控制。"
        "复制时 fail_on_view_limit=true 要求先检查视图资源，否则即使返回 view_limit 也须核对 page_registered。"
        "activate_page / activate_view 切换焦点；bind 把页面绑定到空视图槽；switch_source 切换数据源；close 关闭视口但不删页面；"
        "swap 交换两个视图；zoom/unzoom 缩放或还原；rename 重命名页面；delete_page 删除页面（级联子页，主页受保护）；refresh 请求画布重绘。",
        {**TARGET, "action": {"type": "string", "enum": VIEW_ACTIONS},
         "view_id": TEXT, "other_view_id": TEXT, "other_page_id": TEXT,
         "title": {"type": "string", "maxLength": 300}, "request_id": REQUEST,
         "open_view": {"type": "boolean"}, "activate": {"type": "boolean"},
         "fail_on_view_limit": {"type": "boolean"}},
        ("action",), op_class=AuthorizationClass.SENSITIVE,
    ),
    "create_result": Tool(
        "按已注册页型创建页面（经 ext.page_types 动态解析，支持任意已注册结果页、自定义交互页与无数据源页）。"
        '自由绘制可旋转的三维场景用 builtin:generic_scene3d，无需加载数据。先查 inspect_plugin_contracts(topic="generic_scene3d") 获取图元、网格、重复阵列与相机格式。建议省略 camera 自动取景。'
        '最小示例 {"page_kind":"builtin:generic_scene3d","params":{"scene":{"objects":[{"type":"box","size":[2,1,1],"color":"#4899DF"}]}},"open_view":true,"activate":true,"request_id":"scene-1"}。'
        "从单页派生时 source_id 取原来源、parent_page_id 取原页面 ID。默认只登记。"
        "三维源页沿指定轴积分用 builtin:axis_integral。params 示例 {\"axis_index\":2,\"low\":0,\"up\":0} "
        "取第一个能量层的 XY 图。axis_index 为 0/1/2（X/Y/E），low、up 是从 0 开始且包含两端的绝对索引。"
        '单曲线 builtin:generic_curve 的 params 示例 {"base_curve":{"label":"A","xlabel":"E (eV)",'
        '"x_axis_key":"E","x_data":[0,1,2],"y_data":[2,null,4]}}。'
        '同页多条 scan 或 profile 实测合图用 builtin:generic_curves，parent_page_id 传原页，params 传 '
        '{"curves":{"series":[{"result_id":"测量编号","label":"A"},{"result_id":"另一编号","label":"B"}]}}。'
        '宿主按有效引用取数，失效时仅重测 expired_result_ids。引用不能混填手工坐标。'
        '独立数据的曲线组 builtin:generic_curves 的 params 示例 {"curves":{"xlabel":"t","ylabel":"I","series":'
        '[{"label":"A","x_data":[0,1],"y_data":[3,2]},{"label":"B","x_data":[0,1],"y_data":[1,4]}]}}。'
        "用实际坐标和测量值替换示例。每条曲线横纵坐标等长，x 严格单调且有限，缺测的 y 在原位置填 null。"
        "组内最多 12 条，每条至少两点，横坐标不同时在 curves 中设 x_match_policy 为 per_curve。"
        "open_view 请求打开，activate 请求聚焦。分别核对 page_registered、view_opened、focused，已登记时复用 page_id。",
        {**TARGET, "page_kind": TEXT, "parent_page_id": TEXT,
         "params": {"type": "object", "free": True}, "title": {"type": "string", "maxLength": 300},
         "open_view": {"type": "boolean"}, "activate": {"type": "boolean"},
         "target_view_id": TEXT, "request_id": REQUEST},
        ("page_kind",), op_class=AuthorizationClass.SENSITIVE,
    ),
    "export_1d": Tool(
        "把已登记页面按页型声明的导出格式导出到用户已授权的导出目录（经 core.export，不覆盖已有文件）。",
        {**TARGET, "kind": {"type": "string", "enum": ["data", "figure"]},
         "fmt": {"type": "string", "enum": ["csv", "pdf", "svg", "png", "txt", "mat", "npz"]},
         "filename": TEXT, "request_id": REQUEST, "overwrite": {"type": "boolean"}},
        ("page_id", "fmt", "filename", "request_id"), op_class=AuthorizationClass.EXPORT,
    ),
    "export_map": Tool(
        "把已登记的二维结果页按页型声明的导出格式导出到授权目录（经 core.export，不覆盖已有文件）。",
        {**TARGET, "kind": {"type": "string", "enum": ["data", "figure"]},
         "fmt": {"type": "string", "enum": ["csv", "pdf", "svg", "png", "txt", "mat", "npz"]},
         "filename": TEXT, "request_id": REQUEST, "overwrite": {"type": "boolean"}},
        ("page_id", "fmt", "filename", "request_id"), op_class=AuthorizationClass.EXPORT,
    ),
    "list_page_types": Tool(
        "列出当前所有已注册页型（ext.page_types 动态注册表）及其显示名、数据源要求、画布类型与导出格式。只读。",
        {}, (), op_class=AuthorizationClass.READ,
    ),
    "list_plugin_actions": Tool(
        "列出可用插件动作，默认含完整参数。summary=true 仅列摘要，按 ID 用 describe_plugin_action 展开。"
        "已知动作 ID 和参数时可直接 run_plugin_action，无需重复查询。",
        {"summary": {"type": "boolean"}}, (), op_class=AuthorizationClass.READ,
    ),
    "describe_plugin_action": Tool(
        "只读查看动作参数、单位约束、适用页型、授权类别与示例。动作 ID 是 run_plugin_action 的 tool_id 参数。",
        {"tool_id": TEXT}, ("tool_id",), op_class=AuthorizationClass.READ,
    ),
    "run_plugin_action": Tool(
        "调用插件动作，按工具声明授权。动作标识只填入 tool_id，参数对象放在 params。要在图上框选，先查 "
        "builtin.crop_selection:add_selection 的参数。多个选区用一次 batch_bounds 提交，传入 view_id、"
        "page_id 和 revision，再用 builtin.crop_selection:list_selections 核对编号与范围。"
        "measure 的 boxes 只用于测量。重复请求必须沿用原 request_id 和参数。",
        {"tool_id": TEXT, "params": {"type": "object", "free": True}, "request_id": REQUEST},
        ("tool_id", "request_id"), op_class=AuthorizationClass.SENSITIVE,
    ),
    "inspect_plugin_contracts": Tool(
        "只读查询实时插件契约、槽位、扩展点与范例。优先传类名或类名.方法名查定义，模块名查全文，留空查索引。",
        {"topic": {"type": "string", "minLength": 0, "maxLength": 120}}, (), op_class=AuthorizationClass.READ,
    ),
    "test_plugin_interaction": Tool(
        "在离屏子进程（QT_QPA_PLATFORM=offscreen、Job Object 限额、临时目录、合成数据）运行插件工程的"
        " tests/selftest.json 数值自测与 tests/ui_selftest.py 交互自测（按钮点击、2D/3D 指针交互、"
        "视图/叠加层/热重载断言）。返回绑定当前工程内容 SHA-256 的结构化报告。",
        {"project_id": PROJECT_ID, "timeout": {"type": "number", "minimum": 1, "maximum": 300}},
        ("project_id",), op_class=AuthorizationClass.READ,
    ),
    "query_plugin_api": Tool(
        "与 inspect_plugin_contracts 同源。按类名或类名.方法名查实时定义，模块名查全文，留空查索引。",
        {"query": {"type": "string", "minLength": 0, "maxLength": 200},
         "section": {"type": "string", "minLength": 0, "maxLength": 200}},
        (), op_class=AuthorizationClass.READ,
    ),
    "list_projects": Tool(
        "列出本机制作的插件工程（id、名称、修改时间、完成状态）。只读，不导入 Python。",
        {}, (), op_class=AuthorizationClass.READ,
    ),
    "find_project": Tool(
        "按名称查找本机制作的插件工程。只读。",
        {"name": {**TEXT, "maxLength": 120}}, ("name",), op_class=AuthorizationClass.READ,
    ),
    "search_project_files": Tool(
        "在当前绑定工程内按字面或单行正则逐行搜索文本，返回匹配行位置、裁剪后的上下文与整文件 SHA-256（file_digest）。"
        "每行只报首个命中，按路径/行/列稳定排序，回执上限 32 KiB。只读，不修改工程。",
        {
            "project_id": PROJECT_ID,
            "query": {"type": "string", "minLength": 1, "maxLength": 256,
                      "description": "1–256 个字符的非空白单行文本；默认字面匹配，区分大小写"},
            "regex": {"type": "boolean"},
            "path": REL_PATH,
            "context_lines": {"type": "integer", "minimum": 0, "maximum": 2},
            "max_results": {"type": "integer", "minimum": 1, "maximum": 50},
            "offset": {"type": "integer", "minimum": 0},
        },
        ("project_id", "query"),
        op_class=AuthorizationClass.READ,
    ),
    "read_project_file": Tool(
        "读取当前工程内单个相对文件及整文件摘要 file_digest（供后续带基线写入或局部编辑）。"
        "省略 start_line/end_line 时读取整文件（保留兼容）；同时提供时按 1 起行号分段读取（单次最多 200 行，回执上限 32 KiB）。只读。",
        {
            "project_id": PROJECT_ID,
            "path": REL_PATH,
            "start_line": {"type": "integer", "minimum": 1},
            "end_line": {"type": "integer", "minimum": 1},
        },
        ("project_id", "path"),
        op_class=AuthorizationClass.READ,
    ),
    "edit_project_file": Tool(
        "编辑当前绑定工程的已有 UTF-8 文本文件。追加行用 append_lines（每项是一行，不带换行符），"
        "保留原文、编码和换行风格，已有相同尾行时拒绝重复追加。与 edits 二选一。"
        "局部替换用 edits（1–8 项，每项 old_text/new_text 各不超过 8,192 字符）。"
        "全部旧文本须在同一原文上唯一命中且互不重叠，否则整组不写。优先用于大文件局部修复；"
        "注意模型单次工具参数 JSON 总长（含外壳与转义）仍受 65,536 字符限制。必须提供整文件 file_digest 作为 baseline。",
        {
            "project_id": PROJECT_ID,
            "path": REL_PATH,
            "baseline": FILE_SHA256,
            "request_id": REQUEST,
            "edits": {"type": "array", "items": EDIT_ITEM, "minItems": 1, "maxItems": 8},
            "append_lines": {"type": "array", "minItems": 1, "maxItems": 8, "items": {
                "type": "string", "minLength": 1, "maxLength": 8192, "pattern": r"[^\r\n\x00]+",
            }},
        },
        ("project_id", "path", "baseline", "request_id"),
        op_class=AuthorizationClass.PROJECT_EDIT,
    ),
    "write_project_file": Tool(
        "写入工程内单个相对文件；写入前核对基线摘要防覆盖外部修改。创建新工程时 baseline 为空串、"
        "path 为 plugin.json 且 content 为完整 2.0 清单。保留修订快照。"
        "整文件内容声明上限为 262,144 字符，但模型单次工具参数 JSON 总长（含外壳与转义）受 65,536 字符限制；"
        "修改已有大文件请优先使用 search_project_files + 分段 read_project_file + edit_project_file。",
        PROJECT_SCHEMA["properties"], ("project_id", "path", "content", "baseline", "request_id"),
        op_class=AuthorizationClass.PROJECT_EDIT,
    ),
    "delete_project_file": Tool(
        "删除工程内单个相对文件（带基线核对，保留修订快照）。",
        {"project_id": PROJECT_ID, "path": REL_PATH, "baseline": BASELINE, "request_id": REQUEST},
        ("project_id", "path", "request_id"), op_class=AuthorizationClass.PROJECT_EDIT,
    ),
    "diff_project": Tool(
        "显示工程相对上次成功修订的差异。只读。",
        {"project_id": PROJECT_ID, "path": REL_PATH}, ("project_id",), op_class=AuthorizationClass.READ,
    ),
    "check_project": Tool(
        "对插件工程做静态检查（清单、入口、路径、语法、链接、大小、依赖与宿主兼容），不导入或执行插件代码。只读。",
        {"project_id": PROJECT_ID}, ("project_id",), op_class=AuthorizationClass.READ,
    ),
    "test_project": Tool(
        "运行工程声明的合成数值自测与离屏 GUI/交互自测（同 test_plugin_interaction）。只读执行，不安装。",
        {"project_id": PROJECT_ID, "timeout": {"type": "number", "minimum": 1, "maximum": 300},
         "request_id": REQUEST}, ("project_id",), op_class=AuthorizationClass.READ,
    ),
    "load_project": Tool(
        "请求首次把已通过静态检查与离屏自测的插件工程免确认热加载到当前窗口（按统一三档授权裁决）。"
        "永不安装或导出插件，不写正式安装登记表；返回状态、版本与错误。",
        {"project_id": PROJECT_ID, "confirmed_content_sha256": TEXT, "request_id": REQUEST},
        ("project_id",), op_class=AuthorizationClass.FIRST_LOAD,
    ),
    "reload_project": Tool(
        "热重载已修改的插件工程到当前窗口（按统一三档授权裁决）；停旧任务并保留上一份成功副本，"
        "加载失败自动回滚。",
        {"project_id": PROJECT_ID, "confirmed_content_sha256": TEXT, "request_id": REQUEST},
        ("project_id",), op_class=AuthorizationClass.RELOAD,
    ),
    "rollback_project": Tool(
        "一键回滚到上一份成功试用副本（等价于用户点击风险条的回滚按钮）。",
        {"project_id": PROJECT_ID}, ("project_id",), op_class=AuthorizationClass.SENSITIVE,
    ),
    "request_install_project": Tool(
        "向用户发起将制作工程正式安装到「已安装插件」的确认入口（在对话最底部置底插件卡并展开输入框上方常驻操作条）。"
        "模型无权直接安装，任何授权档位都必须由用户亲自点击「安装」/「更新安装」。调用后本轮暂停等待用户操作。",
        {"project_id": PROJECT_ID, "reason": {"type": "string", "minLength": 1, "maxLength": 400}},
        ("project_id",), interaction=True, op_class=AuthorizationClass.CHOICE,
    ),
    "run_oneshot_code": Tool(
        "在已验证的受限进程（AppContainer + Job Object，仅 Windows）里运行一次性临时数值代码 compute(inputs, params)，"
        "输入按所列轴顺序排列，无效值为 NaN。ranges 按轴坐标，frames 按完整四维快照的原索引取帧，"
        "不能与 T 范围合用。参考帧请另传一个带 frames 的输入，不支持 reference。result_id 限本会话临时曲线或图。"
        "隔离不可用时返回 isolation_unavailable，绝不回退普通 Python。",
        {"request_id": REQUEST,
         "inputs": {"type": "array", "items": ONESHOT_INPUT, "minItems": 1, "maxItems": 8},
         "code": {"type": "string", "minLength": 1, "maxLength": 65536},
         "params": {"type": "object", "free": True},
         "outputs": {"type": "array", "items": ONESHOT_OUTPUT, "minItems": 1, "maxItems": 8}},
        ("request_id", "inputs", "code", "outputs"), op_class=AuthorizationClass.SENSITIVE,
    ),
    "task_status": Tool(
        "查询当前授权范围内一个后台任务的状态、进度与结果。只读。",
        {"task_id": TEXT}, ("task_id",), op_class=AuthorizationClass.READ,
    ),
    "task_stop": Tool(
        "停止一个运行中的后台任务；停止后迟到的结果会被丢弃。",
        {"task_id": TEXT}, ("task_id",), op_class=AuthorizationClass.READ,
    ),
    "ask_user": Tool(
        "当不同选择会明显改变科学结果、范围、产品行为或不可逆操作时向用户提问 1–3 个问题；"
        "每个选项需 id、label、reason。没有推荐项时省略 recommended，最多推荐一项。"
        "没有合理选项时传 options=[] 和 allow_text=true。模型不能替用户选择。",
        {"questions": {"type": "array", "items": ASK_QUESTION, "minItems": 1, "maxItems": 3}},
        ("questions",), interaction=True, op_class=AuthorizationClass.CHOICE,
    ),
    "present_plan": Tool(
        "提交可编辑计划卡等待用户明确选择；计划待决期间只允许只读工具。",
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
         "changes", "verification"), interaction=True, op_class=AuthorizationClass.CHOICE,
    ),
    "update_goal": Tool(
        "在目标进度卡上报告目标进度、条件状态（pending/passed/failed/blocked）与依据；"
        "进度卡展示模型结论与工具实际产物，由模型自行判断是否继续执行或补充验证。"
        "支持增量更新（仅传 id/state/evidence 或使用 updates 数组）。",
        {"criteria": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "text": {"type": "string", "minLength": 1, "maxLength": 2000},
                "state": {"type": "string", "enum": ["pending", "passed", "failed", "blocked"]},
                "evidence": {"type": "string", "maxLength": 4000},
                "evidence_refs": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 16},
                "note": {"type": "string", "maxLength": 500},
                "deliverable_ids": {"type": "array", "items": {"type": "string", "maxLength": 64}, "maxItems": 16},
                "kind": {"type": "string", "maxLength": 64},
            },
            "required": ["id"],
            "additionalProperties": False,
         }, "minItems": 1, "maxItems": 16},
         "updates": {"type": "array", "items": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "state": {"type": "string", "enum": ["pending", "passed", "failed", "blocked"]},
                "evidence": {"type": "string", "maxLength": 4000},
                "evidence_refs": {"type": "array", "items": {"type": "string", "maxLength": 200}, "maxItems": 16},
                "note": {"type": "string", "maxLength": 500},
            },
            "required": ["id"],
            "additionalProperties": False,
         }, "minItems": 1, "maxItems": 16},
         "incremental": {"type": "boolean"},
         "status": {"type": "string", "enum": ["continue", "complete", "blocked"]},
         "reason": {"type": "string", "minLength": 1, "maxLength": 1000}},
        ("status", "reason"), interaction=True, op_class=AuthorizationClass.CHOICE,
    ),
    "propose_skill": Tool(
        "提议把已验证流程保存为可复用 Skill；宿主只展示可编辑预览卡，模型无权写文件。",
        {"source_message_id": {"type": "string", "minLength": 1, "maxLength": 200},
         "name": {"type": "string", "minLength": 1, "maxLength": 60},
         "summary": {"type": "string", "minLength": 1, "maxLength": 200},
         "body": {"type": "string", "minLength": 1, "maxLength": 20000}},
        ("source_message_id", "name", "summary", "body"), interaction=True,
        op_class=AuthorizationClass.CHOICE,
    ),
}

TOOLS: Dict[str, Tool] = {name: replace(tool, builtin_name=name) for name, tool in _TOOL_DICT.items()}
LIBRARY_TOOLS = frozenset({"save_draft", "validate_draft", "test_algorithm", "run_volume_action"})
INTERACTION_TOOLS = _INTERACTION_TOOLS
ANALYSIS_TOOLS = ("get_workspace", "describe_page", "observe_plot", "measure", "preview",
                  "commit_result", "inspect_controls", "operate_control", "run_selection_edc",
                  "list_page_types", "manage_view", "create_result",
                  "export_1d", "export_map", "list_plugin_actions", "describe_plugin_action",
                  "run_plugin_action", "inspect_plugin_contracts")
PLUGIN_ACTION_TOOLS = ("list_plugin_actions", "describe_plugin_action", "run_plugin_action")
AUTHORING_TOOLS = ("query_plugin_api", "inspect_plugin_contracts", "list_projects", "find_project",
                   "search_project_files", "read_project_file", "write_project_file", "edit_project_file",
                   "delete_project_file", "diff_project", "check_project", "test_project",
                   "test_plugin_interaction", "load_project", "reload_project", "rollback_project",
                   "request_install_project")
TASK_TOOLS = ("task_status", "task_stop")
PLAN_ANALYSIS_TOOLS = frozenset({"get_workspace", "describe_page", "observe_plot", "measure",
                                 "preview", "inspect_controls", "run_selection_edc",
                                 "list_plugin_actions", "describe_plugin_action",
                                 "inspect_plugin_contracts", "task_status", "task_stop"})
PLAN_AUTHORING_TOOLS = frozenset({"query_plugin_api", "inspect_plugin_contracts", "list_projects",
                                  "find_project", "search_project_files", "read_project_file",
                                  "diff_project", "check_project", "task_status", "task_stop"})
WORK_MODES = ("analysis", "authoring")
BUILTINS = (None, "plan", "goal")


def _tighten_measure_no_vision(tool: Tool) -> Tool:
    """Return a shallow copy of ``measure`` without image-pointing fields (never mutates TOOLS)."""
    props = {k: v for k, v in tool.properties.items() if k not in ("image_id", "panel", "region")}
    desc = (
        "在页面快照上做只读临时数值测量（不登记页面、不改页面状态）。operation：stats（求和/均值/计数，可选 border 背景对照）、"
        "profile（沿 axis 求和并报告峰值与半高位置）、peaks（投影找极值，可给 layers/extrema）、map（沿 axis 投影二维图）、"
        "scan（逐帧求空间积分，保留扫描轴，需要 4D 扫描数据）。ranges 以绝对索引或物理单位包含两端；boxes 为 roi_axes 顺序的"
        "并集盒框（按索引，grouped=true 时逐框逐层返回峰位及轴坐标范围）[A下限,A上限,B下限,B上限]。当前模型未启用视觉，不支持按图定位。"
        + SCAN_PEAK_HELP
    )
    return replace(tool, description=desc, properties=props)


def _tighten_preview_no_vision(tool: Tool) -> Tool:
    """Return a shallow copy of ``preview`` without ``image`` flag (never mutates TOOLS)."""
    props = {k: v for k, v in tool.properties.items() if k != "image"}
    desc = "查看临时测量结果及证据摘要；提供 review 时执行只读候选-对照均值方向复核（不登记页面）。当前模型未启用视觉，不支持生成或发送预览图。"
    return replace(tool, description=desc, properties=props)


def toolset(work_mode: str, builtin: Optional[str] = None, *, oneshot: bool = False,
            plugin_actions: Any = (), chat_only: bool = False,
            extra_tools: Optional[Mapping[str, Tool]] = None,
            tool_calling: bool = True,
            vision: bool = True) -> Dict[str, Tool]:
    """Single pure source of the offered tool vocabulary for one turn, mode and capability."""
    if work_mode not in WORK_MODES:
        raise ValueError("Unknown work mode: " + str(work_mode))
    if builtin not in BUILTINS:
        raise ValueError("Unknown built-in Skill: " + str(builtin))
    if not tool_calling:
        return {}
    pool: Dict[str, Tool] = dict(TOOLS)
    for key, value in (extra_tools or {}).items():
        if isinstance(value, Tool):
            pool[str(key)] = value
    if chat_only:
        return {name: pool[name] for name in sorted(INTERACTION_TOOLS) if name in pool}
    if builtin == "plan":
        allowed = PLAN_ANALYSIS_TOOLS if work_mode == "analysis" else PLAN_AUTHORING_TOOLS
        names = set(allowed) | set(INTERACTION_TOOLS)
    elif work_mode == "analysis":
        names = set(ANALYSIS_TOOLS) | set(PLUGIN_ACTION_TOOLS) | set(INTERACTION_TOOLS) | set(TASK_TOOLS)
        if oneshot:
            names.add("run_oneshot_code")
    else:
        names = set(AUTHORING_TOOLS) | set(INTERACTION_TOOLS) | set(TASK_TOOLS)
    if not vision:
        names.discard("observe_plot")
    chosen = {name: pool[name] for name in sorted(names) if name in pool}
    if not vision:
        if "measure" in chosen:
            chosen["measure"] = _tighten_measure_no_vision(chosen["measure"])
        if "preview" in chosen:
            chosen["preview"] = _tighten_preview_no_vision(chosen["preview"])
    if builtin == "plan" and "run_selection_edc" in chosen:
        preview = chosen["run_selection_edc"]
        chosen["run_selection_edc"] = replace(
            preview, description="预览页面选区积分 EDC，计划阶段禁止登记结果页。",
            properties={**preview.properties, "register": {"type": "boolean", "enum": [False]}})
    return chosen


def chat_toolset(work_mode: str, builtin: Optional[str] = None, *, oneshot: bool = False,
                 plugin_actions: Any = (), chat_only: bool = False,
                 extra_tools: Optional[Mapping[str, Tool]] = None,
                 tool_calling: bool = True,
                 vision: bool = True) -> Dict[str, Tool]:
    """Built-in chat tool composition."""
    return toolset(
        work_mode, builtin, oneshot=oneshot, plugin_actions=plugin_actions,
        chat_only=chat_only, extra_tools=extra_tools,
        tool_calling=tool_calling, vision=vision,
    )


def catalog_digest(tools: Optional[Mapping[str, Tool]] = None) -> str:
    """Fingerprint of an offered vocabulary: tool names, versions and schemas."""
    tools = TOOLS if tools is None else tools
    encoded = json.dumps([[name, tools[name].version, tools[name].schema()] for name in sorted(tools)],
                         sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]
