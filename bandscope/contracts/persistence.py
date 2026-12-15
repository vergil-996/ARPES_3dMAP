# -*- coding: utf-8 -*-
"""配方持久化、缺失插件无损占位与导出扩展点契约。

纯数据模块：零 Qt/VTK 导入，导入无副作用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Dict, Mapping, Optional, Protocol, Sequence, Tuple

if TYPE_CHECKING:  # pragma: no cover - 仅供类型检查
    from bandscope.contracts.data import DataSnapshot
    from bandscope.contracts.services import PageRecord

#: 2.0 配方容器版本。Schema 1–7 保留完整向后读取与确定性迁移链。
RECIPE_SCHEMA_VERSION = 8

#: 历史迁移链，顺序固定。
RECIPE_MIGRATION_CHAIN: Tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7, 8)


@dataclass(frozen=True)
class PageStateEnvelope:
    """Schema 8 的单页记录。

    缺失插件时，``payload`` / ``display_state`` / ``provenance`` 必须逐字节原样保留，
    再次保存配方时无损写回。
    """

    page_id: str
    parent_page_id: Optional[str]
    page_kind: str
    owner_plugin_id: str
    title: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    display_state: Mapping[str, Any] = field(default_factory=dict)
    plugin_version: str = ""
    plugin_schema_version: int = 1
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "page_id": self.page_id,
            "parent_page_id": self.parent_page_id,
            "page_kind": self.page_kind,
            "owner_plugin_id": self.owner_plugin_id,
            "plugin_version": self.plugin_version,
            "plugin_schema_version": self.plugin_schema_version,
            "title": self.title,
            "display_state": dict(self.display_state),
            "payload": dict(self.payload),
            "provenance": dict(self.provenance),
        }


@dataclass(frozen=True)
class RecipeSchema8:
    """配方容器。

    ``view_state == "empty"`` 的视口不写入 ``pages``，也不阻塞保存。
    """

    schema_version: int = RECIPE_SCHEMA_VERSION
    app_version: str = ""
    pages: Tuple[PageStateEnvelope, ...] = ()
    sources: Tuple[Mapping[str, Any], ...] = ()
    views: Tuple[Mapping[str, Any], ...] = ()
    extra: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class MissingPluginPlaceholder:
    """缺失插件占位页的描述。

    工作区仍创建对应页面记录并保留原 ``page_kind``，渲染由持久化插件提供的占位视图；
    对该页请求导出必须返回 ``plugin_provider_missing``，严禁静默退化为主页或按错误页型导出。
    """

    page_id: str
    page_kind: str
    owner_plugin_id: str
    required_version: str = ""
    payload_digest: str = ""
    message: str = ""


@dataclass(frozen=True)
class PersistenceReceipt:
    """配方读写回执。"""

    ok: bool
    code: str
    message: str
    path: Optional[str] = None
    schema_version: int = RECIPE_SCHEMA_VERSION
    migrated_from: Optional[int] = None
    placeholder_page_ids: Tuple[str, ...] = ()


@dataclass(frozen=True)
class ExportPayload:
    """导出器产出的待写文件内容。"""

    format_id: str
    suggested_filename: str
    mime_type: str = "application/octet-stream"
    data: Optional[bytes] = None
    text: Optional[str] = None


@dataclass(frozen=True)
class ExportReceipt:
    """导出回执。不支持的格式返回 ``unsupported_format``，零静默降级。"""

    ok: bool
    code: str
    message: str
    path: Optional[str] = None
    format_id: str = ""
    bytes_written: int = 0


class ExporterProvider(Protocol):
    """``ext.exporters`` 扩展点的贡献项。"""

    exporter_id: str
    display_name: str
    supported_formats: Sequence[str]

    def export(
        self,
        page: "PageRecord",
        format_id: str,
        data: "DataSnapshot",
        target_path: str,
        *,
        overwrite: bool = False,
    ) -> ExportReceipt:
        ...
