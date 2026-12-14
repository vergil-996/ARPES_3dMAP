# -*- coding: utf-8 -*-
"""插件结果页的快照：曲线组与二维数组的校验、上下文与导出载荷。

唯一真值来自登记时传入的 params。这里只做校验、冻结与读取，不重算、不读
当前数据源；宿主据此建页、画图与导出，Agent 预览走同一份快照。因此换数据或关掉
来源页后，已登记的结果仍然可以查看与导出。

不变式：

- 坐标必须有限且严格单调（升序或降序都允许），长度必须与数据逐一对应；
- 数值里的 NaN 是声明过的缺失点，原样保留、不写零；正负无穷一律拒收；
- 长度不匹配、坐标不单调、类型不对一律返回 None，不拼接、不截断、不补齐；
- 曲线组共用同一条横坐标，逐点完全相等才收。
"""
from __future__ import annotations

import re
from typing import Mapping, Optional, Tuple

import numpy as np

#: 结果页种类：冻结快照，不参与体积计算，也不依赖当前活动数据源。
CURVES_PAGE_KIND = "plugin_curves"
MAP_PAGE_KIND = "plugin_map"

#: 曲线组的视图：与比较页共用 1D 多曲线绘制（各自的标签与图例）。
CURVES_VIEW = "1d_comparison"
#: 二维结果页自己的视图：不带裁剪 / 定位器 / 显示统计这些切片交互。
MAP_VIEW = "plugin_map"

#: 与 Agent 预览的上限一致：一张图最多 12 条曲线。
MAX_CURVES = 12
MAX_POINTS = 200_000
MAX_CELLS = 4_000_000


# ---------------------------------------------------------------------------
# 校验：只认 params，不重算
# ---------------------------------------------------------------------------


def normalize_curves(params) -> Optional[dict]:
    """校验曲线组快照；不合格返回 None（不拼接、不截断、不补齐）。"""
    if not isinstance(params, Mapping):
        return None
    spec = params.get("curves")
    if not isinstance(spec, Mapping):
        return None
    xlabel = _text(spec.get("xlabel"))
    ylabel = _text(spec.get("ylabel"))
    if xlabel is None or ylabel is None:
        return None
    series = spec.get("series")
    if not isinstance(series, (list, tuple)) or not 1 <= len(series) <= MAX_CURVES:
        return None
    shared = None
    curves = []
    for index, item in enumerate(series):
        if not isinstance(item, Mapping):
            return None
        x = _vector(item.get("x_data"))
        y = _vector(item.get("y_data"))
        if x is None or y is None or x.size != y.size:
            return None
        if x.size < 2 or x.size > MAX_POINTS:
            return None
        if not _strict_monotonic(x):
            return None
        if not _finite_or_missing(y):
            return None
        label = _text(item.get("label"), default=f"曲线 {index + 1}")
        if label is None:
            return None
        if shared is None:
            shared = x
        elif not np.array_equal(shared, x):
            # 曲线组共用同一条 x；不同坐标必须由调用方拆成两张结果页。
            return None
        curves.append({"label": label, "y_data": [float(value) for value in y]})
    return {
        "xlabel": xlabel,
        "ylabel": ylabel,
        "x": [float(value) for value in shared],
        "series": curves,
        "point_count": int(shared.size),
        "curve_count": len(curves),
    }


def normalize_map(params) -> Optional[dict]:
    """校验二维结果快照；形状与坐标不符返回 None。"""
    if not isinstance(params, Mapping):
        return None
    spec = params.get("map")
    if not isinstance(spec, Mapping):
        return None
    texts = {}
    for key, default in (
        ("xlabel", ""),
        ("ylabel", ""),
        ("value_label", ""),
        ("value_unit", ""),
        ("x_unit", ""),
        ("y_unit", ""),
    ):
        value = _text(spec.get(key), default=default)
        if value is None:
            return None
        texts[key] = value
    if not texts["value_label"].strip():
        # 物理量必须声明；不给默认的「强度」。
        return None
    x = _vector(spec.get("x"))
    y = _vector(spec.get("y"))
    if x is None or y is None or x.size < 2 or y.size < 2:
        return None
    if not _strict_monotonic(x) or not _strict_monotonic(y):
        return None
    values = spec.get("data")
    if values is None or isinstance(values, (str, bytes, Mapping)):
        return None
    try:
        data = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if data.ndim != 2 or data.shape != (x.size, y.size):
        return None
    if data.size > MAX_CELLS:
        return None
    if not _finite_or_missing(data):
        return None
    result = {
        "x": [float(value) for value in x],
        "y": [float(value) for value in y],
        # 校验后的只读网格：上下文与导出都从这里取，不再重算。
        "data": data,
        "point_count": [int(x.size), int(y.size)],
    }
    result.update(texts)
    return result


# ---------------------------------------------------------------------------
# 上下文：屏幕、出版图与 Agent 预览共用
# ---------------------------------------------------------------------------


def curves_context(title, snapshot: Mapping) -> dict:
    """曲线组上下文：与比较页同一个 view，各自带标签。"""
    x = [float(value) for value in snapshot["x"]]
    curves = [
        {
            "curve_id": f"plugin:{index + 1}",
            "label": str(item["label"]),
            "source_title": str(title or ""),
            "x_data": list(x),
            "y_data": list(item["y_data"]),
            "palette_slot": index,
            "is_base": index == 0,
        }
        for index, item in enumerate(snapshot["series"])
    ]
    return {
        "view": CURVES_VIEW,
        "title": str(title or ""),
        "xlabel": str(snapshot["xlabel"]),
        "ylabel": str(snapshot["ylabel"]),
        # 页面自己声明轴名：不按当前数据源的坐标元数据改写。
        "declared_axis_labels": True,
        "curve_group": True,
        "curves": curves,
    }


def map_context(title, snapshot: Mapping) -> dict:
    """二维结果上下文：带自己的坐标、标签与物理量。"""
    return {
        "view": MAP_VIEW,
        "title": str(title or ""),
        "data": np.asarray(snapshot["data"], dtype=np.float64),
        "x": np.asarray(snapshot["x"], dtype=np.float64),
        "y": np.asarray(snapshot["y"], dtype=np.float64),
        "xlabel": str(snapshot["xlabel"]),
        "ylabel": str(snapshot["ylabel"]),
        "value_label": str(snapshot["value_label"]),
        "value_unit": str(snapshot["value_unit"]),
        "x_unit": str(snapshot["x_unit"]),
        "y_unit": str(snapshot["y_unit"]),
        "declared_axis_labels": True,
    }


def value_label_text(snapshot: Mapping) -> str:
    """色条标题：物理量（单位）；没有单位时只写物理量。"""
    label = str(snapshot.get("value_label") or "").strip() or "值"
    unit = str(snapshot.get("value_unit") or "").strip()
    return f"{label}（{unit}）" if unit else label


# ---------------------------------------------------------------------------
# 导出载荷
# ---------------------------------------------------------------------------


def export_keys(snapshot: Mapping) -> Tuple[str, str]:
    """数值导出的两条坐标键：取自声明的轴名，冲突时退回 x / y。"""
    x_key = _export_key(snapshot.get("xlabel"), "x")
    y_key = _export_key(snapshot.get("ylabel"), "y")
    if y_key == x_key:
        y_key = "y" if x_key != "y" else "y_axis"
    return x_key, y_key


def map_data_payload(snapshot: Mapping) -> Tuple[dict, Optional[str]]:
    """二维数值导出：x 列、y 行、单元格为数值（NaN 即声明缺失）。"""
    x_key, y_key = export_keys(snapshot)
    payload: dict = {
        x_key: np.asarray(snapshot["x"], dtype=np.float64),
        y_key: np.asarray(snapshot["y"], dtype=np.float64),
        # intensity 是既有表格导出识别矩阵主数据的键名；物理量由标签声明。
        "intensity": np.asarray(snapshot["data"], dtype=np.float64),
        "value_label": np.asarray([str(snapshot["value_label"])]),
    }
    for key in ("value_unit", "xlabel", "ylabel", "x_unit", "y_unit"):
        text = str(snapshot.get(key) or "")
        if text:
            payload[key] = np.asarray([text])
    return payload, None


def map_publication_payload(snapshot: Mapping) -> dict:
    """出版图载荷：坐标、标签、色条标题都在这里定死。"""
    return {
        "x": np.asarray(snapshot["x"], dtype=np.float64),
        "y": np.asarray(snapshot["y"], dtype=np.float64),
        "data": np.asarray(snapshot["data"], dtype=np.float64),
        "xlabel": str(snapshot["xlabel"]),
        "ylabel": str(snapshot["ylabel"]),
        "colorbar_label": value_label_text(snapshot),
    }


def curves_publication_payload(title, snapshot: Mapping) -> dict:
    """曲线组出版图载荷：每条曲线带自己的标签。"""
    return {
        "title": str(title or ""),
        "xlabel": str(snapshot["xlabel"]),
        "ylabel": str(snapshot["ylabel"]),
        "x": np.asarray(snapshot["x"], dtype=np.float64),
        "curves": [
            {
                "label": str(item["label"]),
                "y": np.asarray(item["y_data"], dtype=np.float64),
            }
            for item in snapshot["series"]
        ],
    }


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _text(value, *, default: str = ""):
    if value is None:
        return default
    return value if isinstance(value, str) else None


def _vector(value):
    if value is None or isinstance(value, (str, bytes, Mapping)):
        return None
    try:
        array = np.asarray(value, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if array.ndim != 1 or array.size == 0:
        return None
    return array


def _strict_monotonic(values) -> bool:
    if values.size < 2 or not np.all(np.isfinite(values)):
        return False
    steps = np.diff(values)
    return bool(np.all(steps > 0) or np.all(steps < 0))


def _finite_or_missing(values) -> bool:
    """有限值或声明缺失（NaN）；正负无穷与其他非有限值都不收。"""
    return bool(np.all(np.isfinite(values) | np.isnan(values)))


def _export_key(label, fallback: str) -> str:
    token = str(label or "").strip().split(" ")[0]
    token = re.sub(r"[^0-9A-Za-z_]+", "_", token).strip("_")
    if not token or token[0].isdigit():
        return fallback
    return token
