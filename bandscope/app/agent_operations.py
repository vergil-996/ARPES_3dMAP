"""Window-scoped, GUI-thread entry for local and MCP analysis calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import tempfile
import weakref
from dataclasses import replace
from pathlib import Path

import numpy as np

from bandscope.agent.recovery import fingerprint, operation_key
from bandscope.agent.tools import TOOLS, TARGET, Rejected, failure, invalid, is_write
from bandscope.app.agent_memory import TaskMemory, remember, stale
from bandscope.app.agent_workspace import create_result, manage_view
from bandscope.ui.view_grid import MAX_VIEWS
from bandscope.app.analysis_operations import (
    EdcAnalysisRequest, resolve_target, run_selection_edc, runtime_for,
)
from bandscope.app.result_export_operations import Result1DExportRequest, display_flip_for_target, export_1d_result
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


class AgentSession:
    """One grant, scoped to explicitly selected sources and one output directory."""

    def __init__(self, window, sources, directory=None, *, mode="auto", confirm=None, approve_image=None,
                 memory=None, show_preview=None):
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
        self.update(sources, directory, mode)
        window.__dict__.setdefault("_analysis_grants", weakref.WeakSet()).add(self)
        if self.local:
            self.memory = memory

    def update(self, sources, directory, mode):
        """Apply a changed grant to the live session; the next call already sees it."""
        self._epoch += 1
        if hasattr(self, "memory"):
            self.memory.clear()
        self.memory = TaskMemory()
        self.history.clear()
        self.results.clear()
        self.copied_curve = None
        self._image_bytes = 0
        self.sources = frozenset(sources)
        self.directory = Path(directory).resolve(strict=True) if directory else None
        self.mode = mode
        self._plots.clear()
        self._outgoing.clear()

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

    def available(self):
        tools = {k: v for k, v in TOOLS.items()
                 if self.active and (self.directory or k != "export_1d")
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
            if name != "get_workspace" and args["source_id"] not in self.sources:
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
            if name == "export_1d":
                destination = self._destination(args)
            # Images and scientific submissions need the rendered plot or measured values
            # on the approval card. Ask once, when those are available.
            sends_image = name == "observe_plot" or (name == "preview" and args.get("image"))
            if (self.mode == "ask" and not sends_image and name != "commit_result") or (
                    self.mode == "auto" and (name == "export_1d" or args.get("action") == "delete_page")):
                locked = None
                if write and "revision" not in args:
                    locked = self._execute("describe_page", args)
                if not self.confirm or not self.confirm(name, args):
                    return failure("declined")
                if locked:
                    self.recheck(locked)
            self._check()
            if write:
                source = self.window.source_manager.get(args["source_id"])
                if source is None:
                    return failure("source_not_found", executed=False)
                original_pages = set(source.page_ids)
                writing = True
            result = self._execute(name, args)
            self._check()
            if key and result["ok"]:
                self.history[key] = (_digest([name, args]), result)
                if write and (self.local or name == "commit_result"):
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
                created = sorted(set(source.page_ids) - original_pages) if source else []
                return failure("write_unknown", executed=None, requires_user=True,
                               new_page_ids=created, destination_exists=bool(destination and destination.exists()),
                               next_action="无法确认写入结果，请核对工作区或导出目录，禁止换编号重试。")
            return failure("io_error" if isinstance(exc, OSError) else "operation_failed")
        finally:
            self.busy = False

    def _workspace(self):
        manager = self.window.source_manager
        ws = self.window.left_workspace
        sources = []
        for source in manager:
            sid = source.session_id
            if sid not in self.sources or manager.is_closing(sid):
                continue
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
        interval = params.get("time_interval") or {}
        interval = {k: float(interval[k]) for k in ("low", "up") if k in interval}
        actions = ["manage_view"]
        if target.is_current_page:
            actions.extend(["inspect_controls", "operate_control", "create_result"])
        if spec.page_kind == "home" or spec.page_kind in AXIS_PAGE_KINDS:
            actions.extend(("run_selection_edc", "measure", "preview", "commit_result"))
        if self.approve_image and (spec.page_kind == "home" or spec.page_kind in AXIS_PAGE_KINDS
                                   or spec.page_kind in CURVE_1D_PAGE_KINDS):
            actions.append("observe_plot")
        if self.directory and spec.page_kind in CURVE_1D_PAGE_KINDS:
            actions.append("export_1d")
        # Exclude transient view and widget state.
        state = {k: v for k, v in params.items() if k not in ("control_state", "camera")}
        parts = dict(
            target=(target.source_id, spec.page_id), instance=(id(target.session), id(core), id(core.raw_data)),
            scan=_digest([interval, runtime._time_indices_for_spec(spec)]),
            axes=_digest([{k: core.coords[k] for k in axes}, axes, display_flip_for_target(self.window, target)]),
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
