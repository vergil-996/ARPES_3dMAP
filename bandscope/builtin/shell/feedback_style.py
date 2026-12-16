# -*- coding: utf-8 -*-
"""应用级反馈样式：消息框、进度框、提示与原生滚动条的主题 QSS。

1.x 由 ``bandscope.app.startup`` 在创建 ``QApplication`` 之后立即套用；2.0 由
``builtin.shell`` 在创建主窗口之前套用（核销矩阵 §2.2：``startup.py`` 的职责迁入
引导与外壳）。样式串在函数内构造，模块导入期不执行任何调用。
"""
from __future__ import annotations

import bandscope.ui.theme as theme

__all__ = ["app_feedback_style", "apply_app_feedback_style"]

_FEEDBACK_TEMPLATE = """
QMessageBox {
    background-color: %(BG2)s;
}
QMessageBox QLabel {
    color: %(T1)s;
    font-family: %(FONT)s;
    font-size: 14px;
}
QMessageBox QPushButton {
    background-color: %(BG4)s;
    color: %(T1)s;
    border: 1px solid %(BORD)s;
    border-radius: 4px;
    padding: 5px 15px;
    min-width: 72px;
}
QMessageBox QPushButton:hover {
    border-color: %(BORD_S)s;
}
QMessageBox QPushButton:default {
    background-color: %(ACCENT)s;
    color: %(ACC_ON)s;
}
QMessageBox QPushButton:default:hover {
    background-color: %(ACCENT_H)s;
}
QProgressDialog {
    background-color: %(BG2)s;
}
QProgressDialog QLabel {
    color: %(T1)s;
    font-family: %(FONT)s;
    font-size: 14px;
}
QProgressDialog QPushButton {
    background-color: %(BG4)s;
    color: %(T1)s;
    border: 1px solid %(BORD)s;
    border-radius: 4px;
    padding: 5px 15px;
    min-width: 72px;
}
/* 进度框只有「取消」一颗按钮，且 Qt 把它设为默认按钮；这里刻意不给
   :default 上主色，否则取消键会变成高亮主操作，主次反而颠倒。 */
QProgressDialog QPushButton:hover {
    border-color: %(BORD_S)s;
}
QProgressDialog QProgressBar {
    background-color: %(BG1)s;
    color: %(T1)s;
    border: 1px solid %(BORD)s;
    border-radius: 4px;
    text-align: center;
}
QProgressDialog QProgressBar::chunk {
    background-color: %(ACCENT)s;
}
QToolTip {
    background-color: %(BG2)s;
    color: %(T1)s;
    border: 1px solid %(ACC_DIM)s;
    padding: 4px 6px;
}
"""


def app_feedback_style() -> str:
    """当前主题下的反馈样式串（消息框 / 进度框 / 提示 + 原生滚动条）。"""
    return (_FEEDBACK_TEMPLATE % theme.QSS_TOKENS) + theme.scrollbar_qss()


def apply_app_feedback_style() -> None:
    """把反馈样式套到当前 ``QApplication``；没有应用实例时什么也不做。"""
    from PyQt5.QtWidgets import QApplication

    app = QApplication.instance()
    if app is not None:
        app.setStyleSheet(app_feedback_style())
