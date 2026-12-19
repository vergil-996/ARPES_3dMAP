# -*- coding: utf-8 -*-
"""处理对象与任务依据（基于 core.workspace 服务，不依赖旧主窗口）。

替换旧 bandscope.app.agent_target 中对 refactored_app 私有字段的访问：
全部页面/数据源查询都经冻结契约 `IWorkspaceService` 完成。
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

TARGET_NONE = "none"
TARGET_OK = "ok"
TARGET_UNCONFIRMED = "unconfirmed"

NO_TARGET_MESSAGE = "还没有确定处理哪张图。请在输入框旁选择处理对象，或说“处理当前显示的图”。"
NO_TARGET_NEXT = "先请用户选择处理对象，或说“处理当前显示的图”；不要自行改用其他页面。"
MISMATCH_NEXT = "不要改用其他页面；如用户要换图，请用户更换处理对象后重新发起。"
CURRENT_NOT_ALLOWED_MESSAGE = "当前显示的图所在的数据源还没有允许 Agent 使用。请先在「数据源」里允许它，然后再试。"
CURRENT_MISSING_MESSAGE = "当前没有显示的图。"
VIEW_CONFIRM_MESSAGE = "目标页面现在没有显示在主窗口，切换画面需要先征得你的同意。"
VIEW_CONFIRM_NEXT = "先向用户说明需要切换到目标页面并询问；用户明确同意后主程序会记录同意，届时再调用 manage_view 即可；不要自动改变当前画面。"

_DISPLAY_TERMS = (
    "处理当前显示的图", "当前显示的图", "当前显示页面", "当前画面", "现在显示的",
    "眼前这张", "当前这张", "正在显示的", "正在显示的画面", "这张当前图",
)
_DISPLAY_NEGATIONS = ("不要", "别", "不用", "不需要", "勿", "不是", "不处理", "不选")
_WS = re.compile(r"\s+")

_CHANGE_LABELS = (
    ("instance", "数据来源已重新加载"),
    ("scan", "扫描帧或时间范围变了"),
    ("axes", "坐标轴变了"),
    ("selections", "选区变了"),
    ("page", "页面的数据范围或处理状态变了"),
)


def display_page_request(text: Any) -> bool:
    """用户明确要求把处理对象改为发送那一刻主窗口显示的图。"""
    value = str(text or "")
    if not value.strip():
        return False
    compact = _WS.sub("", value)
    for term in _DISPLAY_TERMS:
        start = 0
        while True:
            index = compact.find(term, start)
            if index < 0:
                break
            prefix = compact[max(0, index - 6):index]
            if not any(neg in prefix for neg in _DISPLAY_NEGATIONS):
                return True
            start = index + len(term)
    return False


def _text(value: Any, limit: int = 200) -> Optional[str]:
    return value if isinstance(value, str) and len(value) <= limit else None


def normalize_target(value: Any) -> Optional[Dict[str, Any]]:
    """A persisted session target dict, or None when incomplete/ill-formed."""
    if not isinstance(value, Mapping):
        return None
    source_id = _text(value.get("source_id"), 128)
    page_id = _text(value.get("page_id"), 128)
    if not source_id or not source_id.strip() or not page_id or not page_id.strip():
        return None
    page_title = _text(value.get("page_title"), 300)
    sample_alias = _text(value.get("sample_alias"), 200)
    data_scope = value.get("data_scope_id")
    if data_scope is not None and _text(data_scope, 300) is None:
        return None
    pinned = value.get("pinned_at")
    if isinstance(pinned, bool) or not isinstance(pinned, (int, float)) or pinned != pinned:
        return None
    try:
        pinned_float = float(pinned)
    except (OverflowError, ValueError):
        return None
    if pinned_float in (float("inf"), float("-inf")):
        return None
    return {
        "source_id": source_id.strip(),
        "page_id": page_id.strip(),
        "page_title": (page_title or "").strip(),
        "sample_alias": (sample_alias or "").strip(),
        "data_scope_id": None if data_scope is None else str(data_scope),
        "pinned_at": pinned_float,
    }


def _source_map(workspace: Any) -> Dict[str, Any]:
    if workspace is None:
        return {}
    try:
        return {str(item.source_id): item for item in workspace.list_sources() or ()}
    except Exception:
        return {}


def _alias(workspace: Any, source_id: str, fallback: str = "") -> str:
    source = _source_map(workspace).get(str(source_id or ""))
    if source is not None:
        name = str(getattr(source, "display_name", "") or "").strip()
        if name:
            return name
    return str(fallback or "").strip()


def _page(workspace: Any, page_id: str) -> Any:
    if workspace is None or not page_id:
        return None
    try:
        return workspace.get_page(str(page_id))
    except Exception:
        return None


def page_exists(workspace: Any, source_id: str, page_id: str) -> bool:
    page = _page(workspace, page_id)
    if page is None:
        return False
    page_source = getattr(page, "source_id", None)
    if source_id and page_source is not None and str(page_source) != str(source_id):
        return False
    return True


def page_title(workspace: Any, source_id: str, page_id: str) -> str:
    page = _page(workspace, page_id)
    if page is None:
        return ""
    if source_id and getattr(page, "source_id", None) not in (None, source_id):
        return ""
    return str(getattr(page, "title", "") or "").strip()


def current_display(workspace: Any) -> Optional[Dict[str, Any]]:
    """The page displayed right now, or None when nothing is displayed."""
    if workspace is None:
        return None
    try:
        view = workspace.active_view()
    except Exception:
        view = None
    page = None
    try:
        page = workspace.active_page()
    except Exception:
        page = None
    if page is None and view is not None:
        page_id = getattr(view, "page_id", None)
        if page_id:
            page = _page(workspace, str(page_id))
    if page is None:
        return None
    source_id = str(getattr(page, "source_id", "") or getattr(view, "source_id", "") or "")
    page_id = str(getattr(page, "page_id", "") or "")
    if not page_id:
        return None
    return {
        "source_id": source_id,
        "page_id": page_id,
        "page_title": str(getattr(page, "title", "") or "").strip(),
        "sample_alias": _alias(workspace, source_id),
        "data_scope_id": None,
    }


def make_target(workspace: Any, source_id: Any, page_id: Any) -> Optional[Dict[str, Any]]:
    """Build a complete target record for an existing page, or None."""
    source_id, page_id = str(source_id or ""), str(page_id or "")
    if not source_id or not page_id:
        return None
    if workspace is None:
        return None
    if source_id not in _source_map(workspace):
        return None
    page = _page(workspace, page_id)
    if page is None:
        return None
    if getattr(page, "source_id", None) not in (None, source_id):
        return None
    return normalize_target({
        "source_id": source_id,
        "page_id": page_id,
        "page_title": page_title(workspace, source_id, page_id),
        "sample_alias": _alias(workspace, source_id),
        "data_scope_id": None,
        "pinned_at": time.time(),
    })


def source_pages(workspace: Any, selected_sources: Sequence[str]) -> List[Dict[str, Any]]:
    """Approved sources with their page titles for the target menu."""
    groups: List[Dict[str, Any]] = []
    if workspace is None:
        return groups
    selected = set(selected_sources or ())
    for source in _source_map(workspace).values():
        source_id = str(getattr(source, "source_id", "") or "")
        if not source_id or (selected and source_id not in selected):
            continue
        pages = []
        try:
            records = workspace.list_pages(source_id) or ()
        except Exception:
            records = ()
        for record in records:
            pages.append({
                "page_id": str(getattr(record, "page_id", "") or ""),
                "title": str(getattr(record, "title", "") or "").strip() or "未命名页面",
            })
        groups.append({
            "source_id": source_id,
            "alias": str(getattr(source, "display_name", "") or "").strip() or source_id[:8],
            "pages": pages,
        })
    return groups


def target_label(sample_alias: Any, page_title: Any, fallback: Any = "") -> str:
    sample = str(sample_alias or "").strip()
    title = str(page_title or "").strip()
    if sample and title:
        return sample + " / " + title
    if title:
        return title
    if sample:
        return sample
    return str(fallback or "").strip() or "当前页面"


def mismatch_message(sample_alias: Any, page_title: Any) -> str:
    return ("这次任务处理的是「" + target_label(sample_alias, page_title) + "」。"
            "要换图请先在输入框旁更换处理对象，或说“处理当前显示的图”。")


def mismatch_next() -> str:
    return MISMATCH_NEXT


def change_question(sample_alias: Any, page_title: Any, changed_keys: Sequence[str]) -> str:
    labels = [label for key, label in _CHANGE_LABELS if key in set(changed_keys or ())]
    if not labels:
        labels = ["页面内容变了"]
    return ("处理对象「" + target_label(sample_alias, page_title) + "」在任务执行期间发生了变化："
            + "、".join(labels) + "。按新的状态继续吗？")


def lost_notice(sample_alias: Any, page_title: Any, reason: Any) -> str:
    phrases = {
        "page_deleted": "被删除",
        "source_closed": "被关闭",
        "source_closing": "被关闭",
        "revoked": "不再允许使用",
    }
    phrase = phrases.get(str(reason or ""), "不再可用")
    return ("「" + target_label(sample_alias, page_title) + "」已经" + phrase
            + "，这次任务到此停下。已完成的结果保留。")


def view_confirm_required(binding: Any) -> Tuple[str, str]:
    return (VIEW_CONFIRM_MESSAGE, VIEW_CONFIRM_NEXT)


def revision_of(
    workspace: Any,
    page_id: str,
    *,
    selections: Any = None,
    selection_revision: Any = None,
    frame_indices: Any = None,
) -> str:
    """A stable content revision derived from the page record and live selection/frame state."""
    page = _page(workspace, page_id)
    if page is None:
        return ""
    try:
        import hashlib
        import json

        payload: Dict[str, Any] = {
            "page_id": getattr(page, "page_id", ""),
            "source_id": getattr(page, "source_id", None),
            "page_kind": getattr(page, "page_kind", ""),
            "state_version": getattr(page, "state_version", 1),
            "provenance": dict(getattr(page, "provenance", {}) or {}),
        }
        if selections:
            payload["selections"] = list(selections)
        if selection_revision:
            payload["selection_revision"] = int(selection_revision)
        if frame_indices:
            payload["frame_indices"] = list(frame_indices)
        encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=str)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]
    except Exception:
        return str(getattr(page, "state_version", "") or "")


def target_status(workspace: Any, binding: Optional["TaskBinding"], allowed_sources: Sequence[str] = ()) -> Tuple[str, str]:
    if binding is None:
        return TARGET_NONE, "missing"
    if allowed_sources and binding.source_id not in set(allowed_sources):
        return TARGET_UNCONFIRMED, "revoked"
    if not page_exists(workspace, binding.source_id, binding.page_id):
        sources = _source_map(workspace)
        if binding.source_id not in sources:
            return TARGET_UNCONFIRMED, "source_closed"
        return TARGET_UNCONFIRMED, "page_deleted"
    return TARGET_OK, ""


def invalid_reason(workspace: Any, selected_sources: Sequence[str], binding: Optional["TaskBinding"]) -> str:
    """Why a task binding is no longer usable: '', revoked, page_deleted, source_closed."""
    if binding is None:
        return ""
    if selected_sources and binding.source_id not in set(selected_sources):
        return "revoked"
    sources = _source_map(workspace)
    if workspace is not None and binding.source_id not in sources:
        return "source_closed"
    if not page_exists(workspace, binding.source_id, binding.page_id):
        return "page_deleted"
    return ""


def build_binding(
    workspace: Any,
    target: Any,
    *,
    selection_ids: Optional[Sequence[str]] = None,
    frame_indices: Optional[Sequence[int]] = None,
    revision: Optional[str] = None,
) -> Optional["TaskBinding"]:
    """Pin the resolved target page and its current revision into a TaskBinding."""
    normalized = normalize_target(target)
    if normalized is None or workspace is None:
        return None
    if not page_exists(workspace, normalized["source_id"], normalized["page_id"]):
        return None
    page = _page(workspace, normalized["page_id"])
    provenance = dict(getattr(page, "provenance", {}) or {}) if page is not None else {}
    resolved_selection_ids = (
        tuple(str(item) for item in selection_ids)
        if selection_ids is not None
        else tuple(str(item) for item in (provenance.get("selection_ids") or ()))
    )
    resolved_frame_indices = (
        tuple(int(item) for item in frame_indices if isinstance(item, int) and not isinstance(item, bool))
        if frame_indices is not None
        else tuple(int(item) for item in (provenance.get("frame_indices") or ()) if isinstance(item, int))
    )
    resolved_revision = revision if revision is not None else revision_of(workspace, normalized["page_id"])
    return TaskBinding(
        source_id=normalized["source_id"],
        page_id=normalized["page_id"],
        page_title=page_title(workspace, normalized["source_id"], normalized["page_id"]) or normalized.get("page_title", ""),
        sample_alias=_alias(workspace, normalized["source_id"], normalized.get("sample_alias", "")),
        data_scope_id=normalized.get("data_scope_id"),
        selection_ids=resolved_selection_ids,
        time_interval=dict(provenance.get("time_interval") or {}) if isinstance(provenance.get("time_interval"), Mapping) else {},
        frame_indices=resolved_frame_indices,
        revision=resolved_revision,
        pinned_at=float(normalized.get("pinned_at") or time.time()),
    )


def binding_from_prompt(data: Any) -> Optional["TaskBinding"]:
    if not isinstance(data, Mapping):
        return None
    return TaskBinding(
        source_id="",
        page_id="",
        page_title=str(data.get("page_title") or ""),
        sample_alias=str(data.get("sample_alias") or ""),
        data_scope_id=data.get("data_scope_id"),
        selection_ids=tuple(str(x) for x in (data.get("selection_ids") or ())),
        time_interval=dict(data.get("time_interval") or {}),
        frame_indices=tuple(int(x) for x in (data.get("frame_indices") or ())),
        revision=str(data.get("revision") or ""),
    )


@dataclass(frozen=True)
class TaskBinding:
    """The fixed basis of one task: target page and its pinned state."""

    source_id: str
    page_id: str
    page_title: str = ""
    sample_alias: str = ""
    data_scope_id: Optional[str] = None
    selection_ids: tuple = ()
    time_interval: Dict[str, Any] = field(default_factory=dict, compare=False, hash=False)
    frame_indices: tuple = ()
    revision: str = ""
    pinned_at: float = 0.0
    created_pages: set = field(default_factory=set, compare=False, hash=False)

    def target(self) -> Dict[str, str]:
        return {"source_id": self.source_id, "page_id": self.page_id}

    def matches(self, source_id: Any, page_id: Any) -> bool:
        return str(source_id or "") == self.source_id and str(page_id or "") == self.page_id

    def allows(self, source_id: Any, page_id: Any) -> bool:
        pair = (str(source_id or ""), str(page_id or ""))
        if pair == (self.source_id, self.page_id):
            return True
        return pair in self.created_pages

    def page_for_source(self, source_id: Any) -> Optional[str]:
        matches = [page_id for sid, page_id in sorted(self.created_pages) if sid == source_id]
        return matches[0] if len(matches) == 1 else None

    def add_created_page(self, source_id: Any, page_id: Any) -> None:
        source_id, page_id = str(source_id or ""), str(page_id or "")
        if source_id and page_id:
            self.created_pages.add((source_id, page_id))

    def is_current(self, workspace: Any) -> bool:
        display = current_display(workspace)
        return bool(display and display.get("source_id") == self.source_id
                    and display.get("page_id") == self.page_id)

    def label(self) -> str:
        return target_label(self.sample_alias, self.page_title)

    def prompt_dict(self) -> Dict[str, Any]:
        return {
            "sample_alias": self.sample_alias,
            "page_title": self.page_title,
            "data_scope_id": self.data_scope_id,
            "selection_ids": list(self.selection_ids),
            "time_interval": dict(self.time_interval or {}),
            "frame_indices": list(self.frame_indices),
            "revision": self.revision,
        }


__all__ = [
    "TARGET_NONE", "TARGET_OK", "TARGET_UNCONFIRMED", "TaskBinding",
    "NO_TARGET_MESSAGE", "NO_TARGET_NEXT", "MISMATCH_NEXT",
    "CURRENT_NOT_ALLOWED_MESSAGE", "CURRENT_MISSING_MESSAGE",
    "VIEW_CONFIRM_MESSAGE", "VIEW_CONFIRM_NEXT",
    "display_page_request", "normalize_target", "current_display", "target_status",
    "source_pages", "make_target", "page_title", "target_label", "mismatch_message", "mismatch_next",
    "change_question", "lost_notice", "view_confirm_required", "revision_of",
    "invalid_reason", "build_binding", "binding_from_prompt", "page_exists",
]
