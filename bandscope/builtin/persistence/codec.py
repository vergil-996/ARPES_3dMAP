# -*- coding: utf-8 -*-
"""配方 Schema 8 读写与无损占位载荷的内部专用键约定。

本模块只复用共享纯库 bandscope.core.view_recipe 的迁移/校验能力；
Schema 1–7 的既有迁移链保持在纯库内，这里追加 7→8 与文件级原子读写。
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import tempfile
from typing import Any, Dict, Mapping, Optional, Tuple

from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.persistence import PageStateEnvelope, RECIPE_SCHEMA_VERSION
from bandscope.core.view_recipe import (
    FORMAT,
    SCHEMA8_STATE_DIGEST_KEYS as _CORE_SCHEMA8_STATE_DIGEST_KEYS,
    RecipeError,
    migrate_document_to_schema8,
    plain,
    schema8_state_digest as _core_schema8_state_digest,
    validate_recipe_schema8,
)

#: 缺失插件页面在 page.provenance["params"] 中保存原始载荷的专用键。
MISSING_ENVELOPE_KEY = "__bandscope_missing_plugin_envelope__"
#: 已恢复页面在 page.provenance["params"] 中保存原始信封头的专用键。
ENVELOPE_META_KEY = "__bandscope_page_envelope__"
#: 写入到页面参数里、最终不得进入 provider 序列化载荷的保留键集合。
RESERVED_PARAM_KEYS = frozenset({MISSING_ENVELOPE_KEY, ENVELOPE_META_KEY})

#: 2.0 配方文件格式标识（与旧版 view_recipe 共用 FORMAT）。
RECIPE_FORMAT = FORMAT


class RecipeLoadError(Exception):
    """配方读取失败，携带稳定错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


#: 进入 Schema 8 state_digest 的科学状态键（与共享纯库同一份定义）。
SCHEMA8_STATE_DIGEST_KEYS = _CORE_SCHEMA8_STATE_DIGEST_KEYS


def schema8_state_digest(document: Mapping[str, Any]) -> str:
    """Schema 8 科学状态摘要：跨机器路径无关、键排序稳定。"""
    try:
        return _core_schema8_state_digest(document)
    except RecipeError as exc:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, str(exc)) from exc


def validate_publication(publication: Any) -> None:
    """校验配方中的出版草稿（样式、参数与输出尺寸/格式）；空草稿直接通过。"""
    if publication is None:
        return
    if not isinstance(publication, Mapping):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "出版草稿必须是对象。")
    if not publication:
        return
    try:
        from bandscope.exporting.publication_models import OutputOptions, resolve_style
    except Exception as exc:
        raise RecipeLoadError(
            ErrorCode.RECIPE_INVALID.value, f"出版样式模块不可用：{exc}"
        ) from exc
    style_id = publication.get("style_id", "")
    if not isinstance(style_id, str) or not style_id:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "复现文件引用的出版样式不受支持。")
    family = style_id.split("_")[0]
    try:
        resolved = resolve_style(family, style_id) if family in ("1d", "2d", "3d") else None
    except Exception:
        resolved = None
    if resolved is None or str(getattr(resolved, "style_id", "")) != style_id:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "复现文件引用的出版样式不受支持。")
    if not isinstance(publication.get("style_params"), Mapping) or not isinstance(
        publication.get("overrides"), Mapping
    ):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "出版样式参数无效。")
    output = publication.get("output", {})
    if not isinstance(output, Mapping):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "出版尺寸、分辨率或格式无效。")
    try:
        options = OutputOptions.from_json(json.dumps(dict(output)))
        if json.loads(options.to_json()) != dict(output):
            raise ValueError("出版输出选项回读不一致")
    except Exception as exc:
        raise RecipeLoadError(
            ErrorCode.RECIPE_INVALID.value, f"出版尺寸、分辨率或格式无效：{exc}"
        ) from exc


def has_legacy_inline_paths(document: Mapping[str, Any]) -> bool:
    """旧式手写/过渡 Schema 8 文档：来源只带绝对路径、没有身份摘要。"""
    for item in document.get("sources") or ():
        if not isinstance(item, Mapping):
            continue
        has_path = bool(item.get("path") or item.get("file_path"))
        if has_path and not item.get("sha256"):
            return True
    return False


def is_legacy_schema8_document(document: Mapping[str, Any]) -> bool:
    """旧式手写/过渡 Schema 8 文档：缺 state_digest，且不含 2.0 写入器的状态/身份字段。

    新写入器（save_recipe / build_view_recipe / 旧版迁移）总是写入 state_digest、
    view_state / recipes / results / environment / scopes 之一，或带 sha256/content_id
    的来源身份摘要；只有这些字段全部缺席的旧式手写文档才允许在缺摘要时载入。
    """
    if document.get("state_digest") is not None:
        return False
    for key in ("view_state", "recipes", "results", "environment", "scopes"):
        if document.get(key):
            return False
    sources = document.get("sources")
    if isinstance(sources, list):
        for item in sources:
            if not isinstance(item, Mapping):
                return False
            if item.get("sha256") or item.get("content_id"):
                return False
    elif sources:
        return False
    return True


def validate_schema8_integrity(document: Mapping[str, Any]) -> None:
    """Schema 8 载入前完整性校验：state_digest、处理链/结果、来源摘要与出版草稿。"""
    if not isinstance(document, Mapping):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "复现文件顶层必须是对象。")
    expected_digest = document.get("state_digest")
    if expected_digest is None:
        if not is_legacy_schema8_document(document):
            raise RecipeLoadError(
                ErrorCode.RECIPE_INVALID.value,
                "复现文件缺少科学状态摘要；请在软件内修改后重新导出。",
            )
    elif not isinstance(expected_digest, str) or expected_digest != schema8_state_digest(document):
        raise RecipeLoadError(
            ErrorCode.RECIPE_INVALID.value,
            "科学参数或结果已被编辑；请在软件内修改后重新导出。",
        )
    pages_list = document.get("pages") or []
    pages: Dict[str, Mapping[str, Any]] = {}
    for page in pages_list:
        if isinstance(page, Mapping) and isinstance(page.get("page_id"), str):
            pages[str(page["page_id"])] = page
    raw_sources = document.get("sources") or []
    if isinstance(raw_sources, list):
        for item in raw_sources:
            if not isinstance(item, Mapping):
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "数据来源必须是对象。")
            sha = item.get("sha256")
            if sha is not None:
                text = str(sha)
                if len(text) != 64 or any(ch not in "0123456789abcdefABCDEF" for ch in text):
                    raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "数据来源摘要无效。")
            source_id = item.get("source_id")
            if source_id is not None and (not isinstance(source_id, str) or not source_id.strip()):
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "数据来源身份为空。")
    recipes = document.get("recipes")
    if recipes is not None:
        if not isinstance(recipes, Mapping):
            raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "处理链必须是对象。")
        for key, node in recipes.items():
            page_id = str(key)
            if page_id not in pages:
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "处理链引用了不存在的页面。")
            if not isinstance(node, Mapping):
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "处理链节点必须是对象。")
            page = pages[page_id]
            payload = page.get("payload") if isinstance(page.get("payload"), Mapping) else {}
            params_digest = node.get("params_digest")
            if params_digest is not None and str(params_digest) != stable_digest(payload):
                raise RecipeLoadError(
                    ErrorCode.RECIPE_INVALID.value, "页面参数与处理配方不一致。"
                )
            recipe_id = node.get("recipe_id")
            if recipe_id is not None:
                body = {k: v for k, v in node.items() if k != "recipe_id"}
                if str(recipe_id) != stable_digest(body):
                    raise RecipeLoadError(
                        ErrorCode.RECIPE_INVALID.value,
                        "处理配方已被编辑，不能继续使用原保存结果；请在软件内修改后重新导出。",
                    )
            inputs = node.get("inputs")
            if inputs is not None:
                if not isinstance(inputs, list):
                    raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "处理链输入必须是数组。")
                for parent in inputs:
                    if str(parent) not in pages:
                        raise RecipeLoadError(
                            ErrorCode.RECIPE_INVALID.value, "处理链引用不存在的父页面。"
                        )
    results = document.get("results")
    if results is not None:
        if not isinstance(results, Mapping):
            raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "结果快照必须是对象。")
        for key, saved in results.items():
            page_id = str(key)
            if page_id not in pages:
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "结果快照引用不存在的页面。")
            if not isinstance(saved, Mapping):
                raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "结果快照必须是对象。")
            page = pages[page_id]
            payload = page.get("payload") if isinstance(page.get("payload"), Mapping) else {}
            params_digest = saved.get("params_digest")
            if params_digest is not None and str(params_digest) != stable_digest(payload):
                raise RecipeLoadError(
                    ErrorCode.RECIPE_INVALID.value, "保存的结果快照与页面参数不一致。"
                )
            recipe_id = saved.get("recipe_id")
            if recipe_id is not None and isinstance(recipes, Mapping):
                node = recipes.get(page_id)
                if isinstance(node, Mapping) and node.get("recipe_id") != recipe_id:
                    raise RecipeLoadError(
                        ErrorCode.RECIPE_INVALID.value, "保存的结果快照与处理配方不一致。"
                    )
    for name in ("view_state", "environment", "extra"):
        value = document.get(name)
        if value is not None and not isinstance(value, Mapping):
            raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, f"{name} 必须是对象。")
    validate_publication(document.get("publication"))


def stable_digest(value: Any) -> str:
    """原始载荷的稳定摘要（键排序、无空白、UTF-8）。"""
    try:
        encoded = json.dumps(
            plain(value),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (RecipeError, TypeError, ValueError):
        encoded = repr(value).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def strip_reserved_params(params: Any) -> Dict[str, Any]:
    """去掉持久化内部保留键，返回干净的 provider 参数载荷。"""
    if not isinstance(params, Mapping):
        return {}
    return {
        str(key): copy.deepcopy(value)
        for key, value in params.items()
        if key not in RESERVED_PARAM_KEYS
    }


def missing_meta(params: Any) -> Optional[Mapping[str, Any]]:
    if not isinstance(params, Mapping):
        return None
    meta = params.get(MISSING_ENVELOPE_KEY)
    return meta if isinstance(meta, Mapping) else None


def envelope_meta(params: Any) -> Optional[Mapping[str, Any]]:
    if not isinstance(params, Mapping):
        return None
    meta = params.get(ENVELOPE_META_KEY)
    return meta if isinstance(meta, Mapping) else None


def stored_envelope_dict(params: Any) -> Optional[Dict[str, Any]]:
    """从页面参数里取出读取配方时原样保留的信封字典（如有）。"""
    for meta in (missing_meta(params), envelope_meta(params)):
        if not isinstance(meta, Mapping):
            continue
        envelope = meta.get("envelope")
        if isinstance(envelope, Mapping):
            return copy.deepcopy(dict(envelope))
    return None


def envelope_from_dict(data: Mapping[str, Any]) -> PageStateEnvelope:
    """把 JSON 字典转换为契约的 PageStateEnvelope。"""
    page_id = data.get("page_id")
    if not isinstance(page_id, str) or not page_id:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "页面 ID 为空或无效。")
    page_kind = data.get("page_kind")
    if not isinstance(page_kind, str) or not page_kind:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "页面类型为空或无效。")
    parent = data.get("parent_page_id")
    if parent is not None and not isinstance(parent, str):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "父页面 ID 类型无效。")
    payload = data.get("payload", {})
    display_state = data.get("display_state", {})
    provenance = data.get("provenance", {})
    if not isinstance(payload, Mapping) or not isinstance(display_state, Mapping) or not isinstance(provenance, Mapping):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "页面载荷、显示状态或来源必须是对象。")
    try:
        plugin_schema = int(data.get("plugin_schema_version", 1) or 1)
    except (TypeError, ValueError) as exc:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "插件页面模式版本无效。") from exc
    return PageStateEnvelope(
        page_id=page_id,
        parent_page_id=parent,
        page_kind=page_kind,
        owner_plugin_id=str(data.get("owner_plugin_id") or ""),
        title=str(data.get("title") or ""),
        payload=copy.deepcopy(dict(payload)),
        display_state=copy.deepcopy(dict(display_state)),
        plugin_version=str(data.get("plugin_version") or ""),
        plugin_schema_version=max(1, plugin_schema),
        provenance=copy.deepcopy(dict(provenance)),
    )


def envelope_to_dict(envelope: Any) -> Dict[str, Any]:
    if isinstance(envelope, Mapping):
        return copy.deepcopy(dict(envelope))
    return {
        "page_id": str(envelope.page_id),
        "parent_page_id": envelope.parent_page_id,
        "page_kind": str(envelope.page_kind),
        "owner_plugin_id": str(envelope.owner_plugin_id),
        "plugin_version": str(envelope.plugin_version),
        "plugin_schema_version": int(envelope.plugin_schema_version),
        "title": str(envelope.title),
        "display_state": copy.deepcopy(dict(envelope.display_state)),
        "payload": copy.deepcopy(dict(envelope.payload)),
        "provenance": copy.deepcopy(dict(envelope.provenance)),
    }


def _reject_constant(value: str) -> None:
    raise ValueError(f"JSON 不允许 {value}，缺测值请使用 null。")


def _unique_pairs(values: Any) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for key, value in values:
        if key in result:
            raise ValueError(f"JSON 字段重复：{key}")
        result[key] = value
    return result


def read_recipe_file(source_path: str) -> Tuple[Dict[str, Any], Optional[int]]:
    """读取并迁移任意受支持 Schema 的配方文件；返回 (Schema 8 文档, 原版本)。"""
    try:
        with open(source_path, encoding="utf-8-sig") as stream:
            data = json.load(
                stream,
                parse_constant=_reject_constant,
                object_pairs_hook=_unique_pairs,
            )
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, f"无法读取复现文件：{exc}") from exc
    if not isinstance(data, Mapping):
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "复现文件顶层必须是对象。")
    fmt = data.get("format")
    if fmt is not None and fmt != RECIPE_FORMAT:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "不是受支持的 BandScope 视图复现文件格式。")
    version = data.get("schema_version")
    if type(version) is not int or version < 1 or version > RECIPE_SCHEMA_VERSION:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, "不是受支持的 BandScope 视图复现文件版本。")
    try:
        if version == RECIPE_SCHEMA_VERSION:
            document = validate_recipe_schema8(copy.deepcopy(dict(data)))
            validate_schema8_integrity(document)
            return document, None
        document = migrate_document_to_schema8(copy.deepcopy(dict(data)))
        validate_schema8_integrity(document)
        extra = document.get("extra") if isinstance(document.get("extra"), Mapping) else {}
        legacy = extra.get("legacy_document") if isinstance(extra, Mapping) else None
        if isinstance(legacy, Mapping):
            validate_publication(legacy.get("publication"))
        return document, int(version)
    except RecipeLoadError:
        raise
    except RecipeError as exc:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, str(exc)) from exc
    except Exception as exc:
        raise RecipeLoadError(ErrorCode.RECIPE_INVALID.value, f"配方校验失败：{exc}") from exc


def write_recipe_file(target_path: str, document: Mapping[str, Any]) -> str:
    """原子写出 Schema 8 配方文件；失败不损坏已有旧文件。"""
    normalized = validate_recipe_schema8(dict(document))
    validate_schema8_integrity(normalized)
    text = json.dumps(
        plain(normalized),
        ensure_ascii=False,
        indent=2,
        allow_nan=False,
    ) + "\n"
    target = os.path.abspath(str(target_path))
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".bandscope-recipe-", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    except BaseException:
        try:
            if os.path.exists(temporary):
                os.unlink(temporary)
        except OSError:
            pass
        raise
    return target
