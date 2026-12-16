"""Validate the result file handed back by a restricted algorithm worker.

The worker runs untrusted code, so nothing it writes is trusted. This module is
the only path from a worker result file to the host: it reads NPZ archives with
allow_pickle=False and rejects every payload that is not a declared numeric
array. The algorithm worker of stage 3 reuses this same contract.

Contract
--------
File
    One NPZ archive. Each field is exactly one member named after the field
    plus the .npy suffix, and the member name may not contain a directory
    separator. The optional meta member (default name __meta__) is a zero
    dimensional UTF-8 string array holding the JSON document
    {"units": {"<field>": "<unit>"}}.

Declaration
    ResultSpec lists every allowed field. Undeclared members are rejected, so a
    worker cannot smuggle extra arrays, metadata or executable objects. Each
    FieldSpec declares:

      shape      Tuple of int or None per axis; None means any length on that
                 axis. Rank and every declared length must match exactly. The
                 host never pads, truncates, reshapes or transposes.
      dtype      Optional numpy dtype name; when declared it must match.
      unit       Optional unit string. When declared, the file metadata must
                 state the same unit; a missing or different unit is rejected.
      coordinate Axis array. Must be real, entirely finite, non-empty and
                 strictly monotonic. Descending axes are accepted because
                 BandScope energy axes are commonly descending.
      allow_nan  Data fields only. NaN is accepted only when declared; the
                 summary still reports the finite count so the host can apply
                 its own missing-value limit.

Limits
    Both the file size and the summed uncompressed member size must stay within
    max_bytes, which bounds zip expansion. Every .npy header is parsed before
    any array is materialised, so object dtypes and pickled payloads are
    rejected without deserialising them; string, void and structured dtypes are
    rejected as non numeric.

Result
    read_result returns a JSON serialisable summary: file size plus, for each
    field, shape, dtype, unit, finite count, total count and, for coordinates,
    the monotonic direction and the numeric range. On failure it raises
    bandscope.agent.tools.Rejected with a stable code and details that hold
    only declared names and numeric limits - never a path, array content or
    exception text.

    worker_output_missing             the result file is absent or not a file
    worker_output_too_large           file or expanded size exceeds max_bytes
    worker_output_unreadable          not a readable NPZ or illegal member name
    worker_output_executable_payload  object dtype or pickled payload
    worker_output_bad_dtype           non numeric dtype or dtype mismatch
    worker_output_bad_shape           rank, length or empty coordinate mismatch
    worker_output_undeclared_field    member absent from the declaration
    worker_output_missing_field       declared field absent from the file
    worker_output_nonfinite           infinity, or NaN where not declared
    worker_output_nonmonotonic        coordinate not strictly monotonic
    worker_output_bad_unit            unit missing, mistyped or different
    worker_output_bad_meta            meta member is not the required JSON

An impossible declaration raises ValueError, which is a programming error and
never depends on worker content. The caller decides what the numbers mean and
whether to register a page; this module only answers whether the file matches
the declaration exactly.
"""

from __future__ import annotations

import ast
import json
import zipfile
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from bandscope.builtin.agent.tools import Rejected


MAX_RESULT_BYTES = 32 * 1024 ** 2
META_KEY = "__meta__"

_NUMERIC_KINDS = frozenset("biufc")
_REAL_KINDS = frozenset("iuf")
_MAGIC = b"\x93NUMPY"
_HEADER_BYTES = 8192


@dataclass(frozen=True)
class FieldSpec:
    """One declared array of a worker result file."""

    name: str
    shape: tuple[int | None, ...]
    dtype: str | None = None
    unit: str | None = None
    coordinate: bool = False
    allow_nan: bool = False

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name or "/" in self.name or "\\" in self.name:
            raise ValueError("field name must be one plain archive member name")
        shape = tuple(self.shape)
        if any(size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0)
               for size in shape):
            raise ValueError("shape entries must be non negative integers or None")
        object.__setattr__(self, "shape", shape)
        if self.coordinate and self.allow_nan:
            raise ValueError("a coordinate axis cannot declare missing values")
        if self.dtype is not None:
            try:
                np.dtype(self.dtype)
            except TypeError:
                raise ValueError("dtype must be a numpy dtype name") from None
        if self.unit is not None and not isinstance(self.unit, str):
            raise ValueError("unit must be a string")


@dataclass(frozen=True)
class ResultSpec:
    """The complete set of fields one result file may contain."""

    fields: tuple[FieldSpec, ...]
    max_bytes: int = MAX_RESULT_BYTES
    meta_key: str = META_KEY

    def __post_init__(self):
        fields = tuple(self.fields)
        object.__setattr__(self, "fields", fields)
        names = [item.name for item in fields]
        if len(set(names)) != len(names):
            raise ValueError("field names must be unique")
        if self.meta_key in names:
            raise ValueError("the meta member name is reserved")
        if isinstance(self.max_bytes, bool) or not isinstance(self.max_bytes, int) or self.max_bytes <= 0:
            raise ValueError("max_bytes must be a positive integer")


def read_result(path, spec):
    """Return a JSON serialisable summary of a result file that matches spec."""
    source = Path(path)
    try:
        if not source.is_file():
            raise Rejected("worker_output_missing")
        size = source.stat().st_size
    except OSError:
        raise Rejected("worker_output_missing") from None
    if size > spec.max_bytes:
        raise Rejected("worker_output_too_large", bytes=size, limit=spec.max_bytes)

    descrs = _scan(source, spec)
    declared = [item.name for item in spec.fields]
    extra = set(descrs) - set(declared) - {spec.meta_key}
    if extra:
        raise Rejected("worker_output_undeclared_field", count=len(extra))
    missing = set(declared) - set(descrs)
    if missing:
        raise Rejected("worker_output_missing_field", count=len(missing))
    for item in spec.fields:
        _check_descr(item, descrs[item.name])
    if spec.meta_key in descrs:
        _check_meta_descr(descrs[spec.meta_key])

    try:
        data = np.load(source, allow_pickle=False)
    except (OSError, ValueError, EOFError, zipfile.BadZipFile):
        raise Rejected("worker_output_unreadable") from None
    if not hasattr(data, "files"):
        raise Rejected("worker_output_unreadable")
    try:
        units = _units(data[spec.meta_key]) if spec.meta_key in descrs else {}
        unknown = set(units) - set(declared)
        if unknown:
            raise Rejected("worker_output_bad_meta", count=len(unknown))
        for item in spec.fields:
            declared_unit = units.get(item.name)
            if item.unit is None:
                if declared_unit is not None:
                    raise Rejected("worker_output_bad_unit", field=item.name)
            elif declared_unit != item.unit:
                raise Rejected("worker_output_bad_unit", field=item.name)
        fields = {}
        for item in spec.fields:
            array = data[item.name]
            _check_values(item, array)
            fields[item.name] = _entry(item, array)
    finally:
        data.close()
    return {"bytes": int(size), "fields": fields}


def _as_dtype(descr):
    try:
        return np.dtype(descr)
    except TypeError:
        return None


def _read_descr(raw):
    """Read the dtype descriptor from a .npy header without loading the array."""
    if len(raw) < 10 or raw[:6] != _MAGIC:
        return None
    if raw[6] == 1:
        start, length = 10, int.from_bytes(raw[8:10], "little")
    else:
        start, length = 12, int.from_bytes(raw[8:12], "little")
    if length <= 0 or start + length > len(raw):
        return None
    try:
        header = ast.literal_eval(raw[start:start + length].decode("latin1"))
    except (SyntaxError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(header, dict) or "descr" not in header:
        return None
    return header["descr"]


def _scan(path, spec):
    """Return member name to dtype descriptor, before any array is materialised."""
    descrs = {}
    try:
        with zipfile.ZipFile(path) as archive:
            total = 0
            for info in archive.infolist():
                name = info.filename
                if not name.endswith(".npy") or "/" in name or "\\" in name:
                    raise Rejected("worker_output_unreadable")
                total += info.file_size
                if total > spec.max_bytes:
                    raise Rejected("worker_output_too_large", bytes=total, limit=spec.max_bytes)
                stem = name[:-4]
                if stem in descrs:
                    raise Rejected("worker_output_unreadable")
                with archive.open(info) as handle:
                    descr = _read_descr(handle.read(_HEADER_BYTES))
                if descr is None:
                    raise Rejected("worker_output_unreadable")
                descrs[stem] = descr
    except Rejected:
        raise
    except (OSError, RuntimeError, zipfile.BadZipFile):
        raise Rejected("worker_output_unreadable") from None
    return descrs


def _check_descr(item, descr):
    dtype = _as_dtype(descr)
    if dtype is None:
        raise Rejected("worker_output_bad_dtype", field=item.name)
    if dtype.hasobject:
        raise Rejected("worker_output_executable_payload", field=item.name)
    if dtype.kind not in _NUMERIC_KINDS:
        raise Rejected("worker_output_bad_dtype", field=item.name)
    if item.dtype is not None and dtype != np.dtype(item.dtype):
        raise Rejected("worker_output_bad_dtype", field=item.name)
    if item.coordinate and dtype.kind not in _REAL_KINDS:
        raise Rejected("worker_output_bad_dtype", field=item.name)


def _check_meta_descr(descr):
    dtype = _as_dtype(descr)
    if dtype is None or dtype.hasobject or dtype.kind not in "US":
        raise Rejected("worker_output_bad_meta")


def _check_values(item, array):
    if array.ndim != len(item.shape):
        raise Rejected("worker_output_bad_shape", field=item.name)
    for expected, actual in zip(item.shape, array.shape):
        if expected is not None and expected != actual:
            raise Rejected("worker_output_bad_shape", field=item.name)
    if item.coordinate and array.size == 0:
        raise Rejected("worker_output_bad_shape", field=item.name)
    finite = np.isfinite(array)
    if item.coordinate:
        if not finite.all():
            raise Rejected("worker_output_nonfinite", field=item.name)
        if array.size > 1 and not (np.all(np.diff(array) > 0) or np.all(np.diff(array) < 0)):
            raise Rejected("worker_output_nonmonotonic", field=item.name)
    elif not finite.all():
        if np.isinf(array).any() or not item.allow_nan:
            raise Rejected("worker_output_nonfinite", field=item.name)


def _units(raw):
    if raw.shape != () or raw.dtype.kind not in "US":
        raise Rejected("worker_output_bad_meta")
    text = raw.item()
    if isinstance(text, bytes):
        try:
            text = text.decode("utf-8")
        except UnicodeDecodeError:
            raise Rejected("worker_output_bad_meta") from None
    try:
        document = json.loads(text)
    except (TypeError, ValueError):
        raise Rejected("worker_output_bad_meta") from None
    if not isinstance(document, dict) or set(document) - {"units"}:
        raise Rejected("worker_output_bad_meta")
    units = document.get("units", {})
    if not isinstance(units, dict):
        raise Rejected("worker_output_bad_meta")
    for name, unit in units.items():
        if not isinstance(name, str) or not isinstance(unit, str):
            raise Rejected("worker_output_bad_meta")
    return units


def _order(array):
    if array.size < 2:
        return "single"
    return "increasing" if np.all(np.diff(array) > 0) else "decreasing"


def _entry(item, array):
    entry = {
        "shape": [int(size) for size in array.shape],
        "dtype": array.dtype.name,
        "unit": item.unit,
        "finite": int(np.count_nonzero(np.isfinite(array))),
        "total": int(array.size),
    }
    if item.coordinate:
        entry["coordinate"] = {
            "order": _order(array),
            "minimum": float(array.min()),
            "maximum": float(array.max()),
        }
    return entry
