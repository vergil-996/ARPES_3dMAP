# -*- coding: utf-8 -*-
"""零 Qt 的数据／表格写出：.mat / .npz / .csv / .txt 原子落盘与显式主坐标键。

写出失败不损坏已有旧文件：先写同目录临时文件，完成后再替换目标文件。
调用方给出 primary_x_key 时，表格首列直接用该键，不再只按长度猜轴。
"""
from __future__ import annotations

import os
import tempfile
from typing import Optional, Sequence, Tuple

import numpy as np
from scipy.io import savemat

#: 本身是曲线／矩阵数据的键：匹配横轴时必须排除。
_PRIMARY_KEYS = ("intensity", "sample")

_CURVE_PREFER = ("time", "E", "k", "kx", "ky")
_MATRIX_ROW_PREFER = ("k", "kx", "ky", "E", "time")
_MATRIX_COL_PREFER = ("E", "ky", "kx", "k", "time")


def sanitize_save_path(path, selected_filter=""):
    """按所选过滤器补齐扩展名；与既有对话框行为一致。"""
    root, ext = os.path.splitext(path)
    ext = ext.lower()
    filter_lower = (selected_filter or "").lower()

    if "txt" in filter_lower:
        desired = ".txt"
    elif "csv" in filter_lower:
        desired = ".csv"
    elif "npz" in filter_lower:
        desired = ".npz"
    elif "png" in filter_lower:
        desired = ".png"
    elif "pdf" in filter_lower:
        desired = ".pdf"
    elif "svg" in filter_lower:
        desired = ".svg"
    elif "*.ai" in filter_lower or "illustrator" in filter_lower:
        desired = ".ai"
    else:
        desired = ".mat"

    if ext == desired:
        return path
    return root + desired


def format_cell(value) -> str:
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if np.isnan(number):
        return ""
    if np.isinf(number):
        return "inf" if number > 0 else "-inf"
    return f"{number:.8g}"


def format_comment_value(value) -> str:
    arr = np.asarray(value)
    if arr.ndim == 0:
        return format_cell(arr.item())
    flat = arr.reshape(-1)
    if flat.size <= 6:
        return "[" + ", ".join(format_cell(v) for v in flat) + "]"
    return f"[{flat.size} values]"


def match_1d_axis(
    export_data, length, prefer, exclude: Sequence[str] = ()
) -> Tuple[Optional[str], Optional[np.ndarray]]:
    """按偏好顺序、其次按出现顺序找一根长度匹配的 1D 轴。"""
    for key in prefer:
        if key in exclude:
            continue
        value = export_data.get(key)
        if value is None:
            continue
        arr = np.asarray(value)
        if arr.ndim == 1 and arr.shape[0] == length:
            return key, arr
    for key, value in export_data.items():
        if key in exclude:
            continue
        arr = np.asarray(value)
        if arr.ndim == 1 and arr.shape[0] == length:
            return key, arr
    return None, None


def find_tabular_primary(export_data) -> Tuple[Optional[str], Optional[np.ndarray]]:
    """表格主数据：二维矩阵优先，其次一维曲线。"""
    matrix = None
    curve = None
    for key in _PRIMARY_KEYS:
        value = export_data.get(key)
        if value is None:
            continue
        arr = np.asarray(value)
        if arr.ndim == 2 and matrix is None:
            matrix = arr
        elif arr.ndim == 1 and curve is None:
            curve = arr
    if matrix is not None:
        return "matrix", matrix
    if curve is not None:
        return "curve", curve
    return None, None


def _curve_text(is_csv, export_data, curve, x_key, x_arr) -> str:
    """CSV 只有表头与数据，TXT 额外写小数组元数据注释。"""
    length = curve.shape[0]
    sep = "," if is_csv else "\t"
    lines = []

    if not is_csv:
        for key, value in export_data.items():
            if key in (x_key, "intensity", "sample"):
                continue
            arr = np.asarray(value)
            if arr.ndim == 0 or (arr.ndim == 1 and arr.size <= 6):
                lines.append(f"# {key} = {format_comment_value(value)}")
        lines.append(f"# {x_key or 'index'}{sep}intensity")
    else:
        lines.append(f"{x_key or 'index'},intensity")

    for i in range(length):
        x_cell = format_cell(x_arr[i]) if x_arr is not None else str(i)
        y_cell = format_cell(curve[i])
        lines.append(f"{x_cell}{sep}{y_cell}")

    return "\n".join(lines) + "\n"


def _matrix_text(is_csv, export_data, matrix, row_key, row_arr, col_key, col_arr) -> str:
    n_rows, n_cols = matrix.shape
    sep = "," if is_csv else "\t"
    lines = []

    if not is_csv:
        lines.append(
            f"# rows = {row_key or 'index'} ({n_rows}), "
            f"columns = {col_key or 'index'} ({n_cols})"
        )
        for key, value in export_data.items():
            if key in (row_key, col_key, "sample", "intensity"):
                continue
            arr = np.asarray(value)
            if arr.ndim == 0 or (arr.ndim == 1 and arr.size <= 6):
                lines.append(f"# {key} = {format_comment_value(value)}")

    col_cells = [
        format_cell(c) for c in (col_arr if col_arr is not None else range(n_cols))
    ]
    corner = f"{row_key or 'index'} / {col_key or 'index'}"
    lines.append(sep.join([corner] + col_cells))

    for r in range(n_rows):
        row_cell = (
            format_cell(row_arr[r]) if row_arr is not None else str(r)
        )
        cells = [row_cell] + [
            format_cell(matrix[r, c]) for c in range(n_cols)
        ]
        lines.append(sep.join(cells))

    return "\n".join(lines) + "\n"


def format_tabular_text(export_data, *, format_id, primary_x_key=None) -> str:
    """直接构造文本载荷，避免写临时文件后重新读取。"""
    is_csv = str(format_id).lower() == "csv"
    kind, primary = find_tabular_primary(export_data)
    if kind == "curve":
        x_key, x_arr = None, None
        if primary_x_key is not None:
            candidate = export_data.get(primary_x_key)
            if candidate is not None:
                arr = np.asarray(candidate)
                if arr.ndim == 1 and arr.shape[0] == primary.shape[0]:
                    x_key, x_arr = primary_x_key, arr
        if x_key is None:
            x_key, x_arr = match_1d_axis(
                export_data, primary.shape[0], _CURVE_PREFER, exclude=_PRIMARY_KEYS
            )
        return _curve_text(is_csv, export_data, primary, x_key, x_arr)
    if kind == "matrix":
        row_key, row_arr = match_1d_axis(
            export_data, primary.shape[0], _MATRIX_ROW_PREFER, exclude=_PRIMARY_KEYS
        )
        col_key, col_arr = match_1d_axis(
            export_data,
            primary.shape[1],
            _MATRIX_COL_PREFER,
            exclude=(row_key,) + _PRIMARY_KEYS,
        )
        return _matrix_text(is_csv, export_data, primary, row_key, row_arr, col_key, col_arr)
    raise ValueError("导出数据中不包含可写为文本/表格的一维曲线或二维矩阵。")


def write_curve(path, export_data, curve, x_key, x_arr) -> None:
    _write_text_atomic(path, _curve_text(str(path).lower().endswith(".csv"), export_data, curve, x_key, x_arr))


def write_matrix(path, export_data, matrix, row_key, row_arr, col_key, col_arr) -> None:
    text = _matrix_text(str(path).lower().endswith(".csv"), export_data, matrix, row_key, row_arr, col_key, col_arr)
    _write_text_atomic(path, text)


def save_tabular_to_path(path, export_data, *, primary_x_key=None) -> None:
    fmt = "csv" if str(path).lower().endswith(".csv") else "txt"
    _write_text_atomic(path, format_tabular_text(export_data, format_id=fmt, primary_x_key=primary_x_key))


def save_dict_to_path(path, data_dict, *, primary_x_key=None) -> None:
    """按扩展名写 .npz / .txt / .csv / .mat；原子落盘，失败不损旧文件。"""
    lower = str(path).lower()
    if lower.endswith((".txt", ".csv")):
        save_tabular_to_path(path, data_dict, primary_x_key=primary_x_key)
        return

    serializable = {
        key: np.asarray(value)
        for key, value in data_dict.items()
        if value is not None
    }
    if lower.endswith(".npz"):
        _write_binary_atomic(path, lambda handle: np.savez(handle, **serializable))
        return
    _write_binary_atomic(path, lambda handle: savemat(handle, serializable))


# ---------------------------------------------------------------------------
# 原子写入
# ---------------------------------------------------------------------------


def _temp_path(path) -> str:
    directory = os.path.dirname(os.path.abspath(path)) or "."
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".bandscope-export-")
    os.close(fd)
    return tmp


def _discard(tmp) -> None:
    try:
        os.unlink(tmp)
    except OSError:
        pass


def _write_binary_atomic(path, writer) -> None:
    tmp = _temp_path(path)
    try:
        with open(tmp, "wb") as handle:
            writer(handle)
        os.replace(tmp, path)
    except BaseException:
        _discard(tmp)
        raise


def _write_text_atomic(path, text) -> None:
    tmp = _temp_path(path)
    try:
        with open(tmp, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        _discard(tmp)
        raise
