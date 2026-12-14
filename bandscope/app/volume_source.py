"""A full, read-only volume for one authorised data source.

The restricted executor works one chunk at a time, so it needs the source's whole array
with its axes in role order and the coordinates those axes really carry. The source's
own canonical array (AnalyzerCore.raw_data) already has the file's axes reordered by
their assigned roles, so a file whose axes are in another order, or two axes whose
lengths are equal, is handled by meaning rather than by shape.

Nothing here switches source, page, selection or view: an active source is read from
the window, any other source from the state the workspace saved for it.
"""
from __future__ import annotations

import numpy as np

from bandscope.agent.tools import Rejected
from bandscope.core.axis_assignment import ROLE_LABELS

#: A volume's axes in this order; the scan axis exists only when the source has one.
ROLES = ("X", "Y", "E", "T")


def authorized_volume(window, source_id, ranges=None) -> dict:
    """The full volume of one authorised source: data, axes by role, ranges used.

    ranges maps a role to an inclusive [low, high] index range; omitted roles keep
    their full length. Coordinates are the source's own, in their own order: a
    descending axis stays descending and no spacing is re-sampled. Units come from the
    source's metadata and are empty when the source declares none.
    """
    manager, session = _session(window, source_id)
    core = _core(window, manager, session)
    data, axes = _volume(core)
    chosen = _ranges(ranges, axes)
    slices = tuple(slice(chosen[axis["role"]][0], chosen[axis["role"]][1] + 1) for axis in axes)
    values = np.ascontiguousarray(data[slices])
    for axis in axes:
        low, high = chosen[axis["role"]]
        axis["values"] = axis["values"][low:high + 1]
    # The source must stay untouched even if a caller keeps the array around.
    values.setflags(write=False)
    return {
        "source_id": str(session.session_id),
        "data": values,
        "axes": axes,
        "ranges": {axis["role"]: list(chosen[axis["role"]]) for axis in axes},
    }


def _session(window, source_id):
    manager = getattr(window, "source_manager", None)
    session = manager.get(source_id) if manager is not None else None
    if session is None:
        raise Rejected("source_not_found", source_id=str(source_id))
    return manager, session


def _core(window, manager, session):
    """The source's core: the window's own for the active source, its saved state otherwise."""
    if manager.is_closing(session.session_id):
        raise Rejected("source_unavailable", source_id=str(session.session_id), reason="closing")
    if manager.is_active(session.session_id):
        core = getattr(window, "core", None)
    else:
        core = (session.state or {}).get("core")
    if core is None or getattr(core, "raw_data", None) is None:
        raise Rejected("source_unavailable", source_id=str(session.session_id), reason="no_data")
    if getattr(core, "axis_assignment", None) is None:
        raise Rejected("source_unavailable", source_id=str(session.session_id), reason="no_axes")
    return core


def _volume(core):
    """The canonical array without its trailing singleton, with one axis entry per role."""
    assignment = core.axis_assignment
    order = [str(role) for role in assignment.role_order]
    if order[:3] != ["X", "Y", "E"] or order[3:] not in ([], ["T"]) or len(order) not in (3, 4):
        raise Rejected("source_unavailable", reason="axis_order", roles=order)
    roles = list(order)
    data = np.asarray(core.raw_data, dtype=np.float32)
    if "T" in roles:
        if data.ndim != len(roles):
            raise Rejected("source_unavailable", reason="shape", shape=list(data.shape))
    else:
        if data.ndim != len(roles) + 1 or data.shape[-1] != 1:
            raise Rejected("source_unavailable", reason="shape", shape=list(data.shape))
        data = data[..., 0]

    units = getattr(core, "coord_units", None) or {}
    sources = getattr(core, "coord_sources", None) or {}
    axes = []
    for index, role in enumerate(roles):
        key = "delay" if role == "T" else role
        coordinates = core.coords.get(key)
        if coordinates is None:
            raise Rejected("source_unavailable", reason="missing_coordinate", axis=role)
        values = np.array(coordinates, dtype=np.float64, copy=True).reshape(-1)
        if values.size != data.shape[index] or not np.isfinite(values).all():
            raise Rejected("source_unavailable", reason="coordinate_mismatch", axis=role,
                           size=int(values.size), length=int(data.shape[index]))
        label = str(core.scan_name or "") if role == "T" else ROLE_LABELS[role]
        axes.append({
            "role": role,
            "values": values,
            "unit": str(units.get(key) or ""),
            "label": label,
            "source": str(sources.get(key) or "index"),
        })
    return data, axes


def _ranges(ranges, axes):
    """Inclusive index ranges to read: the full length unless an explicit one is valid."""
    sizes = {axis["role"]: int(axis["values"].size) for axis in axes}
    chosen = {role: [0, size - 1] for role, size in sizes.items()}
    if ranges is None:
        return chosen
    if not isinstance(ranges, dict):
        raise Rejected("invalid_range", role=None, reason="not_a_mapping")
    for role, value in ranges.items():
        name = str(role)
        if name not in sizes:
            raise Rejected("invalid_range", role=name, reason="unknown_role")
        chosen[name] = _bounds(value, name, sizes[name])
    return chosen


def _bounds(value, role, size):
    try:
        low, high = value
    except (TypeError, ValueError):
        raise Rejected("invalid_range", role=role, reason="not_two_values") from None
    for item in (low, high):
        if isinstance(item, bool) or not isinstance(item, (int, np.integer)):
            raise Rejected("invalid_range", role=role, reason="not_an_index")
    low, high = int(low), int(high)
    if low > high:
        raise Rejected("invalid_range", role=role, reason="reversed", low=low, high=high)
    if low < 0 or high >= size:
        raise Rejected("invalid_range", role=role, reason="out_of_bounds", size=size,
                       low=low, high=high)
    return [low, high]
