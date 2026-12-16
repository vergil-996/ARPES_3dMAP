# -*- coding: utf-8 -*-
"""「二维积分演示」的纯数值部分（2.0 协议）。

``DataSnapshot`` 的二维快照数组按契约形状是 ``(ny, nx)``，``axes = (x_axis, y_axis)``：

- ``axis == "x"``：沿 x 轴求和（对列求和），得到沿 y 轴变化的曲线；
- ``axis == "y"``：沿 y 轴求和（对行求和），得到沿 x 轴变化的曲线。

只依赖 NumPy 与冻结契约错误类型；不导入 Qt、宿主或旧扩展协议。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.contracts.errors import ErrorCode, TaskCancelledError

#: 每个分块的行/列数。越大越快，越小取消越灵敏。
CHUNK = 1024

AXIS_X = "x"
AXIS_Y = "y"
AXIS_CHOICES = (AXIS_X, AXIS_Y)


def axis_label(axis: str) -> str:
    return "沿 x 轴积分" if axis == AXIS_X else "沿 y 轴积分"


def axis_text(label: str, unit: str) -> str:
    label_text = str(label or "").strip()
    unit_text = str(unit or "").strip()
    if label_text and unit_text:
        return f"{label_text} ({unit_text})"
    return label_text or unit_text


def integrate_along(data, axis: str, *, cancel: Optional[Any] = None, chunk: int = CHUNK) -> np.ndarray:
    """沿 ``axis`` 对二维数组求和；每个分块前检查一次取消。

    输入数组形状为 ``(ny, nx)``。分块内使用 NumPy 自己的成对求和，常见二维结果
    与直接按轴求和逐位一致。
    """
    values = np.asarray(data, dtype=np.float64)
    if values.ndim != 2:
        raise ValueError("演示插件只处理二维数组。")
    step = max(1, int(chunk))
    if axis == AXIS_X:
        totals = np.zeros(values.shape[0], dtype=np.float64)
        for start in range(0, values.shape[0], step):
            if cancel is not None:
                cancel.raise_if_cancelled()
            stop = min(start + step, values.shape[0])
            totals[start:stop] += values[start:stop, :].sum(axis=1)
        return totals
    if axis == AXIS_Y:
        totals = np.zeros(values.shape[1], dtype=np.float64)
        for start in range(0, values.shape[1], step):
            if cancel is not None:
                cancel.raise_if_cancelled()
            stop = min(start + step, values.shape[1])
            totals[start:stop] += values[:, start:stop].sum(axis=0)
        return totals
    raise ValueError(f"未知的积分方向：{axis!r}")


def curve_spec(axis: str, inputs: Mapping[str, Any]) -> Tuple[str, str, str, str, str, str]:
    """返回 (x_key, x_values_key, x_label, x_unit, title_suffix, source_title)。"""
    source_title = str(inputs.get("source_title") or inputs.get("page_title") or "二维结果")
    if axis == AXIS_X:
        return (
            str(inputs.get("y_axis_key") or "Y"),
            "y_values",
            str(inputs.get("y_label") or "y"),
            str(inputs.get("y_unit") or ""),
            f"{source_title}（沿 x 轴积分）",
            source_title,
        )
    return (
        str(inputs.get("x_axis_key") or "X"),
        "x_values",
        str(inputs.get("x_label") or "x"),
        str(inputs.get("x_unit") or ""),
        f"{source_title}（沿 y 轴积分）",
        source_title,
    )


def run_integral(inputs: Mapping[str, Any], params: Mapping[str, Any], cancel: Any, progress: Any = None) -> Dict[str, Any]:
    """计算任务工作函数：``(inputs, params, cancel[, progress]) -> dict``。

    只读输入，不修改原始数组；返回的 ``x_data``/``y_data`` 为 float64 一维数组。
    """
    axis = str((params or {}).get("axis") or AXIS_X).strip().lower()
    if axis not in AXIS_CHOICES:
        raise ValueError(f"未知的积分方向：{axis!r}")
    data = np.asarray((inputs or {}).get("data"), dtype=np.float64)
    if data.ndim != 2:
        raise ValueError("演示插件只处理二维数组。")
    chunk = int((params or {}).get("chunk") or CHUNK)
    if cancel is not None:
        cancel.raise_if_cancelled()
    totals = integrate_along(data, axis, cancel=cancel, chunk=chunk)
    if cancel is not None:
        cancel.raise_if_cancelled()
    if progress is not None:
        try:
            progress(1.0, "积分完成")
        except Exception:
            pass
    x_key, values_key, x_label, x_unit, title, source_title = curve_spec(axis, inputs)
    x_values = np.asarray((inputs or {}).get(values_key), dtype=np.float64).reshape(-1)
    if x_values.size != totals.size:
        raise ValueError(
            f"积分结果长度 {totals.size} 与横轴坐标长度 {x_values.size} 不一致。"
        )
    xlabel = axis_text(x_label, x_unit)
    return {
        "x_data": np.ascontiguousarray(x_values, dtype=np.float64),
        "y_data": np.ascontiguousarray(totals, dtype=np.float64),
        "xlabel": xlabel,
        "ylabel": "Intensity (a.u.)",
        "x_axis_key": x_key,
        "x_label": x_label,
        "x_unit": x_unit,
        "title": title,
        "source_title": source_title,
        "axis": axis,
        "chunk": int(chunk),
        "source_page": str((inputs or {}).get("page_id") or ""),
        "data_generation": int((inputs or {}).get("data_generation") or 0),
        "source_shape": [int(data.shape[0]), int(data.shape[1])],
    }


def build_generic_curve_params(result: Mapping[str, Any]) -> Dict[str, Any]:
    """把积分结果转成 ``builtin:generic_curve`` 页的合法页面参数。"""
    x_values = np.asarray(result.get("x_data"), dtype=np.float64).reshape(-1)
    y_values = np.asarray(result.get("y_data"), dtype=np.float64).reshape(-1)
    if x_values.size == 0 or x_values.size != y_values.size:
        raise ValueError("积分曲线为空或横纵坐标长度不一致。")
    title = str(result.get("title") or "二维积分结果")
    source_title = str(result.get("source_title") or title)
    base_curve = {
        "curve_kind": "plugin_curve",
        "curve_id": "main",
        "title": title,
        "source_title": source_title,
        "label": title,
        "xlabel": str(result.get("xlabel") or ""),
        "x_axis_key": str(result.get("x_axis_key") or ""),
        "x_data": [float(value) for value in x_values],
        "y_data": [float(value) for value in y_values],
    }
    return {
        "base_curve": base_curve,
        "plugin_analysis": {
            "plugin_id": "integral_demo",
            "axis": str(result.get("axis") or AXIS_X),
            "chunk": int(result.get("chunk") or CHUNK),
            "source_page": str(result.get("source_page") or ""),
            "source_title": source_title,
            "source_shape": list(result.get("source_shape") or []),
            "data_generation": int(result.get("data_generation") or 0),
        },
    }


__all__ = [
    "AXIS_CHOICES",
    "AXIS_X",
    "AXIS_Y",
    "CHUNK",
    "axis_label",
    "axis_text",
    "build_generic_curve_params",
    "curve_spec",
    "integrate_along",
    "run_integral",
]
