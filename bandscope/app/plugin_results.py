"""Register validated algorithm outputs as result pages under their source page.

The restricted process returns numbers only; this module turns each validated output
into the page its kind needs, through the host's own registration entry points. It
never switches the user's page and never writes a file.
"""
from __future__ import annotations

import numpy as np

from bandscope.agent.tools import Rejected


def _value_label(result) -> str:
    """The vertical axis of a curve group: the quantity, with its unit when it has one."""
    unit = str(result.get("unit") or "")
    label = str(result.get("label") or result.get("name") or "结果")
    return f"{label}（{unit}）" if unit else label


def _series(result) -> list:
    """One entry per curve of a group, all on the group's single coordinate axis."""
    x, y = np.asarray(result["arrays"]["x"]), np.asarray(result["arrays"]["y"])
    rows = y if y.ndim == 2 else y.reshape(1, -1)
    return [{"label": str(label), "x_data": x.tolist(), "y_data": row.tolist()}
            for label, row in zip(result["labels"], rows)]


def register_outputs(window, target, results, analysis) -> list:
    """One result page per validated output, under the target's source page.

    Returns [{"name", "kind", "page_id"}] in output order. A page the host refuses
    raises Rejected("result_unavailable"); nothing is written to disk.
    """
    spec = target.spec
    title = str(analysis.get("title") or "算法结果")
    pages = []
    for result in results:
        kind, label = result["kind"], str(result.get("label") or result.get("name") or "结果")
        name = title if len(results) == 1 else f"{title} · {label}"
        common = {"title": name, "source_page_id": spec.page_id, "source_title": spec.title,
                  "data_scope_id": spec.data_scope_id}
        if kind == "curve_1d":
            page = window.add_plugin_result_page(params={
                "curve_kind": "plugin_curve", "plugin_analysis": analysis,
                "base_curve": {"curve_kind": "plugin_curve", "title": name, "source_title": spec.title,
                               "label": label, "xlabel": result["x_label"],
                               "x_data": np.asarray(result["arrays"]["x"]).tolist(),
                               "y_data": np.asarray(result["arrays"]["y"]).tolist()}}, **common)
        elif kind == "curves_1d":
            page = window.add_plugin_curves_page(params={
                "plugin_analysis": analysis,
                "curves": {"xlabel": result["x_label"], "ylabel": _value_label(result),
                           "series": _series(result)}}, **common)
        elif kind == "map_2d":
            page = window.add_plugin_map_page(params={
                "plugin_analysis": analysis,
                "map": {"x": np.asarray(result["arrays"]["x"]).tolist(),
                        "y": np.asarray(result["arrays"]["y"]).tolist(),
                        "data": np.asarray(result["arrays"]["z"]).tolist(), "xlabel": result["x_label"],
                        "ylabel": result["y_label"], "value_label": label,
                        "value_unit": result["unit"], "x_unit": result["axis_unit"],
                        "y_unit": result["axis2_unit"]}}, **common)
        else:
            raise Rejected("invalid_output", name=str(result.get("name")))
        if page is None:
            raise Rejected("result_unavailable", output=str(result.get("name")), executed=False)
        pages.append({"name": result["name"], "kind": kind, "page_id": str(page.page_id)})
    return pages
