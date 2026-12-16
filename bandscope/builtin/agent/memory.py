# -*- coding: utf-8 -*-
"""一次对话内的小型事实记忆：不保存图片载荷，也不保存授权。"""
from __future__ import annotations

from collections import OrderedDict
from typing import Any, Dict, Optional

from .recovery import fingerprint
from .tools import Rejected


def stale(reason: str, action: str, *, decision: bool = False, field: str = "revision") -> Rejected:
    return Rejected("stale_target", reason=reason, field=field, executed=False,
                    next_action=action, requires_user=decision)


def remember(store: Any, key: str, value: Any, limit: int = 256) -> None:
    store[key] = value
    if hasattr(store, "move_to_end"):
        store.move_to_end(key)
    else:
        store.pop(key, None)
        store[key] = value
    while len(store) > limit:
        if hasattr(store, "popitem"):
            try:
                store.popitem(last=False)
            except TypeError:
                store.pop(next(iter(store)))
        else:
            break


class TaskMemory:
    def __init__(self) -> None:
        self.versions: "OrderedDict[str, Any]" = OrderedDict()
        self.plots: "OrderedDict[str, Any]" = OrderedDict()
        self.writes: "OrderedDict[str, Any]" = OrderedDict()
        self.uncertain = False

    def clear(self) -> None:
        self.versions.clear()
        self.plots.clear()
        self.writes.clear()
        self.uncertain = False

    def check_revision(self, old: Optional[str], current: Optional[str], *,
                       pending_confirmation: bool = False) -> None:
        if old == current:
            return
        before = self.versions.get(str(old))
        after = self.versions.get(str(current))
        if before and after and before.get("target") == after.get("target"):
            pending_actions = (
                ("instance", "来源实例已更换，请重新选择来源。"),
                ("scan", "扫描帧或区间已变，请确认应使用哪一帧。"),
                ("axes", "坐标已变，请重新定位和测量。"),
                ("selections", "原选区已变或编号已被复用，请确认实际选区。"),
                ("page", "页面范围或处理状态已变，请重新核对页面再定位。"),
            )
            recoverable_actions = {
                "instance": ("来源实例已更换：请对原页调用 describe_page 核对当前来源实例与页面，"
                             "确认后只重试该步骤，不要改用其他来源。"),
                "scan": ("扫描帧或区间已变：请对同一页面调用 describe_page 获取新的 revision、"
                         "frame_indices 与时间范围，核对应使用的帧后只重试该步骤，不要沿用旧 revision。"),
                "axes": ("坐标已变：请对同一页面调用 describe_page 重新读取坐标轴，"
                         "重新定位后只重试该步骤，不要沿用旧坐标。"),
                "selections": ("原选区已变或编号已被复用：请对同一页面调用 describe_page 核对 selection_ids，"
                               "必要时向用户确认实际选区，再只重试该步骤，不要沿用旧选区编号。"),
                "page": ("页面范围或处理状态已变：请对同一页面调用 describe_page 获取新 revision，"
                         "核对后只重试该步骤，不要沿用旧 revision。"),
            }
            for key, pending_action in pending_actions:
                if before.get(key) != after.get(key):
                    if pending_confirmation:
                        raise stale(key + "_changed", pending_action, decision=True)
                    raise stale(key + "_changed", recoverable_actions[key], decision=False)
        raise stale("unverified_target", "无法验证原目标，请用 describe_page 核对原页，勿套用旧位置。",
                    decision=bool(pending_confirmation))

    def save_plot(self, image_id: str, revision: str, panels: Any) -> None:
        if panels:
            remember(self.plots, fingerprint(image_id), (revision, panels, None), 64)

    def completed(self, key: str, name: str, args: Dict[str, Any], result: Dict[str, Any],
                  destination: Any = None) -> None:
        pid = result.get("result_page_id") or result.get("page_id") or args.get("page_id")
        stamp = None
        if destination:
            info = destination.stat()
            stamp = (info.st_size, info.st_mtime_ns)
        removed = name == "manage_view" and args.get("action") == "delete_page"
        remember(self.writes, key, (name, args.get("source_id"), pid, result.get("filename"), stamp, removed), 512)

    def verify(self, manager: Any, directory: Any) -> Any:
        if self.uncertain:
            raise Rejected("write_unknown")
        verified = []
        for name, sid, pid, filename, stamp, removed in self.writes.values():
            if hasattr(manager, "get_page"):
                page = manager.get_page(pid)
                missing = page is None
                if missing != removed:
                    raise Rejected("result_missing")
            elif hasattr(manager, "has_session"):
                if (not manager.has_session(sid) or manager.is_closing(sid)
                        or manager.owns_page(sid, pid) == removed):
                    raise Rejected("result_missing")
            if filename:
                path = directory / filename if directory else None
                if not path or not path.is_file():
                    raise Rejected("result_missing")
                info = path.stat()
                if (info.st_size, info.st_mtime_ns) != stamp:
                    raise Rejected("result_missing")
            verified.append(dict(tool=name, source_id=sid, page_id=pid, removed=removed))
        return verified


__all__ = ["stale", "remember", "TaskMemory"]
