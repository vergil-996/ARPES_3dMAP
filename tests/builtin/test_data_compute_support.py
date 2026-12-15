"""Synthetic fixtures shared by the R4 data/compute tests.

No real experiment file, user setting or installed plugin is read anywhere.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from bandscope.contracts.data import AxisSpec, ScanAxisSpec, Volume3D, Volume4D

SHAPE_4D = (4, 3, 5, 3)


def make_array(shape):
    size = int(np.prod(shape))
    return (np.arange(size, dtype=np.float32).reshape(shape) * 0.25 + 1.0).astype(np.float32)


def write_npz(path, **arrays):
    target = Path(path)
    np.savez(str(target), **arrays)
    return target


def write_4d_npz(
    path,
    *,
    units=True,
    scan_key="time",
    scan_type="time",
    scan_unit="fs",
    scan_name="Delay",
    shape=SHAPE_4D,
):
    nx, ny, ne, nt = shape
    data = make_array(shape)
    kx = np.array([-1.0, -0.25, 0.5, 1.5], dtype=np.float64)[:nx]
    ky = np.linspace(2.0, -2.0, ny, dtype=np.float64)
    energy = np.linspace(1.5, -1.5, ne, dtype=np.float64)
    scan = np.linspace(-5.0, 6.0, nt, dtype=np.float64) + 0.5 * np.arange(nt) ** 2
    arrays = {
        "sample": data,
        "kx": kx,
        "ky": ky,
        "E": energy,
        scan_key: scan,
        "axis_order": np.asarray(["X", "Y", "E", "T"]),
        "scan_type": np.asarray([scan_type]),
        "scan_name": np.asarray([scan_name]),
    }
    if units:
        arrays.update(
            {
                "kx_unit": np.asarray(["Å⁻¹"]),
                "ky_unit": np.asarray(["Å⁻¹"]),
                "E_unit": np.asarray(["eV"]),
            }
        )
        if scan_unit:
            arrays[scan_key + "_unit"] = np.asarray([scan_unit])
    write_npz(path, **arrays)
    return {"data": data, "kx": kx, "ky": ky, "E": energy, "scan": scan, "shape": shape}


def write_3d_npz(path, *, units=False, shape=(4, 3, 5)):
    nx, ny, ne = shape
    data = make_array(shape)
    kx = np.linspace(-1.0, 1.0, nx, dtype=np.float64)
    ky = np.linspace(2.0, -2.0, ny, dtype=np.float64)
    energy = np.linspace(1.5, -1.5, ne, dtype=np.float64)
    arrays = {
        "sample": data,
        "kx": kx,
        "ky": ky,
        "E": energy,
        "axis_order": np.asarray(["X", "Y", "E"]),
    }
    if units:
        arrays.update(
            {
                "kx_unit": np.asarray(["Å⁻¹"]),
                "ky_unit": np.asarray(["Å⁻¹"]),
                "E_unit": np.asarray(["eV"]),
            }
        )
    write_npz(path, **arrays)
    return {"data": data, "kx": kx, "ky": ky, "E": energy, "shape": shape}


def write_temperature_scan_npz(path, *, with_unit=False, shape=(4, 3, 3)):
    nx, ny, nt = shape
    data = make_array(shape)
    kx = np.linspace(-1.0, 1.0, nx, dtype=np.float64)
    ky = np.linspace(2.0, -2.0, ny, dtype=np.float64)
    temperature = np.array([50.0, 150.0, 300.0], dtype=np.float64)[:nt]
    arrays = {
        "sample": data,
        "kx": kx,
        "ky": ky,
        "temperature": temperature,
        "axis_order": np.asarray(["X", "Y", "T"]),
        "scan_type": np.asarray(["temperature"]),
    }
    if with_unit:
        arrays["temperature_unit"] = np.asarray(["K"])
    write_npz(path, **arrays)
    return {"data": data, "kx": kx, "ky": ky, "temperature": temperature, "shape": shape}


def axis(role, values, unit="", label=""):
    values = np.asarray(values, dtype=np.float64).reshape(-1)
    return AxisSpec(
        role=role,
        label=label or role,
        unit=unit,
        values=values,
        is_monotonic=True,
        is_uniform=True,
    )


def volume3d(array, *, units=("Å⁻¹", "Å⁻¹", "eV"), name="derived3d", e_values=None):
    array = np.asarray(array, dtype=np.float32)
    nx, ny, ne = array.shape
    if e_values is None:
        e_values = np.linspace(1.0, -1.0, ne, dtype=np.float64)
    axes = (
        axis("X", np.arange(nx, dtype=np.float64) * 1.5, units[0], "Kx"),
        axis("Y", np.arange(ny, dtype=np.float64) * -1.0 + 2.0, units[1], "Ky"),
        axis("E", e_values, units[2], "E"),
    )
    return Volume3D(array=array, axes=axes, name=name)


def volume4d(array, *, scan_values=None, scan_label="温度", scan_unit="K", name="derived4d"):
    array = np.asarray(array, dtype=np.float32)
    nx, ny, ne, nt = array.shape
    if scan_values is None:
        scan_values = np.arange(nt, dtype=np.float64) * 100.0 + 50.0
    axes = (
        axis("X", np.arange(nx, dtype=np.float64) * 1.5, "Å⁻¹", "Kx"),
        axis("Y", np.arange(ny, dtype=np.float64) * -1.0 + 2.0, "Å⁻¹", "Ky"),
        axis("E", np.linspace(1.5, -1.5, ne, dtype=np.float64), "eV", "E"),
    )
    scan = ScanAxisSpec(
        scan_type="custom",
        label=scan_label,
        unit=scan_unit,
        values=np.asarray(scan_values, dtype=np.float64),
        is_monotonic=True,
        frame_count=nt,
    )
    return Volume4D(array=array, axes=axes, scan=scan, name=name)
