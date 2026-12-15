"""Synthetic fixtures, temporary verdicts and a fake restricted runner for oneshot tests.

Nothing here reads experimental data, user settings, installed plugins or a real verdict.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import numpy as np


def valid_verdict(path, **overrides):
    """Write a temporary verdict for this exact environment; never the user's verdict."""
    from bandscope.app_metadata import APP_VERSION
    payload = {
        "platform": sys.platform,
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "app_version": APP_VERSION,
        "network_restriction_proven": True,
        "failed": [],
        "unproven": [],
    }
    payload.update(overrides)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload), encoding="utf-8")
    return target


@contextmanager
def verdict_environment(path):
    previous = os.environ.get("BANDSCOPE_ISOLATION_VERDICT")
    os.environ["BANDSCOPE_ISOLATION_VERDICT"] = str(path)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop("BANDSCOPE_ISOLATION_VERDICT", None)
        else:
            os.environ["BANDSCOPE_ISOLATION_VERDICT"] = previous


def install_verdict_environment(path):
    """Set the verdict override and return a restore callable for addCleanup."""
    previous = os.environ.get("BANDSCOPE_ISOLATION_VERDICT")
    os.environ["BANDSCOPE_ISOLATION_VERDICT"] = str(path)

    def restore():
        if previous is None:
            os.environ.pop("BANDSCOPE_ISOLATION_VERDICT", None)
        else:
            os.environ["BANDSCOPE_ISOLATION_VERDICT"] = previous

    return restore


def write_source(path, *, shape=(4, 5, 6, 3), seed=11, coordinates=None):
    """Write one synthetic source NPZ; returns the float32 data array as saved."""
    data = np.random.default_rng(seed).uniform(0.5, 2.0, size=shape).astype(np.float32)
    payload = {}
    if len(shape) == 3:
        roles = ["X", "Y", "E"]
        payload["sample"] = data
    elif len(shape) == 4:
        roles = ["X", "Y", "E", "T"]
        payload["sample"] = data
    else:
        raise ValueError("expected a 3D or 4D synthetic source")
    coordinates = dict(coordinates or {})
    kx = coordinates.get("X", np.linspace(-1.0, 1.0, shape[0]))
    ky = coordinates.get("Y", np.linspace(-2.0, 2.0, shape[1]))
    energy = coordinates.get("E", np.linspace(1.0, -1.0, shape[2]))
    payload.update({"kx": np.asarray(kx, dtype=np.float64),
                    "ky": np.asarray(ky, dtype=np.float64),
                    "E": np.asarray(energy, dtype=np.float64),
                    "axis_mapping_version": 1,
                    "axis_order": np.asarray(roles)})
    if len(shape) == 4:
        delay = coordinates.get("T", np.linspace(-5.0, 3.0, shape[3]))
        payload["time"] = np.asarray(delay, dtype=np.float64)
    target = Path(path)
    np.savez(str(target), **payload)
    return data


def write_result_file(work, request, values):
    """Write a child-protocol result.npz for the declared outputs present in values."""
    work_path = Path(work)
    payload = {}
    units = {}
    present = set()
    for item in request["outputs"]:
        name = item["name"]
        if name in values:
            payload[item["field"]] = np.asarray(values[name], dtype=np.float64)
            present.add(item["field"])
            if item.get("unit"):
                units[item["field"]] = item["unit"]
    payload["__meta__"] = np.array(json.dumps({"units": units}))
    np.savez(str(work_path / "result.npz"), **payload)
    return payload


def write_child_json(work, name, payload):
    (Path(work) / name).write_text(json.dumps(payload), encoding="utf-8")


def read_fake_inputs(work):
    """Read the host's request/input files inside a fake child; test-side view only."""
    work_path = Path(work)
    request = json.loads((work_path / "request.json").read_text(encoding="utf-8"))
    with np.load(str(work_path / "input.npz"), allow_pickle=False) as archive:
        stored = {name: np.array(archive[name]) for name in archive.files}
    inputs = {}
    for spec in request["inputs"]:
        number = spec["index"]
        axes = []
        for position, meta in enumerate(spec.get("axes") or []):
            axis = dict(meta)
            axis["values"] = stored[f"{number}_a{position}"]
            axis["indices"] = stored[f"{number}_i{position}"]
            axes.append(axis)
        item = {"kind": spec["kind"], "data": stored[f"{number}_data"], "axes": axes}
        if spec.get("labels") is not None:
            item["labels"] = list(spec["labels"])
        if spec.get("has_reference"):
            ref_axes = []
            for position, meta in enumerate(spec.get("reference_axes") or []):
                axis = dict(meta)
                axis["values"] = stored[f"{number}_ref_a{position}"]
                axis["indices"] = stored[f"{number}_ref_i{position}"]
                ref_axes.append(axis)
            item["reference"] = {"data": stored[f"{number}_ref"], "axes": ref_axes,
                                 "indices": stored[f"{number}_ref_indices"]}
        inputs[spec["name"]] = item
    return request, stored, inputs


class FakeRunner:
    """A restricted-runner stand-in answering each phase through a test handler.

    handler(work, request, call_index) may write child files and return a dict:
      {"state": "exited"|"terminated", "exit_code": int}
    or None for a successful exit; {"timeout": True} simulates a deadline;
    {"cancel_wait": True} waits until the cancelled callable turns true.
    """

    def __init__(self, handler):
        self.handler = handler
        self.calls = []
        self.work_paths = []
        self.closed = False
        self._stopped = False
        self._handler_error = None
        self._temp_root = Path(tempfile.mkdtemp(prefix="fake-oneshot-"))

    @contextmanager
    def workdir(self):
        work = Path(tempfile.mkdtemp(prefix="work-", dir=self._temp_root))
        self.work_paths.append(work)
        try:
            yield work
        finally:
            shutil.rmtree(str(work), ignore_errors=True)

    def start(self, work, seconds):
        self.calls.append({"work": Path(work), "seconds": float(seconds)})
        return len(self.calls) - 1

    def wait(self, handle, cancelled=None):
        call = self.calls[handle]
        work = call["work"]
        request = json.loads((work / "request.json").read_text(encoding="utf-8"))
        outcome = self.handler(work, request, handle)
        if outcome is None:
            return {"state": "exited", "exit_code": 0}
        if outcome.get("cancel_wait"):
            while cancel_bool(cancelled) is False:
                time.sleep(0.005)
            self._stopped = True
            return {"state": "terminated", "exit_code": 50}
        if outcome.get("timeout"):
            return {"state": "terminated", "exit_code": 50}
        return {"state": str(outcome.get("state", "exited")),
                "exit_code": int(outcome.get("exit_code", 0))}

    def stopped(self):
        return bool(self._stopped)

    def abort(self):
        self._stopped = True

    def close(self):
        self.closed = True
        shutil.rmtree(str(self._temp_root), ignore_errors=True)


def cancel_bool(cancelled):
    if cancelled is None:
        return False
    try:
        return bool(cancelled())
    except Exception:
        return True
