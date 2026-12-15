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
    RecipeError,
    migrate_document_to_schema8,
    plain,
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
            return document, None
        document = migrate_document_to_schema8(copy.deepcopy(dict(data)))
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
