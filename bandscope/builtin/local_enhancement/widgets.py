# -*- coding: utf-8 -*-
"""显示对象卡片（anchor:card.display_target）：选择/新建/删除/重命名区域与锁定范围。"""
from __future__ import annotations

from PyQt5.QtCore import QSignalBlocker, Qt
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.builtin.local_enhancement.enhancement_controls import RegionComboBox, SHOW_ALL_REGIONS_ID

from .registry import runtime_for_context
from .state import DISPLAY_TARGET_ITEM_ID


class DisplayTargetCard(QFrame):
    """局部增强的「显示对象」卡片；由模块级工厂创建并绑定到插件运行时。"""

    def __init__(self, runtime, parent=None):
        super().__init__(parent)
        self._runtime = runtime
        self.setObjectName("enhancement_display_target_card")
        self.setFrameShape(QFrame.NoFrame)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.title_label = QLabel("局部增强", self)
        self.title_label.setObjectName("enhancement_card_title")
        layout.addWidget(self.title_label)
        self.combo = RegionComboBox(self)
        self.combo.setObjectName("enhancement_region_combo")
        self.combo.target_changed.connect(self._on_target_changed)
        self.combo.rename_committed.connect(self._on_rename_committed)
        layout.addWidget(self.combo)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(6)
        self.add_button = QPushButton("新建区域", self)
        self.add_button.setObjectName("enhancement_add_button")
        self.add_button.clicked.connect(self._on_add)
        buttons.addWidget(self.add_button)
        self.delete_button = QPushButton("删除区域", self)
        self.delete_button.setObjectName("enhancement_delete_button")
        self.delete_button.clicked.connect(self._on_delete)
        buttons.addWidget(self.delete_button)
        self.lock_button = QPushButton("锁定范围", self)
        self.lock_button.setObjectName("enhancement_lock_button")
        self.lock_button.setCheckable(True)
        self.lock_button.toggled.connect(self._on_lock_toggled)
        buttons.addWidget(self.lock_button)
        layout.addLayout(buttons)
        self.status_label = QLabel("", self)
        self.status_label.setObjectName("enhancement_status_label")
        self.status_label.setWordWrap(True)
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
            self.add_button.setEnabled(bool(state and state.get("available")))
            self.delete_button.setEnabled(False)
            self.lock_button.setEnabled(False)
            with QSignalBlocker(self.lock_button):
                self.lock_button.setChecked(False)
            self.status_label.setText(str(state.get("status", "")) if state else "")
            return
        regions = list(state.get("regions") or ())
        selected_id = state.get("selected_id")
        show_all = bool(state.get("show_all"))
        self.add_button.setEnabled(True)
        self.combo.blockSignals(True)
        try:
            self.combo.sync(regions, selected_id, show_all=show_all)
        finally:
            self.combo.blockSignals(False)
        selected_region = None
        if not show_all and selected_id is not None:
            selected_region = next(
                (r for r in regions if str(r.get("region_id")) == str(selected_id)), None
            )
        self.delete_button.setEnabled(selected_region is not None)
        self.lock_button.setEnabled(selected_region is not None)
        with QSignalBlocker(self.lock_button):
            self.lock_button.setChecked(bool(state.get("locked")))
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

    def _on_add(self) -> None:
        if self._runtime is not None:
            self._runtime.add_region()

    def _on_delete(self) -> None:
        runtime = self._runtime
        if runtime is None:
            return
        state = runtime.card_state() or {}
        selected_id = state.get("selected_id")
        if selected_id and not state.get("show_all"):
            runtime.delete_region(str(selected_id))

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


def add_region_action_factory(ctx):
    """模块级工厂：右键增强菜单「新建区域」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("新建增强区域")
    action.setObjectName("enhancement_menu_add_region")
    action.triggered.connect(
        lambda _checked=False, _ctx=ctx: (
            runtime_for_context(_ctx).add_region()
            if runtime_for_context(_ctx) is not None
            else None
        )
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


def copy_color_band_action_factory(ctx):
    """模块级工厂：右键增强菜单「复制色带」。"""
    from PyQt5.QtWidgets import QAction

    runtime = runtime_for_context(ctx)
    action = QAction("复制色带")
    action.setObjectName("enhancement_menu_copy_color_band")
    target = _menu_band_target(runtime)
    if runtime is not None and target is not None:
        action.triggered.connect(
            lambda _checked=False, rt=runtime, band_target=target: rt.copy_color_band(band_target)
        )
    else:
        action.setEnabled(False)
    return action


def paste_color_band_action_factory(ctx):
    """模块级工厂：右键增强菜单「粘贴色带」。"""
    from PyQt5.QtWidgets import QAction

    runtime = runtime_for_context(ctx)
    action = QAction("粘贴色带")
    action.setObjectName("enhancement_menu_paste_color_band")
    target = _menu_band_target(runtime)
    can_paste = bool(
        runtime is not None
        and target is not None
        and getattr(runtime, "color_band_clipboard", None)
    )
    action.setEnabled(can_paste)
    if can_paste:
        action.triggered.connect(
            lambda _checked=False, rt=runtime, band_target=target: rt.paste_color_band(band_target)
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


def toggle_lock_action_factory(ctx):
    """模块级工厂：右键增强菜单「锁定/解锁区域范围」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("锁定/解锁增强范围")
    action.setObjectName("enhancement_menu_toggle_lock")
    action.triggered.connect(
        lambda _checked=False, _ctx=ctx: (
            runtime_for_context(_ctx).toggle_lock()
            if runtime_for_context(_ctx) is not None
            else None
        )
    )
    return action


__all__ = [
    "DisplayTargetCard",
    "create_display_target_card",
    "add_region_action_factory",
    "copy_color_band_action_factory",
    "delete_region_action_factory",
    "paste_color_band_action_factory",
    "toggle_lock_action_factory",
]
