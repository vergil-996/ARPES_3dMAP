# -*- coding: utf-8 -*-
"""builtin.canvas 的右键菜单贡献：轴标题编辑入口（2D / 3D）。"""
from __future__ import annotations

from typing import Any

from bandscope.contracts.services import CORE_CANVAS


def create_axis_title_menu(ctx: Any):
    """``canvas.context_menu`` · ``anchor:ctx.axis_title`` 的模块级菜单工厂。"""
    from PyQt5.QtWidgets import QMenu

    service = None
    if ctx is not None:
        try:
            service = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            service = None
    if service is None:
        return None
    view_id = getattr(service, "context_menu_view_id", None)
    state_getter = getattr(service, "axis_title_menu_state", None)
    state = state_getter(view_id) if callable(state_getter) else {}
    if not isinstance(state, dict) or not state.get("can_edit"):
        return None
    view_kind = str(state.get("view_kind") or "")
    menu = QMenu("轴标题")
    if view_kind == "3d":
        edit = menu.addAction("轴标题…")
        edit.triggered.connect(
            lambda _checked=False, vid=view_id: service.edit_three_d_axis_titles(view_id=vid)
        )
        reset = menu.addAction("恢复默认文字")
        reset.setEnabled(bool(state.get("has_text_overrides")))
        reset.triggered.connect(
            lambda _checked=False, vid=view_id: service.reset_three_d_axis_title_texts(view_id=vid)
        )
        return menu
    if view_kind == "2d":
        for axis, label in (("x", "横轴标题…"), ("y", "纵轴标题…")):
            action = menu.addAction(label)
            action.triggered.connect(
                lambda _checked=False, target=axis, vid=view_id: service.edit_2d_axis_title(
                    target, view_id=vid
                )
            )
        reset_text = menu.addAction("恢复默认文字")
        reset_text.setEnabled(bool(state.get("has_text_overrides")))
        reset_text.triggered.connect(
            lambda _checked=False, vid=view_id: service.reset_2d_axis_title_texts(view_id=vid)
        )
        reset_position = menu.addAction("恢复默认位置")
        reset_position.setEnabled(bool(state.get("has_position_overrides")))
        reset_position.triggered.connect(
            lambda _checked=False, vid=view_id: service.reset_2d_axis_title_positions(view_id=vid)
        )
        return menu
    return None


def create_axes_visibility_action(ctx: Any):
    """``canvas.context_menu`` · ``anchor:ctx.axis_title`` 的 3D 坐标轴开关动作。"""
    from PyQt5.QtWidgets import QAction

    service = None
    if ctx is not None:
        try:
            service = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            service = None
    if service is None:
        return None
    view_id = getattr(service, "context_menu_view_id", None)
    if not view_id:
        return None
    state_getter = getattr(service, "axis_title_menu_state", None)
    state = state_getter(view_id) if callable(state_getter) else {}
    if not isinstance(state, dict) or str(state.get("view_kind") or "") != "3d":
        return None
    getter = getattr(service, "show_3d_axes", None)
    current = bool(getter()) if callable(getter) else True
    action = QAction("显示 3D 坐标轴", None)
    action.setObjectName("builtin_canvas_menu_show_3d_axes")
    action.setCheckable(True)
    action.setChecked(current)
    setter = getattr(service, "set_show_3d_axes", None)
    if callable(setter):
        action.toggled.connect(lambda checked=False: setter(bool(checked)))
    return action


def _sort_key(item: Any):
    return (float(getattr(item, "order", 100.0) or 0.0), str(getattr(item, "item_id", "") or ""))


def ordered_menu_contributions(
    contributions, slot_id: str, standard_anchors=()
):
    """按槽位锚点计划排好菜单贡献项（与 shell 槽位约定一致的纯排序）。"""
    items = [item for item in contributions if getattr(item, "slot_id", "") == slot_id]
    items.sort(key=_sort_key)
    anchors = list(standard_anchors or ())
    seen = set(anchors)
    for item in items:
        item_id = str(getattr(item, "item_id", "") or "")
        if getattr(item, "anchor", None) is None and item_id.startswith("anchor:") and item_id not in seen:
            anchors.append(item_id)
            seen.add(item_id)
    referenced = {
        item.anchor.relative_to
        for item in items
        if getattr(item, "anchor", None) is not None and item.anchor.relative_to
    }
    for anchor_id in sorted(referenced):
        if anchor_id not in seen:
            anchors.append(anchor_id)
            seen.add(anchor_id)
    anchor_items = {anchor_id: [] for anchor_id in anchors}
    before = {anchor_id: [] for anchor_id in anchors}
    after = {anchor_id: [] for anchor_id in anchors}
    headers = {anchor_id: [] for anchor_id in anchors}
    footers = {anchor_id: [] for anchor_id in anchors}
    end_items = []
    buckets = {
        "before": before,
        "after": after,
        "inside_header": headers,
        "inside_footer": footers,
    }
    for item in items:
        anchor = getattr(item, "anchor", None)
        if anchor is None:
            item_id = str(getattr(item, "item_id", "") or "")
            if item_id.startswith("anchor:") and item_id in anchor_items:
                anchor_items[item_id].append(item)
            else:
                end_items.append(item)
            continue
        relative_to = getattr(anchor, "relative_to", None)
        if relative_to is None:
            end_items.append(item)
            continue
        bucket = buckets.get(getattr(anchor, "position", "after"))
        if bucket is None or relative_to not in bucket:
            end_items.append(item)
            continue
        bucket[relative_to].append(item)
    ordered = []
    for anchor_id in anchors:
        ordered.extend(before.get(anchor_id, ()))
        ordered.extend(headers.get(anchor_id, ()))
        ordered.extend(anchor_items.get(anchor_id, ()))
        ordered.extend(footers.get(anchor_id, ()))
        ordered.extend(after.get(anchor_id, ()))
    ordered.extend(end_items)
    return ordered


__all__ = [
    "create_axis_title_menu",
    "create_axes_visibility_action",
    "ordered_menu_contributions",
];
