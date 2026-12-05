# -*- coding: utf-8 -*-
"""三维视图「外观」页里的卡片：只有「重播入场效果」与参数位置提示。

参数设置全部在插件管理里本插件条目末尾的「设置」入口（见 settings_panel 模块），
这里不再放任何参数控件。
"""
from __future__ import annotations

from PyQt5.QtCore import pyqtSignal
from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from bandscope.extensions.ui import ActionButton, theme

#: 卡片上的固定提示：参数搬到了哪里。
SETTINGS_HINT = "参数设置在「设置 → 应用管理 → 插件管理」本插件条目的「设置」入口。"


class SwarmPanel(QWidget):
    """重播入口；参数不在这里，改参数请到插件管理的设置入口。"""

    replay_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)

        self.btn_replay = ActionButton(self)
        self.btn_replay.setFixedHeight(30)
        self.btn_replay.setText("重播入场效果")
        self.btn_replay.setToolTip("对当前三维视图里的数据体再播放一次入场动画。")
        theme.style_push_button(self.btn_replay, "primary")
        self.btn_replay.clicked.connect(self._on_replay)
        layout.addWidget(self.btn_replay)

        self.lbl_hint = QLabel(SETTINGS_HINT, self)
        self.lbl_hint.setWordWrap(True)
        self.lbl_hint.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.lbl_hint)

    def _on_replay(self) -> None:
        self.replay_requested.emit()


__all__ = ["SETTINGS_HINT", "SwarmPanel"]
