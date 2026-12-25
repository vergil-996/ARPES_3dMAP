# -*- coding: utf-8 -*-
"""按钮型控件不绘制聚焦框的应用级样式代理。

Qt 的原生焦点框（PE_FrameFocusRect）只在键盘（Tab）获得焦点时绘制，QSS 的 `:focus`
边框则两种焦点都会画。本模块只屏蔽按钮型控件（QAbstractButton 及其子类：推按按钮、
工具按钮、复选框、单选按钮）的原生焦点框，其余绘制全部委托给基础样式，键盘焦点与
激活行为不受影响。

幂等守卫用应用属性而不是样式链回溯：应用级 QSS 存在时 `app.style()` 返回的是
PyQt5 未暴露的 QStyleSheetStyle（被包装成 QCommonStyle，没有 baseStyle），无法从
样式链确认代理是否仍在；重复 `setStyle` 会叠加代理并触发全量 re-polish。
"""
from PyQt5.QtWidgets import QAbstractButton, QProxyStyle, QStyle

#: 安装标记：避免重复包裹基础样式。
_INSTALLED_PROPERTY = "bsNoButtonFocusRect"


def suppresses_focus_rect(element, widget) -> bool:
    """判断一次 drawPrimitive 调用是否属于要屏蔽的按钮型控件焦点框。"""
    return element == QStyle.PE_FrameFocusRect and isinstance(widget, QAbstractButton)


class NoButtonFocusRectStyle(QProxyStyle):
    """除按钮型控件焦点框外，全部委托给基础样式。"""

    def drawPrimitive(self, element, option, painter, widget=None):
        if suppresses_focus_rect(element, widget):
            return
        super().drawPrimitive(element, option, painter, widget)


def _style_chain_contains_own_proxy(app) -> bool:
    """样式链可回溯时（应用级 QSS 尚未设置）确认代理是否已在链上。"""
    style = app.style()
    seen = 0
    while style is not None and seen < 16:
        if isinstance(style, NoButtonFocusRectStyle):
            return True
        base = style.baseStyle() if hasattr(style, "baseStyle") else None
        if base is None or base is style:
            return False
        style = base
        seen += 1
    return False


def install_no_button_focus_rect(app) -> bool:
    """在应用级样式上幂等安装焦点框屏蔽；返回本次是否真的安装了代理。"""
    if app is None:
        return False
    if bool(app.property(_INSTALLED_PROPERTY)):
        return False
    if _style_chain_contains_own_proxy(app):
        app.setProperty(_INSTALLED_PROPERTY, True)
        return False
    base = app.style()
    if base is None:
        return False
    app.setStyle(NoButtonFocusRectStyle(base))
    app.setProperty(_INSTALLED_PROPERTY, True)
    return True
