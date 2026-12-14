"""Fixed reference task for the plugin-creation baseline.

Two deterministic synthetic sources, two boxes on A while the user keeps looking at B,
and an EDC computed straight from the file with NumPy. The built-in assistant and an
MCP client must both reproduce it, keep the result on A and leave B untouched.

The expected values are computed here without importing BandScope: the documented rule
is an inclusive sample range rounded outward, summed over X/Y per energy.
"""
from __future__ import annotations

import hashlib

import numpy as np

#: X, Y, E, T of both sources.
SHAPE = (6, 7, 8, 3)
#: Inclusive delay-frame range a freshly loaded home page shows.
FRAMES = (0, 0)
#: Physical boxes on A in X, Y, E order: (x0, x1, y0, y1, e0, e1). Both share one
#: energy window, as a multi-curve EDC needs for a shared energy axis.
SELECTIONS = (
    (-0.9, -0.3, -1.5, 0.5, -0.8, 0.6),
    (0.2, 0.8, 0.0, 1.8, -0.8, 0.6),
)
FILENAMES = {"csv": "reference.csv", "pdf": "reference.pdf"}
REQUEST_IDS = {"edc": "ref-edc", "csv": "ref-csv", "pdf": "ref-pdf"}


def write_source(path, kind):
    """Write one deterministic 4D source. A and B differ in peak position and height."""
    kx = np.linspace(-1.0, 1.0, SHAPE[0])
    ky = np.linspace(-2.0, 2.0, SHAPE[1])
    energy = np.linspace(1.0, -1.0, SHAPE[2])  # descending, as in an ARPES file
    delay = np.array([-5.0, -2.0, 3.0])
    x, y, e, t = np.meshgrid(kx, ky, energy, delay, indexing="ij")
    background = 0.10 + 0.05 * (x + 1.0) + 0.02 * (y + 2.0)
    if kind == "A":
        peak = np.exp(-((e - 0.10) / 0.25) ** 2) * (1.0 + 0.1 * t)
    else:
        peak = np.exp(-((e + 0.40) / 0.20) ** 2) * (2.0 - 0.1 * t)
    np.savez(path, sample=(background + peak).astype(np.float32), kx=kx, ky=ky, E=energy, time=delay,
             axis_mapping_version=1, axis_order=np.array(["X", "Y", "E", "T"]))
    return path


def inclusive_indices(values, low, high):
    """Inclusive sample range rounded outward, for ascending and descending axes."""
    values = np.asarray(values, dtype=np.float64)
    positions = np.arange(values.size, dtype=np.float64)
    if values[0] > values[-1]:
        values, positions = values[::-1], positions[::-1]
    a, b = np.interp([low, high], values, positions)
    if low == high:
        index = int(np.clip(round(a), 0, values.size - 1))
        return index, index
    return (max(0, int(np.floor(min(a, b) + 1e-10))),
            min(values.size - 1, int(np.ceil(max(a, b) - 1e-10))))


def expected_edc(path, bounds, frames=FRAMES):
    """Independent reference curve: sum X/Y inside the box for every energy sample."""
    with np.load(path) as data:
        sample = np.asarray(data["sample"])
        axes = (np.asarray(data["kx"], dtype=np.float64), np.asarray(data["ky"], dtype=np.float64),
                np.asarray(data["E"], dtype=np.float64))
    low, up = int(frames[0]), int(frames[1])
    volume = sample[..., low] if low == up else np.sum(sample[..., low:up + 1], axis=3, dtype=np.float32)
    (x0, x1), (y0, y1), (e0, e1) = (inclusive_indices(axes[axis], *bounds[2 * axis:2 * axis + 2])
                                    for axis in range(3))
    roi = volume[x0:x1 + 1, y0:y1 + 1, e0:e1 + 1]
    intensity = np.nansum(roi, axis=(0, 1), dtype=np.float64)
    intensity = np.where(np.any(~np.isnan(roi), axis=(0, 1)), intensity, np.nan)
    return axes[2][e0:e1 + 1], intensity


def read_csv(path):
    """Energy column and one column per curve, in file order."""
    table = np.loadtxt(path, delimiter=",", skiprows=1)
    return table[:, 0], table[:, 1:]


def matches_expected(energy, column, want_energy, want, *, rtol=1e-6, atol=1e-9):
    """Compare one curve with the independent result whatever the axis direction."""
    order, wanted = np.argsort(energy), np.argsort(want_energy)
    if energy[order].shape != want_energy[wanted].shape:
        return False
    return bool(np.allclose(energy[order], want_energy[wanted], rtol=1e-9, atol=1e-12)
                and np.allclose(column[order], want[wanted], rtol=rtol, atol=atol, equal_nan=True))


def run_outline(record):
    """What both entry points must agree on; host-issued IDs are left out on purpose."""
    outline = []
    for step in record["steps"]:
        files = tuple(item["ref"] for item in step["artifacts"] if item["kind"] == "file")
        outline.append((step["tool"], step["status"], tuple(item["kind"] for item in step["artifacts"]),
                        files, tuple(step["scopes"]),
                        step["step_id"] if step["step_id"] in REQUEST_IDS.values() else ""))
    return outline


def file_record(path):
    """Name, size and content digest of one output file."""
    data = path.read_bytes()
    return {"name": path.name, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
