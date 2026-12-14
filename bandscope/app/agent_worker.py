"""Host side of algorithm execution: declared input, restricted process, validated result.

The algorithm source is written into a work directory and executed only inside the
staged AppContainer process; the host never imports it. The result comes back as one
NPZ file that must pass worker_output before any array reaches the application.

An algorithm declares one or more outputs, each of one kind:

    curve_1d   x (coordinate) and y (values)             one curve
    curves_1d  x (coordinate) and y (one row per curve)  a group on a shared axis
    map_2d     x, y (coordinates) and z (values)         a two-dimensional map

Each output is validated on its own: dtype, rank and units by worker_output, then the
lengths that must agree with each other and with the declared curve labels.
"""
from __future__ import annotations

import atexit
from contextlib import contextmanager
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import numpy as np

from bandscope.agent import sandbox
from bandscope.agent.tools import Rejected
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result
from bandscope.app_metadata import APP_NAME, APP_VERSION

DEFAULT_TIMEOUT = 30.0
MAX_INPUT_BYTES = 32 * 1024 ** 2
MAX_OUTPUTS = 8
MAX_CURVES = 64
#: Axis roles of a volume, and the rank of each volume output kind.
ROLES = ("X", "Y", "E", "T")
VOLUME_KINDS = {"volume_3d": 3, "volume_4d": 4}
#: Output kind -> field -> (shape, coordinate, allow_nan).
FIELDS = {
    "curve_1d": {"x": ((None,), True, False), "y": ((None,), False, True)},
    "curves_1d": {"x": ((None,), True, False), "y": ((None, None), False, True)},
    "map_2d": {"x": ((None,), True, False), "y": ((None,), True, False), "z": ((None, None), False, True)},
}

CHILD = r'''
import json
import os
import runpy
import sys

import numpy as np


class Contract(Exception):
    """The algorithm did not keep the declared shape of its answer."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


work, entry = sys.argv[1], sys.argv[2]
with open(os.path.join(work, "request.json"), encoding="utf-8") as handle:
    request = json.load(handle)
with np.load(os.path.join(work, "input.npz"), allow_pickle=False) as archive:
    inputs = {name: archive[name] for name in archive.files}
try:
    namespace = runpy.run_path(os.path.join(work, "algorithm.py"))
    function = namespace.get(entry)
    if not callable(function):
        raise Contract("missing_entry")
    returned = function(inputs, request["params"])
    if not isinstance(returned, dict):
        raise Contract("missing_field")
    single = len(request["outputs"]) == 1
    fields = {}
    for key, output, name in request["fields"]:
        # One output may answer with its fields directly; several answer by output name.
        if single and output not in returned and name in returned:
            values = returned[name]
        else:
            part = returned.get(output)
            if not isinstance(part, dict) or name not in part:
                raise Contract("missing_field")
            values = part[name]
        fields[key] = np.asarray(values, dtype=np.float64)
    # An axis without a unit (an index axis) declares none, rather than an empty unit.
    meta = np.array(json.dumps({"units": {key: unit for key, unit in request["units"].items() if unit}}))
    np.savez(os.path.join(work, "result.npz"), __meta__=meta, **fields)
except Contract as error:
    with open(os.path.join(work, "contract.json"), "w", encoding="utf-8") as handle:
        json.dump({"reason": error.reason}, handle)
    sys.exit(32)
except BaseException as error:
    with open(os.path.join(work, "error.json"), "w", encoding="utf-8") as handle:
        json.dump({"type": type(error).__name__, "message": str(error)[:500]}, handle)
    sys.exit(1)
sys.exit(0)
'''


def verdict_path() -> Path:
    """Where the isolation verification records that this environment passed."""
    override = os.environ.get("BANDSCOPE_ISOLATION_VERDICT", "").strip()
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
    if not base:
        base = str(Path.home() / "AppData" / "Local")
    return Path(base) / APP_NAME / "isolation" / "verdict.json"


#: Items a verification may leave unproven without weakening the boundary: a loopback connect
#: that only times out, a bind that is allowed and a name lookup that is merely recorded.
NON_DECISIVE_UNPROVEN = frozenset({"loopback_blocked", "listener_bind_observed", "dns_observed"})


def isolation_passed() -> bool:
    """True only when a verification for this exact environment recorded a proven boundary."""
    try:
        data = json.loads(verdict_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    unproven = data.get("unproven") if isinstance(data, dict) else None
    return (isinstance(data, dict) and data.get("platform") == sys.platform
            and data.get("frozen") == bool(getattr(sys, "frozen", False))
            and data.get("python") == sys.version.split()[0]
            and data.get("app_version") == APP_VERSION
            and data.get("network_restriction_proven") is True and data.get("failed") == []
            and isinstance(unproven, list) and set(unproven) <= NON_DECISIVE_UNPROVEN)


#: Plot axes of an axis-integral page, by the index of the axis it integrates.
PLOT_KEYS = {0: ("Y", "E"), 1: ("X", "E"), 2: ("X", "Y")}


def page_axes(window, target):
    """Axis keys, units and labels of a two-dimensional page; reads no measured values.

    Only what a confirmation shows: the page's own record and the source's axis metadata.
    A page that does not declare its two plot axes is not a declared input.
    """
    from bandscope.app.analysis_operations import runtime_for
    from bandscope.core.axis_units import axis_label

    spec = target.spec
    params = spec.params if isinstance(getattr(spec, "params", None), dict) else {}
    declared = params.get("plot_axes")
    if isinstance(declared, dict) and declared.get("x_key") and declared.get("y_key"):
        x_key, y_key = str(declared["x_key"]), str(declared["y_key"])
    else:
        index = params.get("axis_index")
        keys = PLOT_KEYS.get(index) if type(index) is int else None
        if keys is None:
            raise Rejected("unsupported_page_kind")
        x_key, y_key = keys
    core = runtime_for(window, target).core
    units = dict(getattr(core, "coord_units", {}) or {})
    sources = dict(getattr(core, "coord_sources", {}) or {})
    return {"page_id": str(spec.page_id), "page_title": str(spec.title), "page_kind": str(spec.page_kind),
            "x_key": x_key, "y_key": y_key,
            "x_unit": str(units.get(x_key) or ""), "y_unit": str(units.get(y_key) or ""),
            "x_label": axis_label(x_key, sources.get(x_key), units.get(x_key)),
            "y_label": axis_label(y_key, sources.get(y_key), units.get(y_key))}


def page_inputs(window, target):
    """Read-only two-dimensional page data, on the axes the confirmation showed."""
    from bandscope.app.analysis_operations import runtime_for

    meta = page_axes(window, target)
    context = runtime_for(window, target)._compute_render_context(target.spec)
    axes = context.get("plot_axes") if isinstance(context, dict) else None
    coords = context.get("coords") if isinstance(context, dict) else None
    if not isinstance(axes, dict) or not isinstance(coords, dict):
        raise Rejected("unsupported_page_kind")
    x_key, y_key = str(axes.get("x_key") or ""), str(axes.get("y_key") or "")
    if (context.get("view") != "2d" or (x_key, y_key) != (meta["x_key"], meta["y_key"])
            or x_key not in coords or y_key not in coords):
        raise Rejected("unsupported_page_kind")
    data = np.asarray(context["data"], dtype=np.float64)
    x = np.asarray(coords[x_key], dtype=np.float64).ravel()
    y = np.asarray(coords[y_key], dtype=np.float64).ravel()
    if data.ndim != 2 or data.shape != (x.size, y.size) or data.nbytes > MAX_INPUT_BYTES:
        raise Rejected("unsupported_page_kind")
    return {"data": data, "x": x, "y": y}, meta


def check_units(declaration, meta) -> None:
    """A parameter or an output bound to a page axis must declare that axis's unit."""
    for item in declaration.get("parameters") or ():
        axis = item.get("axis") if isinstance(item, dict) else None
        if axis in ("x", "y"):
            expected = meta["x_unit" if axis == "x" else "y_unit"]
            if str(item.get("unit", "")) != expected:
                raise Rejected("unit_mismatch", parameter=str(item.get("name")),
                               expected=expected, declared=str(item.get("unit", "")))
    for item in declaration.get("outputs") or ():
        if not isinstance(item, dict):
            continue
        for field, key, axis in (("axis_unit", "x_unit", "x"), ("axis2_unit", "y_unit", "y")):
            declared = str(item.get(field) or "")
            if not declared or (field == "axis2_unit" and item.get("kind") != "map_2d"):
                continue
            if declared != meta[key]:
                raise Rejected("unit_mismatch", output=str(item.get("name")), axis=axis,
                               expected=meta[key], declared=declared)


def output_items(declaration) -> list:
    """The declared outputs, each with its kind, labels and units; a malformed one is refused."""
    raw = declaration.get("outputs") or ()
    if not isinstance(raw, list) or not raw or len(raw) > MAX_OUTPUTS:
        raise Rejected("invalid_output")
    items = []
    for index, item in enumerate(raw):
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind not in FIELDS and kind not in VOLUME_KINDS:
            raise Rejected("invalid_output", index=index)
        labels = item.get("labels")
        if (kind != "curves_1d" or not isinstance(labels, list) or len(labels) > MAX_CURVES
                or not all(isinstance(text, str) and text.strip() and len(text) <= 64
                           for text in labels)):
            labels = []
        items.append({
            "index": index, "name": str(item.get("name") or f"output{index}")[:40], "kind": kind,
            "label": str(item.get("label") or item.get("name") or f"输出 {index + 1}")[:80],
            "unit": str(item.get("unit") or ""), "axis_unit": str(item.get("axis_unit") or ""),
            "axis2_unit": str(item.get("axis2_unit") or ""),
            "axis_label": str(item.get("axis_label") or ""),
            "axis2_label": str(item.get("axis2_label") or ""),
            "labels": [text.strip() for text in labels],
            "axes": [str(role) for role in item.get("axes") or () if isinstance(role, str)],
        })
    return items


def _field_unit(item, field, axes) -> str:
    """The unit one field carries: the page's for an axis, the declaration's for values."""
    if field == "x":
        return axes["x_unit"] if axes else item["axis_unit"]
    if field == "y" and item["kind"] == "map_2d":
        return axes["y_unit"] if axes else item["axis2_unit"]
    return item["unit"]


def result_spec(items, axes=None) -> ResultSpec:
    """The whole result file: every output's fields, named by the output's position."""
    fields = []
    for item in items:
        for field, (shape, coordinate, allow_nan) in FIELDS[item["kind"]].items():
            fields.append(FieldSpec(
                f"{item['index']}_{field}", shape, dtype="float64",
                unit=_field_unit(item, field, axes) or None,
                coordinate=coordinate, allow_nan=allow_nan))
    return ResultSpec(fields=tuple(fields))


def _plain(exc, items):
    """A worker_output refusal with the result file's member name read as output and field."""
    details = dict(exc.details)
    field = details.get("field")
    if isinstance(field, str) and "_" in field:
        prefix, _, name = field.partition("_")
        item = next((entry for entry in items if str(entry["index"]) == prefix), None)
        if item is not None:
            details.pop("field")
            details.update({"output": item["name"], "field": name})
    return Rejected(exc.code, **details)


def _output(item, values, summary, axes) -> dict:
    """One validated output: its arrays, the lengths that had to agree, and its units."""
    index, kind, name = item["index"], item["kind"], item["name"]
    x = values[f"{index}_x"]
    if kind == "map_2d":
        y, z = values[f"{index}_y"], values[f"{index}_z"]
        if z.shape != (x.size, y.size):
            raise Rejected("invalid_shape", output=name, expected=[int(x.size), int(y.size)],
                           shape=[int(size) for size in z.shape])
        arrays, labels = {"x": x, "y": y, "z": z}, [name]
    else:
        y = values[f"{index}_y"]
        if kind == "curve_1d":
            if y.shape != x.shape:
                raise Rejected("invalid_shape", output=name, expected=[int(x.size)],
                               shape=[int(size) for size in y.shape])
            labels = [name]
        else:
            if y.ndim != 2 or y.shape[1] != x.size:
                raise Rejected("invalid_shape", output=name, expected=[int(x.size)],
                               shape=[int(size) for size in y.shape])
            labels = item["labels"] or [f"曲线 {n + 1}" for n in range(y.shape[0])]
            if y.shape[0] != len(labels):
                raise Rejected("invalid_shape", output=name, curves=int(y.shape[0]),
                               labels=len(labels))
        arrays = {"x": x, "y": y}
    return {
        "name": name, "kind": kind, "label": item["label"], "unit": item["unit"],
        "axis_unit": axes["x_unit"] if axes else item["axis_unit"],
        "axis2_unit": (axes["y_unit"] if axes else item["axis2_unit"]) if kind == "map_2d" else "",
        "labels": labels,
        "x_label": axes["x_label"] if axes else item["axis_label"],
        "y_label": (axes["y_label"] if axes else item["axis2_label"]) if kind == "map_2d" else "",
        "arrays": arrays,
        "summary": {field: summary["fields"][f"{index}_{field}"] for field in FIELDS[kind]},
    }


class IsolatedRunner:
    """Runs one algorithm revision in the staged AppContainer and validates its results."""

    def __init__(self, root=None, *, timeout=DEFAULT_TIMEOUT):
        self.root = Path(root) if root is not None else Path(tempfile.gettempdir()) / "bandscope-algorithm"
        self.timeout = float(timeout)
        self._base = None
        self._sandbox = None
        self._abort = False
        self._seconds = float(timeout)
        atexit.register(self._close_at_exit)

    def _ensure(self):
        if self._sandbox is not None:
            return
        if not sandbox.available():
            raise Rejected("isolation_unavailable")
        self.root.mkdir(parents=True, exist_ok=True)
        self._base = Path(tempfile.mkdtemp(prefix="session-", dir=self.root))
        runtime = sandbox.stage_runtime(self._base / "runtime")
        self._sandbox = sandbox.Sandbox(runtime)
        sandbox.grant(self._sandbox.sid, self._base / "runtime", "(OI)(CI)(RX)")

    def close(self):
        """Release the temporary profile, the job and the staged runtime."""
        if self._sandbox is not None:
            self._sandbox.close()
            self._sandbox = None
        if self._base is not None:
            shutil.rmtree(self._base, ignore_errors=True)
            self._base = None

    def _close_at_exit(self):
        # A profile left behind would outlive the process; an error at exit has no reader.
        try:
            self.close()
        except Exception:
            pass

    def __call__(self, declaration, revision, params, target, window=None):
        """Run on one page's declared input; axes carry the units the confirmation showed."""
        inputs, meta = page_inputs(window, target)
        check_units(declaration, meta)
        return self.run(declaration, params, inputs, axes=meta)

    def run(self, declaration, params, inputs, *, axes=None, timeout=None):
        """Execute the declared source on numeric inputs; return the validated outputs."""
        self._ensure()
        items = output_items(declaration)
        arrays = {name: np.asarray(value, dtype=np.float64) for name, value in inputs.items()}
        if sum(array.nbytes for array in arrays.values()) > MAX_INPUT_BYTES:
            raise Rejected("input_too_large")
        seconds = float(timeout or self.timeout)
        with self.workdir() as work:
            (work / "algorithm.py").write_text(str(declaration.get("source") or ""), encoding="utf-8")
            request = {
                "params": params, "entry": str(declaration.get("entry") or "run"),
                "outputs": [item["name"] for item in items],
                "fields": [[f"{item['index']}_{field}", item["name"], field]
                           for item in items for field in FIELDS[item["kind"]]],
                "units": {f"{item['index']}_{field}": _field_unit(item, field, axes)
                          for item in items for field in FIELDS[item["kind"]]},
            }
            (work / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
            np.savez(work / "input.npz", **arrays)
            handle = self.start(work, request["entry"], seconds)
            result = self.wait(handle)
            if result["state"] == "terminated":
                raise Rejected("algorithm_timeout", seconds=seconds)
            if result["exit_code"] != 0:
                raise self.failure(work, result["exit_code"])
            path = work / "result.npz"
            try:
                summary = read_result(path, result_spec(items, axes))
            except Rejected as exc:
                raise _plain(exc, items) from None
            with np.load(path, allow_pickle=False) as data:
                values = {name: np.array(data[name], dtype=np.float64) for name in summary["fields"]}
            return [_output(item, values, summary, axes) for item in items]

    def run_volume(self, declaration, params, volume, *, task=None, budget=None, timeout=None):
        """Run a volume algorithm chunk by chunk; the rules are in agent_volume."""
        from bandscope.app.agent_volume import CHUNK_BYTES, run_volume

        return run_volume(self, declaration, params, volume, task=task,
                          budget=CHUNK_BYTES if budget is None else budget, timeout=timeout)

    @contextmanager
    def workdir(self):
        """A private directory only the restricted process may write in."""
        self._ensure()
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._base))
        try:
            sandbox.lower_integrity(work)
            sandbox.grant(self._sandbox.sid, work, "(OI)(CI)(M)")
            yield work
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def start(self, work, entry, seconds):
        """Start one run on the files already written in work; returns its process handle."""
        self._abort = False
        self._seconds = float(seconds)
        _pid, handle = self._sandbox.start(CHILD, [str(work), str(entry)], str(work))
        return handle

    def wait(self, handle):
        """Wait for the run started by start(); a deadline or an abort terminates it."""
        return self._sandbox.wait(handle, int(self._seconds * 1000))

    def abort(self):
        """Stop the run in flight; the wait that follows reports it as stopped."""
        self._abort = True
        if self._sandbox is not None:
            try:
                self._sandbox.terminate()
            except OSError:
                pass

    def stopped(self) -> bool:
        """Whether the run that just ended was stopped by abort()."""
        return bool(self._abort)

    def failure(self, work, code):
        return self._failure(work, code)

    @staticmethod
    def _failure(work, code):
        def read(name):
            try:
                return json.loads((work / name).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None

        error, contract = read("error.json"), read("contract.json")
        if isinstance(error, dict) and error.get("type"):
            return Rejected("algorithm_failed", exception=str(error["type"])[:64],
                            message=str(error.get("message", ""))[:300])
        if isinstance(contract, dict) and contract.get("reason") in ("missing_entry", "missing_field"):
            return Rejected("algorithm_contract", reason=str(contract["reason"]))
        return Rejected("worker_crashed", exit_code=int(code))
