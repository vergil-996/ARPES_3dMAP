# -*- coding: utf-8 -*-
"""非模态恢复提示条：内核隔离故障提供者或回退默认提供者后，在首屏给出可关闭说明。

提示条是主窗口内部的普通控件，不创建模态对话框，不阻塞用户继续操作。可以附带
「查看诊断」「重新启用」等显式动作按钮，动作由调用方注入回调。
"""
from __future__ import annotations

from typing import Callable, Iterable, List, Optional, Sequence, Tuple

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

import bandscope.ui.theme as theme


class RecoveryBanner(QFrame):
    """主窗口顶部的非模态提示条。"""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("RecoveryBanner")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._action_buttons: List[QPushButton] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 10, 14, 10)
        root.setSpacing(6)

        top = QHBoxLayout()
        top.setSpacing(8)
        self.title_label = QLabel("", self)
        self.title_label.setObjectName("RecoveryBannerTitle")
        top.addWidget(self.title_label, 1)
        self.dismiss_button = QPushButton("关闭", self)
        self.dismiss_button.setObjectName("RecoveryBannerDismiss")
        self.dismiss_button.setCursor(Qt.PointingHandCursor)
        self.dismiss_button.setAutoDefault(False)
        self.dismiss_button.clicked.connect(self.dismiss)
        top.addWidget(self.dismiss_button, 0)
        root.addLayout(top)

        self.message_label = QLabel("", self)
        self.message_label.setObjectName("RecoveryBannerMessage")
        self.message_label.setWordWrap(True)
        self.message_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        root.addWidget(self.message_label)

        self.action_row = QHBoxLayout()
        self.action_row.setSpacing(8)
        self.action_row.addStretch(1)
        root.addLayout(self.action_row)

        self.apply_theme()
        self.setVisible(False)

    # -- API ---------------------------------------------------------------

    @property
    def action_buttons(self) -> List[QPushButton]:
        return list(self._action_buttons)

    @property
    def message_text(self) -> str:
        return self.message_label.text()

    @property
    def title_text(self) -> str:
        return self.title_label.text()

    def show_notice(
        self,
        title: str,
        message: str,
        *,
        actions: Optional[Sequence[Tuple[str, Callable[[], None]]]] = None,
    ) -> None:
        """显示提示条；`actions` 为 `(按钮文字, 回调)` 序列。"""
        self.title_label.setText(str(title or "已自动恢复"))
        self.message_label.setText(str(message or ""))
        self._clear_actions()
        for label, callback in list(actions or ()):
            button = QPushButton(str(label), self)
            button.setCursor(Qt.PointingHandCursor)
            button.setAutoDefault(False)
            button.clicked.connect(self._invoke(callback))
            theme.style_push_button(button, "secondary")
            button.setMinimumHeight(28)
            self.action_row.addWidget(button)
            self._action_buttons.append(button)
        self.apply_theme()
        self.setVisible(True)

    @staticmethod
    def _invoke(callback: Callable[[], None]):
        def handler(_checked: bool = False) -> None:
            if callable(callback):
                try:
                    callback()
                except Exception:
                    pass

        return handler

    def dismiss(self) -> None:
        self._clear_actions()
        self.setVisible(False)

    def _clear_actions(self) -> None:
        for button in self._action_buttons:
            try:
                self.action_row.removeWidget(button)
                button.setParent(None)
                button.deleteLater()
            except RuntimeError:
                pass
        self._action_buttons.clear()

    def apply_theme(self) -> None:
        theme.set_stylesheet_if_changed(
            self,
            "QFrame#RecoveryBanner {"
            f" background-color: {theme._qss_color('BG_2')}; border: 1px solid {theme.WARNING};"
            f" border-left: 4px solid {theme.WARNING}; border-radius: {theme.R_S}px; }}"
            f" QLabel#RecoveryBannerTitle {{ color: {theme._qss_color('TEXT_1')}; font-size: 13px;"
            " font-weight: 600; background: transparent; border: none; }"
            f" QLabel#RecoveryBannerMessage {{ color: {theme._qss_color('TEXT_2')}; font-size: 12px;"
            " background: transparent; border: none; }",
        )
        theme.style_push_button(self.dismiss_button, "secondary")
        self.dismiss_button.setMinimumHeight(28)
        for button in self._action_buttons:
            try:
                theme.style_push_button(button, "secondary")
            except RuntimeError:
                pass
