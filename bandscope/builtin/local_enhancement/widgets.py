# -*- coding: utf-8 -*-
"""显示对象卡片（anchor:card.display_target）：选择/新建/删除/重命名区域与锁定范围。"""
from __future__ import annotations

from PyQt5.QtCore import QSignalBlocker, Qt
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

import bandscope.ui.theme as theme
from bandscope.builtin.local_enhancement.enhancement_controls import RegionComboBox, SHOW_ALL_REGIONS_ID
from bandscope.ui.ui_controls import AnimatedLockButton

from .registry import runtime_for_context
from .state import DISPLAY_TARGET_ITEM_ID


class DisplayTargetCard(QFrame):
    """局部增强的「显示对象」卡片；还原 1.x 下拉框 + AnimatedLockButton 紧凑排版。"""

    def __init__(self, runtime, parent=None):
        super().__init__(parent)
        self._runtime = runtime
        self.setObjectName("enhancement_display_target_card")
        self.setFrameShape(QFrame.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 8)
        layout.setSpacing(6)

        # 1.x 形态：仅标题行 +「下拉框 + 锁定」一行；区域的增删由右键菜单与画布交互完成。
        self.title_label = QLabel("显示对象", self)
        self.title_label.setObjectName("enhancement_card_title")
        self.title_label.setStyleSheet(theme.field_label_qss())
        self.title_label.setFixedHeight(22)
        layout.addWidget(self.title_label)

        target_row = QHBoxLayout()
        target_row.setContentsMargins(0, 0, 0, 0)
        target_row.setSpacing(8)
        self.combo = RegionComboBox(self)
        self.combo.setObjectName("enhancement_region_combo")
        self.combo.target_changed.connect(self._on_target_changed)
        self.combo.rename_committed.connect(self._on_rename_committed)
        target_row.addWidget(self.combo, 1)

        self.lock_button = AnimatedLockButton(self)
        self.lock_button.setObjectName("enhancement_lock_button")
        self.lock_button.setAccessibleName("锁定全部强度范围")
        self.lock_button.setToolTip(
            "锁定全部强度范围：开启后，背景与所有增强区域分别按\n"
            "各自当前强度范围固定归一化，颜色与不透明度共用该范围。\n"
            "拖动时间轴或生成新结果页时仍按锁定范围映射，便于逐帧对比；\n"
            "再次点击恢复按每帧数据自动分配。锁定不会禁止编辑色阶或曲线。"
        )
        theme.style_push_button(self.lock_button, "secondary")
        self.lock_button.toggled.connect(self._on_lock_toggled)
        target_row.addWidget(self.lock_button)
        layout.addLayout(target_row)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("enhancement_status_label")
        self.status_label.setWordWrap(True)
        self.status_label.hide()
        layout.addWidget(self.status_label)
        self.setSizePolicy(self.sizePolicy().horizontalPolicy(), self.sizePolicy().verticalPolicy())
        self.sync_from_runtime()

    # ------------------------------------------------------------------ 同步
    def detach_runtime(self) -> None:
        self._runtime = None

    def sync_from_runtime(self) -> None:
        runtime = self._runtime
        state = None
        if runtime is not None:
            try:
                state = runtime.card_state()
            except Exception:
                state = None
        if not state or not state.get("available"):
            self.combo.blockSignals(True)
            try:
                self.combo.sync([], None, show_all=False)
            finally:
                self.combo.blockSignals(False)
            self.lock_button.setEnabled(False)
            with QSignalBlocker(self.lock_button):
                self.lock_button.setChecked(False)
            theme.style_push_button(self.lock_button, "secondary")
            self.status_label.setText(str(state.get("status", "")) if state else "")
            return
        regions = list(state.get("regions") or ())
        selected_id = state.get("selected_id")
        show_all = bool(state.get("show_all"))
        self.combo.blockSignals(True)
        try:
            self.combo.sync(regions, selected_id, show_all=show_all)
        finally:
            self.combo.blockSignals(False)
        locked = bool(state.get("locked"))
        # 1.x 全局锁定：背景与全部区域一起冻结；无区域或「全部显示」下同样可用。
        self.lock_button.setEnabled(True)
        with QSignalBlocker(self.lock_button):
            self.lock_button.setChecked(locked)
        theme.style_push_button(self.lock_button, "primary" if locked else "secondary")
        self.status_label.setText(str(state.get("status", "")))

    # ------------------------------------------------------------------ 动作
    def _on_target_changed(self, region_id) -> None:
        if self._runtime is not None:
            self._runtime.select_target(str(region_id or ""))

    def _on_rename_committed(self, name) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        state = runtime.card_state() or {}
        selected_id = state.get("selected_id")
        if selected_id and not state.get("show_all"):
            runtime.rename_region(str(selected_id), str(name or ""))
        else:
            runtime.sync_cards()

    def _on_lock_toggled(self, checked) -> None:
        if self._runtime is not None:
            self._runtime.toggle_lock(bool(checked))


def create_display_target_card(parent, ctx):
    """模块级槽位工厂：只用传入的 PluginContext 找回自己的运行时。"""
    runtime = runtime_for_context(ctx)
    parent_widget = parent if isinstance(parent, QWidget) else None
    card = DisplayTargetCard(runtime, parent_widget)
    if runtime is not None:
        runtime.attach_card(card)
    return card


def _card_state_for(runtime):
    if runtime is None:
        return None
    try:
        resolver = getattr(runtime, "menu_card_state", None)
        if callable(resolver):
            return resolver()
        return runtime.card_state()
    except Exception:
        return None


def add_region_action_factory(ctx):
    """模块级工厂：右键增强菜单「添加局部增强区域」（到上限时禁用）。"""
    from PyQt5.QtWidgets import QAction

    runtime = runtime_for_context(ctx)
    action = QAction("添加局部增强区域")
    action.setObjectName("enhancement_menu_add_region")
    state = _card_state_for(runtime)
    available = bool(state is None or state.get("available", True))
    at_limit = bool(state and state.get("at_limit"))
    action.setEnabled(available and not at_limit)
    if runtime is not None:
        page_id = None
        getter = getattr(runtime, "context_menu_page_id", None)
        if callable(getter):
            try:
                page_id = getter()
            except Exception:
                page_id = None
        action.triggered.connect(
            lambda _checked=False, rt=runtime, pid=page_id: rt.add_region(page_id=pid)
        )
    return action


def delete_region_action_factory(ctx):
    """模块级工厂：右键增强菜单「删除右键命中的区域 / 当前选中区域」。"""
    from PyQt5.QtWidgets import QAction

    runtime = runtime_for_context(ctx)
    target = None
    if runtime is not None:
        try:
            target = runtime.context_menu_target()
        except Exception:
            target = None
    hit_region = bool(target and target.get("region_id"))
    label = str(target.get("label") or "") if hit_region else ""
    action = QAction(f"删除增强区域「{label}」" if label else "删除增强区域")
    action.setObjectName("enhancement_menu_delete_region")
    has_context = bool(
        runtime is not None and getattr(runtime, "has_context_menu_context", lambda: False)()
    )
    if runtime is not None and hit_region:
        action.triggered.connect(
            lambda _checked=False, rt=runtime: rt.delete_context_region()
        )
    elif has_context:
        # 右键点空白处：1.x 不提供删除入口；禁用动作而不是误删当前选中区域。
        action.setEnabled(False)
    else:
        action.triggered.connect(
            lambda _checked=False, _ctx=ctx: (
                _delete_selected(_ctx)
            )
        )
    return action


def _menu_band_target(runtime):
    if runtime is None:
        return None
    try:
        target = runtime.context_menu_target()
    except Exception:
        target = None
    value = target.get("band_target") if isinstance(target, dict) else None
    if isinstance(value, (tuple, list)) and len(value) == 2:
        return (str(value[0]), value[1])
    return None


def _make_copy_band_action(runtime, band_target):
    from PyQt5.QtWidgets import QAction

    action = QAction("复制色带")
    action.setObjectName("enhancement_menu_copy_color_band")
    action.triggered.connect(
        lambda _checked=False, rt=runtime, target=band_target: rt.copy_color_band(target)
    )
    return action


def _make_paste_band_action(runtime, band_target):
    from PyQt5.QtWidgets import QAction

    action = QAction("粘贴色带")
    action.setObjectName("enhancement_menu_paste_color_band")
    can_paste = bool(getattr(runtime, "color_band_clipboard", None))
    action.setEnabled(can_paste)
    if can_paste:
        action.triggered.connect(
            lambda _checked=False, rt=runtime, target=band_target: rt.paste_color_band(target)
        )
    return action


def copy_color_band_action_factory(ctx):
    """模块级工厂：右键命中色带时返回「复制色带」，未命中返回 None 不显示。"""
    runtime = runtime_for_context(ctx)
    target = _menu_band_target(runtime)
    if runtime is None or target is None:
        return None
    return _make_copy_band_action(runtime, target)


def paste_color_band_action_factory(ctx):
    """模块级工厂：右键命中色带时返回「粘贴色带」，未命中返回 None 不显示。"""
    runtime = runtime_for_context(ctx)
    target = _menu_band_target(runtime)
    if runtime is None or target is None:
        return None
    return _make_paste_band_action(runtime, target)


def copy_color_band_menu_factory(parent, ctx):
    """色带复制菜单项：命中色带时置顶插入主菜单，未命中不创建。"""
    from PyQt5.QtWidgets import QMenu

    menu = parent if isinstance(parent, QMenu) else None
    runtime = runtime_for_context(ctx)
    target = _menu_band_target(runtime)
    if menu is None or runtime is None or target is None:
        return None
    action = _make_copy_band_action(runtime, target)
    action.setParent(menu)
    actions = list(menu.actions())
    if actions:
        menu.insertAction(actions[0], action)
    else:
        menu.addAction(action)
    return None


def paste_color_band_menu_factory(parent, ctx):
    """色带粘贴菜单项：紧随「复制色带」之后置顶插入，未命中不创建。"""
    from PyQt5.QtWidgets import QMenu

    menu = parent if isinstance(parent, QMenu) else None
    runtime = runtime_for_context(ctx)
    target = _menu_band_target(runtime)
    if menu is None or runtime is None or target is None:
        return None
    action = _make_paste_band_action(runtime, target)
    action.setParent(menu)
    actions = list(menu.actions())
    copy_action = next(
        (item for item in actions if item.objectName() == "enhancement_menu_copy_color_band"),
        None,
    )
    if copy_action is not None:
        index = actions.index(copy_action)
        following = actions[index + 1] if index + 1 < len(actions) else None
    else:
        following = actions[0] if actions else None
    if following is not None:
        menu.insertAction(following, action)
    else:
        menu.addAction(action)
    actions = list(menu.actions())
    index = actions.index(action)
    following = actions[index + 1] if index + 1 < len(actions) else None
    if following is not None:
        menu.insertSeparator(following)
    else:
        menu.addSeparator()
    return None


def show_all_regions_action_factory(ctx):
    """模块级工厂：右键菜单「显示全部增强区域」可勾选项（1.x 语义）。"""
    from PyQt5.QtWidgets import QAction

    runtime = runtime_for_context(ctx)
    action = QAction("显示全部增强区域")
    action.setObjectName("enhancement_menu_show_all_regions")
    action.setCheckable(True)
    state = _card_state_for(runtime)
    action.setChecked(bool(state and state.get("show_all")))
    action.setEnabled(bool(state and state.get("available") and state.get("regions")))
    if runtime is not None:
        page_id = None
        getter = getattr(runtime, "context_menu_page_id", None)
        if callable(getter):
            try:
                page_id = getter()
            except Exception:
                page_id = None
        action.toggled.connect(
            lambda checked=False, rt=runtime, pid=page_id: rt.set_show_all(
                bool(checked), page_id=pid
            )
        )
    return action


def _delete_selected(ctx):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    state = runtime.card_state() or {}
    selected_id = state.get("selected_id")
    if selected_id and not state.get("show_all"):
        return runtime.delete_region(str(selected_id))
    return None


__all__ = [
    "DisplayTargetCard",
    "create_display_target_card",
    "add_region_action_factory",
    "copy_color_band_action_factory",
    "copy_color_band_menu_factory",
    "delete_region_action_factory",
    "paste_color_band_action_factory",
    "paste_color_band_menu_factory",
    "show_all_regions_action_factory",
]
