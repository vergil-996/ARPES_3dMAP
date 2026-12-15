"""Save a volume result as its own NPZ source, then reopen it as a separate source.

A result from the restricted process only reaches the workspace after it survives three
checks: the declaration and the arrays must agree, the file just written must read back
as the same arrays and metadata, and the host must reopen it with the same values,
coordinates and units. The file is committed without overwriting anything and the
original source keeps its pages and analyses untouched.
"""
from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import zipfile
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from bandscope.agent.tools import Rejected
from bandscope.core.axis_assignment import ROLES, SCAN_CUSTOM, scalar_text
from bandscope.core.axis_mapping import AXIS_MAPPING_VERSION

#: Volume kind -> the roles its axes must carry, in any order.
VOLUME_ROLES = {"volume_3d": ("X", "Y", "E"), "volume_4d": ("X", "Y", "E", "T")}
#: File key of each role's coordinate. T is a scan, never assumed to be time.
COORD_KEYS = {"X": "kx", "Y": "ky", "E": "E", "T": "scan"}
#: Scalar metadata written next to the arrays, as text.
META_KEYS = ("volume_kind", "volume_name", "quantity", "quantity_unit", "plugin_id",
             "plugin_version", "analysis_params", "analysis_title", "origin_source_id",
             "scan_points", "created_at")

#: 插件体数据结果由绑定任务发起时，用这个上下文标记“另存并打开”不得抢走当前画面。
_KEEP_CURRENT_VIEW = ContextVar("bandscope_keep_current_view", default=False)


@contextmanager
def preserve_current_view():
    """把一次绑定助手调用期间打开的体数据源标记为保持当前画面。"""
    token = _KEEP_CURRENT_VIEW.set(True)
    try:
        yield
    finally:
        _KEEP_CURRENT_VIEW.reset(token)


def preserve_current_view_requested() -> bool:
    return bool(_KEEP_CURRENT_VIEW.get())


def suspend_preserve_current_view() -> bool:
    """取走标志并暂时清掉，避免嵌套的界面调用误继承。"""
    value = bool(_KEEP_CURRENT_VIEW.get())
    if value:
        _KEEP_CURRENT_VIEW.set(False)
    return value


def save_and_open(window, result, *, directory, filename, analysis, task=None,
                  activate=True) -> dict:
    """Write one validated volume, commit it without overwriting, open it as a new source.

    ``activate=False`` opens the new source without changing the active source or page.
    """
    committed = commit_volume(result, directory=directory, filename=filename, analysis=analysis, task=task)
    return open_volume(window, committed["path"], committed["saved"], activate=activate)


def commit_volume(result, *, directory, filename, analysis, task=None) -> dict:
    """Validate and write one volume, then commit it without overwriting.

    The file is written to a temporary NPZ in the target directory, read back and
    compared, and only then linked into place: an existing target is never replaced.
    A cancellation before the commit, or a failed write, leaves no file. Opening the
    committed file through the host is a separate step: that one belongs to the GUI thread.
    """
    name = _filename(filename)
    folder = Path(str(directory))
    if not folder.is_dir():
        raise Rejected("invalid_directory", directory=str(folder))
    valid = _result(result)
    info = _analysis(analysis)
    target = folder / name
    if target.exists():
        raise Rejected("exists", path=str(target))

    created_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = _payload(valid, info, created_at)
    temporary = None
    try:
        handle, temporary_name = tempfile.mkstemp(prefix=".bandscope-volume-", suffix=".npz",
                                                 dir=str(folder))
        os.close(handle)
        temporary = Path(temporary_name)
        try:
            with open(temporary, "wb") as stream:
                np.savez(stream, **payload)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            raise Rejected("disk_full", directory=str(folder), errno=exc.errno) from exc
        saved = _read_saved(temporary)
        _compare_file(saved, valid, info, created_at, str(temporary))
        if task is not None:
            task.check()
        _commit(temporary, target)
        temporary = None
    finally:
        _discard(temporary)
    return {"path": target, "saved": saved}


def open_volume(window, path, saved=None, *, activate=True) -> dict:
    """Open a committed volume through the host and check the host read the same volume."""
    return _open(window, Path(str(path)), saved if saved is not None else _read_saved(path),
                 activate=activate)


def reopen(window, path, *, activate=True) -> dict:
    """Open an already saved volume through the host and check the host read it back."""
    return open_volume(window, path, activate=activate)


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def _filename(filename):
    if not isinstance(filename, str) or not filename or len(filename) > 255:
        raise Rejected("invalid_filename")
    if filename != Path(filename).name or any(sep in filename for sep in ("/", "\\")):
        raise Rejected("invalid_filename")
    if any(character in '<>:"|?*' or ord(character) < 32 for character in filename):
        raise Rejected("invalid_filename")
    if not filename.lower().endswith(".npz") or len(filename) <= len(".npz"):
        raise Rejected("invalid_filename")
    return filename


def _result(result):
    """The declared result, checked against its own kind, axes and coordinates."""
    if not isinstance(result, dict):
        raise Rejected("invalid_result", field="result")
    kind = result.get("kind")
    if kind not in VOLUME_ROLES:
        raise Rejected("invalid_result", field="kind", kind=str(kind))
    declared = result.get("axes")
    if not isinstance(declared, (list, tuple)) or len(declared) != len(VOLUME_ROLES[kind]):
        raise Rejected("invalid_result", field="axes", kind=str(kind))
    data = result.get("data")
    if data is None and isinstance(result.get("arrays"), dict):
        # The executor keeps its outputs under arrays; accept that shape as well.
        data = result["arrays"].get("data")
    if data is None:
        raise Rejected("invalid_result", field="data")
    try:
        data = np.asarray(data, dtype=np.float32)
    except (TypeError, ValueError):
        raise Rejected("invalid_result", field="data") from None
    axes = []
    for item in declared:
        if not isinstance(item, dict):
            raise Rejected("invalid_result", field="axes")
        role = str(item.get("role"))
        values = item.get("values")
        if values is None:
            raise Rejected("invalid_result", field="values", axis=role)
        try:
            values = np.array(values, dtype=np.float64, copy=True).reshape(-1)
        except (TypeError, ValueError):
            raise Rejected("invalid_result", field="values", axis=role) from None
        unit, label = item.get("unit", ""), item.get("label", "")
        if not isinstance(unit, str) or not isinstance(label, str):
            raise Rejected("invalid_result", field="unit", axis=role)
        axes.append({"role": role, "values": values, "unit": unit, "label": label})
    checked = _checked(data, axes, code="invalid_result")
    for field in ("name", "label", "unit"):
        if not isinstance(result.get(field, ""), str):
            raise Rejected("invalid_result", field=field)
    checked["name"] = str(result.get("name", ""))
    checked["label"] = str(result.get("label", ""))
    checked["unit"] = str(result.get("unit", ""))
    return checked


def _checked(data, axes, *, code):
    """Rank, shape, finite strictly monotonic coordinates and unit types, all or nothing."""
    roles = [axis["role"] for axis in axes]
    kind = "volume_4d" if len(roles) == 4 else "volume_3d"
    expected = VOLUME_ROLES[kind]
    if len(roles) != len(expected) or len(set(roles)) != len(roles) or set(roles) != set(expected):
        raise Rejected(code, field="axes", roles=roles, expected=list(expected))
    if data.ndim != len(roles) or tuple(data.shape) != tuple(axis["values"].size for axis in axes):
        raise Rejected(code, field="data", shape=list(np.shape(data)))
    for index, axis in enumerate(axes):
        role = axis["role"]
        values = axis["values"]
        if values.size != data.shape[index] or not values.size:
            raise Rejected(code, field="values", axis=role, reason="empty")
        if not np.isfinite(values).all():
            raise Rejected(code, field="values", axis=role, reason="not_finite")
        if values.size > 1:
            steps = np.diff(values)
            if not (np.all(steps > 0) or np.all(steps < 0)):
                raise Rejected(code, field="values", axis=role, reason="not_monotonic")
        if not isinstance(axis["unit"], str) or not isinstance(axis["label"], str):
            raise Rejected(code, field="unit", axis=role)
    return {"kind": kind, "roles": roles, "data": data, "axes": axes}


def _analysis(analysis):
    if not isinstance(analysis, dict):
        raise Rejected("invalid_analysis", field="analysis")
    plugin_id = analysis.get("plugin_id")
    version = analysis.get("plugin_version")
    source_id = analysis.get("source_id")
    title = analysis.get("title", "")
    params = analysis.get("params", {})
    if not isinstance(plugin_id, str) or not plugin_id:
        raise Rejected("invalid_analysis", field="plugin_id")
    if not isinstance(version, str):
        raise Rejected("invalid_analysis", field="plugin_version")
    if not isinstance(source_id, str) or not source_id:
        raise Rejected("invalid_analysis", field="source_id")
    if not isinstance(title, str):
        raise Rejected("invalid_analysis", field="title")
    if not isinstance(params, dict):
        raise Rejected("invalid_analysis", field="params")
    try:
        text = json.dumps(params, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        raise Rejected("invalid_analysis", field="params") from None
    # The scan points a joint calculation actually used, by their real coordinates.
    scan_points = analysis.get("scan_points", [])
    if not isinstance(scan_points, list) or any(
            isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(item)
            for item in scan_points):
        raise Rejected("invalid_analysis", field="scan_points")
    return {"plugin_id": plugin_id, "plugin_version": version, "params": text,
            "source_id": source_id, "title": title,
            "scan_points": json.dumps([float(item) for item in scan_points])}


# ---------------------------------------------------------------------------
# 写文件
# ---------------------------------------------------------------------------
def _text(value) -> np.ndarray:
    return np.asarray([str(value)])


def _payload(valid, info, created_at) -> dict:
    """The arrays and metadata the loader needs to restore this exact interpretation."""
    data = np.ascontiguousarray(valid["data"], dtype=np.float32)
    payload = {"sample": data}
    labels = {axis["role"]: axis["label"] for axis in valid["axes"]}
    for axis in valid["axes"]:
        key = COORD_KEYS[axis["role"]]
        payload[key] = np.asarray(axis["values"], dtype=np.float64).reshape(-1)
        payload[key + "_unit"] = _text(axis["unit"])
    if "T" in valid["roles"]:
        # The scan axis keeps its own name and unit; it is not assumed to be time.
        payload["scan_type"] = _text(SCAN_CUSTOM)
        payload["scan_name"] = _text(labels["T"])
    payload["axis_order"] = np.asarray(list(valid["roles"]))
    payload["axis_coordinate_keys"] = np.asarray([COORD_KEYS[role] for role in ROLES])
    payload["axis_labels"] = np.asarray([labels.get(role, "") for role in ROLES])
    payload["axis_mapping_version"] = _text(AXIS_MAPPING_VERSION)
    meta = {
        "volume_kind": valid["kind"],
        "volume_name": valid["name"],
        "quantity": valid["label"],
        "quantity_unit": valid["unit"],
        "plugin_id": info["plugin_id"],
        "plugin_version": info["plugin_version"],
        "analysis_params": info["params"],
        "analysis_title": info["title"],
        "origin_source_id": info["source_id"],
        "scan_points": info["scan_points"],
        "created_at": created_at,
    }
    for key in META_KEYS:
        payload[key] = _text(meta[key])
    valid_points = np.isfinite(data)
    if not valid_points.all():
        # Declared missing points: NaN stays NaN, and the mask marks the valid samples.
        payload["valid_mask"] = valid_points.reshape(-1).astype(np.uint8)
        payload["valid_mask_shape"] = np.asarray(data.shape, dtype=np.int64)
    return payload


def _discard(path):
    if path is None:
        return
    try:
        os.unlink(str(path))
    except OSError:
        pass


def _commit(temporary, target):
    """Publish the temporary file under the target name, never replacing an existing one."""
    try:
        os.link(str(temporary), str(target))
    except FileExistsError:
        raise Rejected("exists", path=str(target)) from None
    except OSError:
        _copy_exclusive(temporary, target)
        return
    _discard(temporary)


def _copy_exclusive(temporary, target):
    """Fallback for a file system without hard links: exclusive create, then copy."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(str(target), flags)
    except FileExistsError:
        raise Rejected("exists", path=str(target)) from None
    except OSError as exc:
        raise Rejected("disk_full", path=str(target), errno=exc.errno) from exc
    try:
        with os.fdopen(handle, "wb") as output, open(str(temporary), "rb") as source:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
    except OSError as exc:
        _discard(target)
        raise Rejected("disk_full", path=str(target), errno=exc.errno) from exc
    _discard(temporary)


# ---------------------------------------------------------------------------
# 读回
# ---------------------------------------------------------------------------
def _strings(value):
    return [scalar_text(item) for item in np.asarray(value).reshape(-1)]


def _read_saved(path):
    """Read a volume file back into the same shape a result has, plus its metadata."""
    target = Path(str(path))
    if not target.is_file():
        raise Rejected("invalid_file", path=str(target))
    try:
        with np.load(str(target), allow_pickle=False) as archive:
            names = set(archive.files)
            if "sample" not in names:
                raise Rejected("invalid_file", path=str(target), reason="missing_data")
            data = np.array(archive["sample"], dtype=np.float32)
            order = _strings(archive["axis_order"]) if "axis_order" in names else []
            coordinate_keys = dict(COORD_KEYS)
            if "axis_coordinate_keys" in names:
                declared = _strings(archive["axis_coordinate_keys"])
                if len(declared) == len(ROLES):
                    coordinate_keys = dict(zip(ROLES, declared))
            labels = _strings(archive["axis_labels"]) if "axis_labels" in names else []
            axes = []
            for role in order:
                key = coordinate_keys.get(role, "")
                if not key or key not in names:
                    raise Rejected("invalid_file", path=str(target),
                                   reason="missing_coordinate", axis=role)
                values = np.array(archive[key], dtype=np.float64).reshape(-1)
                unit_key = key + "_unit"
                unit = scalar_text(archive[unit_key]) if unit_key in names else ""
                position = ROLES.index(role) if role in ROLES else -1
                label = labels[position] if 0 <= position < len(labels) else ""
                axes.append({"role": role, "values": values, "unit": unit, "label": label})
            meta = {name: scalar_text(archive[name]) for name in META_KEYS if name in names}
    except Rejected:
        raise
    except (OSError, ValueError, KeyError, EOFError, zipfile.BadZipFile) as exc:
        raise Rejected("invalid_file", path=str(target), reason=type(exc).__name__) from exc
    checked = _checked(data, axes, code="invalid_file")
    if meta.get("volume_kind") and meta["volume_kind"] != checked["kind"]:
        raise Rejected("invalid_file", path=str(target), reason="kind_mismatch")
    checked["kind"] = meta.get("volume_kind") or checked["kind"]
    checked["meta"] = meta
    checked["name"] = meta.get("volume_name", "")
    checked["label"] = meta.get("quantity", "")
    checked["unit"] = meta.get("quantity_unit", "")
    return checked


def _compare_file(saved, valid, info, created_at, path):
    """The file just written must carry exactly the result and the analysis that made it."""
    def wrong(field, **detail):
        raise Rejected("write_mismatch", path=path, field=field, **detail)

    if list(saved["roles"]) != list(valid["roles"]):
        wrong("axes")
    if tuple(saved["data"].shape) != tuple(valid["data"].shape):
        wrong("data", reason="shape")
    if not np.array_equal(saved["data"], valid["data"], equal_nan=True):
        wrong("data")
    if not np.array_equal(np.isnan(saved["data"]), np.isnan(valid["data"])):
        wrong("data", reason="missing")
    for written, declared in zip(saved["axes"], valid["axes"]):
        if written["role"] != declared["role"]:
            wrong("axes")
        if not np.array_equal(written["values"], declared["values"]):
            wrong("coordinate", axis=declared["role"])
        if written["unit"] != declared["unit"]:
            wrong("unit", axis=declared["role"])
        if written["label"] != declared["label"]:
            wrong("label", axis=declared["role"])
    expected = {
        "volume_kind": valid["kind"],
        "volume_name": valid["name"],
        "quantity": valid["label"],
        "quantity_unit": valid["unit"],
        "plugin_id": info["plugin_id"],
        "plugin_version": info["plugin_version"],
        "analysis_params": info["params"],
        "analysis_title": info["title"],
        "origin_source_id": info["source_id"],
        "scan_points": info["scan_points"],
        "created_at": created_at,
    }
    for name, value in expected.items():
        if saved["meta"].get(name) != value:
            wrong(name)


# ---------------------------------------------------------------------------
# 打开
# ---------------------------------------------------------------------------
def _open(window, path, saved, *, activate=True):
    """Load the file through the host entry and prove the host read the same volume."""
    target = str(path)
    manager = getattr(window, "source_manager", None)
    if manager is None:
        raise Rejected("open_failed", path=target, reason="no_workspace")
    before = set(manager.session_ids())
    previous_id = getattr(manager, "active_id", None) if not activate else None
    try:
        if activate:
            opened = window.load_data(target)
        else:
            opener = getattr(window, "open_npz_source_inactive", None)
            if callable(opener):
                opened = opener(target, target)
            else:
                # 兼容没有非激活入口的宿主：打开后恢复原活动源与页面。
                opened = window.load_data(target)
                if (opened and previous_id
                        and getattr(manager, "active_id", None) != previous_id):
                    restore = getattr(window, "activate_source", None)
                    if not callable(restore) or not restore(previous_id):
                        raise Rejected("open_failed", path=target, reason="restore_failed")
    except Rejected:
        raise
    except Exception as exc:
        raise Rejected("open_failed", path=target, reason=type(exc).__name__) from exc
    if not opened:
        raise Rejected("open_failed", path=target)
    added = [session_id for session_id in manager.session_ids() if session_id not in before]
    if len(added) != 1:
        raise Rejected("open_failed", path=target, reason="source_not_registered")
    source_id = added[0]
    session = manager.get(source_id)
    if session is None:
        raise Rejected("open_failed", path=target, reason="source_not_registered")
    core = (getattr(window, "core", None) if manager.is_active(source_id)
            else (session.state or {}).get("core"))
    if core is None or getattr(core, "raw_data", None) is None:
        raise Rejected("open_failed", path=target, reason="no_data")
    reopened = _verify(core, saved, target)
    if saved["label"]:
        # The colour scale of this source shows what it holds, not the default intensity.
        try:
            core.quantity_label = saved["label"] + (
                ("（" + saved["unit"] + "）") if saved["unit"] else "")
        except Exception:
            pass
    origin = saved["meta"].get("origin_source_id", "")
    if origin and str(source_id) == origin:
        raise Rejected("reopen_mismatch", path=target, field="source_id")
    page_id = session.home_page_id or (session.page_ids[0] if session.page_ids else "")
    return {"path": target, "source_id": str(source_id), "page_id": str(page_id),
            "reopened": reopened}


def _verify(core, saved, path):
    """Values, missing points, coordinates, units, scan order and one slice, point by point."""
    def wrong(field, **detail):
        raise Rejected("reopen_mismatch", path=path, field=field, **detail)

    order = list(saved["roles"])
    data = saved["data"]
    canonical_order = ["X", "Y", "E"] + (["T"] if "T" in order else [])
    steps = [order.index(role) for role in canonical_order]
    expected = np.transpose(data, steps) if steps != list(range(len(steps))) else data
    if "T" not in order:
        expected = expected[..., np.newaxis]
    actual = np.asarray(core.raw_data, dtype=np.float32)
    if tuple(actual.shape) != tuple(expected.shape):
        wrong("shape", expected=list(expected.shape), actual=list(actual.shape))
    if not np.array_equal(actual, expected, equal_nan=True):
        wrong("values")
    if not np.array_equal(np.isnan(actual), np.isnan(expected)):
        wrong("missing")

    units = getattr(core, "coord_units", None) or {}
    for axis in saved["axes"]:
        role = axis["role"]
        key = "delay" if role == "T" else role
        coordinates = core.coords.get(key)
        if coordinates is None or not np.array_equal(np.asarray(coordinates).reshape(-1),
                                                     axis["values"]):
            wrong("coordinate", axis=role)
        unit = str(units.get(key) or "")
        if unit != axis["unit"]:
            wrong("unit", axis=role, expected=axis["unit"], actual=unit)

    scan_equal = True
    if "T" in order:
        scan_equal = np.array_equal(np.asarray(core.coords.get("delay")).reshape(-1),
                                    saved["axes"][order.index("T")]["values"])
        if not scan_equal:
            wrong("scan_order")
        label = saved["axes"][order.index("T")]["label"]
        if label and str(core.scan_name) != label:
            wrong("scan_name", expected=label, actual=str(core.scan_name))

    middle = expected.shape[-1] // 2
    for index in sorted({0, middle, expected.shape[-1] - 1}):
        if not np.array_equal(actual[..., index], expected[..., index], equal_nan=True):
            wrong("slice", index=int(index))

    return {
        "kind": saved["kind"],
        "shape": list(expected.shape),
        "roles": order,
        "axes": [{"role": axis["role"], "size": int(axis["values"].size),
                  "unit": axis["unit"]} for axis in saved["axes"]],
        "values_equal": True,
        "missing_equal": True,
        "coordinates_equal": True,
        "units_equal": True,
        "scan_equal": bool(scan_equal),
        "slice_equal": True,
    }
