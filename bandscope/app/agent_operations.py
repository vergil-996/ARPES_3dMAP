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
from dataclasses import replace
from pathlib import Path

import numpy as np

from bandscope.agent.grants import REAL, SEND, checked, default_scopes, missing_scopes
from bandscope.agent.recovery import fingerprint, operation_key
from bandscope.agent.runs import RunLog, StepRecord, status_of
from bandscope.agent.tasks import TaskRegistry
from bandscope.agent.tools import (
    TOOLS, TARGET, LIBRARY_TOOLS, Rejected, catalog_digest, failure, invalid, is_write, required_scopes,
)
from bandscope.app.agent_memory import TaskMemory, remember, stale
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


MODES = ("ask", "auto", "always")


def _digest(value):
    def convert(obj):
        if isinstance(obj, np.ndarray):
            return hashlib.sha256(obj.tobytes()).hexdigest()
        return repr(obj)
    return hashlib.sha256(json.dumps(value, default=convert, sort_keys=True).encode()).hexdigest()[:24]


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


class AgentSession:
    """One grant, scoped to explicitly selected sources and one output directory."""

    def __init__(self, window, sources, directory=None, *, mode="auto", confirm=None, approve_image=None,
                 memory=None, show_preview=None, goal="", scopes=None, extra_scopes=()):
        if mode not in MODES:
            raise ValueError("Unknown permission level")
        self.window = window
        self.confirm = confirm
        self.approve_image = approve_image
        self.show_preview = show_preview
        self.results = {}
        self._plots = {}
        self._outgoing = {}
        self._image_bytes = 0
        self.active = True
        self.history = {}
        self.busy = False
        self.copied_curve = None
        self.cancelled = lambda: False
        self.local = memory is not None
        self._epoch = 0
        self._fixed_scopes = None if scopes is None else checked(scopes)
        self._extra_scopes = checked(extra_scopes)
        self._depth = 0
        self.flow_runs = {}
        self.runs = RunLog("run-" + secrets.token_hex(8), goal=goal, catalog=catalog_digest())
        self.tasks = TaskRegistry()
        self.update(sources, directory, mode)
        window.__dict__.setdefault("_analysis_grants", weakref.WeakSet()).add(self)
        if self.local:
            self.memory = memory

    def update(self, sources, directory, mode):
        """Apply a changed grant to the live session; the next call already sees it."""
        self._reset()
        self.sources = frozenset(sources)
        self.directory = Path(directory).resolve(strict=True) if directory else None
        self.mode = mode
        self._note_grant()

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
        self.flow_runs.clear()
        self.tasks.cancel_all()
        # A grant is one making task: its synthetic test budget starts over with it.
        self.synthetic_tests = 0
        self.task_results = {}

    def _note_grant(self):
        granted = default_scopes(self.sources, self.directory, self.approve_image) | self._extra_scopes
        self.scopes = self._fixed_scopes if self._fixed_scopes is not None else granted
        self.runs.grant(self._epoch, sources=sorted(self.sources), has_directory=self.directory is not None,
                        mode=self.mode, scopes=self.scopes)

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
        tools = {k: v for k, v in TOOLS.items()
                 if self.active and not missing_scopes(self.scopes, v.scopes)
                 and (self.directory or k not in ("export_1d", "export_map"))
                 and (self.approve_image or k != "observe_plot")}
        if self.local and "observe_plot" in tools:
            tool = tools["observe_plot"]
            tools["observe_plot"] = replace(tool, required=tuple(TARGET), description=tool.description +
                " For an initial read of an explicit page you may omit revision. Never guess it. "
                "For image_id use its original revision, even across turns.")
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
                result = self._call(name, args, trace)
            finally:
                self._depth -= 1
        self._record(name, args, result, started, epoch, trace)
        return result

    def step(self, name, args):
        """One step of a flow the host is already running; it shares the outer call's guard."""
        started, epoch, trace = time.time(), self._epoch, {"executed": False}
        self._depth += 1
        try:
            result = self._call(name, args, trace)
        finally:
            self._depth -= 1
        self._record(name, args, result, started, epoch, trace)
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

    def _call(self, name, args, trace):
        # Only the outermost call owns the re-entrancy guard; a flow runs its steps inside it.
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
                return failure("not_authorized")
            tools[name].validate(args)
            missing = missing_scopes(self.scopes, required_scopes(name, args))
            if missing:
                if missing == (SEND,):
                    return failure("image_declined")
                return failure("not_authorized", missing_scopes=list(missing))
            if "source_id" in args and args["source_id"] not in self.sources:
                return failure("not_authorized")
            if "revision" in args and not re.fullmatch(r"[0-9a-f]{24}", args["revision"]):
                raise stale("invalid_revision", "先调用 describe_page，下一批使用真实 revision，禁止占位符。",
                            decision=False)
            key = args.get("request_id")
            if key in self.history:
                digest, result = self.history[key]
                return result if digest == _digest([name, args]) else failure("request_conflict")
            if len(self.history) >= 512:
                return failure("session_limit")
            write = is_write(name, args)
            if write and self.memory.uncertain:
                return failure("write_unknown", executed=False)
            step = operation_key(name, args) if write else None
            if name == "commit_result" and args["result_id"] in self.results:
                # New trial IDs must not defeat deduplication of the same frozen measurement.
                step = fingerprint([name, args["revision"], args["artifact"],
                                    self.results[args["result_id"]].options])
            if write and step in self.memory.writes:
                return failure("repeated_operation", executed=False, next_action="已核对原结果，请继续下一步。")
            destination = None
            if name in ("export_1d", "export_map"):
                destination = self._destination(args)
            # Images and scientific submissions need the rendered plot or measured values
            # on the approval card. Ask once, when those are available.
            sends_image = name == "observe_plot" or (name == "preview" and args.get("image"))
            if (self.mode == "ask" and not sends_image and name != "commit_result") or (
                    self.mode == "auto" and (name in ("export_1d", "export_map")
                                              or args.get("action") == "delete_page")):
                locked = None
                if write and "revision" not in args:
                    locked = self._execute("describe_page", args)
                if not self.confirm or not self.confirm(name, args):
                    return failure("declined")
                if locked:
                    self.recheck(locked)
            self._check()
            if write and "source_id" in args:
                source = self.window.source_manager.get(args["source_id"])
                if source is None:
                    return failure("source_not_found", executed=False)
                original_pages = set(source.page_ids)
                writing = True
            trace["executed"] = True
            result = self._execute(name, args)
            self._check()
            if key and result["ok"]:
                self.history[key] = (_digest([name, args]), result)
                if write and "page_id" in args and name not in LIBRARY_TOOLS and (
                        self.local or name == "commit_result"):
                    self.memory.completed(step, name, args, result, destination)
            return result
        except Rejected as exc:
            return exc.receipt()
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

    def library(self):
        """The window's personal plugin library, or None when the host has none."""
        return self.window.__dict__.get("_personal_library")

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
        if name in LIBRARY_TOOLS:
            from bandscope.app.agent_flows import library_call
            return library_call(self, name, args)
        if name == "task_status":
            self.tasks.reap()
            status = self.tasks.query(args["task_id"])
            if status is None:
                return failure("unknown_task", task_id=str(args["task_id"])[:64], executed=False)
            return dict(ok=True, **status, result=self.task_results.get(str(args["task_id"])))
        if name == "task_stop":
            return dict(ok=self.tasks.cancel(args["task_id"]), task_id=str(args["task_id"])[:64],
                        executed=False)
        if name == "get_workspace":
            return self._workspace()
        sid, pid = args["source_id"], args["page_id"]
        target = resolve_target(self.window, EdcAnalysisRequest(sid, pid))
        if name == "manage_view":
            return manage_view(self.window, target, args)
        if name in ("create_result", "inspect_controls", "operate_control"):
            if not target.is_current_page or not self.window.left_workspace.view_for_page(pid):
                raise stale("focus_changed", "目标页已失焦，请核对原页，不能改用焦点页。", field="page_id")
            if name == "create_result":
                return create_result(self, target, args["action"], args.get("axis", "E"))
            from bandscope.app.agent_controls import controls
            return controls(self, name, args)
        entries = {str(e.selection_id): e for e in
                   self.window.selection_controller.page_selections.entries_for_page(pid)}
        page = self._describe(target, entries)
        if name == "describe_page":
            return page
        self.memory.check_revision(args.get("revision", page["revision"]), page["revision"])
        if name not in page["actions"]:
            raise Rejected("unsupported_page_kind")
        if name == "observe_plot":
            return self._observe(target, page, args)
        if name in ("measure", "preview", "commit_result"):
            from bandscope.app.agent_analysis import analysis_call
            return analysis_call(self, target, name, page, args)
        if name == "export_1d":
            return self._export(args)
        if name == "export_map":
            return self._export_map(args)
        ids = args.get("selection_ids", list(entries))
        if not ids or not set(ids).issubset(entries):
            raise Rejected("invalid_selection" if ids else "no_selections")
        outcome = run_selection_edc(self.window, EdcAnalysisRequest(
            sid, pid, selections=[entries[i] for i in ids],
            register=args.get("register", False), activate=False, commit_active_edits=False))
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
            if not reference or reference[0] != page["revision"]:
                raise stale("image_expired", "图片引用已过期，重新核对原页并按原层号取图，不沿用旧点。",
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
            if not reference or reference[0] != page["revision"]:
                raise stale("image_expired", "图片引用已过期，重新核对原页后取整图。",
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
        self.memory.check_revision(page["revision"], current["revision"])

    @property
    def needs_image_confirmation(self):
        return self.mode != "always"

    def approve_plot(self, page, png, panels, metadata, redrawn=False, *, origin=None, tool="observe_plot"):
        # A supported recipient and an open image channel are required even in always mode.
        if not self.approve_image:
            raise Rejected("image_declined")
        if len(self._plots) >= 16 or len(self._outgoing) >= 4:
            raise Rejected("plot_limit")
        if len(png) > 2 * 1024**2 or self._image_bytes + len(png) > 12 * 1024**2:
            raise Rejected("plot_limit")
        if self.needs_image_confirmation and not self.approve_image(png, {**page, **metadata, "tool": tool}):
            self.approve_image = None
            self._outgoing.clear()
            raise Rejected("image_declined")
        self.recheck(page)
        if origin is not None:
            from bandscope.app.agent_analysis import require_temporary
            require_temporary(self, page, origin)
        image_id = secrets.token_hex(12)
        self._plots[image_id] = (page["revision"], panels, origin)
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
                    shape=list(outcome.shape) if outcome.shape is not None else None,
                    value_label=outcome.value_label)

    def _destination(self, args):
        name = args["filename"]
        fmt = args["fmt"]
        if (args["kind"], fmt) not in {("data", "csv"), ("figure", "pdf")}:
            raise Rejected("unsupported_format")
        if (not re.fullmatch(r"[\w-][\w -]{0,95}\." + fmt, name)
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
        return dict(ok=True, page_id=args["page_id"], filename=dest.name, fmt=args["fmt"])
