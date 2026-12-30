"""窗口级冲突协调：判定并行会话同时操作时的处理方式（不依赖 Qt）。

本模块只做纯逻辑判定，不执行操作、不弹窗、不写文件。调用方需要：

- 会话打开/关闭时调用 `register_session` / `release_session`；
- 任务开始/结束时调用 `note_task_start` / `note_task_end`；
- 页面显示状态被用户或其他会话改变时调用 `note_display_state`；
- 每次会改变画面、共享设置、插件工程、试用版本或导出文件前调用 `decide`。

`decide` 返回的 `Decision` 给出处理方式、机器可读的规则名、白话说明和给模型
的下一步指令。本模块不撤销已放行的操作，调用方按 `action` 执行对应处理。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

from .target import target_label

EFFECT_READ = "read"
EFFECT_DISPLAY = "display"
EFFECT_DATA = "data"
EFFECT_CREATE = "create"
EFFECT_VIEW = "view"
EFFECT_EXPORT = "export"
EFFECT_PLUGIN_PROJECT = "plugin_project"
EFFECT_PLUGIN_TRIAL = "plugin_trial"
EFFECTS = (
    EFFECT_READ, EFFECT_DISPLAY, EFFECT_DATA, EFFECT_CREATE, EFFECT_VIEW,
    EFFECT_EXPORT, EFFECT_PLUGIN_PROJECT, EFFECT_PLUGIN_TRIAL,
)

ACTION_ALLOW = "allow"
ACTION_FORK = "fork"
ACTION_PAUSE_ASK = "pause_ask"
ACTION_RENAME = "rename"
ACTION_ASK = "ask"
ACTION_FORK_DRAFT = "fork_draft"
ACTIONS = (ACTION_ALLOW, ACTION_FORK, ACTION_PAUSE_ASK, ACTION_RENAME, ACTION_ASK, ACTION_FORK_DRAFT)

REASON_READ_SHARED = "read_shared"
REASON_CREATE_INDEPENDENT = "create_independent"
REASON_VIEW_OK = "view_ok"
REASON_DISPLAY_OK = "display_ok"
REASON_DISPLAY_SAME_VALUE = "display_same_value"
REASON_DISPLAY_OTHER_SESSION = "display_other_session"
REASON_DISPLAY_CHANGED_SINCE_SEEN = "display_changed_since_seen"
REASON_DATA_OK = "data_no_conflict"
REASON_DATA_SAME_PARAMS = "data_same_params"
REASON_DATA_DIFFERENT_PARAMS = "data_different_params"
REASON_PLUGIN_PROJECT_OK = "plugin_project_ok"
REASON_PLUGIN_PROJECT_CONFLICT = "plugin_project_conflict"
REASON_PLUGIN_TRIAL_OK = "plugin_trial_ok"
REASON_PLUGIN_TRIAL_CONFLICT = "plugin_trial_conflict"
REASON_EXPORT_OK = "export_ok"
REASON_EXPORT_AUTO_RENAMED = "export_auto_renamed"
REASON_EXPORT_NAME_TAKEN = "export_name_taken"
REASON_TASK_STOPPED = "task_stopped"
REASON_SESSION_CLOSED = "session_closed"


@dataclass(frozen=True)
class Operation:
    """一次待判定的操作。`payload` 可为配色、去噪参数、导出名等比较值。"""

    session_id: str
    task_id: str
    effect: str
    batch_id: str = ""
    source_id: str = ""
    page_id: str = ""
    shared_key: str = ""
    payload: object = None
    display_digest: str = ""
    auto_name: bool = False
    page_label: str = ""
    other_trial: bool = False
    connection_id: str = ""
    peer_connections: frozenset = frozenset()

    def __post_init__(self):
        if self.effect not in EFFECTS:
            raise ValueError("Unknown operation effect: " + str(self.effect))


@dataclass(frozen=True)
class Decision:
    """冲突判定结果。`reason` 为规则名，`message` 为白话说明。"""

    action: str
    reason: str
    message: str = ""
    next_action: str = ""
    new_name: str = ""

    def __post_init__(self):
        if self.action not in ACTIONS:
            raise ValueError("Unknown decision action: " + str(self.action))


def _canonical(value):
    """把 payload 归一成可比较的不可变值；字典键顺序与集合顺序不影响结果。"""
    if value is None:
        return ("none",)
    if isinstance(value, bool):
        return ("bool", value)
    if isinstance(value, (int, float, str)):
        return ("val", type(value).__name__, value)
    if isinstance(value, dict):
        items = sorted((str(key), _canonical(item)) for key, item in value.items())
        return ("dict", tuple(items))
    if isinstance(value, (list, tuple)):
        return ("list", tuple(_canonical(item) for item in value))
    if isinstance(value, (set, frozenset)):
        items = sorted(repr(_canonical(item)) for item in value)
        return ("set", tuple(items))
    return ("other", repr(value))


def _norm_path(path):
    text = str(path or "")
    if not text:
        return ""
    try:
        return os.path.normcase(os.path.normpath(text))
    except Exception:
        return text


def _binding_values(binding):
    if binding is None:
        return "", "", "", ""
    if isinstance(binding, dict):
        return (str(binding.get("source_id") or ""), str(binding.get("page_id") or ""),
                str(binding.get("sample_alias") or ""), str(binding.get("page_title") or ""))
    return (str(getattr(binding, "source_id", "") or ""), str(getattr(binding, "page_id", "") or ""),
            str(getattr(binding, "sample_alias", "") or ""), str(getattr(binding, "page_title", "") or ""))


@dataclass
class _TaskState:
    session_id: str
    task_id: str
    source_id: str = ""
    page_id: str = ""
    page_label: str = ""
    display_seen: dict = field(default_factory=dict)      # page_id -> digest
    display_writes: dict = field(default_factory=dict)    # page_id -> canonical payload
    data_claims: dict = field(default_factory=dict)       # shared_key -> canonical payload
    project_claims: dict = field(default_factory=dict)    # plugin key -> (connection id, token)
    trial_claims: dict = field(default_factory=dict)
    exports: dict = field(default_factory=dict)           # requested normalized path -> Decision

    @property
    def key(self):
        return (self.session_id, self.task_id)


@dataclass
class _ProjectReservation:
    claims: dict
    key: str
    previous: object
    current: object

    @classmethod
    def acquire(cls, claims, key, connection_id, reservations):
        previous = claims.get(key)
        claims[key] = (connection_id, object())
        if reservations is not None:
            reservations.append(cls(claims, key, previous, claims[key]))

    def rollback(self):
        # 嵌套回调可能已在相同任务成功写入，不能释放后来的占用。
        if self.claims.get(self.key) is self.current:
            if self.previous is None:
                self.claims.pop(self.key, None)
            else:
                self.claims[self.key] = self.previous


class ConflictCoordinator:
    """一个窗口共享的冲突判定器（纯逻辑，无界面与线程语义）。"""

    def __init__(self, *, path_exists=None):
        self._path_exists = path_exists if callable(path_exists) else os.path.exists
        self._sessions = set()
        self._closed_sessions = set()
        self._tasks = {}              # (session_id, task_id) -> _TaskState
        self._session_tasks = {}      # session_id -> {task_key}
        self._ended_tasks = set()     # 明确结束过的 (session_id, task_id)
        self._page_display = {}       # page_id -> (digest, by)
        self._page_labels = {}        # page_id -> 展示名
        self._export_claims = {}      # normalized path -> task_key

    # ------------------------------------------------------------ 会话与任务

    def register_session(self, session_id):
        sid = str(session_id or "")
        if not sid:
            return False
        self._closed_sessions.discard(sid)
        self._sessions.add(sid)
        return True

    def release_session(self, session_id):
        """释放一个会话及其全部运行中任务的占用；之后不再算作冲突方。"""
        sid = str(session_id or "")
        if not sid:
            return False
        released = False
        if sid in self._sessions:
            self._sessions.discard(sid)
            released = True
        self._closed_sessions.add(sid)
        keys = set(self._session_tasks.pop(sid, ()) or ())
        for key in list(self._tasks):
            if key[0] == sid:
                keys.add(key)
        for key in keys:
            if self._drop_task(key, mark_ended=True):
                released = True
        for norm, owner in list(self._export_claims.items()):
            if owner[0] == sid:
                self._export_claims.pop(norm, None)
                released = True
        return released

    def note_task_start(self, session_id, task_id, binding):
        """登记一个运行中的任务及它绑定的目标页面。`binding` 可为 TaskBinding。"""
        sid = str(session_id or "")
        tid = str(task_id or "")
        if not sid:
            return False
        if sid not in self._sessions:
            self._sessions.add(sid)
            self._closed_sessions.discard(sid)
        key = (sid, tid)
        self._drop_task(key, mark_ended=False)
        self._ended_tasks.discard(key)
        source_id, page_id, sample_alias, page_title = _binding_values(binding)
        label = ""
        if sample_alias or page_title:
            label = target_label(sample_alias, page_title)
        if page_id:
            if label:
                self._page_labels[page_id] = label
            elif page_id in self._page_labels:
                label = self._page_labels[page_id]
        task = _TaskState(session_id=sid, task_id=tid, source_id=source_id,
                          page_id=page_id, page_label=label)
        if page_id and page_id in self._page_display:
            digest = self._page_display[page_id][0]
            if digest:
                task.display_seen[page_id] = digest
        self._tasks[key] = task
        self._session_tasks.setdefault(sid, set()).add(key)
        return True

    def ensure_task(self, session_id, task_id, binding):
        """确保任务已登记但不清除已有写入记录与占用。"""
        sid = str(session_id or "")
        tid = str(task_id or "")
        if not sid:
            return False
        key = (sid, tid)
        existing = self._tasks.get(key)
        if existing is not None:
            source_id, page_id, sample_alias, page_title = _binding_values(binding)
            if source_id and not existing.source_id:
                existing.source_id = source_id
            if page_id and not existing.page_id:
                existing.page_id = page_id
            if page_id and (sample_alias or page_title):
                label = target_label(sample_alias, page_title)
                self._page_labels[page_id] = label
                if not existing.page_label:
                    existing.page_label = label
            return True
        return self.note_task_start(session_id, task_id, binding)

    def note_task_end(self, session_id, task_id):
        """任务结束/停止：释放它的绑定、写入记录与占用。"""
        key = (str(session_id or ""), str(task_id or ""))
        return self._drop_task(key, mark_ended=True)

    def _drop_task(self, key, *, mark_ended):
        task = self._tasks.pop(key, None)
        if task is None:
            if mark_ended and key[0]:
                self._ended_tasks.add(key)
            return False
        keys = self._session_tasks.get(task.session_id)
        if keys:
            keys.discard(key)
            if not keys:
                self._session_tasks.pop(task.session_id, None)
        for norm, owner in list(self._export_claims.items()):
            if owner == key:
                self._export_claims.pop(norm, None)
        if mark_ended:
            self._ended_tasks.add(key)
        return True

    def _session_has_running_task(self, session_id):
        sid = str(session_id or "")
        return any(task.session_id == sid for task in self._tasks.values())

    # ------------------------------------------------------------ 页面显示状态

    def note_display_state(self, page_id, digest, by):
        """记录页面显示状态摘要；`by` 为会话 id 或 "user"。"""
        pid = str(page_id or "")
        if not pid:
            return False
        self._page_display[pid] = (str(digest or ""), str(by or ""))
        return True

    # ------------------------------------------------------------ 判定入口

    def _inactive(self, op):
        sid, tid = op.session_id, op.task_id
        if sid in self._closed_sessions and sid not in self._sessions:
            return Decision(
                ACTION_ASK, REASON_SESSION_CLOSED,
                "这个对话已经关闭，这次操作不会执行。",
                "停止这次操作，不改动任何内容。",
            )
        if (sid, tid) in self._ended_tasks:
            return Decision(
                ACTION_ASK, REASON_TASK_STOPPED,
                "这项任务已经停止，不能再改动画面、数据或文件。需要继续的话请重新发起。",
                "停止这次操作，不要改动任何内容；如用户需要，请用户重新发起任务。",
            )
        return None

    def decide(self, op, *, reservations=None):
        if not isinstance(op, Operation):
            raise TypeError("decide expects an Operation")
        inactive = self._inactive(op)
        if inactive is not None:
            return inactive
        sid, tid = op.session_id, op.task_id
        task = self._tasks.get((sid, tid))
        if task is None:
            if sid not in self._sessions:
                self._sessions.add(sid)
            task = _TaskState(session_id=sid, task_id=tid)
            self._tasks[(sid, tid)] = task
            self._session_tasks.setdefault(sid, set()).add((sid, tid))
        effect = op.effect
        if effect == EFFECT_READ:
            return self._decide_read(op, task)
        if effect == EFFECT_CREATE:
            return self._decide_create(op, task)
        if effect == EFFECT_VIEW:
            return self._decide_view(op, task)
        if effect == EFFECT_DISPLAY:
            return self._decide_display(op, task)
        if effect == EFFECT_DATA:
            return self._decide_data(op, task)
        if effect == EFFECT_PLUGIN_PROJECT:
            return self._decide_plugin_project(op, task, reservations)
        if effect == EFFECT_PLUGIN_TRIAL:
            return self._decide_plugin_trial(op, task, reservations)
        if effect == EFFECT_EXPORT:
            return self._decide_export(op, task)
        raise ValueError("Unknown operation effect: " + str(effect))

    # ------------------------------------------------------------ 读取与独立计算

    def _decide_read(self, op, task):
        self._note_seen_if_first(op, task)
        label = self._label(op, task)
        return Decision(
            ACTION_ALLOW, REASON_READ_SHARED,
            "可以同时读取「" + label + "」，结果会分别登记，不改动主画面。",
            "继续读取或计算，只把结果登记在原数据下；不要切换主画面正在看的图。",
        )

    def _decide_create(self, op, task):
        return Decision(
            ACTION_ALLOW, REASON_CREATE_INDEPENDENT,
            "可以创建独立结果，不会与另一项任务冲突。",
            "继续创建结果并按登记方式保存；不要切换主画面正在看的图。",
        )

    def _decide_view(self, op, task):
        self._note_seen_if_first(op, task)
        return Decision(ACTION_ALLOW, REASON_VIEW_OK, "可以查看这个结果。", "")

    def _note_seen_if_first(self, op, task):
        pid = str(op.page_id or "")
        if not pid or pid in task.display_seen:
            return
        digest, _by = self._current_digest(op)
        if digest:
            task.display_seen[pid] = digest

    # ------------------------------------------------------------ 显示改变（配色）

    def _decide_display(self, op, task):
        pid = str(op.page_id or "")
        label = self._label(op, task)
        payload = _canonical(op.payload)
        if not pid:
            return Decision(ACTION_ALLOW, REASON_DISPLAY_OK,
                            "可以在「" + label + "」上应用这次显示调整。", "继续应用并记录结果。")
        current, by = self._current_digest(op)
        last = task.display_seen.get(pid)
        if last is None and current:
            task.display_seen[pid] = current
            last = current
        changed = False
        if last is not None and current and current != last:
            if by == op.session_id:
                task.display_seen[pid] = current
            elif by and by != "user" and not self._session_has_running_task(by):
                # 修改者已经不再运行，不算当前冲突方；按最新状态继续。
                task.display_seen[pid] = current
            else:
                changed = True
        if changed:
            return Decision(
                ACTION_FORK, REASON_DISPLAY_CHANGED_SINCE_SEEN,
                "「" + label + "」在你上次查看后有了变化。为保留这次修改，会在独立页面上应用新的显示效果，原页面保持不变。",
                "改为在从原页面修改前状态复制出的独立页面上应用这次修改，原页面保持不变；后续选区和参数只在新页面使用，不串用。",
            )
        other_writes = []
        other_uses_page = False
        for other in self._tasks.values():
            if other.session_id == op.session_id:
                continue
            wrote = pid in other.display_writes
            bound = self._task_on_page(other, op.source_id, pid)
            if wrote:
                other_writes.append(other.display_writes[pid])
            if wrote or bound:
                other_uses_page = True
        if other_uses_page:
            if other_writes and all(value == payload for value in other_writes):
                self._record_display_write(task, pid, current, payload)
                return Decision(
                    ACTION_ALLOW, REASON_DISPLAY_SAME_VALUE,
                    "另一个会话要改成的显示效果相同，可以直接应用。",
                    "继续应用这次显示调整。",
                )
            return Decision(
                ACTION_FORK, REASON_DISPLAY_OTHER_SESSION,
                "另一个会话也在处理「" + label + "」。为分别保留两种效果，这次会以修改前的状态生成独立页面，原页面保持不变。",
                "改为在从原页面修改前状态复制出的独立页面上应用这次修改，原页面保持不变；后续选区和参数只在新页面使用，不串用。",
            )
        self._record_display_write(task, pid, current, payload)
        return Decision(
            ACTION_ALLOW, REASON_DISPLAY_OK,
            "可以在「" + label + "」上应用这次显示调整。",
            "继续应用并记录结果；保持其他页面不变。",
        )

    def _record_display_write(self, task, page_id, current, payload):
        task.display_writes[page_id] = payload
        if current:
            task.display_seen[page_id] = current

    # ------------------------------------------------------------ 共享数据设置（去噪）

    def _decide_data(self, op, task):
        key = self._resource_key(op)
        payload = _canonical(op.payload)
        if not key:
            return Decision(ACTION_ALLOW, REASON_DATA_OK,
                            "可以应用这组设置。", "继续应用并记录结果。")
        others = []
        for other in self._tasks.values():
            if other.session_id == op.session_id:
                continue
            if key in other.data_claims:
                others.append(other.data_claims[key])
        if any(value != payload for value in others):
            return Decision(
                ACTION_PAUSE_ASK, REASON_DATA_DIFFERENT_PARAMS,
                "另一个会话也在处理同一份数据，而且用的设置不一样。为了不悄悄改掉对方的结果，这一步先暂停。你想用哪一组设置？",
                "只暂停这一步，向用户说明另一项任务正在对同一份数据使用不同设置，问用户选择哪一组；未得到答复前不要改动这份数据，其他不冲突的步骤可以继续。",
            )
        task.data_claims[key] = payload
        if others:
            return Decision(ACTION_ALLOW, REASON_DATA_SAME_PARAMS,
                            "另一个会话用的是同一组设置，可以一起继续。",
                            "继续应用这组设置。")
        return Decision(ACTION_ALLOW, REASON_DATA_OK,
                        "可以应用这组设置。", "继续应用并记录结果。")

    # ------------------------------------------------------------ 插件工程与试用

    def probe_project(self, op):
        """只读探测。轮询等待状态时不登记任务，不持有工程或试用占用。"""
        inactive = self._inactive(op)
        if inactive is not None:
            return inactive
        if op.effect == EFFECT_PLUGIN_PROJECT:
            return self._decide_plugin_project(op, None)
        if op.effect == EFFECT_PLUGIN_TRIAL:
            return self._decide_plugin_trial(op, None)
        raise ValueError("Expected a plugin project or trial operation")

    def _decide_plugin_project(self, op, task, reservations=None):
        key = self._resource_key(op)
        if key:
            if self._other_project_claim(op, key):
                return Decision(
                    ACTION_FORK_DRAFT, REASON_PLUGIN_PROJECT_CONFLICT,
                    "另一个会话也正在处理这个插件。为保留双方的修改，这次会另存一份独立草稿，不覆盖对方的内容。",
                    "把这次修改保存为独立草稿，不要改动原工程或对方正在使用的版本。",
                )
            if task is not None:
                _ProjectReservation.acquire(task.project_claims, key, op.connection_id, reservations)
        return Decision(ACTION_ALLOW, REASON_PLUGIN_PROJECT_OK,
                        "可以修改这个插件的工程。", "继续修改工程。")

    def _decide_plugin_trial(self, op, task, reservations=None):
        key = self._resource_key(op)
        if key:
            if self._other_project_claim(op, key):
                return Decision(
                    ACTION_ASK, REASON_PLUGIN_TRIAL_CONFLICT,
                    "另一个会话正在编辑或试用这个插件。切换当前窗口的运行版本需要你确认。",
                    "请确认是否切换试用版本。取消会保留当前正在使用的版本。",
                )
            if task is not None:
                _ProjectReservation.acquire(task.trial_claims, key, op.connection_id, reservations)
        return Decision(ACTION_ALLOW, REASON_PLUGIN_TRIAL_OK,
                        "可以试用这个插件。", "继续试用，结束后按约定恢复。")

    def _other_project_claim(self, op, key):
        # 窗口内的试用可以在创建它的任务结束后继续存在。
        if op.other_trial:
            return True
        for other in tuple(self._tasks.values()):
            for claims in (other.project_claims, other.trial_claims):
                if key in claims and (other.session_id != op.session_id or claims[key][0] in op.peer_connections):
                    return True
        return False

    # ------------------------------------------------------------ 导出

    def _decide_export(self, op, task):
        raw = self._export_path(op)
        if not raw:
            return Decision(ACTION_ALLOW, REASON_EXPORT_OK,
                            "可以继续导出。", "继续保存，完成后把保存路径告诉用户。")
        requested = _norm_path(raw)
        cached = task.exports.get(requested)
        if cached is not None:
            return cached
        taken = requested in self._export_claims or self._exists(raw)
        if not taken:
            decision = Decision(
                ACTION_ALLOW, REASON_EXPORT_OK,
                "将保存到「" + raw + "」。",
                "继续保存到该路径，完成后把保存路径告诉用户。",
            )
            self._export_claims[requested] = task.key
            task.exports[requested] = decision
            return decision
        if op.auto_name:
            root, ext = os.path.splitext(raw)
            for index in range(2, 100000):
                candidate = root + " (" + str(index) + ")" + ext
                candidate_norm = _norm_path(candidate)
                if candidate_norm in self._export_claims:
                    continue
                if self._exists(candidate):
                    continue
                decision = Decision(
                    ACTION_RENAME, REASON_EXPORT_AUTO_RENAMED,
                    "「" + raw + "」已经存在，或正在被另一个任务导出，不能覆盖。这次会自动另存为「" + candidate + "」。",
                    "使用新文件名「" + candidate + "」保存，不要覆盖原文件；完成后把保存路径告诉用户。",
                    new_name=candidate,
                )
                self._export_claims[candidate_norm] = task.key
                task.exports[requested] = decision
                return decision
        return Decision(
            ACTION_ASK, REASON_EXPORT_NAME_TAKEN,
            "「" + raw + "」已经存在，或正在被另一个任务导出，不能覆盖。请换一个文件名。",
            "先暂停这次导出，向用户说明目标文件名已被占用，请用户指定另一个文件名；不要覆盖已有文件。",
        )

    def _export_path(self, op):
        if op.shared_key:
            return str(op.shared_key)
        payload = op.payload
        if isinstance(payload, str):
            return payload
        if isinstance(payload, dict):
            for name in ("path", "target_path", "output_path", "name", "filename"):
                value = payload.get(name)
                if isinstance(value, str) and value.strip():
                    return value
        return ""

    def _exists(self, path):
        try:
            return bool(self._path_exists(path))
        except Exception:
            # 无法确认时按已存在处理，绝不覆盖。
            return True

    # ------------------------------------------------------------ 辅助

    def _current_digest(self, op):
        pid = str(op.page_id or "")
        if pid and pid in self._page_display:
            digest, by = self._page_display[pid]
            if digest:
                return digest, by
        return str(op.display_digest or ""), ""

    def _task_on_page(self, task, source_id, page_id):
        if not page_id or task.page_id != page_id:
            return False
        if source_id and task.source_id and source_id != task.source_id:
            return False
        return True

    def _label(self, op, task):
        given = str(op.page_label or "").strip()
        if given:
            return given
        pid = str(op.page_id or "")
        if pid and pid in self._page_labels:
            return self._page_labels[pid]
        if task is not None and task.page_label and (not pid or task.page_id == pid):
            return task.page_label
        return "当前页面"

    def _resource_key(self, op):
        if op.shared_key:
            return str(op.shared_key)
        payload = op.payload
        if isinstance(payload, dict):
            for name in ("plugin_id", "id", "key"):
                value = payload.get(name)
                if isinstance(value, str) and value.strip():
                    return value
        return ""


__all__ = [
    "Operation", "Decision", "ConflictCoordinator",
    "EFFECT_READ", "EFFECT_DISPLAY", "EFFECT_DATA", "EFFECT_CREATE", "EFFECT_VIEW",
    "EFFECT_EXPORT", "EFFECT_PLUGIN_PROJECT", "EFFECT_PLUGIN_TRIAL", "EFFECTS",
    "ACTION_ALLOW", "ACTION_FORK", "ACTION_PAUSE_ASK", "ACTION_RENAME", "ACTION_ASK",
    "ACTION_FORK_DRAFT", "ACTIONS",
]
