"""Window-scoped, GUI-thread entry for local and MCP analysis calls."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

import numpy as np

from bandscope.agent.tools import TOOLS, Rejected, failure
from bandscope.app.agent_workspace import create_result, manage_view
from bandscope.ui.view_grid import MAX_VIEWS
from bandscope.app.analysis_operations import (
    EdcAnalysisRequest, resolve_target, run_selection_edc, runtime_for,
)
from bandscope.app.result_export_operations import Result1DExportRequest, export_1d_result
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
    label = axis_label(key, core.coord_sources.get(key), core.coord_units.get(key))
    return {"label": label, "count": int(values.size),
            "range": [float(finite.min()), float(finite.max())] if finite.size else None}


class AgentSession:
    """One grant, scoped to explicitly selected sources and one output directory."""

    def __init__(self, window, sources, directory=None, *, mode="auto", confirm=None):
        if mode not in MODES:
            raise ValueError("Unknown permission level")
        self.window = window
        self.confirm = confirm
        self.active = True
        self.history = {}
        self.busy = False
        self.copied_curve = None
        self.cancelled = lambda: False
        self.update(sources, directory, mode)

    def update(self, sources, directory, mode):
        """Apply a changed grant to the live session; the next call already sees it."""
        self.sources = frozenset(sources)
        self.directory = Path(directory).resolve(strict=True) if directory else None
        self.mode = mode

    def revoke(self):
        self.active = False
        self.history.clear()
        self.copied_curve = None

    def available(self):
        return {k: v for k, v in TOOLS.items()
                if self.active and (self.directory or k != "export_1d")}

    def _check(self):
        if not self.active or self.cancelled():
            raise Rejected("revoked")

    def call(self, name, args):
        if self.busy:
            return failure("busy")
        self.busy = True
        try:
            self._check()
            if name not in self.available():
                return failure("not_authorized")
            TOOLS[name].validate(args)
            key = args.get("request_id")
            if key in self.history:
                digest, result = self.history[key]
                return result if digest == _digest([name, args]) else failure("request_conflict")
            if len(self.history) >= 512:
                return failure("session_limit")
            if name != "get_workspace" and args["source_id"] not in self.sources:
                return failure("not_authorized")
            if name == "export_1d":
                self._destination(args)
            if self.mode == "ask" or (self.mode == "auto" and
                                      (name == "export_1d" or args.get("action") == "delete_page")):
                if not self.confirm or not self.confirm(name, args):
                    return failure("declined")
            self._check()
            result = self._execute(name, args)
            if key and result["ok"]:
                self.history[key] = (_digest([name, args]), result)
            return result
        except (Rejected, EdcOperationError) as exc:
            return failure(exc.code)
        except FileExistsError:
            return failure("file_exists")
        except OSError:
            return failure("io_error")
        except Exception:
            # No exception text: upstream diagnostics can contain filenames or user labels.
            return failure("operation_failed")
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
            actions.append("run_selection_edc")
        if self.directory and spec.page_kind in CURVE_1D_PAGE_KINDS:
            actions.append("export_1d")
        # Exclude transient view and widget state.
        state = {k: v for k, v in params.items() if k not in ("control_state", "camera")}
        revision = _digest([
            target.source_id, spec.page_id, spec.page_kind, id(core), spec.data_scope_id,
            self.window._session_denoise_generation(target.session),
            getattr(runtime, "_scope_generation", 0), float(runtime.rotation_angle or 0),
            {k: core.coords[k] for k in axes}, axes, state,
            selectors.creation_revision(spec.page_id), list(entries.values()),
        ])
        return dict(ok=True, source_id=target.source_id, page_id=spec.page_id,
                    kind=spec.page_kind, axes=axes, revision=revision, actions=actions,
                    selection_ids=list(entries), time_interval=interval)

    def _execute(self, name, args):
        if name == "get_workspace":
            return self._workspace()
        sid, pid = args["source_id"], args["page_id"]
        target = resolve_target(self.window, EdcAnalysisRequest(sid, pid))
        if name == "manage_view":
            return manage_view(self.window, target, args)
        if name in ("create_result", "inspect_controls", "operate_control"):
            if not target.is_current_page or not self.window.left_workspace.view_for_page(pid):
                raise Rejected("stale_target")
            if name == "create_result":
                return create_result(self, target, args["action"], args.get("axis", "E"))
            from bandscope.app.agent_controls import controls
            return controls(self, name, args)
        entries = {str(e.selection_id): e for e in
                   self.window.selection_controller.page_selections.entries_for_page(pid)}
        page = self._describe(target, entries)
        if name == "describe_page":
            return page
        if args["revision"] != page["revision"]:
            raise Rejected("stale_target")
        if name not in page["actions"]:
            raise Rejected("unsupported_page_kind")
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
