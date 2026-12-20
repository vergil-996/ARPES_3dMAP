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
    background-color: palette(alternate-base);
}
QMessageBox QLabel {
    color: palette(window-text);
    font-family: %(FONT)s;
    font-size: 14px;
}
QMessageBox QPushButton {
    background-color: palette(light);
    color: palette(window-text);
    border: 1px solid palette(mid);
    border-radius: 4px;
    padding: 5px 15px;
    min-width: 72px;
}
QMessageBox QPushButton:hover {
    border-color: palette(placeholder-text);
}
QMessageBox QPushButton:default {
    background-color: palette(highlight);
    color: palette(highlighted-text);
}
QMessageBox QPushButton:default:hover {
    background-color: palette(bright-text);
}
QProgressDialog {
    background-color: palette(alternate-base);
}
QProgressDialog QLabel {
    color: palette(window-text);
    font-family: %(FONT)s;
    font-size: 14px;
}
QProgressDialog QPushButton {
    background-color: palette(light);
    color: palette(window-text);
    border: 1px solid palette(mid);
    border-radius: 4px;
    padding: 5px 15px;
    min-width: 72px;
}
/* 进度框只有「取消」一颗按钮，且 Qt 把它设为默认按钮；这里刻意不给
   :default 上主色，否则取消键会变成高亮主操作，主次反而颠倒。 */
QProgressDialog QPushButton:hover {
    border-color: palette(placeholder-text);
}
QProgressDialog QProgressBar {
    background-color: palette(base);
    color: palette(window-text);
    border: 1px solid palette(mid);
    border-radius: 4px;
    text-align: center;
}
QProgressDialog QProgressBar::chunk {
    background-color: palette(highlight);
}
QToolTip {
    background-color: palette(alternate-base);
    color: palette(window-text);
    border: 1px solid palette(mid);
    padding: 4px 6px;
}
QInputDialog, QColorDialog {
    background-color: palette(window);
    color: palette(window-text);
}
QInputDialog QLabel, QColorDialog QLabel {
    color: palette(window-text);
    background: transparent;
}
"""


def _feedback_suffix_qss() -> str:
    """静态反馈扩展样式：全部基于 palette(...)，深浅切换间逐字节一致。"""
    return _FEEDBACK_TEMPLATE % {"FONT": theme.FONT_FAMILY}


def app_feedback_style() -> str:
    """当前主题下的完整应用样式（全局控件 QSS + 消息框 / 进度框 / 输入框 / 提示）。"""
    return theme.application_qss() + _feedback_suffix_qss()


def apply_app_feedback_style() -> None:
    """把应用样式登记并套到当前 ``QApplication``；没有应用实例时什么也不做。"""
    from PyQt5.QtWidgets import QApplication

    theme.register_application_qss_suffix(_feedback_suffix_qss())
    app = QApplication.instance()
    if app is None:
        return
    style = theme.effective_application_qss()
    if app.styleSheet() != style:
        app.setStyleSheet(style)
