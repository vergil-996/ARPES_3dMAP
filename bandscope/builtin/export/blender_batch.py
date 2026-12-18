# -*- coding: utf-8 -*-
"""Blender 导出的页面枚举与批量快照协调（2.0：候选资格由页型提供者声明）。"""
from __future__ import annotations

from dataclasses import dataclass

from bandscope.contracts.services import CORE_EXPORT, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.exporting.publication_export import ExportError


class BlenderFreezeError(ExportError):
    pass


@dataclass(frozen=True)
class BlenderPageCandidate:
    session_id: str
    page_id: str
    source_title: str
    page_title: str
    current: bool = False
    grouped: bool = False

    @property
    def key(self):
        return self.session_id, self.page_id

    @property
    def display_title(self):
        return f"{self.source_title} → {self.page_title}"


def _resolve_service(ctx, service_id):
    getter = getattr(ctx, "get_service", None)
    if not callable(getter):
        return None
    try:
        return getter(service_id, required=False)
    except Exception:
        return None


def _provider_declares_blender(provider, page=None) -> bool:
    """页型提供者通过 surface_kind / export_formats 声明 Blender 可导出能力。

    实现了可选成员 ``surface_kind_for(page)`` 的页型按页面解析：停在二维切片态的页面
    （如 ``builtin:home`` 的单层切片页）不是三维体数据，不列为候选。
    """
    if provider is None:
        return False
    if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
        return False
    formats = tuple(getattr(provider, "export_formats", ()) or ())
    if "blender_project" in formats:
        return True
    surface_kind = str(getattr(provider, "surface_kind", "") or "")
    resolver = getattr(provider, "surface_kind_for", None)
    if callable(resolver) and page is not None:
        try:
            resolved = resolver(page)
        except Exception:
            resolved = None
        if isinstance(resolved, str) and resolved.strip():
            surface_kind = resolved.strip()
    return surface_kind == "3d"


def _providers_by_kind(ctx):
    try:
        contributions = tuple(ctx.contributions(EXT_PAGE_TYPES) or ())
    except Exception:
        return {}
    providers = {}
    for provider in contributions:
        if bool(getattr(provider, "is_missing_plugin_placeholder", False)):
            continue
        key = str(getattr(provider, "page_kind", "") or "")
        if key and key not in providers:
            providers[key] = provider
    return providers


def list_blender_pages(ctx):
    """按数据源与页面树顺序列出候选；候选由页型提供者声明，不按页型字面量特判。"""
    workspace = _resolve_service(ctx, CORE_WORKSPACE)
    if workspace is None:
        return []
    providers = _providers_by_kind(ctx)
    try:
        pages = tuple(workspace.list_pages() or ())
    except Exception:
        return []
    try:
        sources = tuple(workspace.list_sources() or ())
    except Exception:
        sources = ()
    source_titles = {}
    for source in sources:
        source_id = str(getattr(source, "source_id", "") or "")
        if source_id:
            source_titles[source_id] = str(getattr(source, "display_name", "") or source_id)
    try:
        active = workspace.active_page()
    except Exception:
        active = None
    active_page_id = str(getattr(active, "page_id", "") or "") if active is not None else ""
    result = []
    for page in pages:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            continue
        provider = providers.get(str(getattr(page, "page_kind", "") or ""))
        if not _provider_declares_blender(provider, page):
            continue
        source_id = str(getattr(page, "source_id", "") or "")
        result.append(BlenderPageCandidate(
            source_id,
            page_id,
            source_titles.get(source_id, source_id),
            str(getattr(page, "title", "") or ""),
            current=bool(page_id == active_page_id),
        ))
    return result


def capture_blender_snapshots(ctx, selections, *, cancel_event=None, progress=None, timeout=180):
    """逐页经 core.export 公开契约冻结 3D 结果；失败或取消抛出 BlenderFreezeError。"""
    del timeout  # 2.0 公开契约同步抓取页面快照，无需等待后台精确刷新。
    candidates = {candidate.key: candidate for candidate in list_blender_pages(ctx)}
    ordered, seen = [], set()
    for session_id, page_id in selections:
        key = (str(session_id), str(page_id))
        if key in seen:
            continue
        seen.add(key)
        if key not in candidates:
            raise BlenderFreezeError(f"页面不可导出或已失效：{session_id}/{page_id}")
        ordered.append(candidates[key])
    if not ordered:
        raise BlenderFreezeError("请至少勾选一个 3D 页面。")
    from bandscope.builtin.export.blender import publication_snapshot_for_page

    snapshots = []
    for index, candidate in enumerate(ordered):
        if cancel_event is not None and cancel_event.is_set():
            raise BlenderFreezeError("已取消批量冻结；未开始写出工程。")
        if progress is not None:
            progress(index, len(ordered), f"冻结 {candidate.display_title}")
        try:
            snapshot = publication_snapshot_for_page(ctx, candidate.page_id)
            if snapshot.view != "3d" or snapshot.view_family != "3d":
                raise BlenderFreezeError(f"页面当前结果不是 3D：{candidate.display_title}")
            snapshot.source_session_id = candidate.session_id
            snapshots.append(snapshot)
        except BlenderFreezeError:
            raise
        except Exception as exc:
            raise BlenderFreezeError(f"冻结页面失败：{candidate.display_title}\n{exc}") from exc
    if progress is not None:
        progress(len(ordered), len(ordered), "全部页面已冻结")
    return snapshots


__all__ = [
    "BlenderFreezeError",
    "BlenderPageCandidate",
    "capture_blender_snapshots",
    "list_blender_pages",
]
