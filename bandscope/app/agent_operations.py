"""Window-scoped, GUI-thread entry for local and MCP analysis calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import time
import weakref
from collections import OrderedDict
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from bandscope.agent import policy
from bandscope.agent.grants import REAL, SEND, checked, default_scopes, missing_scopes
from bandscope.agent.intent import (
    BLANK_VIEW_MESSAGE, BLANK_VIEW_NEXT_ACTION, blank_view_request, cancelled_step_for_tool, has_consent,
)
from bandscope.agent.recovery import fingerprint, operation_key
from bandscope.agent.runs import RunLog, StepRecord, status_of
from bandscope.agent.tasks import TaskRegistry
from bandscope.agent.tools import (
    TOOLS, TARGET, LIBRARY_TOOLS, Rejected, catalog_digest, failure, invalid, is_write, required_scopes,
    toolset,
)
from bandscope.app.agent_conflicts import (
    EFFECT_DATA, EFFECT_DISPLAY, EFFECT_EXPORT, EFFECT_PLUGIN_PROJECT, EFFECT_PLUGIN_TRIAL, Operation,
)
from bandscope.app.agent_memory import TaskMemory, remember, stale
from bandscope.app.agent_target import (
    MISMATCH_NEXT, NO_TARGET_MESSAGE, NO_TARGET_NEXT,
    current_display, invalid_reason, lost_notice, mismatch_message, page_title, target_label,
)
from bandscope.app.agent_workspace import create_result, manage_view
from bandscope.ui.view_grid import MAX_VIEWS
from bandscope.app.analysis_operations import (
    EdcAnalysisRequest, resolve_target, run_selection_edc, runtime_for,
)
from bandscope.app.plugin_result_pages import (
    CURVES_PAGE_KIND,
    MAP_PAGE_KIND,
    normalize_curves,
    normalize_map,
)
from bandscope.app.result_export_operations import (
    MapExportRequest,
    Result1DExportRequest,
    display_flip_for_target,
    export_1d_result,
    export_map_result,
)
from bandscope.core.axis_units import axis_label
from bandscope.core.result_1d import CURVE_1D_PAGE_KINDS
from bandscope.processing.edc_operation import AXIS_PAGE_KINDS, EdcOperationError


MODES = policy.LEVELS

#: Tool families whose executors live in registered host handlers.
HANDLER_TOOLS = frozenset({
    "query_plugin_api", "list_projects", "find_project", "read_project_file",
    "write_project_file", "delete_project_file", "diff_project", "check_project",
    "test_project", "load_project", "reload_project",
    "list_plugin_actions", "describe_plugin_action", "run_plugin_action",
    "run_oneshot_code",
})

#: Workspace writes whose page is locked during a confirmation.
_LOCKED_WRITES = frozenset({"manage_view", "create_result", "operate_control"})
#: Tools that operate on one data page and may omit source_id/page_id to use the task binding.
PAGE_TOOLS = frozenset({"describe_page", "observe_plot", "measure", "preview", "commit_result",
                        "manage_view", "create_result", "inspect_controls", "operate_control",
                        "run_selection_edc", "export_1d", "export_map", "run_plugin_action"})
_VIEW_ACTIONS_CHANGING = frozenset({"new", "open", "activate", "switch_source", "zoom", "unzoom"})
#: View actions that may consume a recorded switch consent (close only when it changes focus).
_VIEW_ACTIONS_CONSENT = _VIEW_ACTIONS_CHANGING | {"close"}
_TARGET_INVALID_MISSING_MESSAGE = "处理对象已失效，请在输入框旁选择处理对象，或说“处理当前显示的图”。"
_VIEW_CONFIRM_NEXT = "先向用户说明需要切换到目标页面并征得同意；用户同意后再调用 manage_view，不要自动改变当前画面。"


def result_pages(name, args, result, default_source_id=""):
    """(source_id, page_id) pairs created by one successful tool receipt."""
    if not isinstance(result, dict) or not result.get("ok"):
        return []
    args = args if isinstance(args, dict) else {}
    default_sid = str(default_source_id or result.get("source_id") or args.get("source_id") or "")
    pairs = []

    def add(sid, pid):
        sid, pid = str(sid or ""), str(pid or "")
        if sid and pid and (sid, pid) not in pairs:
            pairs.append((sid, pid))

    if result.get("result_page_id"):
        add(default_sid, result["result_page_id"])
    elif name == "create_result" and result.get("page_id"):
        add(default_sid, result["page_id"])
    elif name == "manage_view" and args.get("action") == "new" and result.get("page_id"):
        add(default_sid, result["page_id"])
    if name == "run_plugin_action":
        nested = result.get("result")
        if isinstance(nested, dict):
            pid = nested.get("page_id")
            if isinstance(pid, str) and pid:
                sid = str(nested.get("source_id") or default_sid)
                add(sid, pid)
        slices = result.get("slices")
        if isinstance(slices, (list, tuple)):
            for item in slices:
                if isinstance(item, dict):
                    pid = item.get("page_id")
                    if isinstance(pid, str) and pid:
                        add(default_sid, pid)
        if not pairs and isinstance(result.get("page_id"), str) and result["page_id"]:
            add(default_sid, result["page_id"])
    return pairs


def _view_target_label(window, source_id, page_id):
    """本次调用要切换到的页面：来源别名、页面标题与合并显示文本。"""
    manager = getattr(window, "source_manager", None)
    alias = ""
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            session = getter(source_id)
        except Exception:
            session = None
        alias = str(getattr(session, "alias", "") or "").strip()
    try:
        title = str(page_title(window, source_id, page_id) or "").strip()
    except Exception:
        title = ""
    return alias, title, target_label(alias, title)


def _digest(value):
    def convert(obj):
        if isinstance(obj, np.ndarray):
            return hashlib.sha256(obj.tobytes()).hexdigest()
        return repr(obj)
    return hashlib.sha256(json.dumps(value, default=convert, sort_keys=True).encode()).hexdigest()[:24]


_STALE_DEFAULT_ACTION = ("目标或输入版本已变化：请先用 describe_page 或 inspect_controls 重新读取当前页面与控件，"
                         "核对变化后只重试该步骤，不要沿用旧 revision 或旧目标。")
_STALE_USER_HINT = "页面或输入已变化，请重新核对当前页面后再继续。"


def _locate_conflict_page_spec(window, source_id, page_id):
    manager = getattr(window, "source_manager", None)
    workspace = getattr(window, "left_workspace", None)
    if workspace is not None:
        try:
            spec = workspace.page_by_id(page_id)
        except Exception:
            spec = None
        if spec is not None:
            owner = None
            getter = getattr(manager, "owner_of", None) if manager is not None else None
            if callable(getter):
                try:
                    owner = getter(page_id)
                except Exception:
                    owner = None
            if owner is None or str(owner) == str(source_id):
                return spec
    session = None
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            session = getter(source_id)
        except Exception:
            session = None
    state = getattr(session, "state", None) or {}
    pages = ((state.get("workspace") or {}).get("pages") or ())
    for spec in pages:
        if str(getattr(spec, "page_id", "")) == str(page_id):
            return spec
    return None


def display_digest(window, source_id, page_id):
    """当前页面显示状态摘要：显示控件变化、手动调色和选区变化都会改变摘要。

    当前页与后台页使用同一形状的摘要，切换页面本身不会造成假的“手动修改”。
    """
    source_id, page_id = str(source_id or ""), str(page_id or "")
    if not source_id or not page_id:
        return ""
    spec = _locate_conflict_page_spec(window, source_id, page_id)
    if spec is None:
        return ""
    display = None
    try:
        display = current_display(window)
    except Exception:
        display = None
    current = bool(display and str(display.get("source_id")) == source_id
                   and str(display.get("page_id")) == page_id)
    params = getattr(spec, "params", None)
    params = params if isinstance(params, dict) else {}
    control = params.get("control_state") if isinstance(params.get("control_state"), dict) else {}
    if current:
        render = None
        try:
            pr = getattr(window, "page_render", None)
            if pr is not None and callable(getattr(pr, "export_state", None)):
                render = pr.export_state()
        except Exception:
            render = None
        image_state = None
        try:
            bar = getattr(window, "timeline_bar", None)
            if bar is not None and callable(getattr(bar, "export_state", None)):
                image_state = bar.export_state()
        except Exception:
            image_state = None
    else:
        render = control.get("render") if isinstance(control.get("render"), dict) else {}
        image_state = control.get("image") if isinstance(control.get("image"), dict) else {}
    render = render if isinstance(render, dict) else {}
    image_state = image_state if isinstance(image_state, dict) else {}

    def number(value):
        try:
            return round(float(value), 9)
        except (TypeError, ValueError):
            return value

    style = render.get("display_style")
    try:
        from bandscope.core.display_style import (
            is_independent, legacy_display_style, resolved_display_style,
        )
        if isinstance(style, dict):
            style = resolved_display_style(style) if is_independent(style) else legacy_display_style(
                style.get("levels", (0, 50, 100)), style.get("opacity_mode", "线性"),
                style.get("colormap_range", (0.0, 1.0)))
    except Exception:
        style = repr(style)
    normalized_style = None
    if isinstance(style, dict):
        opacity = style.get("opacity") if isinstance(style.get("opacity"), dict) else {}
        points = opacity.get("points") if isinstance(opacity.get("points"), (list, tuple)) else ()
        normalized_style = {
            "levels": [number(v) for v in (style.get("levels") or ())],
            "colormap_range": [number(v) for v in (style.get("colormap_range") or ())],
            "opacity_mode": str(style.get("opacity_mode") or ""),
            "opacity_points": [[number(p[0]), number(p[1])] for p in points
                               if isinstance(p, (list, tuple)) and len(p) == 2],
            "opacity_interpolation": str(opacity.get("interpolation") or ""),
        }
    elif style is not None:
        normalized_style = repr(style)

    def interval_snapshot(controller_name, param_key):
        stored = params.get(param_key)
        if not isinstance(stored, dict):
            return None
        data = None
        if current:
            controller = getattr(window, controller_name, None)
            interval = getattr(controller, "interval", None) if controller is not None else None
            as_dict = getattr(interval, "as_dict", None) if interval is not None else None
            if callable(as_dict):
                try:
                    data = as_dict()
                except Exception:
                    data = None
        if not isinstance(data, dict):
            data = stored
        return {"low": number(data.get("low")), "up": number(data.get("up")),
                "locked": bool(data.get("locked", False)),
                "axis_key": str(data.get("axis_key") or "")}

    def selections_snapshot():
        try:
            selections = window.selection_controller.page_selections
            entries = [{"id": e.selection_id, "name": e.name, "selection": repr(e.selection)}
                       for e in selections.entries_for_page(page_id)]
            return {"active": selections.active_id(page_id), "entries": entries}
        except Exception:
            return None

    theme_name = ""
    try:
        from bandscope.ui import theme as _theme
        theme_name = str(_theme.current_theme())
    except Exception:
        pass
    drawing = None
    fn = getattr(window, "_active_drawing_ratio", None)
    if callable(fn):
        try:
            ratio = fn()
            drawing = ratio.as_mapping() if callable(getattr(ratio, "as_mapping", None)) else ratio
        except Exception:
            drawing = None
    state = {
        "page_kind": str(getattr(spec, "page_kind", "") or ""),
        "data_scope_id": getattr(spec, "data_scope_id", None),
        "params": {k: v for k, v in params.items() if k not in ("control_state", "camera")},
        "camera": params.get("camera"),
        "colormap": render.get("combo_cmap"),
        "style": normalized_style,
        "image": {key: image_state.get(key)
                  for key in ("switch_axes", "switch_flip", "rotation_angle")},
        "rotation": number(getattr(window, "rotation_angle", 0.0)),
        "time_interval": interval_snapshot("time_interval_controller", "time_interval"),
        "axis_interval": interval_snapshot("axis_interval_controller", "axis_interval"),
        "selections": selections_snapshot(),
        "theme": theme_name,
        "drawing_ratio": drawing,
    }
    try:
        return _digest(state)
    except Exception:
        return hashlib.sha256(repr(state).encode("utf-8")).hexdigest()[:24]


def _conflict_page_label(window, source_id, page_id, binding=None):
    if binding is not None and binding.matches(source_id, page_id):
        return binding.label()
    alias = ""
    manager = getattr(window, "source_manager", None)
    getter = getattr(manager, "get", None) if manager is not None else None
    if callable(getter):
        try:
            source = getter(source_id)
            alias = str(getattr(source, "alias", "") or "").strip()
        except Exception:
            alias = ""
    try:
        title = page_title(window, source_id, page_id)
    except Exception:
        title = ""
    return target_label(alias, title)


def _conflict_data_scope(window, source_id, page_id, binding=None):
    if binding is not None and binding.matches(source_id, page_id) \
            and binding.data_scope_id is not None:
        return str(binding.data_scope_id)
    spec = _locate_conflict_page_spec(window, source_id, page_id)
    scope = getattr(spec, "data_scope_id", None) if spec is not None else None
    if scope is None and spec is not None:
        params = getattr(spec, "params", None)
        if isinstance(params, dict):
            scope = params.get("data_scope_id")
    return str(scope) if scope not in (None, "") else "full"


def _rejected_receipt(exc):
    """Render a raised Rejected receipt; every stale_target receipt stays consistent."""
    if exc.code != "stale_target":
        return exc.receipt()
    details = dict(exc.details)
    details.setdefault("reason", "target_changed")
    details.setdefault("field", "revision")
    details.setdefault("executed", False)
    details.setdefault("requires_user", False)
    details.setdefault("next_action", _STALE_DEFAULT_ACTION)
    details.setdefault("hint", _STALE_USER_HINT)
    return failure("stale_target", **details)


def _axis(core, key):
    values = np.asarray(core.coords.get(key, ()), dtype=float).ravel()
    finite = values[np.isfinite(values)]
    assignment = getattr(core, "axis_assignment", None)
    scan = key == "delay" and assignment is not None and assignment.has_scan and not assignment.is_time
    label = axis_label(key, core.coord_sources.get(key), core.coord_units.get(key),
                       name="Scan" if scan else None, use_time_default=not scan)
    return {"label": label, "count": int(values.size), "source": core.coord_sources.get(key),
            "unit": core.coord_units.get(key), "descending": bool(values.size and values[0] > values[-1]),
            "range": [float(finite.min()), float(finite.max())] if finite.size else None}


def _plugin_result_axes(spec):
    """插件结果页自己声明的轴：坐标、单位与物理量都来自冻结快照。

    这类页面不重算、不读当前数据；描述它们时借用活动数据源的 X/Y/E 会把
    坐标和单位说错，因此单独给出 honest 的两条轴。
    """
    kind = str(getattr(spec, "page_kind", "") or "")
    params = dict(getattr(spec, "params", None) or {})
    if kind == CURVES_PAGE_KIND:
        snapshot = normalize_curves(params)
        if snapshot is None:
            return None
        x = np.asarray(snapshot["x"], dtype=np.float64)
        values = np.concatenate(
            [np.asarray(item["y_data"], dtype=np.float64) for item in snapshot["series"]]
        )
        finite = values[np.isfinite(values)]
        return {
            "x": {"label": snapshot["xlabel"], "count": int(x.size), "source": "declared",
                  "unit": None, "descending": bool(x.size and x[0] > x[-1]),
                  "range": [float(x.min()), float(x.max())]},
            "y": {"label": snapshot["ylabel"], "count": int(finite.size), "source": "declared",
                  "unit": None, "descending": False,
                  "range": ([float(finite.min()), float(finite.max())]
                            if finite.size else None)},
        }
    if kind == MAP_PAGE_KIND:
        snapshot = normalize_map(params)
        if snapshot is None:
            return None
        x = np.asarray(snapshot["x"], dtype=np.float64)
        y = np.asarray(snapshot["y"], dtype=np.float64)
        data = np.asarray(snapshot["data"], dtype=np.float64)
        finite = data[np.isfinite(data)]
        return {
            "X": {"label": snapshot["xlabel"], "count": int(x.size), "source": "declared",
                  "unit": snapshot["x_unit"] or None, "descending": bool(x[0] > x[-1]),
                  "range": [float(x.min()), float(x.max())]},
            "Y": {"label": snapshot["ylabel"], "count": int(y.size), "source": "declared",
                  "unit": snapshot["y_unit"] or None, "descending": bool(y[0] > y[-1]),
                  "range": [float(y.min()), float(y.max())]},
            "value": {"label": snapshot["value_label"], "count": int(finite.size),
                      "source": "declared", "unit": snapshot["value_unit"] or None,
                      "descending": False,
                      "range": ([float(finite.min()), float(finite.max())]
                                if finite.size else None)},
        }
    return None


def _artifacts(name, args, receipt):
    """What a step produced: opaque page, file, image and measurement references."""
    items = []
    if receipt.get("result_page_id"):
        items.append(("page", str(receipt["result_page_id"])[:128]))
    elif receipt.get("page_id") and (name == "create_result" or
                                     (name == "manage_view" and args.get("action") == "new")):
        items.append(("page", str(receipt["page_id"])[:128]))
    for page in receipt.get("new_page_ids") or ():
        items.append(("page_unverified", str(page)[:128]))
    if receipt.get("filename"):
        items.append(("file", str(receipt["filename"])[:128]))
    if receipt.get("image_id"):
        items.append(("image", str(receipt["image_id"])[:128]))
    if receipt.get("result_id"):
        items.append(("measurement", str(receipt["result_id"])[:128]))
    return tuple(items)


#: Tools whose heavy phase moves off the UI thread when a controller installs ``defer``.
DEFERRED_TOOLS = frozenset({
    "test_project", "run_plugin_action", "run_oneshot_code", "measure", "export_1d", "export_map",
})

#: Default timeout (seconds) per deferred background phase; None = enforced by the tool itself.
DEFERRED_TIMEOUTS = {
    "test_project": None,
    "run_plugin_action": 180.0,
    "run_oneshot_code": 120.0,
    "measure": 180.0,
    "export_1d": 180.0,
    "export_map": 180.0,
}


class DeferredStage:
    """One background phase of a deferred tool call (pure Python, no Qt)."""

    def __init__(self, kind, fn, *, timeout=None, heavy=False, estimate_bytes=0, phase="", on_result=None):
        if not callable(fn):
            raise TypeError("stage function must be callable")
        self.kind = str(kind or "")
        self.fn = fn
        self.timeout = None if timeout is None else float(timeout)
        self.heavy = bool(heavy)
        self.estimate_bytes = max(0, int(estimate_bytes or 0))
        self.phase = str(phase or "")
        self.on_result = on_result if callable(on_result) else None


class DeferredCall:
    """UI-thread continuation of a tool call whose heavy work runs in the background.

    The controller submits ``stage`` to the shared JobRunner (or polls a plugin
    numeric handle described by ``numeric``), calls :meth:`advance` on the UI
    thread when a phase finishes and settles the original call with the final
    receipt returned from :meth:`AgentSession._complete_deferred`.
    """

    def __init__(self, session, name, args, *, started, epoch, trace, stage=None,
                 on_result=None, numeric=None, request_id="", destination=None, write=False,
                 step=None, on_cancel=None, on_timeout=None, cancel_receipt=None,
                 timeout_receipt=None, via_handler=False, via_execute=False):
        self.session = session
        self.name = name
        self.args = args
        self.started = started
        self.epoch = epoch
        self.trace = trace
        self.stage = stage
        self.numeric = numeric
        self._on_result = on_result
        self._on_cancel = on_cancel
        self._on_timeout = on_timeout
        self._cancel_receipt_fn = cancel_receipt
        self._timeout_receipt_fn = timeout_receipt
        self.request_id = request_id
        self.destination = destination
        self.write = bool(write)
        self.step = step
        self.via_handler = bool(via_handler)
        self.via_execute = bool(via_execute)
        self.finished = False
        self.final_receipt = None

    @property
    def is_numeric(self):
        return isinstance(self.numeric, dict)

    def poll_numeric(self):
        """UI thread: (done, state, progress, message, raw_receipt_or_None)."""
        info = self.numeric if isinstance(self.numeric, dict) else None
        if info is None:
            return True, "failed", 0.0, "", failure("operation_failed")
        handle = info.get("handle")
        session = info.get("session")
        status = {}
        if callable(getattr(session, "numeric_task_status", None)):
            try:
                status = session.numeric_task_status(handle) or {}
            except Exception:
                status = {}
        done_flag = getattr(handle, "done", None)
        done = bool(status.get("done")) or bool(callable(done_flag) and done_flag())
        state = str(status.get("status") or getattr(handle, "status", "") or "")
        progress = float(status.get("progress") or getattr(handle, "progress", 0.0) or 0.0)
        message = str(status.get("message") or getattr(handle, "progress_message", "") or "")
        if not done:
            return False, state or "running", progress, message, None
        receipt = getattr(handle, "receipt", None)
        if not isinstance(receipt, dict):
            receipt = failure("operation_failed")
        return True, "done", progress, message, receipt

    def cancel_numeric(self):
        info = self.numeric if isinstance(self.numeric, dict) else None
        if info is None:
            return False
        handle = info.get("handle")
        session = info.get("session")
        canceller = getattr(session, "cancel_numeric_task", None)
        if callable(canceller):
            try:
                plugin_id = info.get("plugin_id") or getattr(handle, "plugin_id", "")
                return bool(canceller(plugin_id, handle))
            except Exception:
                return False
        return False

    def advance(self, outcome, *, error=None, timed_out=False):
        """UI thread: consume one finished background phase.

        Returns ``(next_stage, final_receipt)``: when ``next_stage`` is a
        :class:`DeferredStage` the controller submits it; otherwise the call is
        finished and ``final_receipt`` is final.
        """
        if timed_out:
            return None, self._finish(self.timeout())
        if error is not None:
            return None, self._finish(self.cancel(str(error)))
        try:
            handler = self._on_result
            if self.stage is not None and callable(getattr(self.stage, "on_result", None)):
                handler = self.stage.on_result
            step = handler(outcome) if callable(handler) else outcome
        except Rejected as exc:
            step = _rejected_receipt(exc)
        except EdcOperationError as exc:
            step = failure(exc.code)
        except FileExistsError:
            step = failure("file_exists")
        except OSError:
            step = failure("io_error")
        except Exception:
            step = failure("operation_failed")
        if isinstance(step, DeferredStage):
            self.stage = step
            return step, None
        if not isinstance(step, dict):
            step = failure("operation_failed")
        if "ok" not in step:
            step = dict(step, ok=not step.get("error_code"))
        return None, self._finish(step)

    def _finish(self, receipt):
        receipt = self.session._complete_deferred(self, receipt)
        self.final_receipt = receipt
        self.finished = True
        return receipt

    def _cleanup(self, timed_out=False):
        try:
            if self.is_numeric:
                self.cancel_numeric()
            callback = self._on_timeout if timed_out else self._on_cancel
            if callable(callback):
                callback()
        except Exception:
            pass

    def _raw_cancel_receipt(self, reason):
        if callable(self._cancel_receipt_fn):
            try:
                value = self._cancel_receipt_fn(str(reason or "cancelled"))
                if isinstance(value, dict):
                    return value
            except Exception:
                pass
        details = {"executed": False, "reason": str(reason or "cancelled")}
        if self.request_id:
            details["request_id"] = self.request_id
        return failure("cancelled", **details)

    def _raw_timeout_receipt(self):
        if callable(self._timeout_receipt_fn):
            try:
                value = self._timeout_receipt_fn()
                if isinstance(value, dict):
                    return value
            except Exception:
                pass
        details = {"executed": False}
        if self.request_id:
            details["request_id"] = self.request_id
        return failure("timeout", **details)

    def cancel(self, reason="cancelled"):
        """UI thread: cancel the active phase; returns the raw cancelled receipt."""
        self._cleanup(timed_out=False)
        return self._raw_cancel_receipt(reason)

    def timeout(self):
        """UI thread: abandon the active phase; returns the raw timeout receipt."""
        self._cleanup(timed_out=True)
        return self._raw_timeout_receipt()

    def complete_cancel(self, reason="cancelled"):
        return self._finish(self.cancel(reason))

    def complete_timeout(self):
        return self._finish(self.timeout())

    def finish_receipt(self, receipt):
        """UI thread: finalize with an explicit receipt (normalized like a tool result)."""
        if not isinstance(receipt, dict):
            receipt = failure("operation_failed")
        if "ok" not in receipt:
            receipt = dict(receipt, ok=not receipt.get("error_code"))
        return self._finish(receipt)

    def fail(self, code="operation_failed", message=""):
        details = {"executed": False}
        if self.request_id:
            details["request_id"] = self.request_id
        if message:
            details["reason"] = str(message)[:200]
        return self.finish_receipt(failure(str(code or "operation_failed"), **details))

    def abort(self, reason="cancelled", *, timed_out=False):
        """UI thread: abort without session bookkeeping (stop / close / grant loss)."""
        self._cleanup(timed_out=timed_out)
        receipt = self._raw_timeout_receipt() if timed_out else self._raw_cancel_receipt(reason)
        self.finished = True
        self.final_receipt = receipt
        return receipt


def _plugin_roots(host):
    roots = []
    fn = getattr(host, "_roots", None) if host is not None else None
    if callable(fn):
        try:
            roots = list(fn() or ())
        except Exception:
            roots = []
    return roots


def _sanitize_plugin_payload(host, payload):
    try:
        from bandscope.app import agent_projects
        return agent_projects._sanitize_json(dict(payload), _plugin_roots(host))
    except Exception:
        return dict(payload) if isinstance(payload, dict) else {}


def _finalize_plugin_receipt(host, raw):
    if not isinstance(raw, dict):
        return failure("operation_failed")
    payload = _sanitize_plugin_payload(host, raw)
    if not payload.get("ok") and isinstance(payload.get("code"), str) and "error_code" not in payload:
        payload["error_code"] = payload["code"]
    if "ok" not in payload:
        payload["ok"] = not payload.get("error_code")
    return payload


def _plugin_error_receipt(session, host, code, message, *, action_id="", request_id="", trial=False,
                          details=None):
    raw = None
    factory = getattr(session, "_numeric_error_receipt", None)
    if callable(factory):
        try:
            raw = factory(code, message, action_id=action_id, request_id=request_id,
                          trial=trial, details=details)
        except Exception:
            raw = None
    if not isinstance(raw, dict):
        raw = failure(str(code or "operation_failed"), action_id=str(action_id or ""),
                      request_id=str(request_id or ""), trial=bool(trial), executed=False,
                      message=str(message or code or ""))
    return _finalize_plugin_receipt(host, raw)


class AgentSession:
    """One grant, scoped to explicitly selected sources and one output directory."""

    def __init__(self, window, sources, directory=None, *, mode="auto", confirm=None, approve_image=None,
                 memory=None, show_preview=None, goal="", scopes=None, extra_scopes=()):
        if mode not in policy.LEVELS:
            raise ValueError("Unknown permission level")
        self.window = window
        self.confirm = confirm
        self.approve_image = approve_image
        self.show_preview = show_preview
        self.results = {}
        self._plots = OrderedDict()
        self._outgoing = {}
        self._image_bytes = 0
        self.active = True
        self.history = OrderedDict()
        self.busy = False
        self.copied_curve = None
        self.cancelled = lambda: False
        self.last_user_text = ""
        self.cancelled_steps = ()
        self.blank_view_requested = False
        self.blank_view_consented = False
        self.binding = None
        self.binding_required = False
        self.target_invalid = False
        self.view_switch_consented = False
        self.conflict_gate = None
        self.conflict_auto_name = None
        self.session_foreground = True
        self.local = memory is not None
        self._epoch = 0
        self._fixed_scopes = None if scopes is None else checked(scopes)
        self._extra_scopes = checked(extra_scopes)
        self._depth = 0
        self._confirm_guard = False
        self.policy = mode
        self.mode = mode
        self.work_mode = "analysis"
        self.builtin = None
        self.oneshot = False
        self.plugin_actions = ()
        self.chat_only = False
        self.interaction_tools = True
        self.handlers = {}
        self.policy_log = []
        self.runs = RunLog("run-" + secrets.token_hex(8), goal=goal, catalog=catalog_digest())
        self.tasks = TaskRegistry()
        # Stage 3B wiring installed by TaskController: heaviest tools leave the UI thread.
        self.defer = None
        self.project_host = None
        self.oneshot_runner = None
        self.deferred_task = None
        self.deferred_timeouts = {}
        self.update(sources, directory, mode)
        window.__dict__.setdefault("_analysis_grants", weakref.WeakSet()).add(self)
        if self.local:
            self.memory = memory

    def update(self, sources, directory, mode):
        """Apply a changed grant to the live session; the next call already sees it."""
        self._reset()
        self.sources = frozenset(sources)
        self.directory = Path(directory).resolve(strict=True) if directory else None
        self.policy = mode
        self.mode = mode
        self._note_grant()

    def set_policy(self, level):
        """Change only the confirmation policy; receipts, results, history and queues stay intact."""
        if level not in policy.LEVELS:
            raise ValueError("Unknown permission level")
        before = self.policy
        if level == before:
            return None
        self.policy = level
        self.mode = level
        record = {"kind": "level", "time": time.time(), "before": before, "after": level,
                  "epoch": self._epoch, "affected": [], "outcome": "changed"}
        self.policy_log.append(record)
        if len(self.policy_log) > 512:
            del self.policy_log[:-512]
        return record

    def set_handlers(self, mapping):
        """Register host executors for authoring, plugin-action and one-off tools."""
        if mapping is None:
            self.handlers = {}
            return
        if not isinstance(mapping, dict):
            raise TypeError("handlers must be a mapping")
        self.handlers = {name: handler for name, handler in mapping.items()
                         if isinstance(name, str) and name and callable(handler)}

    def set_context(self, work_mode="analysis", builtin=None, oneshot=False, plugin_actions=(),
                    chat_only=False):
        """Set the tool vocabulary context; toolset() stays the single source of truth."""
        if work_mode not in ("analysis", "authoring"):
            raise ValueError("Unknown work mode")
        if builtin not in (None, "plan", "goal"):
            raise ValueError("Unknown built-in Skill")
        self.work_mode = work_mode
        self.builtin = builtin
        self.oneshot = bool(oneshot)
        if isinstance(plugin_actions, dict):
            values = list(plugin_actions.keys())
        else:
            values = list(plugin_actions or ())
        self.plugin_actions = tuple(sorted({str(value) for value in values
                                            if isinstance(value, str) and value}))
        self.chat_only = bool(chat_only)
        return self

    def lock_to_analysis(self):
        """Narrow a paired MCP session to analysis tools and loaded-plugin actions only."""
        self.work_mode = "analysis"
        self.builtin = None
        self.oneshot = False
        self.interaction_tools = False
        return self

    def op_class(self, name, args):
        return policy.classify(name, args if isinstance(args, dict) else {})

    def decision(self, name, args):
        """(decision, op_class) for one concrete call under the current level."""
        op_class = self.op_class(name, args)
        return policy.decide(self.policy, op_class), op_class

    def _remember_history(self, key, digest, result):
        if not key:
            return
        self.history[key] = (digest, result)
        if isinstance(self.history, OrderedDict):
            self.history.move_to_end(key)
            while len(self.history) > 2048:
                self.history.popitem(last=False)

    def _geometry_compatible(self, old_rev, new_rev):
        if old_rev == new_rev:
            return True
        versions = getattr(self.memory, "versions", None) if hasattr(self, "memory") else None
        if not isinstance(versions, dict):
            return False
        before = versions.get(old_rev)
        after = versions.get(new_rev)
        if not (isinstance(before, dict) and isinstance(after, dict)):
            return False
        if before.get("target") != after.get("target"):
            return False
        return all(before.get(k) == after.get(k) for k in ("instance", "scan", "axes", "page"))

    def confirmation_needed(self, name, args):
        """True when the host must ask the user before running this call."""
        if not isinstance(name, str):
            return False
        decision, _cls = self.decision(name, args)
        return decision == "ask"

    def display_digest(self, source_id=None, page_id=None):
        binding = getattr(self, "binding", None)
        source_id = source_id or (binding.source_id if binding is not None else "")
        page_id = page_id or (binding.page_id if binding is not None else "")
        return display_digest(self.window, source_id, page_id)

    def _conflict_auto(self, name, args, filename=None):
        fn = getattr(self, "conflict_auto_name", None)
        payload = args if filename is None else dict(args, filename=filename)
        if callable(fn):
            try:
                return bool(fn(name, payload))
            except Exception:
                pass
        return True

    def conflict_operations(self, name, args, *, session_id, task_id, batch_id="",
                            destination=None):
        """把一次工具调用分类成冲突协调器的 Operation 列表（只读/独立动作返回空）。"""
        if not isinstance(name, str) or not session_id:
            return []
        args = args if isinstance(args, dict) else {}
        binding = getattr(self, "binding", None)
        source_id = str(args.get("source_id")
                        or (binding.source_id if binding is not None else "") or "")
        page_id = str(args.get("page_id")
                      or (binding.page_id if binding is not None else "") or "")
        label = _conflict_page_label(self.window, source_id, page_id, binding)
        common = dict(session_id=str(session_id), task_id=str(task_id),
                      batch_id=str(batch_id or ""), source_id=source_id, page_id=page_id,
                      page_label=label)
        if name == "operate_control":
            control_id = str(args.get("control_id") or "")
            try:
                from bandscope.app.agent_controls import (
                    canonical_denoise_payload, control_effect, parse,
                )
            except Exception:
                return []
            effect = control_effect(control_id)
            if effect == "data":
                payload = canonical_denoise_payload(args.get("value"))
                key = source_id + "|" + _conflict_data_scope(
                    self.window, source_id, page_id, binding)
                return [Operation(effect=EFFECT_DATA, shared_key=key, payload=payload, **common)]
            if effect != "display":
                return []
            parsed = parse(args.get("value"))
            digest = display_digest(self.window, source_id, page_id)
            payload = {"control_id": control_id, "value": parsed}
            return [Operation(effect=EFFECT_DISPLAY, payload=payload,
                              display_digest=digest, **common)]
        if name in ("export_1d", "export_map"):
            dest = destination if isinstance(destination, Path) else self._destination(args)
            auto = self._conflict_auto(name, args)
            return [Operation(effect=EFFECT_EXPORT, shared_key=str(dest), payload=str(dest),
                              auto_name=auto, **common)]
        if name == "run_oneshot_code":
            directory = getattr(self, "directory", None)
            outputs = args.get("outputs")
            operations = []
            if isinstance(outputs, list) and directory is not None:
                for item in outputs:
                    if not isinstance(item, dict):
                        continue
                    filename = item.get("filename")
                    if not isinstance(filename, str) or not filename.strip():
                        continue
                    try:
                        dest = Path(directory) / filename
                    except Exception:
                        continue
                    auto = self._conflict_auto(name, args, filename=filename)
                    operations.append(Operation(
                        effect=EFFECT_EXPORT, shared_key=str(dest), payload=str(dest),
                        auto_name=auto, **common))
            return operations
        if name in ("write_project_file", "delete_project_file"):
            project_id = str(args.get("project_id") or "")
            return [Operation(effect=EFFECT_PLUGIN_PROJECT, shared_key=project_id,
                              payload={"path": args.get("path")}, **common)]
        if name in ("load_project", "reload_project"):
            project_id = str(args.get("project_id") or "")
            return [Operation(effect=EFFECT_PLUGIN_TRIAL, shared_key=project_id, **common)]
        return []

    def _log_decision(self, name, op_class, decision, approved=None, detail=""):
        entry = {"kind": "decision", "time": time.time(), "tool": str(name or "")[:64],
                 "op_class": str(op_class or "")[:32], "decision": decision, "level": self.policy,
                 "approved": approved, "detail": str(detail or "")[:200]}
        self.policy_log.append(entry)
        if len(self.policy_log) > 512:
            del self.policy_log[:-512]
        return entry

    def _reset(self):
        """Invalidate what the previous grant produced, including its running tasks."""
        self._epoch += 1
        if hasattr(self, "memory"):
            self.memory.clear()
        self.memory = TaskMemory()
        self.history.clear()
        self.results.clear()
        self.copied_curve = None
        self._image_bytes = 0
        self._plots.clear()
        self._outgoing.clear()
        self.tasks.cancel_all()
        self.task_results = {}

    def _note_grant(self):
        granted = default_scopes(self.sources, self.directory, self.approve_image) | self._extra_scopes
        self.scopes = self._fixed_scopes if self._fixed_scopes is not None else granted
        self.runs.grant(self._epoch, sources=sorted(self.sources), has_directory=self.directory is not None,
                        mode=self.policy, scopes=self.scopes)

    def set_scopes(self, scopes):
        """Change the granted authorizations. Each one is checked on its own from now on."""
        fixed = checked(scopes)
        if fixed == self.scopes:
            return
        self._fixed_scopes = fixed
        self._reset()
        self._note_grant()

    def revoke(self, *, end_turn=False):
        self.active = False
        self.results.clear()
        self._epoch += 1
        if not end_turn:
            self.memory.clear()
        self.history.clear()
        self.copied_curve = None
        self._plots.clear()
        self._outgoing.clear()
        self.tasks.cancel_all()
        if not self.runs.ended:
            self.runs.end("turn_ended" if end_turn else "revoked")

    def available(self):
        """Offered tools for this session context, filtered by the current grant."""
        if not self.active:
            return {}
        offered = toolset(self.work_mode, self.builtin, oneshot=self.oneshot,
                           plugin_actions=self.plugin_actions, chat_only=self.chat_only)
        tools = {}
        for k, v in offered.items():
            if not self.interaction_tools and v.interaction:
                continue
            if missing_scopes(self.scopes, v.scopes):
                continue
            if k in ("export_1d", "export_map") and not self.directory:
                continue
            if k == "observe_plot" and not self.approve_image:
                continue
            tools[k] = v
        if self.local and "observe_plot" in tools:
            tool = tools["observe_plot"]
            tools["observe_plot"] = replace(tool, required=(), description=tool.description +
                " source_id, page_id and revision may be omitted to use the active/bound page.")
        return tools

    def _check(self):
        if not self.active or self.cancelled() or (self.busy and self._started != self._epoch):
            raise Rejected("revoked")

    def call(self, name, args):
        """Host entry shared by the built-in assistant and MCP. Every step is recorded."""
        # A request that arrives while a step is running is refused; a flow uses step().
        started, epoch, trace = time.time(), self._epoch, {"executed": False}
        if self._depth:
            result = failure("busy")
        else:
            self._depth += 1
            try:
                result = self._call(name, args, trace, started, epoch)
            finally:
                self._depth -= 1
        if isinstance(result, DeferredCall):
            return result
        self._record(name, trace.get("args", args), result, started, epoch, trace)
        return result

    def step(self, name, args):
        """One step of a flow the host is already running; it shares the outer call's guard."""
        started, epoch, trace = time.time(), self._epoch, {"executed": False}
        self._depth += 1
        try:
            result = self._call(name, args, trace, started, epoch)
        finally:
            self._depth -= 1
        if isinstance(result, DeferredCall):
            return result
        self._record(name, trace.get("args", args), result, started, epoch, trace)
        return result

    def _record(self, name, args, result, started, epoch, trace):
        try:
            tool = TOOLS.get(name) if isinstance(name, str) else None
            call = args if isinstance(args, dict) else {}
            receipt = result if isinstance(result, dict) else {}
            key = call.get("request_id")
            executed = receipt.get("executed", trace["executed"])
            self.runs.record(StepRecord(
                step_id=str(key)[:128] if isinstance(key, str) and key else self.runs.next_step_id(),
                tool=str(name)[:64], tool_version=tool.version if tool else 0,
                params_digest=_digest([name, {k: v for k, v in call.items() if k != "request_id"}]),
                target=(str(call.get("source_id", ""))[:128], str(call.get("page_id", ""))[:128]),
                revision=str(call.get("revision") or receipt.get("revision") or "")[:64],
                scopes=tuple(sorted(required_scopes(name, call))) if tool else (),
                grant_epoch=epoch, status=status_of(bool(receipt.get("ok")), executed), executed=executed,
                artifacts=_artifacts(name, call, receipt), error_code=str(receipt.get("error_code", ""))[:64],
                started=started, ended=time.time()))
        except Exception:
            # A record must never fail a step; count the gap instead.
            self.runs.unrecorded += 1

    def _target_failure(self, code, message, next_action, **extra):
        return failure(code, executed=False, message=message, hint=message,
                       next_action=next_action, **extra)

    def _binding_invalid_failure(self, binding, reason):
        return self._target_failure(
            "target_invalid", lost_notice(binding.sample_alias, binding.page_title, reason),
            "处理对象已经失效：请立即停下并告诉用户原因，不要改用其他页面，不要继续写入。",
            reason=reason, requires_user=True)

    def _no_target_failure(self):
        return self._target_failure("no_target", NO_TARGET_MESSAGE, NO_TARGET_NEXT)

    def _missing_target_failure(self):
        if getattr(self, "target_invalid", False):
            return self._target_failure("target_invalid", _TARGET_INVALID_MISSING_MESSAGE,
                                        NO_TARGET_NEXT)
        return self._no_target_failure()

    def _resolve_owner(self, page_id):
        manager = getattr(self.window, "source_manager", None)
        owner_of = getattr(manager, "owner_of", None) if manager is not None else None
        if callable(owner_of):
            try:
                owner = owner_of(page_id)
                if owner:
                    return str(owner)
            except Exception:
                pass
        return None

    def _guard_oneshot(self, args):
        binding = getattr(self, "binding", None)
        inputs = args.get("inputs")
        if not isinstance(inputs, list):
            return args, None
        normalized_inputs = []
        for item in inputs:
            if not isinstance(item, dict):
                normalized_inputs.append(item)
                continue
            provided_source = item.get("source_id")
            provided_page = item.get("page_id")
            if ((provided_source is not None and not isinstance(provided_source, str))
                    or (provided_page is not None and not isinstance(provided_page, str))):
                normalized_inputs.append(item)
                continue
            if provided_page is None and provided_source is None:
                if binding is not None:
                    sid, pid = binding.source_id, binding.page_id
                else:
                    display = current_display(self.window)
                    if display and display.get("source_id") in self.sources and display.get("page_id"):
                        sid, pid = display["source_id"], display["page_id"]
                    else:
                        return args, self._missing_target_failure()
            elif provided_page is not None and provided_source is None:
                pid = provided_page
                sid = self._resolve_owner(pid)
                if not sid and binding is not None and pid == binding.page_id:
                    sid = binding.source_id
                if not sid:
                    return args, failure("not_authorized")
            elif provided_page is None:
                sid = provided_source
                if binding is not None and sid == binding.source_id:
                    pid = binding.page_id
                else:
                    display = current_display(self.window)
                    if display and display.get("source_id") == sid and display.get("page_id"):
                        pid = display["page_id"]
                    else:
                        return args, self._missing_target_failure()
            else:
                sid, pid = provided_source, provided_page
            if sid not in self.sources:
                return args, failure("not_authorized")
            new_item = dict(item)
            new_item["source_id"] = sid
            new_item["page_id"] = pid
            normalized_inputs.append(new_item)
        normalized = dict(args)
        normalized["inputs"] = normalized_inputs
        return normalized, None

    def _mismatch_failure(self, binding):
        return self._target_failure("target_mismatch",
                                    mismatch_message(binding.sample_alias, binding.page_title),
                                    MISMATCH_NEXT)

    def _source_page_owner_failure(self, source_id, page_id):
        manager = getattr(self.window, "source_manager", None)
        owner_of = getattr(manager, "owner_of", None) if manager is not None else None
        if not callable(owner_of):
            return None
        try:
            owner = owner_of(page_id)
        except Exception:
            owner = None
        if owner is not None and str(owner) != str(source_id):
            message = "所选页面不属于这个数据源，已阻止这次操作。"
            return self._target_failure(
                "source_page_mismatch", message,
                "请让数据源和页面对应同一份数据后重试；不要改用其他页面或数据源。")
        return None

    def _guard_target(self, name, args):
        if not isinstance(args, dict):
            return args, None
        if name == "run_oneshot_code":
            return self._guard_oneshot(args)
        if name not in PAGE_TOOLS:
            return args, None
        provided_source = args.get("source_id")
        provided_page = args.get("page_id")
        if ((provided_source is not None and not isinstance(provided_source, str))
                or (provided_page is not None and not isinstance(provided_page, str))):
            return args, None
        binding = getattr(self, "binding", None)
        if provided_page is None and provided_source is None:
            if binding is not None and not invalid_reason(self.window, self.sources, binding):
                sid, pid = binding.source_id, binding.page_id
            else:
                display = current_display(self.window)
                if display and display.get("source_id") in self.sources and display.get("page_id"):
                    sid, pid = display["source_id"], display["page_id"]
                else:
                    return args, self._missing_target_failure()
            normalized = dict(args)
            normalized["source_id"] = sid
            normalized["page_id"] = pid
            return normalized, None
        if provided_page is not None and provided_source is None:
            pid = provided_page
            sid = self._resolve_owner(pid)
            if not sid and binding is not None and pid == binding.page_id:
                sid = binding.source_id
            if not sid:
                if len(self.sources) == 1:
                    sid = next(iter(self.sources))
                else:
                    return args, failure("not_authorized")
            if sid not in self.sources:
                return args, failure("not_authorized")
            normalized = dict(args)
            normalized["source_id"] = sid
            normalized["page_id"] = pid
            return normalized, None
        if provided_page is None:
            sid = provided_source
            if sid not in self.sources:
                return args, failure("not_authorized")
            if binding is not None and sid == binding.source_id:
                pid = binding.page_id
            else:
                display = current_display(self.window)
                if display and display.get("source_id") == sid and display.get("page_id"):
                    pid = display["page_id"]
                else:
                    return args, self._missing_target_failure()
            normalized = dict(args)
            normalized["source_id"] = sid
            normalized["page_id"] = pid
            return normalized, None
        sid, pid = provided_source, provided_page
        if sid not in self.sources:
            return args, failure("not_authorized")
        mismatch = self._source_page_owner_failure(sid, pid)
        if mismatch is not None:
            return args, mismatch
        return args, None

    def _guard_view_visibility(self, name, args):
        return None

    def describe_state(self, source_id, page_id):
        target = resolve_target(self.window, EdcAnalysisRequest(source_id, page_id))
        entries = {str(e.selection_id): e for e in
                   self.window.selection_controller.page_selections.entries_for_page(target.spec.page_id)}
        return target, self._describe(target, entries)

    def result_activation(self, page):
        binding = getattr(self, "binding", None)
        if binding is None or not isinstance(page, dict):
            return False
        if not binding.matches(page.get("source_id"), page.get("page_id")):
            return False
        if not bool(getattr(self, "session_foreground", True)):
            return False
        return binding.is_current(self.window)

    def _remember_created_page(self, name, args, result):
        binding = getattr(self, "binding", None)
        if binding is None or not isinstance(result, dict) or not result.get("ok"):
            return
        args = args if isinstance(args, dict) else {}
        for sid, pid in result_pages(name, args, result, binding.source_id):
            if sid in self.sources:
                binding.add_created_page(sid, pid)

    def _call(self, name, args, trace, started=None, epoch=None):
        # Only the outermost call owns the re-entrancy guard; a flow runs its steps inside it.
        if started is None:
            started = time.time()
        if epoch is None:
            epoch = self._epoch
        outer = self._depth == 1
        if outer:
            if self.busy:
                return failure("busy")
            self.busy = True
            self._started = self._epoch
        writing = False
        try:
            self._check()
            tools = self.available()
            if name not in tools:
                if name in PAGE_TOOLS and self.work_mode == "authoring":
                    message = ("现在在插件制作模式，不能直接操作数据页面。"
                               "没有处理对象时，请先在输入框旁选择处理对象，或说“处理当前显示的图”。")
                    return failure("not_authorized", executed=False, message=message, hint=message,
                                   next_action="如需操作数据页面，请先切回分析模式，并先选择处理对象或说“处理当前显示的图”。")
                return failure("not_authorized")
            guarded, rejected_target = self._guard_target(name, args)
            if rejected_target is not None:
                return rejected_target
            args = guarded
            trace["args"] = args
            blocked_step = cancelled_step_for_tool(getattr(self, "cancelled_steps", ()), name, args)
            if blocked_step:
                message = f"「{blocked_step}」这一步你已经取消，我不会执行它。"
                return failure("step_cancelled", executed=False, message=message, hint=message,
                               next_action="该步骤已被用户取消，不要再尝试；按剩余目标继续。")
            tools[name].validate(args)
            if tools[name].interaction:
                # Interaction tools are handled by the task controller; a bare session never runs them.
                return failure("not_executed", reason="interaction", executed=False)
            missing = missing_scopes(self.scopes, required_scopes(name, args))
            if missing:
                if missing == (SEND,):
                    return failure("image_declined")
                return failure("not_authorized", missing_scopes=list(missing))
            if "source_id" in args and args["source_id"] not in self.sources:
                return failure("not_authorized")
            if name == "manage_view" and args.get("action") == "new":
                text = getattr(self, "last_user_text", "")
                requested = bool(getattr(self, "blank_view_requested", False)) or blank_view_request(text)
                consented = bool(getattr(self, "blank_view_consented", False)) or has_consent(text)
                if requested and not consented:
                    # No blank views exist; copying a page requires the user's explicit consent.
                    return failure("blank_view_unsupported", executed=False, requires_user=True,
                                   message=BLANK_VIEW_MESSAGE, hint=BLANK_VIEW_MESSAGE,
                                   next_action=BLANK_VIEW_NEXT_ACTION)
            rejected_view = self._guard_view_visibility(name, args)
            if rejected_view is not None:
                return rejected_view
            if "revision" in args and not re.fullmatch(r"[0-9a-f]{24}", args["revision"]):
                if name in ("export_1d", "export_map"):
                    raise stale("invalid_revision",
                                "先调用 describe_page 获取真实 revision 后再导出。",
                                decision=False)
                args = {k: v for k, v in args.items() if k != "revision"}
            key = args.get("request_id")
            if key in self.history:
                digest, result = self.history[key]
                return result if digest == _digest([name, args]) else failure("request_conflict")
            write = is_write(name, args)
            if write and name not in self.handlers and self.memory.uncertain:
                return failure("write_unknown", executed=False)
            step = operation_key(name, args) if write else None
            if name == "commit_result" and args["result_id"] in self.results:
                # New trial IDs must not defeat deduplication of the same frozen measurement.
                step = fingerprint([name, args.get("revision", ""), args["artifact"],
                                    self.results[args["result_id"]].options])
            if write and name not in ("operate_control", "manage_view") and step in self.memory.writes:
                return failure("repeated_operation", executed=False, next_action="已核对原结果，请继续下一步。")
            destination = None
            if name in ("export_1d", "export_map"):
                destination = self._destination(args)
            # Confirmation follows the unified policy; images and commit_result confirm
            # through their own card-ready points so the rendered plot or measured values are shown.
            op_class = policy.classify(name, args)
            decision = policy.decide(self.policy, op_class)
            if decision == "click":
                self._log_decision(name, op_class, "click")
                return failure("user_action_required", executed=False,
                               next_action="该操作只能由用户在界面上点击完成。")
            sends_image = name == "observe_plot" or (name == "preview" and args.get("image"))
            central_ask = (decision == "ask" and not sends_image and name != "commit_result")
            confirmed = False
            if central_ask:
                locked = None
                if write and "revision" not in args and name in _LOCKED_WRITES:
                    locked = self._execute("describe_page", args)
                if not self.confirm or not self.confirm(name, args):
                    self._log_decision(name, op_class, "ask", False)
                    return failure("declined")
                self._log_decision(name, op_class, "ask", True)
                confirmed = True
                if locked:
                    self.recheck(locked)
            elif decision == "auto":
                self._log_decision(name, op_class, "auto", True)
            self._check()
            history_digest = _digest([name, args])
            trace["request_digest"] = history_digest
            gate = getattr(self, "conflict_gate", None)
            if callable(gate):
                directive = gate(name, args, {"destination": destination})
                if isinstance(directive, dict):
                    if directive.get("receipt") is not None:
                        result = directive["receipt"]
                        if not isinstance(result, dict):
                            result = failure("operation_failed")
                        if not result.get("ok"):
                            return result
                        if isinstance(directive.get("args"), dict):
                            args = directive["args"]
                            trace["args"] = args
                        trace["executed"] = True
                        self._check()
                        if key and result["ok"]:
                            self._remember_history(key, history_digest, result)
                            if write and "page_id" in args and name not in LIBRARY_TOOLS and (
                                    self.local or name == "commit_result"):
                                try:
                                    self.memory.completed(step, name, args, result, destination)
                                except Exception:
                                    pass
                        try:
                            self._remember_created_page(name, args, result)
                        except Exception:
                            pass
                        return result
                    if isinstance(directive.get("args"), dict):
                        args = directive["args"]
                        trace["args"] = args
                        if name in ("export_1d", "export_map"):
                            destination = self._destination(args)
            previous_guard = self._confirm_guard
            self._confirm_guard = confirmed
            try:
                if name in self.handlers:
                    trace["executed"] = True
                    if self.defer is not None and name in DEFERRED_TOOLS:
                        staged = self._prepare_deferred_handler(name, args, trace, started, epoch)
                        if isinstance(staged, DeferredCall):
                            return staged
                        if isinstance(staged, dict):
                            return self._finish_handler_call(name, args, staged, trace)
                    if name == "run_plugin_action" and getattr(self, "binding_required", False):
                        from bandscope.app.volume_results import preserve_current_view
                        with preserve_current_view():
                            result = self._call_handler(name, args)
                    else:
                        result = self._call_handler(name, args)
                    return self._finish_handler_call(name, args, result, trace)
                if write and "source_id" in args:
                    source = self.window.source_manager.get(args["source_id"])
                    if source is None:
                        return failure("source_not_found", executed=False)
                    original_pages = set(source.page_ids)
                    writing = True
                trace["executed"] = True
                self._deferred_context = (started, epoch, trace, step, destination)
                try:
                    result = self._execute(name, args)
                finally:
                    self._deferred_context = None
                if isinstance(result, DeferredCall):
                    return result
                self._check()
                if key and result["ok"]:
                    self._remember_history(key, history_digest, result)
                    if write and "page_id" in args and name not in LIBRARY_TOOLS and (
                            self.local or name == "commit_result"):
                        self.memory.completed(step, name, args, result, destination)
                if result["ok"]:
                    self._remember_created_page(name, args, result)
                    if name == "manage_view" and args.get("action") in _VIEW_ACTIONS_CONSENT:
                        self.view_switch_consented = False
                return result
            finally:
                self._confirm_guard = previous_guard
        except Rejected as exc:
            return _rejected_receipt(exc)
        except EdcOperationError as exc:
            return failure(exc.code)
        except FileExistsError:
            return failure("file_exists")
        except Exception as exc:
            # No exception text: upstream diagnostics can contain filenames or user labels.
            if writing:
                self.memory.uncertain = True
                source = self.window.source_manager.get(args["source_id"])
                created = (sorted(set(source.page_ids) - original_pages)
                           if source and "source_id" in args else [])
                return failure("write_unknown", executed=None, requires_user=True,
                               new_page_ids=created, destination_exists=bool(destination and destination.exists()),
                               next_action="无法确认写入结果，请核对工作区或导出目录，禁止换编号重试。")
            return failure("io_error" if isinstance(exc, OSError) else "operation_failed")
        finally:
            if outer:
                self.busy = False

    def _finish_handler_call(self, name, args, result, trace):
        """Shared post-handler bookkeeping for sync and deferred handler tools."""
        try:
            self._check()
        except Rejected as exc:
            result = _rejected_receipt(exc)
        if not isinstance(result, dict):
            result = failure("operation_failed")
        if "ok" not in result:
            result = dict(result, ok=not result.get("error_code"))
        key = args.get("request_id") if isinstance(args, dict) else None
        digest_value = trace.get("request_digest") if isinstance(trace, dict) else None
        if key and result.get("ok"):
            self._remember_history(key, digest_value or _digest([name, args]), result)
        if result.get("ok"):
            self._remember_created_page(name, args, result)
        return result

    def _deferred_timeout(self, name, default):
        values = getattr(self, "deferred_timeouts", None)
        if isinstance(values, dict) and name in values:
            return values[name]
        return default

    def _new_deferred(self, name, args, started, epoch, trace, **kwargs):
        args = args if isinstance(args, dict) else {}
        request_id = args.get("request_id") if isinstance(args.get("request_id"), str) else ""
        return DeferredCall(self, name, args, started=started, epoch=epoch, trace=trace,
                            request_id=request_id, **kwargs)

    def _prepare_deferred_handler(self, name, args, trace, started, epoch):
        try:
            if name == "test_project":
                return self._stage_test_project(args, started, epoch, trace)
            if name == "run_plugin_action":
                return self._stage_run_plugin_action(args, started, epoch, trace)
            if name == "run_oneshot_code":
                return self._stage_run_oneshot(args, started, epoch, trace)
        except Rejected:
            raise
        except Exception:
            return None
        return None

    def _stage_test_project(self, args, started, epoch, trace):
        args = args if isinstance(args, dict) else {}
        host = self.project_host
        has_staged = host is not None and all(callable(getattr(host, n, None)) for n in (
            "prepare_test_project", "run_test_project_cases", "finish_test_project"))
        if not has_staged:
            handler = self.handlers.get("test_project")
            if not callable(handler):
                return None
            snapshot = dict(args)

            def job(token, progress):
                try:
                    return handler(snapshot)
                except Exception:
                    return failure("operation_failed")

            timeout = self._deferred_timeout("test_project", 60.0)
            stage = DeferredStage("test_project", job, timeout=timeout, heavy=True, phase="handler")
            return self._new_deferred(
                "test_project", args, started, epoch, trace, stage=stage,
                on_result=lambda outcome: (outcome if isinstance(outcome, dict)
                                           else failure("operation_failed")),
                via_handler=True)
        receipt, plan = host.prepare_test_project(args)
        if receipt is not None:
            return receipt
        if plan is None:
            return failure("operation_failed")
        declaration = getattr(plan, "declaration", None) or {}
        cases = list(declaration.get("cases") or ()) if isinstance(declaration, dict) else []
        files = getattr(plan, "files", None) or {}
        estimate = (sum(len(data) for data in files.values()
                        if isinstance(data, (bytes, bytearray)))
                    if isinstance(files, dict) else 0)
        timeout = self._deferred_timeout("test_project", None)

        def job(token, progress):
            return host.run_test_project_cases(plan, cancel_token=token, progress=progress)

        def on_result(outcome):
            return host.finish_test_project(plan, outcome if isinstance(outcome, dict) else {})

        def cancel_receipt(reason):
            outcome = {"cancelled": True, "samples": [], "ran_any": False,
                       "launch_failed": False, "total": len(cases)}
            try:
                return host.finish_test_project(plan, outcome)
            except Exception:
                return failure("cancelled", executed=False)

        stage = DeferredStage("test_project", job, timeout=timeout, heavy=True,
                              estimate_bytes=estimate, phase="cases", on_result=on_result)
        return self._new_deferred("test_project", args, started, epoch, trace, stage=stage,
                                  cancel_receipt=cancel_receipt, via_handler=True)

    def _stage_run_plugin_action(self, args, started, epoch, trace):
        args = args if isinstance(args, dict) else {}
        host = self.project_host
        session = None
        if host is not None:
            session = getattr(host, "_session", None) or getattr(host, "session", None)
        if session is not None and all(callable(getattr(session, n, None)) for n in (
                "describe_action", "capture_numeric_input", "submit_numeric_task",
                "numeric_task_status")):
            return self._stage_plugin_numeric(host, session, args, started, epoch, trace)
        handler = self.handlers.get("run_plugin_action")
        if not callable(handler):
            return None
        snapshot = dict(args)

        def job(token, progress):
            try:
                return handler(snapshot)
            except Exception:
                return failure("operation_failed")

        timeout = self._deferred_timeout("run_plugin_action", 60.0)
        stage = DeferredStage("run_plugin_action", job, timeout=timeout, heavy=True, phase="handler")
        return self._new_deferred(
            "run_plugin_action", args, started, epoch, trace, stage=stage,
            on_result=lambda outcome: (_finalize_plugin_receipt(host, outcome)
                                       if isinstance(outcome, dict) else failure("operation_failed")),
            via_handler=True)

    def _stage_plugin_numeric(self, host, session, args, started, epoch, trace):
        from contextlib import nullcontext
        try:
            from bandscope.extensions.api import parse_action_id
        except Exception:
            parse_action_id = None
        action_id = str(args.get("action_id") or "")
        source_id = str(args.get("source_id") or "")
        page_id = str(args.get("page_id") or "")
        params = args.get("params") or {}
        request_id = args.get("request_id") if isinstance(args.get("request_id"), str) else ""
        plugin_id = ""
        if callable(parse_action_id):
            try:
                plugin_id, _local = parse_action_id(action_id)
            except Exception:
                plugin_id = ""
        trial = False
        trial_summary = getattr(host, "_trial_summary", None)
        if callable(trial_summary) and plugin_id:
            try:
                summary = trial_summary(plugin_id)
                trial = isinstance(summary, dict) and summary.get("state") == "running"
            except Exception:
                trial = False
        described = {}
        try:
            described = session.describe_action(action_id) or {}
        except Exception as exc:
            return _plugin_error_receipt(session, host, "plugin_host_error", str(exc),
                                         action_id=action_id, request_id=request_id, trial=trial)
        if not isinstance(described, dict) or not described.get("ok"):
            code = (described.get("code") if isinstance(described, dict) else "") or "unknown_action"
            message = (described.get("message") if isinstance(described, dict) else "") or ""
            details = described.get("details") if isinstance(described, dict) else None
            return _plugin_error_receipt(session, host, code, message, action_id=action_id,
                                         request_id=request_id, trial=trial, details=details)
        action = described.get("action") if isinstance(described.get("action"), dict) else {}
        if action.get("plugin_id"):
            plugin_id = str(action.get("plugin_id"))
        input_kinds = action.get("input_kinds")
        if not isinstance(input_kinds, (list, tuple)) or len(input_kinds) != 1:
            return _plugin_error_receipt(session, host, "wrong_input_kind",
                                         "一次只能绑定一个来源或页面输入。",
                                         action_id=action_id, request_id=request_id, trial=trial)
        timeout = self._deferred_timeout("run_plugin_action", 60.0)
        preserve = bool(getattr(self, "binding_required", False))
        try:
            from bandscope.app.volume_results import preserve_current_view, suspend_preserve_current_view
        except Exception:
            preserve_current_view = None
            suspend_preserve_current_view = None
        context = (preserve_current_view() if (preserve and callable(preserve_current_view))
                   else nullcontext())
        try:
            with context:
                numeric_input = session.capture_numeric_input(
                    plugin_id, str(input_kinds[0]), source_id=source_id, page_id=page_id,
                    output_kind=action.get("output_kind"))
                try:
                    handle = session.submit_numeric_task(
                        plugin_id, action_id, numeric_input, dict(params), trial=bool(trial),
                        timeout=timeout, request_id=request_id)
                except TypeError:
                    handle = session.submit_numeric_task(
                        plugin_id, action_id, numeric_input, dict(params), trial=bool(trial),
                        timeout=timeout)
            if callable(suspend_preserve_current_view):
                try:
                    suspend_preserve_current_view()
                except Exception:
                    pass
        except Exception as exc:
            code = str(getattr(exc, "code", "") or "plugin_host_error")
            message = str(getattr(exc, "message", "") or str(exc))
            details = getattr(exc, "details", None)
            if not isinstance(details, dict):
                details = None
            return _plugin_error_receipt(session, host, code, message, action_id=action_id,
                                         request_id=request_id, trial=trial, details=details)

        def on_result(raw):
            return _finalize_plugin_receipt(host, raw)

        def cancel_receipt(reason):
            return failure("cancelled", executed=False, action_id=action_id,
                           request_id=request_id, trial=bool(trial))

        def timeout_receipt():
            return failure("timeout", executed=False, action_id=action_id,
                           request_id=request_id, trial=bool(trial))

        numeric = {"handle": handle, "session": session, "plugin_id": plugin_id,
                   "timeout": timeout, "started": time.monotonic()}
        return self._new_deferred("run_plugin_action", args, started, epoch, trace,
                                  numeric=numeric, on_result=on_result,
                                  cancel_receipt=cancel_receipt,
                                  timeout_receipt=timeout_receipt, via_handler=True)

    def _stage_run_oneshot(self, args, started, epoch, trace):
        args = args if isinstance(args, dict) else {}
        timeout = self._deferred_timeout("run_oneshot_code", 30.0)
        runner = getattr(self, "oneshot_runner", None)
        window = self.window
        sources = set(self.sources)
        directory = self.directory
        if callable(runner):
            snapshot = dict(args)

            def job(token, progress):
                def cancelled():
                    if token.cancelled:
                        return True
                    try:
                        callback = getattr(self, "cancelled", None)
                        return bool(callback()) if callable(callback) else False
                    except Exception:
                        return True
                try:
                    return runner(window, snapshot, sources=sources, directory=directory,
                                  cancelled=cancelled)
                except TypeError:
                    try:
                        return runner(window, snapshot, sources=sources, directory=directory)
                    except Exception:
                        return failure("operation_failed")
                except Exception:
                    return failure("operation_failed")

            def on_result(result):
                if not isinstance(result, dict):
                    return failure("operation_failed")
                if "ok" not in result:
                    result = dict(result, ok=not result.get("error_code"))
                return result

            stage = DeferredStage("run_oneshot_code", job, timeout=timeout, heavy=True,
                                  phase="runner", on_result=on_result)
            return self._new_deferred("run_oneshot_code", args, started, epoch, trace,
                                      stage=stage, via_handler=True)
        try:
            from bandscope.app import agent_oneshot
        except Exception:
            return None

        def session_cancelled():
            try:
                callback = getattr(self, "cancelled", None)
                return bool(callback()) if callable(callback) else False
            except Exception:
                return True

        try:
            early, run_stage = agent_oneshot.prepare_run(
                window, args, sources=sources, directory=directory, cancelled=session_cancelled)
        except Exception as exc:
            return failure(str(getattr(exc, "code", "") or "operation_failed"), executed=False)
        if early is not None:
            return early
        if run_stage is None:
            return failure("operation_failed")
        request_id = str(getattr(run_stage, "request_id", "") or "")

        def cleanup():
            try:
                agent_oneshot.abort_run(run_stage)
            except Exception:
                pass

        def timeout_receipt():
            return failure("timeout", executed=False, request_id=request_id, phase="phase",
                           next_action="一次性计算超时；临时资源已清理，可重新发起该计算。")

        def synthetic_job(token, progress):
            return agent_oneshot.run_synthetic(run_stage, cancel_token=token, progress=progress)

        def real_job(token, progress):
            return agent_oneshot.run_real(run_stage, cancel_token=token, progress=progress)

        def after_synthetic(result):
            if result is not None:
                return result
            try:
                early2 = agent_oneshot.load_real_inputs(run_stage, window,
                                                        cancel_token=session_cancelled)
            except Exception as exc:
                return failure(str(getattr(exc, "code", "") or "operation_failed"), executed=False)
            if early2 is not None:
                return early2
            return DeferredStage("run_oneshot_code", real_job, timeout=timeout, heavy=True,
                                 phase="real", on_result=after_real)

        def after_real(result):
            if result is not None:
                return result
            try:
                return agent_oneshot.finish_run(run_stage, window,
                                                cancel_token=session_cancelled,
                                                directory=directory)
            except Exception as exc:
                return failure(str(getattr(exc, "code", "") or "operation_failed"), executed=False)

        first = DeferredStage("run_oneshot_code", synthetic_job, timeout=timeout, heavy=True,
                              phase="synthetic", on_result=after_synthetic)
        return self._new_deferred("run_oneshot_code", args, started, epoch, trace, stage=first,
                                  on_cancel=cleanup, on_timeout=cleanup,
                                  timeout_receipt=timeout_receipt, via_handler=True)

    def _stage_measure(self, args, target, page, started, epoch, trace, step=None, destination=None):
        try:
            from bandscope.app import agent_analysis
        except Exception:
            return None
        runtime = runtime_for(self.window, target)
        source, options = agent_analysis.prepare_measure(self, target, page, args, runtime=runtime)
        timeout = self._deferred_timeout("measure", getattr(agent_analysis, "MEASURE_TIMEOUT", 45.0))

        def job(token, progress):
            return agent_analysis.compute_measure(source, options, cancel_token=token,
                                                  progress=progress, timeout=timeout)

        def on_result(value):
            if isinstance(value, dict) and "ok" in value:
                return value
            return agent_analysis.finish_measure(self, target, page, options, value)

        stage = DeferredStage("measure", job, timeout=timeout, heavy=True, phase="measure",
                              on_result=on_result)
        return self._new_deferred("measure", args, started, epoch, trace, stage=stage,
                                  via_execute=True, write=False, step=step, destination=destination)

    def _stage_export(self, name, args, target, page, started, epoch, trace,
                      step=None, destination=None):
        args = args if isinstance(args, dict) else {}
        try:
            from bandscope.app import result_export_operations as reo
            from bandscope.app.plugin_result_pages import MAP_PAGE_KIND, normalize_map
        except Exception:
            return None
        dest = destination if isinstance(destination, Path) else self._destination(args)
        if os.path.lexists(dest):
            raise Rejected("file_exists")
        directory = self.directory
        spec = target.spec
        if directory is None:
            raise Rejected("invalid_directory")
        receipt_extra = {}
        if name == "export_1d":
            request = reo.Result1DExportRequest(
                source_id=args.get("source_id"), page_id=args.get("page_id"),
                output_path=str(dest), kind=args.get("kind"), fmt=args.get("fmt"),
                shared_energy_csv=True)
            try:
                fmt = reo._resolve_format(request)
                runtime = runtime_for(self.window, target)
                context = reo._compute_context(runtime, spec)
                if context is None:
                    return failure("source_unavailable")
                if context.get("crop_empty"):
                    return failure("empty_result")
                model = reo._build_model(self.window, runtime, target, context, request)
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, str) and code:
                    return failure(code)
                return failure("source_unavailable")
            shared_csv = (request.kind == "data" and request.shared_energy_csv and fmt == "csv"
                          and getattr(model, "source_curve_kind", "") == "edc_curve"
                          and getattr(model, "page_kind", "") == "curve_comparison_1d"
                          and len(getattr(model, "curves", ())) > 1)
            target_light = SimpleNamespace(
                source_id=target.source_id,
                spec=SimpleNamespace(page_id=str(spec.page_id),
                                     title=str(getattr(spec, "title", "")),
                                     page_kind=str(getattr(spec, "page_kind", "")), params={}))

            def writer(path):
                if request.kind == "data":
                    if shared_csv:
                        reo._write_shared_energy_csv(model, str(path))
                    else:
                        reo._write_data(model, fmt, str(path))
                else:
                    reo._write_figure(target_light, model, fmt, str(path), request)

            failure_code = "source_unavailable" if request.kind == "data" else "render_failed"
        elif name == "export_map":
            try:
                fmt = reo._resolve_format(reo.MapExportRequest(
                    source_id=args.get("source_id"), page_id=args.get("page_id"),
                    output_path=str(dest), kind=args.get("kind"), fmt=args.get("fmt")))
                if str(getattr(spec, "page_kind", "")) != MAP_PAGE_KIND:
                    return failure("unsupported_page_kind")
                snapshot = normalize_map(dict(getattr(spec, "params", None) or {}))
                if snapshot is None:
                    return failure("empty_result")
                request = reo.MapExportRequest(
                    source_id=args.get("source_id"), page_id=args.get("page_id"),
                    output_path=str(dest), kind=args.get("kind"), fmt=args.get("fmt"))
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, str) and code:
                    return failure(code)
                return failure("source_unavailable")
            point_count = snapshot.get("point_count") or (0, 0)
            receipt_extra = {
                "shape": [int(point_count[0]), int(point_count[1])],
                "value_label": str(snapshot.get("value_label") or ""),
            }

            def writer(path):
                if request.kind == "data":
                    reo._write_map_grid(snapshot, str(path), delimiter=",")
                else:
                    reo._write_map_figure(snapshot, fmt, str(path), request)

            failure_code = "render_failed" if request.kind == "figure" else "source_unavailable"
        else:
            return None

        def job(token, progress):
            try:
                with tempfile.TemporaryDirectory(dir=str(directory)) as folder:
                    tmp = Path(folder) / dest.name
                    writer(tmp)
                    if token.cancelled:
                        return failure("cancelled", executed=False)
                    if os.path.lexists(dest):
                        raise FileExistsError()
                    if os.name == "nt":
                        os.rename(str(tmp), str(dest))
                    else:
                        os.link(str(tmp), str(dest))
                return None
            except FileExistsError:
                return failure("file_exists")
            except OSError:
                return failure("io_error")
            except Exception as exc:
                code = getattr(exc, "code", None)
                if isinstance(code, str) and code:
                    return failure(code)
                return failure(failure_code)

        def on_result(outcome):
            if isinstance(outcome, dict):
                if not outcome.get("ok"):
                    return failure(str(outcome.get("error_code") or "operation_failed"))
            elif outcome is not None:
                return failure("operation_failed")
            self._check()
            if dest != self._destination(args):
                try:
                    if os.path.lexists(dest):
                        os.unlink(str(dest))
                except OSError:
                    pass
                raise Rejected("invalid_destination")
            return dict(ok=True, page_id=args["page_id"], filename=dest.name,
                        fmt=args["fmt"], path=str(dest), **receipt_extra)

        timeout = self._deferred_timeout(name, 60.0)
        stage = DeferredStage(name, job, timeout=timeout, heavy=True, phase="write",
                              on_result=on_result)
        return self._new_deferred(name, args, started, epoch, trace, stage=stage,
                                  via_execute=True, write=True, step=step, destination=dest)

    def _complete_deferred(self, deferred, result):
        """UI thread: finish a deferred call with the same bookkeeping as ``_call``."""
        name, args, trace = deferred.name, deferred.args, deferred.trace
        try:
            if not isinstance(result, dict):
                result = failure("operation_failed")
            if "ok" not in result:
                result = dict(result, ok=not result.get("error_code"))
            self._check()
        except Rejected as exc:
            result = _rejected_receipt(exc)
        except Exception:
            result = failure("operation_failed")
        key = args.get("request_id") if isinstance(args, dict) else None
        history_digest = trace.get("request_digest") if isinstance(trace, dict) else None
        if result.get("ok") and deferred.via_handler:
            if key:
                self._remember_history(key, history_digest or _digest([name, args]), result)
            try:
                self._remember_created_page(name, args, result)
            except Exception:
                pass
        elif result.get("ok"):
            if key:
                self._remember_history(key, history_digest or _digest([name, args]), result)
            if (deferred.write and isinstance(args, dict) and "page_id" in args
                    and name not in LIBRARY_TOOLS and (self.local or name == "commit_result")):
                try:
                    self.memory.completed(deferred.step, name, args, result, deferred.destination)
                except Exception:
                    pass
            try:
                self._remember_created_page(name, args, result)
            except Exception:
                pass
            if name == "manage_view" and args.get("action") in _VIEW_ACTIONS_CONSENT:
                self.view_switch_consented = False
        try:
            self._record(name, args, result, deferred.started, deferred.epoch, trace)
        except Exception:
            pass
        deferred.finished = True
        deferred.final_receipt = result
        return result

    def _call_handler(self, name, args):
        try:
            result = self.handlers[name](args)
        except Rejected as exc:
            return _rejected_receipt(exc)
        except Exception:
            return failure("operation_failed", executed=None if is_write(name, args) else False)
        if not isinstance(result, dict):
            return failure("operation_failed")
        if "ok" not in result:
            result = dict(result, ok=not result.get("error_code"))
        return result

    def _workspace(self):
        manager = self.window.source_manager
        ws = self.window.left_workspace
        sources = []
        for source in manager:
            sid = source.session_id
            if sid not in self.sources or manager.is_closing(sid):
                continue
            if missing_scopes(self.scopes, (REAL,)):
                break  # Without the real-run grant the workspace lists nothing.
            pages = []
            for pid in source.page_ids:
                target = resolve_target(self.window, EdcAnalysisRequest(sid, pid))
                vid = ws.view_for_page(pid)
                pages.append({"page_id": pid, "kind": target.spec.page_kind, "view_id": vid,
                              "slot": ws.view_order.index(vid) + 1 if vid else None,
                              "focused": target.is_current_page})
            sources.append({"source_id": sid, "active": manager.active_id == sid, "pages": pages})
        return dict(ok=True, sources=sources, can_export=bool(self.directory),
                    view_count=len(ws.view_order), view_limit=MAX_VIEWS,
                    zoomed=bool(self.window._view_is_zoomed()))

    def _describe(self, target, entries):
        runtime = runtime_for(self.window, target)
        core = runtime.core
        spec = target.spec
        params = spec.params or {}
        selectors = self.window.selection_controller.page_selections
        axes = {k: _axis(core, k) for k in ("X", "Y", "E", "delay") if k in core.coords}
        # 冻结的插件结果页有自己的坐标、单位与物理量：不借用当前数据源的轴。
        declared_axes = _plugin_result_axes(spec)
        if declared_axes is not None:
            axes = declared_axes
        interval = params.get("time_interval") or {}
        interval = {k: float(interval[k]) for k in ("low", "up") if k in interval}
        actions = ["manage_view"]
        if target.is_current_page:
            actions.extend(["inspect_controls", "operate_control", "create_result"])
        if spec.page_kind == "home" or spec.page_kind in AXIS_PAGE_KINDS:
            actions.extend(("run_selection_edc", "measure", "preview", "commit_result"))
        if self.approve_image and (spec.page_kind == "home" or spec.page_kind in AXIS_PAGE_KINDS
                                   or spec.page_kind in CURVE_1D_PAGE_KINDS
                                   or spec.page_kind == MAP_PAGE_KIND):
            actions.append("observe_plot")
        if self.directory and spec.page_kind in CURVE_1D_PAGE_KINDS:
            actions.append("export_1d")
        if self.directory and spec.page_kind == MAP_PAGE_KIND:
            actions.append("export_map")
        # Exclude transient view and widget state.
        state = {k: v for k, v in params.items() if k not in ("control_state", "camera")}
        parts = dict(
            target=(target.source_id, spec.page_id), instance=(id(target.session), id(core), id(core.raw_data)),
            scan=_digest([interval, runtime._time_indices_for_spec(spec)]),
            axes=_digest([{k: core.coords.get(k) for k in axes}, axes,
                          display_flip_for_target(self.window, target)]),
            selections=_digest([selectors.creation_revision(spec.page_id), list(entries.values())]),
            page=_digest([spec.page_kind, spec.data_scope_id,
                          self.window._session_denoise_generation(target.session),
                          getattr(runtime, "_scope_generation", 0), float(runtime.rotation_angle or 0), state]))
        revision = _digest(parts)
        remember(self.memory.versions, revision, parts)
        measured = params.get("measurement", {}).get("measurement")
        return dict(ok=True, source_id=target.source_id, page_id=spec.page_id,
                    kind=spec.page_kind, axes=axes, revision=revision, actions=actions,
                    selection_ids=list(entries), time_interval=interval,
                    frame_indices=list(map(int, runtime._time_indices_for_spec(spec))),
                    **(dict(measured=measured, source_page_id=spec.source_page_id) if measured else {}))

    def _execute(self, name, args):
        _deferred = getattr(self, "_deferred_context", None)
        if name in LIBRARY_TOOLS:
            return failure("not_authorized", executed=False)
        if name in HANDLER_TOOLS:
            return failure("not_executed", reason="handler_unavailable", executed=False)
        if name == "task_status":
            hook = getattr(self, "deferred_task", None)
            if callable(hook):
                try:
                    value = hook("status", args["task_id"])
                except Exception:
                    value = None
                if isinstance(value, dict):
                    return value
            self.tasks.reap()
            status = self.tasks.query(args["task_id"])
            if status is None:
                return failure("unknown_task", task_id=str(args["task_id"])[:64], executed=False)
            return dict(ok=True, **status, result=self.task_results.get(str(args["task_id"])))
        if name == "task_stop":
            hook = getattr(self, "deferred_task", None)
            if callable(hook):
                try:
                    value = hook("stop", args["task_id"])
                except Exception:
                    value = None
                if isinstance(value, dict):
                    return value
            return dict(ok=self.tasks.cancel(args["task_id"]), task_id=str(args["task_id"])[:64],
                        executed=False)
        if name == "get_workspace":
            return self._workspace()
        target = resolve_target(self.window, EdcAnalysisRequest(args.get("source_id"), args.get("page_id")))
        sid, pid = str(target.source_id), str(target.spec.page_id)
        if args.get("source_id") != sid or args.get("page_id") != pid:
            args = dict(args, source_id=sid, page_id=pid)
        if name == "manage_view":
            return manage_view(self.window, target, args)
        if name in ("create_result", "inspect_controls", "operate_control"):
            if not target.is_current_page or not self.window.left_workspace.view_for_page(pid):
                if self._confirm_guard:
                    raise stale("focus_changed",
                                "确认期间目标页已失焦，已拒绝该操作；请重新核对原页后再决定是否执行。",
                                decision=True, field="page_id")
                raise stale("focus_changed",
                            "目标页未处于当前激活视图：请先调用 manage_view(action='activate') 激活该页面后再重试。",
                            decision=False, field="page_id")
            if name == "create_result":
                return create_result(self, target, args["action"], args.get("axis", "E"))
            from bandscope.app.agent_controls import controls
            return controls(self, name, args)
        entries = {str(e.selection_id): e for e in
                   self.window.selection_controller.page_selections.entries_for_page(pid)}
        page = self._describe(target, entries)
        if name == "describe_page":
            return page
        if self._confirm_guard or name in ("export_1d", "export_map"):
            self.memory.check_revision(args.get("revision", page["revision"]), page["revision"],
                                       pending_confirmation=bool(self._confirm_guard))
        if name not in page["actions"]:
            raise Rejected("unsupported_page_kind")
        if name == "observe_plot":
            return self._observe(target, page, args)
        if name == "measure":
            if self.defer is not None and _deferred is not None:
                staged = self._stage_measure(args, target, page, *_deferred)
                if isinstance(staged, DeferredCall):
                    return staged
                if isinstance(staged, dict):
                    return staged
            from bandscope.app.agent_analysis import analysis_call
            return analysis_call(self, target, name, page, args)
        if name in ("preview", "commit_result"):
            from bandscope.app.agent_analysis import analysis_call
            return analysis_call(self, target, name, page, args)
        if name == "export_1d":
            if self.defer is not None and _deferred is not None:
                staged = self._stage_export("export_1d", args, target, page, *_deferred)
                if isinstance(staged, DeferredCall):
                    return staged
                if isinstance(staged, dict):
                    return staged
            return self._export(args)
        if name == "export_map":
            if self.defer is not None and _deferred is not None:
                staged = self._stage_export("export_map", args, target, page, *_deferred)
                if isinstance(staged, DeferredCall):
                    return staged
                if isinstance(staged, dict):
                    return staged
            return self._export_map(args)
        ids = args.get("selection_ids", list(entries))
        if not ids or not set(ids).issubset(entries):
            raise Rejected("invalid_selection" if ids else "no_selections")
        outcome = run_selection_edc(self.window, EdcAnalysisRequest(
            sid, pid, selections=[entries[i] for i in ids],
            register=args.get("register", False),
            activate=self.result_activation({"source_id": sid, "page_id": pid}),
            commit_active_edits=False))
        if not outcome.ok:
            return failure(outcome.error_code)
        curves = outcome.result.to_summary_dict()["curves"]
        safe = ("selection_id", "point_count", "x_range", "y_range")
        return dict(ok=True, source_id=sid, page_id=pid, revision=page["revision"],
                    result_page_id=outcome.result_page_id, energy=page["axes"].get("E"),
                    curves=[{k: c[k] for k in safe if k in c} for c in curves])

    def panel(self, page, args):
        previous = None
        redrawn = False
        origin = None
        if "image_id" in args:
            reference = self._plots.get(args["image_id"])
            if not reference and self.local:
                reference = self.memory.plots.get(fingerprint(args["image_id"]))
                redrawn = bool(reference)
            if not reference or not self._geometry_compatible(reference[0], page["revision"]):
                raise stale("image_expired",
                            "图片引用已过期：请重新调用 describe_page 核对原页，并按原层号重新取图，"
                            "只重试该步骤，不沿用旧点。",
                            decision=False, field="image_id")
            _, panels, origin = reference
            if origin is not None:
                from bandscope.app.agent_analysis import require_temporary
                require_temporary(self, page, origin)
            number = args.get("panel", 1 if len(panels) == 1 else 0)
            if not 1 <= number <= len(panels):
                raise invalid("panel", f"指定原图面板编号 1–{len(panels)}")
            previous = panels[number - 1]
        return previous, redrawn, origin

    def _observe(self, target, page, args):
        from bandscope.rendering.agent_plot import render_plot

        if str(getattr(target.spec, "page_kind", "")) in (CURVES_PAGE_KIND, MAP_PAGE_KIND):
            return self._observe_plugin_result(target, page, args)
        previous, redrawn, origin = self.panel(page, args)
        runtime = runtime_for(self.window, target)
        if origin is None:
            context = runtime._compute_render_context(target.spec)
        else:
            # A projected, cropped or masked preview is not a layer of the host page.
            from bandscope.app.agent_analysis import preview_context
            context = preview_context(self.results[origin], runtime, target.spec)
        png, panels, metadata = render_plot(
            context, page, args, previous, flip=display_flip_for_target(self.window, target))
        return self.approve_plot(page, png, panels, metadata, redrawn, origin=origin)

    def _observe_plugin_result(self, target, page, args):
        """冻结的插件结果页：离屏重绘同一份快照（曲线组或多曲线 / 二维网格）。"""
        from bandscope.app.plugin_result_pages import (
            curves_publication_payload,
            map_publication_payload,
        )
        from bandscope.exporting.plugin_result_figures import render_curves_png, render_map_png

        if args.get("indices") is not None or args.get("plane") is not None or args.get("region") is not None:
            raise invalid("region", "冻结的插件结果页不支持切片或圈选，直接取整图即可")
        if "image_id" in args:
            reference = self._plots.get(args["image_id"])
            if not reference and self.local:
                reference = self.memory.plots.get(fingerprint(args["image_id"]))
            if not reference or not self._geometry_compatible(reference[0], page["revision"]):
                raise stale("image_expired",
                            "图片引用已过期：请重新调用 describe_page 核对原页后重新取整图，"
                            "并只重试该步骤。",
                            decision=False, field="image_id")
        spec = target.spec
        params = dict(getattr(spec, "params", None) or {})
        if spec.page_kind == CURVES_PAGE_KIND:
            snapshot = normalize_curves(params)
            if snapshot is None:
                raise Rejected("empty_plot")
            png = render_curves_png(curves_publication_payload(spec.title, snapshot))
            metadata = {"curve_count": int(snapshot["curve_count"])}
        else:
            snapshot = normalize_map(params)
            if snapshot is None:
                raise Rejected("empty_plot")
            png = render_map_png(map_publication_payload(snapshot))
            metadata = {
                "shape": [int(value) for value in snapshot["point_count"]],
                "value_label": snapshot["value_label"],
                "value_unit": snapshot["value_unit"],
            }
        return self.approve_plot(page, png, (), metadata)

    def recheck(self, page):
        self._check()
        if page["source_id"] not in self.sources:
            raise Rejected("revoked")
        current = self._execute("describe_page", {key: page[key] for key in ("source_id", "page_id")})
        self.memory.check_revision(page["revision"], current["revision"], pending_confirmation=True)

    @property
    def needs_image_confirmation(self):
        return policy.decide(self.policy, policy.SENSITIVE) != "auto"

    def approve_plot(self, page, png, panels, metadata, redrawn=False, *, origin=None, tool="observe_plot"):
        # A supported recipient and an open image channel are required even in always mode.
        if not self.approve_image:
            raise Rejected("image_declined")
        if len(self._outgoing) >= 16 or len(png) > 16 * 1024**2:
            raise Rejected("plot_limit")
        if self.needs_image_confirmation:
            if not self.approve_image(png, {**page, **metadata, "tool": tool}):
                self.approve_image = None
                self._outgoing.clear()
                raise Rejected("image_declined")
            self.recheck(page)
        if origin is not None:
            from bandscope.app.agent_analysis import require_temporary
            require_temporary(self, page, origin)
        image_id = secrets.token_hex(12)
        self._plots[image_id] = (page["revision"], panels, origin)
        if isinstance(self._plots, OrderedDict):
            self._plots.move_to_end(image_id)
            while len(self._plots) > 64:
                self._plots.popitem(last=False)
        if self.local and origin is None:
            self.memory.save_plot(image_id, page["revision"], panels)
        self._outgoing[image_id] = png
        self._image_bytes += len(png)
        return dict(ok=True, source_id=page["source_id"], page_id=page["page_id"],
                    revision=page["revision"], time_interval=page["time_interval"],
                    image_id=image_id, bytes=len(png), redrawn=redrawn,
                    summary="旧图已过期，已核对原页并重绘" if redrawn else "已授权单次读图", **metadata)

    def take_image(self, image_id):
        """Consume one approved image; never put the bytes into a tool receipt."""
        self._check()
        image = self._outgoing.pop(image_id, None)
        if image is None:
            raise Rejected("revoked")
        return image

    def _export_map(self, args):
        dest = self._destination(args)
        if os.path.lexists(dest):
            raise Rejected("file_exists")
        # Publish a completed sibling without an overwrite race.
        with tempfile.TemporaryDirectory(dir=self.directory) as folder:
            tmp = Path(folder) / dest.name
            outcome = export_map_result(self.window, MapExportRequest(
                source_id=args["source_id"], page_id=args["page_id"], output_path=str(tmp),
                kind=args["kind"], fmt=args["fmt"]))
            if not outcome.ok:
                return failure(outcome.error_code)
            self._check()
            if dest != self._destination(args):
                raise Rejected("invalid_destination")
            if os.name == "nt":
                os.rename(tmp, dest)
            else:
                os.link(tmp, dest)
        return dict(ok=True, page_id=args["page_id"], filename=dest.name, fmt=args["fmt"],
                    path=str(dest),
                    shape=list(outcome.shape) if outcome.shape is not None else None,
                    value_label=outcome.value_label)

    def _destination(self, args):
        name = args["filename"]
        fmt = args["fmt"]
        if (args["kind"], fmt) not in {("data", "csv"), ("figure", "pdf")}:
            raise Rejected("unsupported_format")
        if (not re.fullmatch(r"[\w-][\w ()\-]{0,95}\." + fmt, name)
                or re.match(r"(?i)^(con|prn|aux|nul|com\d|lpt\d) *\.", name)
                or self.directory.resolve(strict=True) != self.directory):
            raise Rejected("invalid_destination")
        return self.directory / name

    def _export(self, args):
        dest = self._destination(args)
        if os.path.lexists(dest):
            raise Rejected("file_exists")
        # Publish a completed sibling without an overwrite race.
        with tempfile.TemporaryDirectory(dir=self.directory) as folder:
            tmp = Path(folder) / dest.name
            outcome = export_1d_result(self.window, Result1DExportRequest(
                source_id=args["source_id"], page_id=args["page_id"], output_path=str(tmp),
                kind=args["kind"], fmt=args["fmt"], shared_energy_csv=True))
            if not outcome.ok:
                return failure(outcome.error_code)
            self._check()
            if dest != self._destination(args):
                raise Rejected("invalid_destination")
            if os.name == "nt":
                os.rename(tmp, dest)
            else:
                os.link(tmp, dest)
        return dict(ok=True, page_id=args["page_id"], filename=dest.name, fmt=args["fmt"],
                    path=str(dest))
