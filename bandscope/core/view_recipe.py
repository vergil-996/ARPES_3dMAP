"""Versioned, declarative view recipes. No Qt, VTK or executable payloads."""
from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import threading
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from bandscope.core.display_style import (
    INDEPENDENT_MODE,
    editable_display_state,
    has_restricted_normalization,
    is_independent,
    legacy_display_style,
    legacy_render_quality,
    looks_like_display_style,
    migrate_display_state,
    resolved_display_style,
    with_display_mode,
)
from bandscope.core.local_enhancement import (
    RENDER_QUALITY_KEY,
    STATE_KEY,
    create_display_state,
)

#: 旧配方里承载局部增强显示态的页型（历史 Schema 迁移专用声明）。
LEGACY_DISPLAY_PAGE_KINDS = frozenset({
    "home", "axis_integral", "axis_integral_crop",
    "second_derivative", "plugin_derived",
})

FORMAT = "bandscope.view"
SCHEMA_VERSION = 7
#: schema 7 起 view_state 记录绘制比例与保存时的世界间距。
DRAWING_RATIO_SCHEMA_VERSION = 7
TIME_PAGE_SCHEMA_VERSION = 3
FULL_RANGE_SCHEMA_VERSION = 4
OPACITY_POINTS_SCHEMA_VERSION = 5
OPACITY_INTERPOLATION_SCHEMA_VERSION = 6
PAGE_KINDS = frozenset({"home", "axis_integral", "axis_integral_crop",
                        "slice_dos", "energy_dos", "edc_curve", "second_derivative",
                        "curve_comparison_1d", "log_curve", "plugin_curve", "plugin_derived", "path_slice"})
LEGACY_PAGE_KINDS = PAGE_KINDS | {"time_integral"}


class RecipeError(ValueError):
    """A recipe cannot be faithfully saved or restored."""


def plain(value):
    """Detach ordinary data; JSON null represents missing numeric samples."""
    if isinstance(value, np.ndarray):
        return plain(value.tolist())
    if isinstance(value, np.generic):
        return plain(value.item())
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if math.isinf(value):
            raise RecipeError("复现记录中不能包含无穷值。")
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {k: plain(v) for k, v in value.items()}
    raise RecipeError(f"不支持的复现参数类型：{type(value).__name__}")


def digest(value):
    encoded = json.dumps(plain(value), ensure_ascii=False, sort_keys=True,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def state_digest(document):
    """Paths may be relocated; scientific state must stay bound to its results."""
    keys = ("primary_source_id", "recipes", "pages", "scopes", "target_page_id",
            "home_page_id", "environment", "view_state", "results")
    state = {k: document.get(k) for k in keys}
    state["sources"] = {sid: {k: v for k, v in source.items() if k != "path"}
                        for sid, source in document.get("sources", {}).items()}
    return digest(state)


#: 进入 Schema 8 state_digest 的科学状态键（publication 有独立校验，不进入摘要；
#: 这样出版图成对导出在快照上追加 publication 草稿不会使配方摘要失效）。
SCHEMA8_STATE_DIGEST_KEYS = (
    "pages",
    "sources",
    "views",
    "recipes",
    "scopes",
    "results",
    "environment",
    "view_state",
    "extra",
)


def schema8_state_digest(document):
    """Schema 8 科学状态摘要：跨机器路径无关、键排序稳定。"""
    state = {key: document.get(key) for key in SCHEMA8_STATE_DIGEST_KEYS}
    return digest(state)


def _legacy_page_params(params, page_kind):
    result = copy.deepcopy(params)
    if page_kind not in LEGACY_DISPLAY_PAGE_KINDS:
        return result
    state = result.get(STATE_KEY)
    if state is None:
        state = create_display_state(legacy=True)
        render = (result.get("control_state") or {}).get("render") or {}
        levels = []
        for key, default in (("s_low", 0.0), ("s_gamma", 50.0), ("s_up", 100.0)):
            levels.append(float((render.get(key) or {}).get("value", default)))
        state["background"] = legacy_display_style(levels, render.get("combo_map", "线性"))
    state = migrate_display_state(state, legacy=True)
    result[STATE_KEY] = state
    result[RENDER_QUALITY_KEY] = legacy_render_quality()
    return result


def _remap_recipe_references(value, key_map):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in {"recipe_id", "source_recipe_id"} and isinstance(item, str):
                result[key] = key_map.get(item, item)
            else:
                result[key] = _remap_recipe_references(item, key_map)
        return result
    if isinstance(value, list):
        return [_remap_recipe_references(item, key_map) for item in value]
    if isinstance(value, tuple):
        return tuple(_remap_recipe_references(item, key_map) for item in value)
    return value


def _migrate_legacy_document(document):
    result = copy.deepcopy(document)
    pages = result["pages"]
    params_by_node = {}
    for page in pages:
        old_key = page["recipe_id"]
        params_by_node[old_key] = _legacy_page_params(page["params"], page["page_kind"])
    key_map = {}
    migrated_nodes = {}

    def visit(old_key):
        if old_key in key_map:
            return key_map[old_key]
        node = copy.deepcopy(result["recipes"][old_key])
        node["inputs"] = [visit(parent) for parent in node["inputs"]]
        if old_key in params_by_node:
            node["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        else:
            node["params"] = _remap_recipe_references(node["params"], key_map)
        new_key = digest(node)
        key_map[old_key] = new_key
        migrated_nodes[new_key] = node
        return new_key

    for old_key in result["recipes"]:
        visit(old_key)
    for page in pages:
        old_key = page["recipe_id"]
        page["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        page["recipe_id"] = key_map[old_key]
    result["recipes"] = migrated_nodes
    view = result.get("view_state") or {}
    levels = view.get("levels", (0.0, 50.0, 100.0))
    view["display"] = {
        "background_style": legacy_display_style(levels, view.get("opacity_mode", "线性")),
        "resolved_range": view.get("locked_range"),
        "state": None,
    }
    view["render_quality"] = legacy_render_quality()
    result["view_state"] = view
    result["schema_version"] = TIME_PAGE_SCHEMA_VERSION
    result["state_digest"] = state_digest(result)
    return result


def _without_legacy_time_page_kind(value):
    if isinstance(value, dict):
        return {
            key: (
                "home"
                if key in {"page_kind", "source_page_kind"} and item == "time_integral"
                else _without_legacy_time_page_kind(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_without_legacy_time_page_kind(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_without_legacy_time_page_kind(item) for item in value)
    return value


def _migrate_time_page_document(document):
    result = copy.deepcopy(document)
    pages = result["pages"]
    params_by_node = {}
    for page in pages:
        old_key = page["recipe_id"]
        params_by_node[old_key] = _without_legacy_time_page_kind(page["params"])
        if page["page_kind"] == "time_integral":
            page["page_kind"] = "home"
    key_map = {}
    migrated_nodes = {}

    def visit(old_key):
        if old_key in key_map:
            return key_map[old_key]
        node = copy.deepcopy(result["recipes"][old_key])
        node["inputs"] = [visit(parent) for parent in node["inputs"]]
        if node.get("operation") == "time_integral":
            node["operation"] = "home"
        if old_key in params_by_node:
            node["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        else:
            node["params"] = _remap_recipe_references(node["params"], key_map)
        node["params"] = _without_legacy_time_page_kind(node["params"])
        new_key = digest(node)
        key_map[old_key] = new_key
        migrated_nodes[new_key] = node
        return new_key

    for old_key in result["recipes"]:
        visit(old_key)
    for page in pages:
        old_key = page["recipe_id"]
        page["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        page["params"] = _without_legacy_time_page_kind(page["params"])
        page["recipe_id"] = key_map[old_key]
    result["recipes"] = migrated_nodes
    result["schema_version"] = TIME_PAGE_SCHEMA_VERSION
    result["state_digest"] = state_digest(result)
    return result


def _full_range_value(value):
    if isinstance(value, dict):
        if is_independent(value):
            return resolved_display_style(value)
        result = {key: _full_range_value(item) for key, item in value.items()}
        if has_restricted_normalization(value.get("display_style")):
            result["display_range"] = None
        if has_restricted_normalization(value.get("background_style")):
            result["resolved_range"] = None
            result.pop("background_level_info", None)
        return result
    if isinstance(value, list):
        return [_full_range_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_full_range_value(item) for item in value)
    return value


def _full_range_params(params):
    result = _full_range_value(copy.deepcopy(params))
    original_state = params.get(STATE_KEY) or {}
    state = result.get(STATE_KEY) or {}
    for original, converted in zip(original_state.get("regions", []), state.get("regions", [])):
        if has_restricted_normalization(original.get("style")) and converted.pop("locked_range", None) is not None:
            converted["lock_pending"] = True
    if (has_restricted_normalization(original_state.get("common_style"))
            and state.pop("common_locked_range", None) is not None):
        state["common_lock_pending"] = True
    return result


def full_range_display_override(override):
    original = copy.deepcopy(override) or {}
    display = original.get("display") or {}
    restricted = has_restricted_normalization(display.get("background_style"))
    result = _full_range_value(original)
    if not restricted:
        return result
    result.pop("level_info", None)
    if result.get("locked_range") is not None:
        result["locked_range"] = None
        result["relock_full_range"] = True
    return result


def _migrate_full_range_document(document):
    result = copy.deepcopy(document)
    pages = result["pages"]
    params_by_node = {page["recipe_id"]: _full_range_params(page["params"]) for page in pages}
    key_map = {}
    migrated_nodes = {}

    def visit(old_key):
        if old_key in key_map:
            return key_map[old_key]
        node = copy.deepcopy(result["recipes"][old_key])
        node["inputs"] = [visit(parent) for parent in node["inputs"]]
        params = params_by_node.get(old_key, _full_range_params(node["params"]))
        node["params"] = _remap_recipe_references(params, key_map)
        new_key = digest(node)
        key_map[old_key] = new_key
        migrated_nodes[new_key] = node
        return new_key

    for old_key in result["recipes"]:
        visit(old_key)
    for page in pages:
        old_key = page["recipe_id"]
        page["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        page["recipe_id"] = key_map[old_key]
    result["recipes"] = migrated_nodes
    for saved in (result.get("results") or {}).values():
        if isinstance(saved, dict) and isinstance(saved.get("params"), dict):
            saved["params"] = _remap_recipe_references(
                _full_range_params(saved["params"]), key_map,
            )

    view = _full_range_value(result.get("view_state") or {})
    display = view.get("display") or {}
    restricted = has_restricted_normalization(display.get("background_style"))
    target = next((page for page in pages if page["page_id"] == result.get("target_page_id")), None)
    if target is not None:
        original_target = next(page for page in document["pages"]
                               if page["page_id"] == target["page_id"])
        original_state = original_target["params"].get(STATE_KEY) or {}
        restricted = restricted or has_restricted_normalization(original_state.get("background"))
    if restricted:
        view.pop("level_info", None)
        if view.get("locked_range") is not None:
            view["locked_range"] = None
            view["relock_full_range"] = True
    result["view_state"] = view
    result["schema_version"] = FULL_RANGE_SCHEMA_VERSION
    result["state_digest"] = state_digest(result)
    return result


def _migrate_drawing_ratio_document(document):
    """schema 6 → 7：view_state 补上默认绘制比例，世界间距留空由读取方回退。"""

    result = copy.deepcopy(document)
    view = result.get("view_state") or {}
    view.setdefault("drawing_ratio", {"x": 1.0, "y": 1.0, "e": 1.0})
    view.setdefault("drawing_spacing", None)
    result["view_state"] = view
    result["schema_version"] = DRAWING_RATIO_SCHEMA_VERSION
    result["state_digest"] = state_digest(result)
    return result


def document_reference_distance(document):
    """复现文件对应的不透明度参考距离：取第一个带完整形状的 ROI 来源。

    新版复现文件在 view_state 里带 drawing_spacing（保存时的世界间距）；旧文件没有
    这一项，按历史「每轴跨 200 单位」换算，保证旧记录仍能原样打开。
    """
    from bandscope.core.drawing_ratio import legacy_full_spacing
    from bandscope.processing.display_transfer import opacity_reference_distance

    stored = (document.get("view_state") or {}).get("drawing_spacing")
    for scope in (document.get("scopes") or {}).values():
        shape = scope.get("full_shape") if isinstance(scope, dict) else None
        if isinstance(shape, (list, tuple)) and len(shape) >= 3:
            sizes = tuple(int(size) for size in shape[:3])
            spacing = (
                tuple(float(value) for value in stored)
                if isinstance(stored, (list, tuple)) and len(stored) == 3
                else legacy_full_spacing(sizes)
            )
            return opacity_reference_distance(sizes, spacing)
    return None


def editable_display_value(value, reference_distance=None):
    """递归把显示样式（含控制状态与色阶覆写）转换为可编辑点列。"""
    if isinstance(value, dict):
        if looks_like_display_style(value):
            return with_display_mode(
                value, INDEPENDENT_MODE, reference_distance=reference_distance,
            )
        converted = {}
        for key, item in value.items():
            if key == STATE_KEY and isinstance(item, dict):
                converted[key] = editable_display_state(
                    item, reference_distance=reference_distance,
                )
            else:
                converted[key] = editable_display_value(item, reference_distance)
        return converted
    if isinstance(value, list):
        return [editable_display_value(item, reference_distance) for item in value]
    if isinstance(value, tuple):
        return tuple(editable_display_value(item, reference_distance) for item in value)
    return value


def _migrate_editable_opacity_document(
        document, target_schema=OPACITY_POINTS_SCHEMA_VERSION,
):
    """迁移点列与插值字段；旧记录缺少插值模式时明确还原为直线。"""
    result = copy.deepcopy(document)
    reference_distance = document_reference_distance(result)

    def convert(value):
        return editable_display_value(value, reference_distance)

    pages = result["pages"]
    params_by_node = {page["recipe_id"]: convert(page["params"]) for page in pages}
    key_map = {}
    migrated_nodes = {}

    def visit(old_key):
        if old_key in key_map:
            return key_map[old_key]
        node = copy.deepcopy(result["recipes"][old_key])
        node["inputs"] = [visit(parent) for parent in node["inputs"]]
        node["params"] = _remap_recipe_references(
            params_by_node.get(old_key, convert(node["params"])), key_map,
        )
        new_key = digest(node)
        key_map[old_key] = new_key
        migrated_nodes[new_key] = node
        return new_key

    for old_key in result["recipes"]:
        visit(old_key)
    for page in pages:
        old_key = page["recipe_id"]
        page["params"] = _remap_recipe_references(params_by_node[old_key], key_map)
        page["recipe_id"] = key_map[old_key]
    result["recipes"] = migrated_nodes
    for saved in (result.get("results") or {}).values():
        if isinstance(saved, dict):
            if isinstance(saved.get("params"), dict):
                saved["params"] = _remap_recipe_references(convert(saved["params"]), key_map)
            if isinstance(saved.get("context"), dict):
                saved["context"] = convert(saved["context"])
    result["view_state"] = convert(result.get("view_state") or {})
    if isinstance(result.get("publication"), dict):
        result["publication"] = convert(result["publication"])
    result["schema_version"] = target_schema
    result["state_digest"] = state_digest(result)
    return result


def file_stamp(path):
    stat = os.stat(path)
    return (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)


def file_digest(path, expected_stamp=None):
    before = file_stamp(path)
    if expected_stamp is not None and before != expected_stamp:
        raise RecipeError("原始 NPZ 在加载后发生变化，请重新加载数据。")
    result = hashlib.sha256()
    with open(path, "rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    if file_stamp(path) != before:
        raise RecipeError("原始 NPZ 在读取过程中发生变化，请重新加载数据。")
    return result.hexdigest()


class SourceIdentity:
    """File hashing starts at load time; source IDs also include the axis layout."""
    def __init__(self, path):
        self.path = Path(path).resolve().as_posix()
        self.stamp = file_stamp(self.path)
        self.future = Future()

        def work():
            try:
                self.future.set_result(file_digest(self.path, self.stamp))
            except Exception as exc:
                self.future.set_exception(exc)
        threading.Thread(target=work, name="bandscope-source-hash", daemon=True).start()

    def descriptor(self, layout, *, verify_current=True):
        sha = self.future.result()
        if verify_current:
            try:
                current_stamp = file_stamp(self.path)
            except FileNotFoundError:
                # A completed load-time digest still identifies data after a move.
                current_stamp = self.stamp
            if current_stamp != self.stamp:
                raise RecipeError("原始 NPZ 在加载后发生变化，请重新加载数据。")
        serialized_layout = plain(layout)
        identity_layout = {
            key: value for key, value in serialized_layout.items()
            if key not in {"warnings", "manual"}
        }
        source_id = digest({"sha256": sha, "layout": identity_layout})
        return {"source_id": source_id, "path": self.path, "sha256": sha,
                "size": self.stamp[0], "layout": serialized_layout}


class ProvenanceStore:
    """Immutable effective computations, retained across page/clipboard lifetimes."""
    def __init__(self):
        self.sources = {}
        self.nodes = {}

    def add(self, source, operation, params, inputs=(), **metadata):
        self.sources[source["source_id"]] = copy.deepcopy(source)
        node = plain({"operation": operation, "operation_version": 1,
                      "source_id": source["source_id"], "inputs": list(inputs),
                      "params": params, **metadata})
        key = digest(node)
        self.nodes.setdefault(key, node)
        return key

    def closure(self, roots):
        selected = {}
        def visit(key):
            if key in selected:
                return
            node = self.nodes[key]
            selected[key] = copy.deepcopy(node)
            for parent in node["inputs"]:
                visit(parent)
        for root in roots:
            visit(root)
        ids = {n["source_id"] for n in selected.values()}
        return ({key: copy.deepcopy(self.sources[key]) for key in ids}, selected)


def _object(value, name):
    if not isinstance(value, dict):
        raise RecipeError(f"{name} 必须是对象。")
    return value


@dataclass
class ViewRecipeDocument:
    data: dict

    def validate(self):
        d = _object(self.data, "复现文件")
        version = d.get("schema_version")
        if version == 8 and d.get("format") in (None, FORMAT):
            self.data = validate_recipe_schema8(d)
            return self
        if d.get("format") != FORMAT or type(version) is not int or version not in set(range(1, SCHEMA_VERSION + 1)):
            raise RecipeError("不是受支持的 BandScope 视图复现文件版本。")
        page_kinds = LEGACY_PAGE_KINDS if version < TIME_PAGE_SCHEMA_VERSION else PAGE_KINDS
        sources = _object(d.get("sources"), "sources")
        if d.get("primary_source_id") not in sources:
            raise RecipeError("缺少主原始数据来源。")
        for sid, source in sources.items():
            _object(source, "数据来源")
            if len(str(source.get("sha256", ""))) != 64 or source.get("source_id") != sid:
                raise RecipeError("数据来源摘要无效。")
            _object(source.get("layout"), "NPZ 解析信息")
        pages = d.get("pages")
        if not isinstance(pages, list) or not pages:
            raise RecipeError("页面树为空。")
        by_id = {}
        for page in pages:
            _object(page, "页面")
            pid = page.get("page_id")
            if not isinstance(pid, str) or not pid or pid in by_id:
                raise RecipeError("页面 ID 为空或重复。")
            if page.get("page_kind") not in page_kinds:
                raise RecipeError(f"不支持的页面类型：{page.get('page_kind')}")
            _object(page.get("params"), "页面参数")
            by_id[pid] = page
        if d.get("target_page_id") not in by_id or d.get("home_page_id") not in by_id:
            raise RecipeError("缺少目标页面或原始页面。")
        if by_id[d["home_page_id"]]["page_kind"] != "home":
            raise RecipeError("原始页面类型无效。")
        def check_graph(items, parents):
            visited, visiting = set(), set()
            def visit(key):
                if key in visiting:
                    raise RecipeError("来源依赖包含循环。")
                if key in visited:
                    return
                if key not in items:
                    raise RecipeError("来源依赖引用不存在的节点。")
                visiting.add(key)
                for p in parents(items[key]):
                    visit(p)
                visiting.remove(key)
                visited.add(key)
            for key in items:
                visit(key)
        check_graph(by_id, lambda p: [p["source_page_id"]] if p.get("source_page_id") else [])
        nodes = _object(d.get("recipes"), "recipes")
        for key, node in nodes.items():
            _object(node, "处理节点")
            if node.get("operation") not in page_kinds or node.get("operation_version") != 1:
                raise RecipeError("处理节点类型或版本不受支持。")
            if node.get("source_id") not in sources or not isinstance(node.get("inputs"), list):
                raise RecipeError("处理节点来源无效。")
            if digest(node) != key:
                raise RecipeError("处理配方已被编辑，不能继续使用原保存结果；请在软件内修改后重新导出。")
        check_graph(nodes, lambda n: n["inputs"])
        for page in pages:
            node = nodes.get(page.get("recipe_id"))
            if node is None or node["params"] != page["params"]:
                raise RecipeError("页面参数与计算配方不一致。")
            if node.get("result_digest") is not None:
                saved = d.get("results", {}).get(page["page_id"], {})
                if digest(saved.get("context")) != node["result_digest"]:
                    raise RecipeError("保存的结果快照与处理配方不一致。")
        for name in ("environment", "view_state", "scopes", "publication"):
            _object(d.get(name), name)
        if d.get("state_digest") != state_digest(d):
            raise RecipeError("科学参数或结果已被编辑；请在软件内修改后重新导出。")
        plain(d)
        if version == 1:
            self.data = _migrate_time_page_document(_migrate_legacy_document(d))
            return self.validate()
        if version == 2:
            self.data = _migrate_time_page_document(d)
            return self.validate()
        if version == 3:
            self.data = _migrate_full_range_document(d)
            return self.validate()
        if version == 4:
            self.data = _migrate_editable_opacity_document(d)
            return self.validate()
        if version == 5:
            self.data = _migrate_editable_opacity_document(
                d, OPACITY_INTERPOLATION_SCHEMA_VERSION,
            )
            return self.validate()
        if version == 6:
            self.data = _migrate_drawing_ratio_document(d)
            return self.validate()
        return self

    def dumps(self):
        self.validate()
        document = copy.deepcopy(self.data)
        # 旧版 Schema 1–7 的复现文件不保留原始数据路径；Schema 8 专门保留绝对
        # path 以便恢复时经内置数据加载命令重新加载来源（设计所需）。
        if document.get("schema_version") != RECIPE_SCHEMA_VERSION:
            for source in document.get("sources", {}).values():
                source.pop("path", None)
        return json.dumps(plain(document), ensure_ascii=False, indent=2, allow_nan=False) + "\n"

    @classmethod
    def load(cls, path):
        def reject(value):
            raise RecipeError(f"JSON 不允许 {value}，缺测值请使用 null。")
        def pairs(values):
            obj = {}
            for key, value in values:
                if key in obj:
                    raise RecipeError(f"JSON 字段重复：{key}")
                obj[key] = value
            return obj
        try:
            with open(path, encoding="utf-8-sig") as stream:
                data = json.load(stream, parse_constant=reject, object_pairs_hook=pairs)
            return cls(data).validate()
        except (OSError, ValueError, TypeError, RecursionError) as exc:
            raise RecipeError(f"无法读取复现文件：{exc}") from exc


def sidecar_path(image_path):
    return str(image_path) + ".bsview.json"


# ===========================================================================
# Recipe Schema 8（2.0 插件架构）
# ===========================================================================

#: Schema 8 容器版本；与 bandscope.contracts.persistence.RECIPE_SCHEMA_VERSION 一致。
RECIPE_SCHEMA_VERSION = 8

#: 旧版配方页型到 2.0 命名空间页型的确定性迁移表。
_LEGACY_TO_V2_PAGE_KIND = {
    "home": "builtin:home",
    "axis_integral": "builtin:axis_integral",
    "axis_integral_crop": "builtin:axis_integral_crop",
    "slice_dos": "builtin:slice_dos",
    "energy_dos": "builtin:energy_dos",
    "edc_curve": "builtin:edc_curve",
    "second_derivative": "builtin:second_derivative",
    "curve_comparison_1d": "builtin:curve_comparison_1d",
    "log_curve": "builtin:log_curve",
    "plugin_curve": "builtin:generic_curve",
    "plugin_curves": "builtin:generic_curves",
    "plugin_derived": "builtin:generic_map2d",
    "plugin_map": "builtin:generic_map2d",
    "path_slice": "builtin:path_slice",
}

_LEGACY_TO_V2_OWNER = {
    "builtin:home": "builtin.display_controls",
    "builtin:axis_integral": "builtin.slicing",
    "builtin:axis_integral_crop": "builtin.slicing",
    "builtin:path_slice": "builtin.slicing",
    "builtin:slice_dos": "builtin.spectral_analysis",
    "builtin:energy_dos": "builtin.spectral_analysis",
    "builtin:edc_curve": "builtin.spectral_analysis",
    "builtin:second_derivative": "builtin.spectral_analysis",
    "builtin:curve_comparison_1d": "builtin.spectral_analysis",
    "builtin:log_curve": "builtin.spectral_analysis",
    "builtin:generic_curve": "builtin.spectral_analysis",
    "builtin:generic_curves": "builtin.spectral_analysis",
    "builtin:generic_map2d": "builtin.spectral_analysis",
}

_SCHEMA8_PAGE_FIELDS = (
    "page_id", "parent_page_id", "page_kind", "owner_plugin_id",
    "plugin_version", "plugin_schema_version", "title",
    "display_state", "payload", "provenance",
)


def legacy_page_kind_to_v2(page_kind):
    """把旧版页型名确定性映射为 2.0 命名空间页型；未知值原样保留。"""
    text = str(page_kind or "")
    return _LEGACY_TO_V2_PAGE_KIND.get(text, text)


def recipe_view_slots(document):
    """按显式记录重建布局。旧配方只存绑定项，允许少量隐含的空槽。

    容量由工作区按实际资源判断。这里仅限制没有记录支撑的空洞，防止
    单个稀疏索引诱发巨大列表或大量空窗口。新配方逐个记录所有空槽。
    """
    views = document.get("views") or ()
    extra = document.get("extra") or {}
    empty = extra.get("empty_view_slots", [])
    if not isinstance(empty, list):
        raise RecipeError("空视图槽列表必须是数组。")
    slots = {}
    pages = set()

    def insert(index, view):
        if type(index) is not int or index < 0 or index in slots:
            raise RecipeError("视图槽序号必须是非负整数且不可重复。")
        slots[index] = view

    for index in empty:
        insert(index, None)
    for ordinal, view in enumerate(views):
        page_id = view["page_id"]
        if page_id in pages:
            raise RecipeError("同一页面不能同时绑定多个视图。")
        pages.add(page_id)
        insert(view.get("slot_index", ordinal), view)
    focused_empty = extra.get("focused_empty_slot")
    if focused_empty is not None and (
        type(focused_empty) is not int or focused_empty not in slots or slots[focused_empty] is not None
    ):
        raise RecipeError("空视图焦点必须引用已声明的空槽。")
    count = max(slots, default=-1) + 1
    # 只为旧格式补洞，额外开销有界；对连续的实际视图和显式空槽均不设数量阈值。
    if count - len(slots) > (0 if "empty_view_slots" in extra else 32):
        raise RecipeError("视图布局缺少过多空槽记录，无法安全恢复。")
    return tuple(slots.get(i) for i in range(count))


def validate_recipe_schema8(document):
    """校验并规范化 Schema 8 配方容器（RecipeSchema8 的数据形态）。"""
    d = _object(copy.deepcopy(document), "复现文件")
    fmt = d.get("format")
    if fmt is not None and fmt != FORMAT:
        raise RecipeError("不是受支持的 BandScope 视图复现文件格式。")
    version = d.get("schema_version")
    if type(version) is not int or version != RECIPE_SCHEMA_VERSION:
        raise RecipeError("不是受支持的 BandScope 视图复现文件版本。")
    pages = d.get("pages")
    if not isinstance(pages, list):
        raise RecipeError("页面列表必须是数组。")
    normalized_pages = []
    page_ids = set()
    for raw_page in pages:
        page = _object(raw_page, "页面")
        page_id = page.get("page_id")
        if not isinstance(page_id, str) or not page_id or page_id in page_ids:
            raise RecipeError("页面 ID 为空或重复。")
        page_kind = page.get("page_kind")
        if not isinstance(page_kind, str) or not page_kind.strip():
            raise RecipeError("页面类型为空。")
        parent = page.get("parent_page_id")
        if parent is not None and not isinstance(parent, str):
            raise RecipeError("父页面 ID 类型无效。")
        owner = page.get("owner_plugin_id", "")
        if not isinstance(owner, str):
            raise RecipeError("页面所属插件类型无效。")
        plugin_version = page.get("plugin_version", "")
        if not isinstance(plugin_version, str):
            raise RecipeError("插件版本类型无效。")
        plugin_schema = page.get("plugin_schema_version", 1)
        if type(plugin_schema) is not int or plugin_schema < 1:
            raise RecipeError("插件页面模式版本无效。")
        title = page.get("title", "")
        if not isinstance(title, str):
            raise RecipeError("页面标题类型无效。")
        payload = _object(page.get("payload", {}), "页面载荷")
        display_state = _object(page.get("display_state", {}), "页面显示状态")
        provenance = _object(page.get("provenance", {}), "页面来源")
        normalized = copy.deepcopy(page)
        normalized.update(
            page_id=page_id,
            parent_page_id=parent,
            page_kind=page_kind,
            owner_plugin_id=owner,
            plugin_version=plugin_version,
            plugin_schema_version=plugin_schema,
            title=title,
            payload=payload,
            display_state=display_state,
            provenance=provenance,
        )
        normalized_pages.append(normalized)
        page_ids.add(page_id)
    for page in normalized_pages:
        parent = page.get("parent_page_id")
        if parent is not None and parent not in page_ids:
            raise RecipeError("父页面引用不存在的页面。")
    raw_sources = d.get("sources", [])
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        raise RecipeError("数据来源必须是数组。")
    sources = []
    for item in raw_sources:
        sources.append(copy.deepcopy(_object(item, "数据来源")))
    raw_views = d.get("views", [])
    if raw_views is None:
        raw_views = []
    if not isinstance(raw_views, list):
        raise RecipeError("视图列表必须是数组。")
    views = []
    for item in raw_views:
        view = _object(item, "视图")
        state = view.get("view_state", "bound")
        if state == "empty":
            # 未绑定空视图槽不得写入配方；读取时容错跳过。
            continue
        if state != "bound":
            raise RecipeError("视图状态无效。")
        view_page_id = view.get("page_id")
        if not isinstance(view_page_id, str) or not view_page_id:
            raise RecipeError("视图缺少绑定页面 ID。")
        if view_page_id not in page_ids:
            raise RecipeError("视图引用不存在的页面。")
        normalized_view = copy.deepcopy(view)
        normalized_view["view_state"] = "bound"
        normalized_view["page_id"] = view_page_id
        views.append(normalized_view)
    extra = _object(d.get("extra", {}) or {}, "扩展信息")
    target_page_id = extra.get("target_page_id")
    if target_page_id is not None:
        if not isinstance(target_page_id, str) or not target_page_id:
            raise RecipeError("目标页面 ID 类型无效。")
        if target_page_id not in page_ids:
            raise RecipeError("目标页面引用不存在的页面。")
    app_version = d.get("app_version", "")
    if not isinstance(app_version, str):
        app_version = ""
    result = {key: copy.deepcopy(value) for key, value in d.items() if key not in {
        "format", "schema_version", "app_version", "pages", "sources", "views", "extra",
    }}
    result.update(
        format=FORMAT,
        schema_version=RECIPE_SCHEMA_VERSION,
        app_version=app_version,
        pages=normalized_pages,
        sources=sources,
        views=views,
        extra=extra,
    )
    recipe_view_slots(result)
    plain(result)
    expected_digest = result.get("state_digest")
    if expected_digest is not None:
        if not isinstance(expected_digest, str) or expected_digest != schema8_state_digest(result):
            raise RecipeError("科学参数或结果已被编辑；请在软件内修改后重新导出。")
    return result


def _schema8_from_legacy(legacy, original_schema):
    primary = legacy["primary_source_id"]
    pages = []
    for page in legacy["pages"]:
        kind = legacy_page_kind_to_v2(page.get("page_kind"))
        residual = {
            key: copy.deepcopy(value)
            for key, value in page.items()
            if key not in {"page_id", "page_kind", "params", "title"}
        }
        provenance = {
            "source_id": primary,
            "legacy_page_fields": residual,
            "migrated_from_schema": int(legacy.get("schema_version") or 7),
        }
        pages.append({
            "page_id": str(page["page_id"]),
            "parent_page_id": page.get("source_page_id") or page.get("parent_page_id"),
            "page_kind": kind,
            "owner_plugin_id": _LEGACY_TO_V2_OWNER.get(kind, ""),
            "plugin_version": "",
            "plugin_schema_version": 1,
            "title": str(page.get("title") or ""),
            "display_state": {},
            "payload": copy.deepcopy(page.get("params") or {}),
            "provenance": provenance,
        })
    sources = []
    for source_id, source in (legacy.get("sources") or {}).items():
        record = copy.deepcopy(source)
        if isinstance(record, dict):
            record.setdefault("source_id", source_id)
        sources.append(record)
    # Schema 8 视图容器不保留旧版单视口的相机/显示细节，但目标页与焦点必须映射到
    # 新容器：旧版只有一个当前页面，迁移为一个 slot 0 的已绑定聚焦视图；旧版
    # target_page_id / home_page_id 同时写入 extra 供运行时与后续迁移使用。
    page_ids = {str(page["page_id"]) for page in pages}
    legacy_target = str(legacy.get("target_page_id") or "")
    if legacy_target not in page_ids:
        legacy_target = str(legacy.get("home_page_id") or "")
    if legacy_target not in page_ids and pages:
        legacy_target = str(pages[0]["page_id"])
    views = []
    if legacy_target:
        views.append({
            "view_id": "migrated-view-1",
            "slot_index": 0,
            "view_state": "bound",
            "page_id": legacy_target,
            "source_id": primary,
            "is_focused": True,
            "is_zoomed": False,
        })
    extra = {
        "migrated_from_schema": int(original_schema or 7),
        "legacy_document": plain(copy.deepcopy(legacy)),
    }
    if legacy_target:
        extra["target_page_id"] = legacy_target
    legacy_home = legacy.get("home_page_id")
    if isinstance(legacy_home, str) and legacy_home in page_ids:
        extra["home_page_id"] = legacy_home
    document = {
        "format": FORMAT,
        "schema_version": RECIPE_SCHEMA_VERSION,
        "app_version": str(legacy.get("app_version") or ""),
        "pages": pages,
        "sources": sources,
        "views": views,
        "extra": extra,
    }
    validated = validate_recipe_schema8(document)
    validated["state_digest"] = schema8_state_digest(validated)
    return validated


def migrate_document_to_schema8(document):
    """把 Schema 1–7 旧配方确定性迁移到 Schema 8；Schema 8 原样校验返回。

    旧版迁移链仍由 ViewRecipeDocument 的既有 1→…→7 实现承担，
    本函数只在其上追加 7→8。
    """
    d = _object(copy.deepcopy(document), "复现文件")
    version = d.get("schema_version")
    if version == RECIPE_SCHEMA_VERSION:
        return validate_recipe_schema8(d)
    original = int(version) if type(version) is int else 7
    legacy = ViewRecipeDocument(copy.deepcopy(d)).validate().data
    return _schema8_from_legacy(legacy, original)
