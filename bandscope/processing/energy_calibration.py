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


def axis_direction(values) -> float:
    """Return +1.0 for ascending/flat axes and -1.0 for descending axes."""
    axis = _coordinate_axis(values)
    if axis.size <= 1:
        return 1.0
    return 1.0 if float(axis[-1]) >= float(axis[0]) else -1.0


def axis_value_at_index(values, logical_index: float) -> float:
    """Evaluate physical coordinate at a fractional index (linearly extrapolated)."""
    axis = _coordinate_axis(values)
    idx = _logical_index(logical_index, "logical_index")
    if axis.size == 1:
        return float(axis[0])
    if idx <= 0.0:
        return float(axis[0] + idx * (axis[1] - axis[0]))
    last = float(axis.size - 1)
    if idx >= last:
        return float(axis[-1] + (idx - last) * (axis[-1] - axis[-2]))
    i0 = int(np.floor(idx))
    i1 = min(i0 + 1, axis.size - 1)
    t = idx - i0
    return float(axis[i0] + t * (axis[i1] - axis[i0]))


def resolve_zero_index(values, *, target_value: float = 0.0) -> float:
    """Locate the fractional logical index where ``values`` equals ``target_value``.

    Monotonic axes support piecewise linear interpolation and end-segment
    extrapolation (preserving off-screen confirmed zeros). Non-monotonic axes
    fall back to the nearest sample index.
    """
    axis = _coordinate_axis(values)
    target = float(target_value)
    if not np.isfinite(target):
        raise ValueError("target_value must be finite.")
    n = int(axis.size)
    if n <= 1:
        return 0.0
    diffs = np.diff(axis)
    ascending = bool(np.all(diffs >= 0.0))
    descending = bool(np.all(diffs <= 0.0))
    if not (ascending or descending):
        return float(int(np.argmin(np.abs(axis - target))))
    for i in range(n - 1):
        a = float(axis[i])
        b = float(axis[i + 1])
        if a == b:
            if target == a:
                return float(i)
            continue
        t = (target - a) / (b - a)
        if 0.0 <= t <= 1.0:
            return float(i + t)
    # Out-of-range linear extrapolation from first or last non-zero segment.
    if ascending:
        if target < float(axis[0]):
            for i in range(n - 1):
                span = float(axis[i + 1] - axis[i])
                if span != 0.0:
                    return float(i) + (target - float(axis[i])) / span
            return 0.0
        for i in range(n - 2, -1, -1):
            span = float(axis[i + 1] - axis[i])
            if span != 0.0:
                return float(i) + (target - float(axis[i])) / span
        return float(n - 1)
    # Descending
    if target > float(axis[0]):
        for i in range(n - 1):
            span = float(axis[i + 1] - axis[i])
            if span != 0.0:
                return float(i) + (target - float(axis[i])) / span
        return 0.0
    for i in range(n - 2, -1, -1):
        span = float(axis[i + 1] - axis[i])
        if span != 0.0:
            return float(i) + (target - float(axis[i])) / span
    return float(n - 1)


def shift_axis_zero_by_index(values, zero_index: float) -> np.ndarray:
    """Translate an axis so ``zero_index`` (possibly off-screen) becomes zero."""
    axis = _coordinate_axis(values)
    zero = _logical_index(zero_index, "zero_index")
    physical_zero = axis_value_at_index(axis, zero)
    with np.errstate(over="ignore", invalid="ignore"):
        shifted = axis - physical_zero
    if not np.isfinite(shifted).all():
        raise ValueError("Zero-shifted coordinates must be finite.")
    shifted.setflags(write=False)
    return shifted


def calibrate_axis_by_index(
    values,
    first_index: float,
    second_index: float,
    target_spacing: float,
    *,
    unit: str = "",
    zero_index: float | None = None,
) -> EnergyCalibrationResult:
    """Rebuild a uniform axis from two sample indices and target spacing.

    - Uses ``abs(second_index - first_index)`` so crossing lines are allowed.
    - Preserves original ascending/descending direction.
    - Preserves the currently effective zero position when ``zero_index`` is None
      (including extrapolated off-screen zeros), so confirming spacing never jumps zero.
    """
    axis = _coordinate_axis(values)
    first = _logical_index(first_index, "first_index")
    second = _logical_index(second_index, "second_index")
    for name, index in (("first_index", first), ("second_index", second)):
        if not 0.0 <= index <= axis.size - 1:
            raise ValueError(f"{name} is outside the axis range.")
    gap = abs(second - first)
    if gap <= 1e-12:
        raise ValueError("Reference lines must be distinct.")
    target = _target_spacing(target_spacing)
    if unit is None:
        unit = ""
    if not isinstance(unit, str):
        raise ValueError("Axis unit must be a string or None.")
    direction = axis_direction(axis)
    zero = resolve_zero_index(axis) if zero_index is None else _logical_index(zero_index, "zero_index")
    with np.errstate(over="ignore", invalid="ignore", divide="ignore", under="ignore"):
        step = target / gap
        calibrated = (np.arange(axis.size, dtype=np.float64) - zero) * direction * step
    if not np.isfinite(step) or step <= 0.0:
        raise ValueError("Calibration step must be finite and positive.")
    if not np.isfinite(calibrated).all():
        raise ValueError("Calibrated coordinates must be finite.")
    calibrated.setflags(write=False)
    return EnergyCalibrationResult(
        energy=calibrated,
        source_spacing=float(gap),
        target_spacing=target,
        scale=float(step),
        reference_index=first,
        second_index=second,
        zero_index=float(zero),
        unit=unit,
    )
