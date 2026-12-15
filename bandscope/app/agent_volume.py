"""Volume algorithms: chunked execution in the restricted process, resources, assembly.

A volume algorithm declares which input axes the host may split and how much
neighbourhood each split needs. The host passes one chunk at a time with that
neighbourhood, the algorithm answers with the chunk's own part of every output, and the
host checks each answer against the coordinates it already holds before placing it.
Nothing is sampled, interpolated or padded: a chunk that does not fit its place stops
the run.
"""
from __future__ import annotations

import itertools
import json
import math
import shutil
import tempfile
import time
from pathlib import Path

import numpy as np

from bandscope.agent import sandbox
from bandscope.agent.tools import Rejected
from bandscope.agent.worker_output import FieldSpec, ResultSpec, read_result
from bandscope.app import agent_worker as worker
from bandscope.app.agent_worker import ROLES, VOLUME_KINDS

#: Bytes of one chunk's input. Its float64 answer stays under the 32 MiB result limit.
CHUNK_BYTES = 8 * 1024 ** 2
MAX_VOLUME_INPUT = 2 * 1024 ** 3
MAX_VOLUME_OUTPUT = 1024 ** 3
MIN_FREE_BYTES = 256 * 1024 ** 2


def volume_items(declaration) -> dict:
    """The declared volume outputs, the axes the host may split and the neighbourhood."""
    items = [item for item in worker.output_items(declaration) if item["kind"] in VOLUME_KINDS]
    if not items:
        raise Rejected("invalid_output")
    chunking = declaration.get("chunking") or {}
    split = [role for role in chunking.get("axes") or () if role in ROLES]
    halo = {role: int(value) for role, value in (chunking.get("halo") or {}).items() if role in ROLES}
    if not split or (declaration.get("joint") is True and "T" in split):
        # A joint calculation needs the whole approved scan sequence at every position.
        raise Rejected("invalid_chunking")
    for item in items:
        axes = item["axes"]
        if len(axes) != VOLUME_KINDS[item["kind"]] or len(set(axes)) != len(axes):
            raise Rejected("invalid_output_axes", output=item["name"])
    return {"outputs": items, "split": split, "halo": halo}


def chunk_plan(shape, roles, split, halo, budget) -> list:
    """Inclusive core ranges of every chunk: one block per splittable axis, sized to the budget."""
    size = dict(zip(roles, shape))
    block = {role: (1 if role in split else size[role]) for role in roles}

    def cost(candidate):
        return 4 * math.prod(min(size[role], candidate[role] + 2 * halo.get(role, 0)) for role in roles)

    if cost(block) > budget:
        raise Rejected("input_too_large", chunk_bytes=int(cost(block)), budget=int(budget))
    while True:
        options = []
        for role in split:
            if block[role] >= size[role]:
                continue
            trial = {**block, role: min(size[role], block[role] * 2)}
            if cost(trial) <= budget:
                options.append((trial[role], role, trial))
        if not options:
            break
        # Grow the smallest block first, so the chunks stay balanced.
        options.sort(key=lambda option: (option[0], option[1]))
        block = options[0][2]
    starts = [range(0, size[role], block[role]) for role in roles]
    return [{role: (start[index], min(size[role], start[index] + block[role]) - 1)
             for index, role in enumerate(roles)}
            for start in itertools.product(*starts)]


def estimate_resources(volume, items, directory=None) -> dict:
    """What one run needs before it starts: input, temporary, output, reopened memory, free disk."""
    sizes = {axis["role"]: int(np.asarray(axis["values"]).size) for axis in volume["axes"]}
    output_bytes = sum(4 * math.prod(sizes[role] for role in item["axes"]) for item in items["outputs"])
    free = shutil.disk_usage(str(directory)).free if directory else None
    return {
        "samples": int(np.asarray(volume["data"]).size),
        "input_bytes": int(np.asarray(volume["data"]).nbytes),
        "temp_bytes": int(CHUNK_BYTES * 2),
        "output_bytes": int(output_bytes),
        "reopen_bytes": int(output_bytes * 3 // 2),
        "free_bytes": None if free is None else int(free),
    }


def check_resources(estimate) -> None:
    """Refuse a run that cannot fit, with the sample count it would have to stay under."""
    if estimate["input_bytes"] > MAX_VOLUME_INPUT:
        raise Rejected("resource_limit", kind="input", limit=MAX_VOLUME_INPUT,
                       bytes=estimate["input_bytes"],
                       next_action=f"把范围缩小到约 {MAX_VOLUME_INPUT // 4} 个采样点以内。")
    if estimate["output_bytes"] > MAX_VOLUME_OUTPUT:
        raise Rejected("resource_limit", kind="output", limit=MAX_VOLUME_OUTPUT,
                       bytes=estimate["output_bytes"],
                       next_action=f"把范围缩小到约 {MAX_VOLUME_OUTPUT // 4} 个采样点以内。")
    free = estimate["free_bytes"]
    if free is not None and free < estimate["output_bytes"] + estimate["temp_bytes"] + MIN_FREE_BYTES:
        raise Rejected("resource_limit", kind="disk", limit=MIN_FREE_BYTES, bytes=int(free),
                       next_action="磁盘余量不足：换一个有空间的目录，或缩小范围。")


def select_frames(volume, frames=None, reference=None):
    """The approved scan frames as one volume, and the reference frames beside it.

    Frames are scan-axis indices in the order the user approved them, with the source's
    own coordinates. Nothing is summed or reordered before the algorithm sees the data.
    """
    axes = {axis["role"]: axis for axis in volume["axes"]}
    if "T" not in axes:
        if frames or reference:
            raise Rejected("invalid_range", role="T", reason="no_scan_axis")
        return volume, None
    data, values = volume["data"], np.asarray(axes["T"]["values"])
    size = int(values.size)

    def pick(selection, role):
        if selection is None:
            return list(range(size))
        if (not isinstance(selection, list) or not selection
                or any(isinstance(item, bool) or not isinstance(item, int) or not 0 <= item < size
                       for item in selection)
                or len(set(selection)) != len(selection)):
            raise Rejected("invalid_range", role=role, reason="frames")
        return list(selection)

    chosen = pick(frames, "T")
    selected = {**volume, "data": np.ascontiguousarray(data[..., chosen]),
                "axes": [dict(axis, values=axis["values"][chosen]) if axis["role"] == "T" else dict(axis)
                         for axis in volume["axes"]]}
    if reference is None:
        return selected, None
    wanted = pick(reference, "R")
    return selected, {"data": np.ascontiguousarray(data[..., wanted]), "values": values[wanted]}


def _spec(item, axis_units) -> ResultSpec:
    """The result file of one chunk: the output's values and the coordinates of its axes."""
    fields = [FieldSpec(f"{item['index']}_data", (None,) * len(item["axes"]), dtype="float64",
                        unit=item["unit"] or None, allow_nan=True)]
    for role in item["axes"]:
        fields.append(FieldSpec(f"{item['index']}_{role}", (None,), dtype="float64",
                                unit=axis_units.get(role) or None, coordinate=True))
    return ResultSpec(fields=tuple(fields))


def _chunk(runner, declaration, items, params, data, coords, roles, core, outputs, timeout,
            reference=None, stats=None):
    """Run one chunk and place every output's part where its coordinates say it belongs."""
    origin, stops = [], []
    for position, role in enumerate(roles):
        low, high = core[role]
        halo = items["halo"].get(role, 0)
        start, stop = max(0, low - halo), min(data.shape[position], high + halo + 1)
        origin.append(start)
        stops.append(stop)
    arrays = {
        "data": np.ascontiguousarray(data[tuple(slice(a, b) for a, b in zip(origin, stops))]),
        "core": np.array([[core[role][0], core[role][1]] for role in roles], dtype=np.int64),
        "origin": np.array(origin, dtype=np.int64),
        **coords,
    }
    if reference is not None:
        # The reference frames share the chunk's spatial window; all of them are passed.
        arrays["reference"] = np.ascontiguousarray(
            reference["data"][tuple(slice(a, b) for a, b in zip(origin[:-1], stops[:-1]))])
        arrays["reference_T"] = reference["values"]
    axis_units = {role: str((items["axis_units"].get(role) or "")) for role in roles}
    request = {
        "params": params, "entry": str(declaration.get("entry") or "run"),
        "outputs": [item["name"] for item in items["outputs"]],
        "fields": [[f"{item['index']}_{field}", item["name"], field]
                   for item in items["outputs"] for field in ("data", *item["axes"])],
        "units": {f"{item['index']}_{field}": (item["unit"] if field == "data"
                                                   else axis_units.get(field, ""))
                  for item in items["outputs"] for field in ("data", *item["axes"])},
    }
    with runner.workdir() as work:
        (work / "algorithm.py").write_text(str(declaration.get("source") or ""), encoding="utf-8")
        (work / "request.json").write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        np.savez(work / "input.npz", **arrays)
        handle = runner.start(work, request["entry"], timeout)
        result = runner.wait(handle)
        # An abort may land before the wait starts: the child is then already gone,
        # with the code the job object gives a terminated process.
        if result["state"] == "terminated" or (runner.stopped() and result["exit_code"] == sandbox.TERMINATED):
            if runner.stopped():
                raise Rejected("task_stopped", executed=None)
            raise Rejected("algorithm_timeout", seconds=timeout)
        if result["exit_code"] != 0:
            raise runner.failure(work, result["exit_code"])
        path = work / "result.npz"
        for item, output in zip(items["outputs"], outputs):
            summary = read_result(path, _spec(item, axis_units))
            with np.load(path, allow_pickle=False) as archive:
                values = {name: np.array(archive[name], dtype=np.float64)
                          for name in archive.files if name != "__meta__"}
            part = values[f"{item['index']}_data"]
            expected = tuple(core[role][1] - core[role][0] + 1 for role in item["axes"])
            if part.shape != expected:
                raise Rejected("invalid_shape", output=item["name"], expected=list(expected),
                               shape=list(part.shape))
            for role in item["axes"]:
                low, high = core[role]
                if not np.array_equal(values[f"{item['index']}_{role}"], coords[role][low:high + 1]):
                    raise Rejected("coordinate_mismatch", output=item["name"], axis=role)
            output[tuple(slice(core[role][0], core[role][1] + 1) for role in item["axes"])] = (
                part.astype(np.float32))
            if stats is not None:
                # What one chunk held at once, and what it wrote to the temporary directory.
                stats["peak_bytes"] = max(stats["peak_bytes"], int(arrays["data"].nbytes + part.nbytes))
                stats["temp_bytes"] += int((work / "input.npz").stat().st_size + path.stat().st_size)


def run_volume(runner, declaration, params, volume, *, task=None, budget=CHUNK_BYTES, timeout=None):
    """Run a volume algorithm chunk by chunk; return the assembled, validated outputs."""
    items = volume_items(declaration)
    data = np.ascontiguousarray(volume["data"], dtype=np.float32)
    roles = [str(axis["role"]) for axis in volume["axes"]]
    coords = {str(axis["role"]): np.asarray(axis["values"], dtype=np.float64) for axis in volume["axes"]}
    units = {str(axis["role"]): str(axis.get("unit") or "") for axis in volume["axes"]}
    labels = {str(axis["role"]): str(axis.get("label") or "") for axis in volume["axes"]}
    if (len(set(roles)) != len(roles) or any(role not in ROLES for role in roles)
            or data.ndim != len(roles)
            or any(data.shape[index] != coords[role].size for index, role in enumerate(roles))):
        raise Rejected("invalid_volume")
    items["axis_units"] = units
    reference = volume.get("reference")
    if reference is not None:
        reference = {"data": np.ascontiguousarray(reference["data"], dtype=np.float32),
                     "values": np.asarray(reference["values"], dtype=np.float64)}
        if reference["data"].ndim != data.ndim or reference["data"].shape[:-1] != data.shape[:-1]:
            raise Rejected("invalid_volume")
    plan = chunk_plan(data.shape, roles, items["split"], items["halo"], budget)
    outputs = [np.empty(tuple(coords[role].size for role in item["axes"]), dtype=np.float32)
               for item in items["outputs"]]
    seconds = float(timeout or runner.timeout)
    started, stats = time.monotonic(), {"peak_bytes": 0, "temp_bytes": 0}
    for number, core in enumerate(plan, 1):
        if task is not None:
            task.check()
            task.advance((number - 1) / len(plan), f"分块 {number}/{len(plan)}")
        _chunk(runner, declaration, items, params, data, coords, roles, core, outputs, seconds,
               reference, stats)
    if task is not None:
        task.advance(1.0, "完成")
    results = []
    for item, output in zip(items["outputs"], outputs):
        results.append({
            "name": item["name"], "kind": item["kind"], "label": item["label"], "unit": item["unit"],
            "axes": [{"role": role, "values": coords[role], "unit": units[role], "label": labels[role]}
                     for role in item["axes"]],
            "arrays": {"data": output, **{role: coords[role] for role in item["axes"]}},
            "summary": {"chunks": len(plan), "seconds": round(time.monotonic() - started, 3),
                        **stats, "shape": list(output.shape),
                        "finite": int(np.isfinite(output).sum()), "total": int(output.size),
                        "bytes": int(output.nbytes)},
        })
    return results
