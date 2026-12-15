"""Pure-data source model shared by the data service and its loader.

A :class:`SourceCore` owns one loaded dataset in canonical ``(X, Y, E, T)`` order
(with a trailing singleton frame axis for static 3D data), its coordinates, units
and the candidates needed to run an axis-assignment transaction.  All exposed
arrays are read-only views; the source is never modified by readers.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.data import AxisSpec, ScanAxisSpec, as_readonly
from bandscope.core.axis_assignment import (
    ROLE_LABELS,
    SCAN_TIME,
    AxisAssignment,
    assignment_coordinates,
    canonical_data,
    default_scan_name,
    validate_assignment,
)
from bandscope.core.axis_units import DEFAULT_TIME_UNIT, TIME_AXIS_KEY

ROLE_ORDER = ("X", "Y", "E")


class DataError(Exception):
    """Structured failure inside the data plugin carrying a contract error code."""

    def __init__(self, code: str, message: str, *, details: Optional[Mapping[str, Any]] = None) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details = dict(details or {})


def is_monotonic_values(values) -> bool:
    array = np.asarray(values, dtype=np.float64).reshape(-1)
    if array.size <= 1:
        return True
    if not np.isfinite(array).all():
        return False
    steps = np.diff(array)
    return bool(np.all(steps >= 0.0) or np.all(steps <= 0.0))


def is_uniform_values(values) -> bool:
    array = np.asarray(values, dtype=np.float64).reshape(-1)
    if array.size <= 1:
        return True
    if not np.isfinite(array).all():
        return False
    steps = np.diff(array)
    if steps.size <= 1:
        return True
    return bool(np.allclose(steps, steps[0], rtol=1e-9, atol=0.0))


def honest_axis_unit(core: "SourceCore", role: str) -> str:
    """Truthful unit transcription: only a time scan with no unit defaults to fs.

    Spatial and energy axes never receive an invented unit; a scan axis keeps its
    declared unit, and only ``scan_type == "time"`` falls back to ``"fs"``.
    """
    key = TIME_AXIS_KEY if role == "T" else role
    text = str(core.coord_units.get(key) or "").strip()
    if text:
        return text
    if role == "T" and core.scan_kind == SCAN_TIME:
        return DEFAULT_TIME_UNIT
    return ""


def build_axis_spec(
    core: "SourceCore",
    role: str,
    *,
    ranges: Optional[Mapping[str, Tuple[int, int]]] = None,
    is_flipped_display: bool = False,
) -> AxisSpec:
    values = core.coords[role]
    if ranges and role in ranges:
        low, high = ranges[role]
        values = values[int(low): int(high) + 1]
    values = np.asarray(values)
    return AxisSpec(
        role=role,
        label=ROLE_LABELS[role],
        unit=honest_axis_unit(core, role),
        values=as_readonly(values),
        is_monotonic=is_monotonic_values(values),
        is_uniform=is_uniform_values(values),
        is_flipped_display=bool(is_flipped_display),
    )


def build_axis_specs(
    core: "SourceCore",
    *,
    ranges: Optional[Mapping[str, Tuple[int, int]]] = None,
    e_flipped: bool = False,
) -> Tuple[AxisSpec, ...]:
    return (
        build_axis_spec(core, "X", ranges=ranges),
        build_axis_spec(core, "Y", ranges=ranges),
        build_axis_spec(core, "E", ranges=ranges, is_flipped_display=bool(e_flipped)),
    )


def build_scan_spec(core: "SourceCore") -> Optional[ScanAxisSpec]:
    if not core.has_scan_axis:
        return None
    values = np.asarray(core.coords.get("delay"), dtype=np.float64).reshape(-1)
    return ScanAxisSpec(
        scan_type=str(core.scan_kind),
        label=str(core.scan_name or default_scan_name(core.scan_kind)),
        unit=honest_axis_unit(core, "T"),
        values=values,
        is_monotonic=is_monotonic_values(values),
        frame_count=int(values.size),
    )


def _readonly_candidates(candidates: Mapping[str, Any]) -> Dict[str, np.ndarray]:
    return {str(key): as_readonly(np.asarray(value)) for key, value in candidates.items()}


def _copy_units(units: Optional[Mapping[str, Mapping[str, Optional[str]]]]) -> Dict[str, Dict[str, Optional[str]]]:
    return {str(role): dict(values) for role, values in (units or {}).items()}


@dataclass
class SourceCore:
    """One loaded source in canonical role order with read-only arrays."""

    array_key: str
    source_array: np.ndarray
    raw_data: np.ndarray
    axis_assignment: AxisAssignment
    auto_axis_assignment: AxisAssignment
    coordinate_candidates: Dict[str, np.ndarray]
    coordinate_candidate_units: Dict[str, Dict[str, Optional[str]]]
    original_coordinate_candidates: Dict[str, np.ndarray]
    original_coordinate_candidate_units: Dict[str, Dict[str, Optional[str]]]
    coords: Dict[str, np.ndarray]
    coord_sources: Dict[str, str]
    coord_units: Dict[str, Optional[str]]
    source_layout: Dict[str, Any]

    @property
    def has_scan_axis(self) -> bool:
        return bool(
            "T" in self.axis_assignment.role_order
            and self.axis_assignment.axis_roles.get("T") is not None
        )

    @property
    def scan_kind(self) -> str:
        return self.axis_assignment.scan_kind if self.has_scan_axis else "unknown"

    @property
    def scan_name(self) -> str:
        return self.axis_assignment.display_scan_name

    @property
    def frame_count(self) -> int:
        return int(self.raw_data.shape[3])

    @classmethod
    def apply_assignment(
        cls,
        raw,
        assignment: AxisAssignment,
        *,
        candidates: Mapping[str, Any],
        automatic: Optional[AxisAssignment] = None,
        candidate_units: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
        original_candidates: Optional[Mapping[str, Any]] = None,
        original_candidate_units: Optional[Mapping[str, Mapping[str, Optional[str]]]] = None,
    ) -> "SourceCore":
        validated = validate_assignment(assignment.clone(), candidates)
        source_array = as_readonly(np.asarray(raw, dtype=np.float32))
        canonical = as_readonly(np.asarray(canonical_data(validated, source_array)))
        coordinates, sources = assignment_coordinates(validated, candidates)
        coords = {
            "X": as_readonly(np.asarray(coordinates["X"])),
            "Y": as_readonly(np.asarray(coordinates["Y"])),
            "E": as_readonly(np.asarray(coordinates["E"])),
            "delay": as_readonly(np.asarray(coordinates["T"])),
        }
        coord_sources = {
            ("delay" if role == "T" else role): str(source)
            for role, source in sources.items()
        }
        coord_units = {
            "X": validated.coord_units.get("X"),
            "Y": validated.coord_units.get("Y"),
            "E": validated.coord_units.get("E"),
            "delay": validated.coord_units.get("T"),
        }
        original_candidates = candidates if original_candidates is None else original_candidates
        original_candidate_units = (
            candidate_units if original_candidate_units is None else original_candidate_units
        )
        return cls(
            array_key=str(validated.array_key),
            source_array=source_array,
            raw_data=canonical,
            axis_assignment=validated,
            auto_axis_assignment=automatic.clone() if automatic is not None else validated.clone(),
            coordinate_candidates=_readonly_candidates(candidates),
            coordinate_candidate_units=_copy_units(candidate_units),
            original_coordinate_candidates=_readonly_candidates(original_candidates),
            original_coordinate_candidate_units=_copy_units(original_candidate_units),
            coords=coords,
            coord_sources=coord_sources,
            coord_units=coord_units,
            source_layout=validated.to_layout(coord_sources),
        )

    def copy_with_assignment(
        self,
        assignment: AxisAssignment,
        *,
        restore_original_coordinates: bool = False,
    ) -> "SourceCore":
        updated = assignment.clone()
        updated.manual = True
        candidates = (
            self.original_coordinate_candidates
            if restore_original_coordinates
            else self.coordinate_candidates
        )
        candidate_units = (
            self.original_coordinate_candidate_units
            if restore_original_coordinates
            else self.coordinate_candidate_units
        )
        return SourceCore.apply_assignment(
            self.source_array,
            updated,
            candidates=candidates,
            automatic=self.auto_axis_assignment,
            candidate_units=candidate_units,
            original_candidates=self.original_coordinate_candidates,
            original_candidate_units=self.original_coordinate_candidate_units,
        )
