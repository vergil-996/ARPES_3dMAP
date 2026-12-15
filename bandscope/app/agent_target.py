"""处理对象与任务依据：会话目标、当前画面、绑定与失效判断（无 Qt 依赖）。"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

TARGET_NONE = "none"
TARGET_OK = "ok"
TARGET_UNCONFIRMED = "unconfirmed"

NO_TARGET_MESSAGE = "还没有确定处理哪张图。请在输入框旁选择处理对象，或说“处理当前显示的图”。"
NO_TARGET_NEXT = "先请用户选择处理对象，或说“处理当前显示的图”；不要自行改用其他页面。"
MISMATCH_NEXT = "不要改用其他页面；如用户要换图，请用户更换处理对象后重新发起。"
CURRENT_NOT_ALLOWED_MESSAGE = "当前显示的图所在的数据源还没有允许助手使用。请先在「数据源」里允许它，然后再试。"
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


def display_page_request(text):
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


def _text(value, limit=200):
    return value if isinstance(value, str) and len(value) <= limit else None


def normalize_target(value):
    """A persisted session target dict, or None when incomplete/ill-formed."""
    if not isinstance(value, dict):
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
        pinned = float(pinned)
    except (OverflowError, ValueError):
        return None
    if pinned in (float("inf"), float("-inf")):
        return None
    return {
        "source_id": source_id.strip(), "page_id": page_id.strip(),
        "page_title": (page_title or "").strip(),
        "sample_alias": (sample_alias or "").strip(),
        "data_scope_id": None if data_scope is None else str(data_scope),
        "pinned_at": pinned,
    }


def _manager(window):
    return getattr(window, "source_manager", None)


def _workspace(window):
    return getattr(window, "left_workspace", None)


def _spec_title(spec):
    return str(getattr(spec, "title", "") or "").strip()


def _spec_scope(spec):
    value = getattr(spec, "data_scope_id", None)
    return None if value is None else str(value)


def _find_spec(window, source_id, page_id):
    """Locate one page spec without mutating anything; None when absent."""
    workspace = _workspace(window)
    manager = _manager(window)
    if workspace is None or manager is None:
        return None
    is_active = getattr(manager, "active_id", None) == source_id
    try:
        if is_active:
            finder = getattr(workspace, "page_by_id", None)
            if callable(finder):
                spec = finder(page_id)
                if spec is not None:
                    return spec
            current = getattr(workspace, "current_spec", None)
            if callable(current):
                spec = current()
                if spec is not None and str(getattr(spec, "page_id", "")) == page_id:
                    return spec
        getter = getattr(manager, "get", None)
        session = getter(source_id) if callable(getter) else None
        if session is not None:
            pages = ((getattr(session, "state", None) or {}).get("workspace") or {}).get("pages") or ()
            for spec in pages:
                if str(getattr(spec, "page_id", "")) == page_id:
                    return spec
        finder = getattr(workspace, "page_by_id", None)
        if callable(finder):
            spec = finder(page_id)
            owner = getattr(manager, "owner_of", None)
            if spec is not None and callable(owner) and owner(page_id) == source_id:
                return spec
    except Exception:
        return None
    return None


def _alias(window, source_id, fallback=""):
    manager = _manager(window)
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            source = getter(source_id)
            alias = str(getattr(source, "alias", "") or "").strip()
            if alias:
                return alias
        except Exception:
            pass
    return str(fallback or "").strip()


def _page_exists(window, source_id, page_id):
    manager = _manager(window)
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            source = getter(source_id)
            if source is None:
                return False
            pages = getattr(source, "page_ids", None)
            if pages is not None and page_id not in pages:
                return False
        except Exception:
            return False
    return _find_spec(window, source_id, page_id) is not None


def current_display(window):
    """The page displayed right now, or None when nothing is displayed."""
    manager = _manager(window)
    if manager is None:
        return None
    source_id = getattr(manager, "active_id", None)
    if not source_id:
        return None
    workspace = _workspace(window)
    if workspace is None:
        return None
    page_id = getattr(workspace, "current_page_id", None)
    if not page_id:
        current = getattr(workspace, "current_spec", None)
        spec = current() if callable(current) else None
        page_id = getattr(spec, "page_id", None) if spec is not None else None
    if not page_id:
        return None
    page_id = str(page_id)
    spec = _find_spec(window, source_id, page_id)
    return {
        "source_id": str(source_id), "page_id": page_id,
        "page_title": _spec_title(spec) if spec is not None else "",
        "sample_alias": _alias(window, str(source_id)),
        "data_scope_id": _spec_scope(spec) if spec is not None else None,
    }


def make_target(window, source_id, page_id):
    """Build a complete target record for an existing page, or None."""
    source_id, page_id = str(source_id or ""), str(page_id or "")
    if not source_id or not page_id:
        return None
    manager = _manager(window)
    if manager is None:
        return None
    getter = getattr(manager, "get", None)
    source = None
    if callable(getter):
        try:
            source = getter(source_id)
        except Exception:
            source = None
    if source is None:
        return None
    pages = getattr(source, "page_ids", None)
    if pages is not None and page_id not in pages:
        return None
    spec = _find_spec(window, source_id, page_id)
    if spec is None:
        return None
    return normalize_target({
        "source_id": source_id, "page_id": page_id,
        "page_title": _spec_title(spec), "sample_alias": _alias(window, source_id),
        "data_scope_id": _spec_scope(spec), "pinned_at": time.time(),
    })


def page_title(window, source_id, page_id):
    spec = _find_spec(window, str(source_id or ""), str(page_id or ""))
    return _spec_title(spec)


def target_status(window, selected_sources, target):
    """Resolve a stored session target: (status, reason). Never guesses by title."""
    target = normalize_target(target) if target is not None else None
    if target is None:
        return TARGET_NONE, ""
    source_id, page_id = target["source_id"], target["page_id"]
    if source_id not in set(selected_sources or ()):
        return TARGET_UNCONFIRMED, "revoked"
    manager = _manager(window)
    if manager is None:
        if _workspace(window) is None:
            return TARGET_UNCONFIRMED, "unavailable"
        return (TARGET_OK, "") if _page_exists(window, source_id, page_id) else (TARGET_UNCONFIRMED, "page_deleted")
    getter = getattr(manager, "get", None)
    source = None
    if callable(getter):
        try:
            source = getter(source_id)
        except Exception:
            source = None
    if source is None:
        return TARGET_UNCONFIRMED, "source_closed"
    is_closing = getattr(manager, "is_closing", None)
    if callable(is_closing):
        try:
            if is_closing(source_id):
                return TARGET_UNCONFIRMED, "source_closing"
        except Exception:
            pass
    if not _page_exists(window, source_id, page_id):
        return TARGET_UNCONFIRMED, "page_deleted"
    return TARGET_OK, ""


def source_pages(window, selected_sources):
    """Approved sources with their page titles for the target menu."""
    groups = []
    manager = _manager(window)
    if manager is None:
        return groups
    selected = set(selected_sources or ())
    try:
        sources = list(manager)
    except Exception:
        sources = []
    for source in sources:
        source_id = str(getattr(source, "session_id", "") or "")
        if not source_id or source_id not in selected:
            continue
        is_closing = getattr(manager, "is_closing", None)
        if callable(is_closing):
            try:
                if is_closing(source_id):
                    continue
            except Exception:
                pass
        pages = []
        try:
            page_ids = list(getattr(source, "page_ids", ()) or ())
        except Exception:
            page_ids = []
        for page_id in page_ids:
            page_id = str(page_id)
            spec = _find_spec(window, source_id, page_id)
            if spec is None:
                continue
            title = _spec_title(spec) or "未命名页面"
            pages.append({"page_id": page_id, "title": title})
        groups.append({"source_id": source_id,
                       "alias": str(getattr(source, "alias", "") or "").strip() or source_id[:8],
                       "pages": pages})
    return groups


def target_label(sample_alias, page_title, fallback=""):
    sample = str(sample_alias or "").strip()
    title = str(page_title or "").strip()
    if sample and title:
        return sample + " / " + title
    if title:
        return title
    if sample:
        return sample
    return str(fallback or "").strip() or "当前页面"


def mismatch_message(sample_alias, page_title):
    return ("这次任务处理的是「" + target_label(sample_alias, page_title) + "」。"
            "要换图请先在输入框旁更换处理对象，或说“处理当前显示的图”。")


def mismatch_next():
    return MISMATCH_NEXT


def change_question(sample_alias, page_title, changed_keys):
    labels = [label for key, label in _CHANGE_LABELS if key in set(changed_keys or ())]
    if not labels:
        labels = ["页面内容变了"]
    return ("处理对象「" + target_label(sample_alias, page_title) + "」在任务执行期间发生了变化："
            + "、".join(labels) + "。按新的状态继续吗？")


def lost_notice(sample_alias, page_title, reason):
    phrases = {
        "page_deleted": "被删除",
        "source_closed": "被关闭",
        "source_closing": "被关闭",
        "revoked": "不再允许使用",
    }
    phrase = phrases.get(str(reason or ""), "不再可用")
    return ("「" + target_label(sample_alias, page_title) + "」已经" + phrase
            + "，这次任务到此停下。已完成的结果保留。")


def view_confirm_required(binding):
    return (VIEW_CONFIRM_MESSAGE, VIEW_CONFIRM_NEXT)


@dataclass(frozen=True)
class TaskBinding:
    """The fixed basis of one task: target page and its pinned state."""

    source_id: str
    page_id: str
    page_title: str = ""
    sample_alias: str = ""
    data_scope_id: str | None = None
    selection_ids: tuple = ()
    time_interval: dict = field(default_factory=dict, compare=False, hash=False)
    frame_indices: tuple = ()
    revision: str = ""
    pinned_at: float = 0.0
    created_pages: set = field(default_factory=set, compare=False, hash=False)

    def target(self):
        return {"source_id": self.source_id, "page_id": self.page_id}

    def matches(self, source_id, page_id):
        return (str(source_id or "") == self.source_id
                and str(page_id or "") == self.page_id)

    def allows(self, source_id, page_id):
        pair = (str(source_id or ""), str(page_id or ""))
        if pair == (self.source_id, self.page_id):
            return True
        return pair in self.created_pages

    def page_for_source(self, source_id):
        """The created page under one source, when exactly one is known."""
        matches = [page_id for sid, page_id in sorted(self.created_pages) if sid == source_id]
        return matches[0] if len(matches) == 1 else None

    def add_created_page(self, source_id, page_id):
        source_id, page_id = str(source_id or ""), str(page_id or "")
        if source_id and page_id:
            self.created_pages.add((source_id, page_id))

    def is_current(self, window):
        display = current_display(window)
        return bool(display and display.get("source_id") == self.source_id
                    and display.get("page_id") == self.page_id)

    def label(self):
        return target_label(self.sample_alias, self.page_title)

    def prompt_dict(self):
        return {
            "sample_alias": self.sample_alias,
            "page_title": self.page_title,
            "data_scope_id": self.data_scope_id,
            "selection_ids": list(self.selection_ids),
            "time_interval": dict(self.time_interval or {}),
            "frame_indices": list(self.frame_indices),
            "revision": self.revision,
        }


def invalid_reason(window, selected_sources, binding):
    """Why a task binding is no longer usable: '', revoked, page_deleted, source_closed, source_closing."""
    if binding is None:
        return ""
    if binding.source_id not in set(selected_sources or ()):
        return "revoked"
    manager = _manager(window)
    if manager is None:
        return "" if _page_exists(window, binding.source_id, binding.page_id) else "page_deleted"
    getter = getattr(manager, "get", None)
    source = None
    if callable(getter):
        try:
            source = getter(binding.source_id)
        except Exception:
            source = None
    if source is None:
        return "source_closed"
    is_closing = getattr(manager, "is_closing", None)
    if callable(is_closing):
        try:
            if is_closing(binding.source_id):
                return "source_closing"
        except Exception:
            pass
    if not _page_exists(window, binding.source_id, binding.page_id):
        return "page_deleted"
    return ""


def build_binding(grant, window, target):
    """Pin the resolved target page and its current revision into a TaskBinding."""
    target = normalize_target(target)
    if target is None:
        return None
    resolved, page = grant.describe_state(target["source_id"], target["page_id"])
    spec = resolved.spec
    alias = _alias(window, str(resolved.source_id), target.get("sample_alias", ""))
    frame_indices = page.get("frame_indices")
    return TaskBinding(
        source_id=str(resolved.source_id),
        page_id=str(spec.page_id),
        page_title=_spec_title(spec) or target.get("page_title", ""),
        sample_alias=alias,
        data_scope_id=_spec_scope(spec) if _spec_scope(spec) is not None else target.get("data_scope_id"),
        selection_ids=tuple(str(item) for item in (page.get("selection_ids") or ())),
        time_interval=dict(page.get("time_interval") or {}),
        frame_indices=tuple(int(item) for item in frame_indices) if isinstance(frame_indices, (list, tuple)) else (),
        revision=str(page.get("revision") or ""),
        pinned_at=float(target.get("pinned_at") or time.time()),
    )


def binding_from_prompt(data):
    """Rebuild a minimal binding-like view from a prompt dict (tests/inspection)."""
    if not isinstance(data, dict):
        return None
    return TaskBinding(
        source_id="", page_id="", page_title=str(data.get("page_title") or ""),
        sample_alias=str(data.get("sample_alias") or ""),
        data_scope_id=data.get("data_scope_id"),
        selection_ids=tuple(str(x) for x in (data.get("selection_ids") or ())),
        time_interval=dict(data.get("time_interval") or {}),
        frame_indices=tuple(int(x) for x in (data.get("frame_indices") or ())),
        revision=str(data.get("revision") or ""),
    )


__all__ = [
    "TARGET_NONE", "TARGET_OK", "TARGET_UNCONFIRMED", "TaskBinding",
    "NO_TARGET_MESSAGE", "NO_TARGET_NEXT", "MISMATCH_NEXT",
    "CURRENT_NOT_ALLOWED_MESSAGE", "CURRENT_MISSING_MESSAGE",
    "VIEW_CONFIRM_MESSAGE", "VIEW_CONFIRM_NEXT",
    "display_page_request", "normalize_target", "current_display", "target_status",
    "source_pages", "make_target", "page_title", "target_label", "mismatch_message", "mismatch_next",
    "change_question", "lost_notice", "view_confirm_required",
    "invalid_reason", "build_binding", "binding_from_prompt",
]
