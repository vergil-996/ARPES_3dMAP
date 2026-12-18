# -*- coding: utf-8 -*-
"""工作区区域控件：页面树 + 数据源切换（左）与 6 格视图网格（中）。

这里只负责 ``ext.shell_regions`` 两个结构性区域的展示与交互，所有页面 / 数据源 /
视图状态都由 :class:`WorkspaceService` 持有。控件复用共享 UI 库里的
``ViewGrid``、``PageTreePanel`` 与 ``SourceSwitcherBar``，不持有第二份模型。
"""
from __future__ import annotations

from typing import Optional, Sequence, Tuple

from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from .page_tree import PageTreePanel
from .view_grid import PAGE_MIME, ViewGrid

#: 空视图槽的默认标题（显示在视图标题条上）。
EMPTY_VIEW_TITLE = "空白视图"


class WorkspaceViewGrid(ViewGrid):
    """视图网格：在基类拖放之外把「页面拖入的位置」一并报告给宿主。"""

    #: ``(page_id, target_view_id)``；拖到无具体视图格的区域时 ``target_view_id`` 为空串。
    page_drop_at_requested = pyqtSignal(str, str)

    def focused_view_widget(self) -> Optional[QWidget]:
        """返回当前聚焦视图的画面区容器（供外壳悬浮工具栏精确定位）。"""
        active_id = getattr(self, "_active_id", None)
        if active_id:
            body = getattr(self, "_bodies", {}).get(active_id)
            if isinstance(body, QWidget) and body.isVisible():
                return body
        return None

    def _handle_drop(self, event, position):
        mime = event.mimeData()
        page_id = self._payload(mime, PAGE_MIME)
        if page_id:
            target = self.view_at(position)
            event.setDropAction(Qt.CopyAction)
            event.accept()
            self._clear_placeholder_highlight()
            self.page_drop_at_requested.emit(str(page_id), str(target or ""))
            return
        super()._handle_drop(event, position)


class EmptySlotGuide(QFrame):
    """Level 1 空视图槽的占位引导：提示拖入页面、槽头选择器绑定已有页面。"""

    bind_requested = pyqtSignal(str, str)

    def __init__(self, view_id: str, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.view_id = str(view_id)
        self.setObjectName("workspace_empty_view_slot")
        self._updating = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(8)
        layout.addStretch(1)

        self.title_label = QLabel("空白视图", self)
        self.title_label.setObjectName("workspace_empty_title")
        self.title_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self.title_label)

        self.hint_label = QLabel("将左侧页面拖入此格，或从下方选择页面绑定到此视图。", self)
        self.hint_label.setObjectName("workspace_empty_hint")
        self.hint_label.setAlignment(Qt.AlignCenter)
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)

        picker_row = QHBoxLayout()
        picker_row.setSpacing(8)
        picker_row.addStretch(1)
        self.picker_label = QLabel("选择页面：", self)
        self.picker_label.setObjectName("workspace_empty_picker_label")
        picker_row.addWidget(self.picker_label)
        self.page_picker = QComboBox(self)
        self.page_picker.setObjectName("workspace_empty_page_picker")
        self.page_picker.setMinimumWidth(160)
        self.page_picker.currentIndexChanged.connect(self._on_picker_changed)
        picker_row.addWidget(self.page_picker)
        picker_row.addStretch(1)
        layout.addLayout(picker_row)
        layout.addStretch(1)

        self.apply_theme()

    # ------------------------------------------------------------------ 页面选择器
    def set_bindable_pages(self, pages: Sequence[Tuple[str, str]]) -> None:
        """刷新可绑定页面列表；保持无选择占位项，不触发绑定信号。"""
        items = [(str(page_id), str(title)) for page_id, title in (pages or ())]
        self._updating = True
        blocker = self.page_picker.blockSignals(True)
        try:
            self.page_picker.clear()
            self.page_picker.addItem("选择页面…", None)
            for page_id, title in items:
                self.page_picker.addItem(title, page_id)
            self.page_picker.setCurrentIndex(0)
            self.page_picker.setEnabled(bool(items))
        finally:
            self.page_picker.blockSignals(blocker)
            self._updating = False

    def bindable_page_ids(self):
        result = []
        for index in range(self.page_picker.count()):
            page_id = self.page_picker.itemData(index)
            if page_id:
                result.append(str(page_id))
        return result

    def bind_page(self, page_id: str) -> bool:
        """选择指定页面并发出绑定请求（供槽头选页器与测试驱动）。"""
        index = self.page_picker.findData(str(page_id))
        if index <= 0:
            return False
        blocker = self.page_picker.blockSignals(True)
        try:
            self.page_picker.setCurrentIndex(index)
        finally:
            self.page_picker.blockSignals(blocker)
        self.bind_requested.emit(self.view_id, str(page_id))
        return True

    def _on_picker_changed(self, index: int) -> None:
        if self._updating:
            return
        page_id = self.page_picker.itemData(index)
        if page_id:
            self.bind_requested.emit(self.view_id, str(page_id))

    # ------------------------------------------------------------------ 主题
    def apply_theme(self) -> None:
        self.setStyleSheet(
            """
            QFrame#workspace_empty_view_slot {
                background-color: %(BG2)s;
                border: 1px dashed %(BORD)s;
                border-radius: 8px;
            }
            QLabel#workspace_empty_title {
                color: %(T2)s;
                font-size: 13px;
                font-weight: 600;
                background: transparent;
            }
            QLabel#workspace_empty_hint,
            QLabel#workspace_empty_picker_label {
                color: %(T3)s;
                font-size: 11px;
                background: transparent;
            }
            """
            % {
                "BG2": theme.BG_2,
                "BORD": theme.BORDER_HEX,
                "T2": theme.TEXT_2,
                "T3": theme.TEXT_3,
            }
        )


class WorkspaceLeftPanel(QWidget):
    """左侧工作区面板：只保留常驻页面树（数据源切换器唯一入口在顶栏）。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("workspace_left_panel")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.page_tree = PageTreePanel(self)
        layout.addWidget(self.page_tree, 1)

    def apply_theme(self) -> None:
        self.page_tree.apply_theme()
        for guide in self.findChildren(EmptySlotGuide):
            guide.apply_theme()
