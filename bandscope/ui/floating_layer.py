"""画布浮窗的让位规则。

工具条、框选次级栏、Z 旋钮、裁剪范围浮窗、轴坐标浮窗与描边浮窗都是挂在宿主
窗口名下的 ``Qt.Tool`` 顶层窗口。Windows 上被拥有的窗口永远压在宿主之上，工具窗口
一旦 ``raise_()`` 或重新 ``show()`` 还会压到对话框上面并接走点击——所以只要宿主名下
还有别的顶层窗口（模态或非模态对话框）可见，浮窗就必须让位。
"""
import weakref

from PyQt5 import sip
from PyQt5.QtCore import QEvent, Qt, QTimer
from PyQt5.QtWidgets import QApplication, QWidget

#: 应用自己的浮层与菜单：它们不算「别的顶层窗口」。
LAYER_WINDOW_TYPES = (Qt.Tool, Qt.ToolTip, Qt.Popup)

#: 顶层窗口的这些变化之后要重新同步浮窗显隐。
LAYER_EVENTS = (
    QEvent.Show,
    QEvent.Hide,
    QEvent.WindowActivate,
    QEvent.WindowDeactivate,
)


def is_layer_window(window) -> bool:
    """是否应用自己的浮层或菜单（工具窗口、提示、弹出菜单）。"""
    return window is not None and window.windowType() in LAYER_WINDOW_TYPES


def is_owned_by(window, host) -> bool:
    """顶层窗口是否挂在宿主名下：直接做它的子窗口，或经由别的对话框间接挂上去。"""
    if window is None or host is None:
        return False
    parent = window.parentWidget()
    while parent is not None:
        if parent is host:
            return True
        parent = parent.parentWidget()
    return False


def foreign_windows(host):
    """宿主名下此刻可见的其它顶层窗口（对话框等）；不含应用自己的浮层。"""
    app = QApplication.instance()
    if app is None:
        return ()
    return tuple(
        window
        for window in app.topLevelWidgets()
        if window is not host
        and window.isVisible()
        and not is_layer_window(window)
        and is_owned_by(window, host)
    )


def blocking_windows(host):
    """此刻挡住浮窗的顶层窗口：模态对话框在前，或宿主名下有可见的其它顶层窗口。"""
    app = QApplication.instance()
    if app is None:
        return ()
    blocked = []
    modal = app.activeModalWidget()
    if modal is not None and modal.windowType() != Qt.Popup:
        blocked.append(modal)
    for window in foreign_windows(host):
        if window not in blocked:
            blocked.append(window)
    return tuple(blocked)


def layer_blocked(host) -> bool:
    """浮窗此刻是否必须让位。"""
    return bool(blocking_windows(host))


def is_layer_event(watched, event) -> bool:
    """顶层窗口的显示 / 隐藏 / 激活变化：浮窗要按最新层级重新同步。"""
    return (
        event.type() in LAYER_EVENTS
        and isinstance(watched, QWidget)
        and watched.isWindow()
    )


def defer(owner, delay_ms, callback):
    """延迟执行 ``callback``；``owner`` 到时已经销毁就跳过。

    应用级事件过滤器里排队的回调会在事件循环里执行，那时浮窗的 C++ 对象可能已经
    销毁：直接调用会抛 RuntimeError，并被 PyQt 转成 qFatal 终止进程。
    """
    reference = weakref.ref(owner)

    def run():
        target = reference()
        if target is None or sip.isdeleted(target):
            return
        try:
            callback()
        except RuntimeError:
            # 回调执行途中对象被销毁（同一事件循环里极少见）：静默放弃。
            pass

    QTimer.singleShot(delay_ms, run)
