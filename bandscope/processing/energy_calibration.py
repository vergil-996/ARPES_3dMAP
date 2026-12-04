"""Two-reference energy calibration with an optional independent zero line."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class EnergyCalibrationResult:
    energy: np.ndarray
    source_spacing: float
    target_spacing: float
    scale: float
    reference_index: float
    second_index: float
    zero_index: float | None = None
    unit: str = ""


def _coordinate_axis(values):
    message = "Energy coordinates must be a numeric one-dimensional sequence."
    try:
        raw = np.asarray(values)
        if raw.ndim != 1 or np.iscomplexobj(raw):
            raise ValueError(message)
        axis = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not axis.size or not np.isfinite(axis).all():
        raise ValueError("Energy coordinates must be non-empty and finite.")
    return np.array(axis, dtype=np.float64, copy=True)


def _logical_index(value, name):
    message = f"{name} must be a finite scalar logical index."
    try:
        raw = np.asarray(value)
        if raw.ndim != 0 or np.iscomplexobj(raw):
            raise ValueError(message)
        index = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not np.isfinite(index):
        raise ValueError(message)
    return index


def _target_spacing(value):
    message = "Target spacing must be a finite positive scalar."
    try:
        raw = np.asarray(value)
        if raw.ndim != 0 or np.iscomplexobj(raw):
            raise ValueError(message)
        target = float(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(message) from exc
    if not np.isfinite(target) or target <= 0.0:
        raise ValueError(message)
    return target


def set_energy_zero(energy, zero_index):
    """Translate an existing energy axis without changing scale or spacing."""
    axis = _coordinate_axis(energy)
    zero = _logical_index(zero_index, "zero_index")
    if not 0.0 <= zero <= axis.size - 1:
        raise ValueError("zero_index is outside the energy axis.")
    physical_zero = float(np.interp(
        zero, np.arange(axis.size, dtype=np.float64), axis
    ))
    with np.errstate(over="ignore", invalid="ignore"):
        shifted = axis - physical_zero
    if not np.isfinite(shifted).all():
        raise ValueError("Zero-shifted energy coordinates must be finite.")
    shifted.setflags(write=False)
    return shifted


def calibrate_energy_axis(
    energy,
    reference_index,
    second_index,
    target_spacing,
    *,
    unit="",
    zero_index=None,
):
    """Regenerate a uniform energy axis from two references and an optional zero."""
    axis = _coordinate_axis(energy)
    reference = _logical_index(reference_index, "reference_index")
    second = _logical_index(second_index, "second_index")

    for name, index in (("reference_index", reference), ("second_index", second)):
        if not 0.0 <= index <= axis.size - 1:
            raise ValueError(f"{name} is outside the energy axis.")
    if reference == second:
        raise ValueError("Calibration indices must be distinct.")
    zero = reference if zero_index is None else _logical_index(zero_index, "zero_index")
    if not 0.0 <= zero <= axis.size - 1:
        raise ValueError("zero_index is outside the energy axis.")

    target = _target_spacing(target_spacing)
    if unit is None:
        unit = ""
    if not isinstance(unit, str):
        raise ValueError("Energy unit must be a string or None.")

    source = float(second - reference)
    with np.errstate(over="ignore", invalid="ignore", divide="ignore", under="ignore"):
        scale = target / source
        calibrated = (np.arange(axis.size, dtype=np.float64) - zero) * target / source
    if not np.isfinite(scale) or scale == 0.0:
        raise ValueError("Calibration scale must be finite and non-zero.")
    if not np.isfinite(calibrated).all():
        raise ValueError("Calibrated energy coordinates must be finite.")

    calibrated.setflags(write=False)
    return EnergyCalibrationResult(
        energy=calibrated,
        source_spacing=source,
        target_spacing=target,
        scale=float(scale),
        reference_index=reference,
        second_index=second,
        zero_index=zero,
        unit=unit,
    )
