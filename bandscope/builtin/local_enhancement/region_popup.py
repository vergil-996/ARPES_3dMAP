# -*- coding: utf-8 -*-
"""局部增强区域的坐标/名称/移除交互浮窗（与框选工具浮窗交互形态保持一致）。"""
from __future__ import annotations

from typing import Any, Mapping, Optional, Sequence

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QLineEdit, QPushButton

import bandscope.ui.theme as theme
from bandscope.ui.floating_bounds_popup import FloatingBoundsPopup

#: 区域名称的最大长度：与框选工具保持一致，避免标号过长遮挡数据。
NAME_MAX_LENGTH = 40


class EnhancementRegionPopup(FloatingBoundsPopup):
    """局部增强区域的交互浮窗：区域名称读写框、坐标上下限输入与「移除选区」按钮。"""

    remove_requested = pyqtSignal()
    #: 用户正在输入区域名称（逐字发出，画布标号、下拉框与浮窗标题实时联动）。
    name_edited = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("enhancement_region_popup")
        self.set_title("局部增强范围")
        self.remove_button = QPushButton("移除选区", self)
        self.remove_button.setObjectName("enhancement_popup_remove_button")
        self.remove_button.setFixedHeight(34)
        theme.style_push_button(self.remove_button, "danger")
        self.remove_button.clicked.connect(self.remove_requested)
        self.actions_layout.addWidget(self.remove_button, 1)
        self.set_region(None, (), None)

    def _add_extra_rows(self, layout):
        row = QHBoxLayout()
        row.setSpacing(8)
        name_label = QLabel("区域名称", self)
        name_label.setStyleSheet(theme.field_label_qss())
        self.name_edit = QLineEdit(self)
        self.name_edit.setObjectName("enhancement_popup_name_edit")
        self.name_edit.setFixedHeight(32)
        self.name_edit.setStyleSheet(theme.value_input_qss())
        self.name_edit.setCursor(Qt.IBeamCursor)
        self.name_edit.setClearButtonEnabled(True)
        self.name_edit.setMaxLength(NAME_MAX_LENGTH)
        name_label.setBuddy(self.name_edit)
        self.name_edit.textEdited.connect(self.name_edited)
        row.addWidget(name_label)
        row.addWidget(self.name_edit, 1)
        layout.addLayout(row)

    def set_region(
        self,
        region: Optional[Mapping[str, Any]],
        axis_labels: Sequence[str],
        physical_bounds: Optional[Sequence[float]],
    ) -> None:
        """按当前选中局部增强区域刷新标题、名称框与物理坐标；无区域时全部置灰。"""
        has_region = isinstance(region, Mapping) and physical_bounds is not None
        self.set_axis_bounds(axis_labels if has_region else (), physical_bounds if has_region else None)
        if not has_region:
            self.set_title("局部增强范围")
            self.name_edit.setPlaceholderText("R—")
            if self.name_edit.text():
                self.name_edit.setText("")
            self.name_edit.setEnabled(False)
            self.remove_button.setEnabled(False)
            return
        label = str(region.get("label") or region.get("name") or "")
        default_name = str(region.get("default_name") or label or "R1")
        name = str(region.get("name") or label or "")
        display_text = "" if name == default_name else name
        self.set_title(f"局部增强范围 {label}" if label else "局部增强范围")
        self.name_edit.setPlaceholderText(default_name)
        if self.name_edit.text() != display_text:
            if not (self.name_edit.hasFocus() and self.name_edit.text().strip() == name):
                self.name_edit.setText(display_text)
        self.name_edit.setEnabled(True)
        self.remove_button.setEnabled(True)


__all__ = ["EnhancementRegionPopup", "NAME_MAX_LENGTH"]
