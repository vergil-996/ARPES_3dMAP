# -*- coding: utf-8 -*-
"""builtin.canvas 的右键菜单贡献：轴标题编辑入口（2D / 3D）。"""
from __future__ import annotations

import weakref
from typing import Any

from bandscope.builtin.canvas.topics import (
    CANVAS_FOCUSED_VIEW_CHANGED_TOPIC,
    CANVAS_SHOW_AXES_CHANGED_TOPIC,
)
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
    # 1.x：轴标题项平铺在主右键菜单中（而非嵌套子菜单）；直接调用工厂的测试仍可读取该 QMenu。
    menu.setProperty("bandscopeFlattenMenu", True)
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
    getter = getattr(service, "show_view_axes", None)
    current = bool(getter(view_id)) if callable(getter) else True
    action = QAction("显示 3D 坐标轴", None)
    action.setObjectName("builtin_canvas_menu_show_3d_axes")
    action.setCheckable(True)
    action.setChecked(current)
    setter = getattr(service, "set_view_axes", None)
    if callable(setter):
        action.toggled.connect(lambda checked=False, vid=view_id: setter(vid, bool(checked)))
    return action


def create_axes_toggle_widget(parent: Any, ctx: Any):
    """``canvas.floating_toolbar`` · ``anchor:tool.axes`` 的「显示坐标」开关按钮。

    只作用于当前聚焦的 3D 视图：勾选态以画布服务的按视图状态为准，在
    「坐标轴变化」与「焦点变化」两个主题上同步。
    """
    from PyQt5.QtCore import QObject, QSize, Qt, QTimer, pyqtSlot
    from PyQt5.QtWidgets import QToolButton, QWidget
    import bandscope.ui.theme as theme

    parent_widget = parent if isinstance(parent, QWidget) else None
    service = None
    if ctx is not None:
        try:
            service = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            service = None
    button = QToolButton(parent_widget)
    button.setObjectName("builtin_canvas_axes_toggle")
    button.setProperty("workspaceChecked", True)
    button.setProperty("buttonKind", "quiet")
    button.setStyleSheet(theme.tool_button_qss("quiet"))
    button.setAccessibleName("显示坐标")
    button.setToolTip("显示坐标")
    button.setCheckable(True)
    button.setAutoRaise(True)
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    button.setToolButtonStyle(Qt.ToolButtonIconOnly)
    try:
        theme.set_button_icon(button, "ic_fluent_grid_regular", 16)
    except Exception:
        pass
    button.setIconSize(QSize(16, 16))
    focused_getter = getattr(service, "focused_view_id", None)
    view_getter = getattr(service, "show_view_axes", None)
    view_setter = getattr(service, "set_view_axes", None)

    def _current_state() -> bool:
        """聚焦视图的坐标轴状态；没有聚焦视图时回落全局默认值。"""
        try:
            view_id = focused_getter() if callable(focused_getter) else None
            if view_id and callable(view_getter):
                return bool(view_getter(view_id))
            getter = getattr(service, "show_3d_axes", None)
            return bool(getter()) if callable(getter) else True
        except Exception:
            return True

    # 订阅与延迟回调的生命周期可能超过这次工具栏挂载。
    button_ref = weakref.ref(button)

    def _present(value: bool) -> None:
        button = button_ref()
        if button is None:
            return
        try:
            if bool(button.isChecked()) == bool(value):
                return
            prior = button.blockSignals(True)
            try:
                button.setChecked(bool(value))
            finally:
                button.blockSignals(prior)
        except RuntimeError:
            # 控件已被销毁（宿主已释放）：放弃同步，不再触碰底层对象。
            return

    _present(_current_state())

    def _on_toggled(value: bool) -> None:
        try:
            if callable(view_setter) and callable(focused_getter):
                view_id = focused_getter()
                applied = bool(view_id) and bool(view_setter(view_id, bool(value)))
            else:
                # 兼容只有全局开关的服务替身。
                setter = getattr(service, "set_show_3d_axes", None)
                applied = bool(setter(bool(value))) if callable(setter) else False
        except Exception:
            applied = False
        if not applied:
            # 聚焦视图不是 3D 面：按钮回到服务里的真实状态。
            _present(_current_state())

    button.toggled.connect(_on_toggled)

    subscriber = getattr(ctx, "subscribe", None)
    disposables = []
    if callable(subscriber):
        for topic in (CANVAS_SHOW_AXES_CHANGED_TOPIC, CANVAS_FOCUSED_VIEW_CHANGED_TOPIC):
            try:
                disposable = subscriber(topic, lambda _payload=None: _present(_current_state()))
            except Exception:
                disposable = None
            if disposable is not None:
                disposables.append(disposable)
    if disposables:
        # destroyed 在子对象析构前发出。用无参 Qt 槽避免包装正在析构的按钮。
        class _SubscriptionGuard(QObject):
            @pyqtSlot()
            def release(self) -> None:
                for disposable in disposables:
                    try:
                        disposable.release()
                    except Exception:
                        pass

        guard = _SubscriptionGuard(button)
        button.destroyed.connect(guard.release)
    # 宿主恢复每视图控件状态之后，再以服务状态为准同步一次。
    try:
        QTimer.singleShot(0, lambda: _present(_current_state()))
    except Exception:
        pass
    return button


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
