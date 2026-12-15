"""Small in-memory facts for one conversation. No image payloads or grants."""
from collections import OrderedDict

from bandscope.agent.recovery import fingerprint
from bandscope.agent.tools import Rejected


def stale(reason, action, *, decision=False, field="revision"):
    """Build a stale-target rejection.

    Stale receipts are recoverable by default: the model is told which page to
    re-read with describe_page and to retry only the failed step, while
    Recovery bounds the number of correction rounds and pauses on
    recovery_limit. Pass decision=True only when a page or selection changed
    while a user confirmation was pending (AgentSession.recheck): the approved
    operation is refused and the turn stops for the user to decide again.
    """
    return Rejected("stale_target", reason=reason, field=field, executed=False,
                    next_action=action, requires_user=decision)


def remember(store, key, value, limit=256):
    store[key] = value
    store.move_to_end(key)
    while len(store) > limit:
        store.popitem(last=False)


class TaskMemory:
    def __init__(self):
        self.versions = OrderedDict()
        self.plots = OrderedDict()
        self.writes = OrderedDict()
        self.uncertain = False

    def clear(self):
        self.versions.clear()
        self.plots.clear()
        self.writes.clear()
        self.uncertain = False

    def check_revision(self, old, current, *, pending_confirmation=False):
        """Compare two page revisions.

        Outside a pending confirmation a changed input is a recoverable stale
        receipt: next_action directs the model to re-read the same page with
        describe_page and retry only the failed step (Recovery bounds retries).
        While a confirmation is pending the same change stops the turn and
        requires the user to decide again.
        """
        if old == current:
            return
        before = self.versions.get(old)
        after = self.versions.get(current)
        if before and after and before["target"] == after["target"]:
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
                if before[key] != after[key]:
                    if pending_confirmation:
                        raise stale(key + "_changed", pending_action, decision=True)
                    raise stale(key + "_changed", recoverable_actions[key], decision=False)
        raise stale("unverified_target", "无法验证原目标，请用 describe_page 核对原页，勿套用旧位置。",
                    decision=bool(pending_confirmation))

    def save_plot(self, image_id, revision, panels):
        if panels:
            remember(self.plots, fingerprint(image_id), (revision, panels, None), 64)

    def completed(self, key, name, args, result, destination=None):
        # Retain only the IDs needed to verify a continuation, never the arguments.
        pid = result.get("result_page_id") or result.get("page_id") or args["page_id"]
        stamp = None
        if destination:
            info = destination.stat()
            stamp = (info.st_size, info.st_mtime_ns)
        removed = name == "manage_view" and args.get("action") == "delete_page"
        remember(self.writes, key, (name, args["source_id"], pid, result.get("filename"), stamp, removed), 512)

    def verify(self, manager, directory):
        if self.uncertain:
            raise Rejected("write_unknown")
        verified = []
        for name, sid, pid, filename, stamp, removed in self.writes.values():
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
