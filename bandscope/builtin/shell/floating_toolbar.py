# -*- coding: utf-8 -*-
"""视图内透明圆角悬浮工具栏与框选次栏宿主（移植自 1.x ``canvas_overlay.py``）。

原生桌面平台上采用顶层无边框透明浮窗（``Qt.Tool | Qt.FramelessWindowHint`` +
``WA_TranslucentBackground``），抗锯齿自绘圆角卡片叠加在聚焦视图（2D / 3D VTK）
内侧右上角；支持整条背景/拖动把手拖动（按比例记忆位置、双击复位）、窗口缩放/移动
跟随、网格几何变化跟随、对话框让位与恢复。离屏平台（``offscreen``）下自动降级为
隐藏式容器，不创建顶层 Win32 浮窗，保证自动化与离屏测试零残留。

悬浮工具栏（``canvas.floating_toolbar``）状态按活动视图记忆：位置比例与各贡献控件
的勾选/可用状态随视图切换保存与恢复；弹出面板（如旋转圆盘）在宿主名下有其它顶层
对话框时让位，非模态对话框前只 dismiss 不提交未写完输入，对话框关闭后恢复展开。
框选次栏（``canvas.selection_toolbar``）由 ``FloatingSelectionPanel`` 承载，锚定在
框选工具按钮左侧，随框选工具激活显隐。
"""
from __future__ import annotations

import logging
from typing import Dict, List, Mapping, Optional, Tuple

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QObject, QPoint, QRect, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import QApplication, QFrame, QMenu, QVBoxLayout, QWidget

import bandscope.ui.theme as theme
from bandscope.ui.floating_layer import (
    blocking_windows,
    defer,
    foreign_windows,
    is_layer_event,
    is_owned_by,
    layer_blocked,
    raise_overlay,
    stack_overlay_below_companions,
)

_LOGGER = logging.getLogger("bandscope.shell.floating_toolbar")


def _is_offscreen_platform() -> bool:
    import os

    env = str(os.environ.get("QT_QPA_PLATFORM", "") or "").strip().lower()
    if env in ("offscreen", "minimal", "minimalegl"):
        return True
    app = QApplication.instance()
    if app is not None:
        try:
            name = str(app.platformName() or "").strip().lower()
            if name in ("offscreen", "minimal", "minimalegl"):
                return True
        except Exception:
            pass
    return False


def _descendant_popup_windows(root: QWidget) -> List[QWidget]:
    """宿主控件树里由插件创建、挂在自身名下的顶层弹出面板（如旋转圆盘）。"""
    popups: List[QWidget] = []
    if root is None:
        return popups
    try:
        children = root.findChildren(QWidget)
    except RuntimeError:
        return popups
    for child in children:
        try:
            if not isinstance(child, QWidget):
                continue
            if not child.isWindow():
                continue
            if isinstance(child, QMenu):
                continue
            if child.parentWidget() is None:
                continue
            if child.windowType() != Qt.Tool:
                continue
        except RuntimeError:
            continue
        if child not in popups:
            popups.append(child)
    return popups


class _DragHandle(QFrame):
    """工具条顶部的拖动把手：按住拖动整条，双击复位到默认右上角。"""

    drag_pressed = pyqtSignal(object)
    drag_moved = pyqtSignal(object)
    drag_released = pyqtSignal()
    reset_requested = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("canvas_tool_drag_handle")
        self.setFixedSize(20, 5)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("按住拖动工具条；双击复位")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self._pressed = False
        self.apply_theme()

    def apply_theme(self) -> None:
        theme.set_stylesheet_if_changed(
            self,
            "QFrame#canvas_tool_drag_handle {"
            f" background-color: {theme.BORDER_STRONG};"
            " border: none; border-radius: 2px; }"
            "QFrame#canvas_tool_drag_handle:hover {"
            f" background-color: {theme._qss_color('TEXT_3')}; }}",
        )

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.drag_pressed.emit(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._pressed:
            self.drag_moved.emit(event.globalPos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._pressed and event.button() == Qt.LeftButton:
            self._pressed = False
            self.drag_released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._pressed = False
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class FloatingToolbarOverlay(QFrame):
    """承载 ``canvas.floating_toolbar`` 槽位宿主的视图内透明圆角悬浮工具栏。"""

    PADDING = 4
    CORNER_RADIUS = 7
    MARGIN_RIGHT = 12
    MARGIN_TOP = 12

    def __init__(
        self,
        owner_window: QWidget,
        slot_host: QWidget,
    ) -> None:
        self._native_floating = not _is_offscreen_platform()
        flags = (
            (Qt.Tool | Qt.FramelessWindowHint)
            if self._native_floating
            else Qt.Widget
        )
        super().__init__(owner_window, flags)
        self.setObjectName("canvas_tool_overlay")
        if self._native_floating:
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setStyleSheet(
            "QFrame#canvas_tool_overlay { background: transparent; border: none; }"
        )

        self._owner_window = owner_window
        self._slot_host = slot_host
        self._target_widget: Optional[QWidget] = None
        self._active_view_id = ""
        self._view_states: Dict[str, Dict[str, object]] = {}
        self._state_captured_for_switch = ""
        self._user_ratio: Optional[Tuple[float, float]] = None
        self._drag_offset: Optional[QPoint] = None
        self._dragging = False
        self._should_show = False
        self._disposed = False
        self._host_suspended = False
        self._popups_suspended = False
        self._suspended_popups: List[QWidget] = []
        self._watched_widgets: List[QWidget] = []
        self._last_local_pos: Optional[Tuple[int, int]] = None
        self._last_size: Optional[Tuple[int, int]] = None

        layout = QVBoxLayout(self)
        pad = self.PADDING
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(4)

        self.drag_handle = _DragHandle(self)
        self.drag_handle.drag_pressed.connect(self._begin_drag)
        self.drag_handle.drag_moved.connect(self._drag_to)
        self.drag_handle.drag_released.connect(self._end_drag)
        self.drag_handle.reset_requested.connect(self.clear_user_position)
        layout.addWidget(self.drag_handle, 0, Qt.AlignHCenter)

        slot_host.setParent(self)
        layout.addWidget(slot_host, 0, Qt.AlignHCenter)

        if not self._native_floating:
            # 离屏模式不占位、不弹顶层窗口，但槽位宿主仍在对象树内可被查询。
            self.hide()

        self._install_event_filters()

    # -- 生命周期与事件过滤 -----------------------------------------------
    def _install_event_filters(self) -> None:
        try:
            self._owner_window.installEventFilter(self)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.installEventFilter(self)
            except Exception:
                pass

    def _update_watched_targets(self, target: Optional[QWidget]) -> None:
        for widget in self._watched_widgets:
            try:
                if not sip.isdeleted(widget):
                    widget.removeEventFilter(self)
            except Exception:
                pass
        self._watched_widgets = []
        if target is None:
            return
        current: Optional[QWidget] = target
        while current is not None and current is not self._owner_window:
            try:
                current.installEventFilter(self)
                self._watched_widgets.append(current)
            except Exception:
                pass
            try:
                current = current.parentWidget()
            except Exception:
                break

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._should_show = False
        self._update_watched_targets(None)
        try:
            self._owner_window.removeEventFilter(self)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        try:
            self.hide()
        except RuntimeError:
            pass

    def apply_theme(self) -> None:
        self.drag_handle.apply_theme()
        self.update()

    # -- 位置与目标 -------------------------------------------------------
    def clear_user_position(self) -> None:
        self._user_ratio = None
        if self._active_view_id:
            state = self._view_states.get(self._active_view_id)
            if isinstance(state, dict):
                state["position_ratio"] = None
        self.reposition()

    def set_user_ratio(self, ratio: Optional[Tuple[float, float]]) -> None:
        """直接设置位置比例（0..1）；供程序恢复与测试驱动。"""
        if ratio is None:
            self._user_ratio = None
        else:
            try:
                self._user_ratio = (
                    max(0.0, min(1.0, float(ratio[0]))),
                    max(0.0, min(1.0, float(ratio[1]))),
                )
            except Exception:
                self._user_ratio = None
        self.reposition()

    @property
    def user_ratio(self) -> Optional[Tuple[float, float]]:
        return self._user_ratio

    @property
    def last_local_position(self) -> Optional[Tuple[int, int]]:
        return self._last_local_pos

    @property
    def target_widget(self) -> Optional[QWidget]:
        return self._target_widget

    @property
    def active_view_id(self) -> str:
        return self._active_view_id

    def _has_visible_items(self) -> bool:
        try:
            entries = getattr(self._slot_host, "_entries", None)
            if isinstance(entries, dict):
                return any(
                    entry.visible and entry.widget is not None
                    for entry in entries.values()
                )
        except Exception:
            pass
        return True

    # -- 每视图状态 -------------------------------------------------------
    def capture_state(self) -> Dict[str, object]:
        """记住当前视图：位置比例与各贡献控件的勾选/可用状态。"""
        controls = None
        try:
            capture = getattr(self._slot_host, "capture_control_states", None)
            if callable(capture):
                controls = capture()
        except Exception:
            controls = None
        return {
            "position_ratio": self._user_ratio,
            "controls": controls or {},
        }

    def restore_state(self, state: Mapping[str, object], *, reopen_panels: bool = True) -> None:
        state = state or {}
        ratio = state.get("position_ratio")
        if isinstance(ratio, (list, tuple)) and len(ratio) == 2:
            try:
                self._user_ratio = (
                    max(0.0, min(1.0, float(ratio[0]))),
                    max(0.0, min(1.0, float(ratio[1]))),
                )
            except Exception:
                self._user_ratio = None
        else:
            self._user_ratio = None
        controls = state.get("controls")
        restore = getattr(self._slot_host, "restore_control_states", None)
        if callable(restore) and isinstance(controls, Mapping):
            try:
                restore(controls)
            except Exception:
                pass
        if reopen_panels:
            self._restore_panels_from_state(state)
        self.reposition()

    def _restore_panels_from_state(self, state: Mapping[str, object]) -> None:
        # 次栏/旋钮的展开由工具与插件控件自身状态驱动；这里仅保留兼容入口。
        return None

    def capture_current_view_state(self) -> None:
        """在切换到新视图/新页前保存当前视图的工具栏状态。"""
        view_id = self._active_view_id
        if not view_id:
            return
        self._view_states[view_id] = self.capture_state()
        self._state_captured_for_switch = view_id

    def _restore_view_state(self, view_id: str) -> None:
        state = self._view_states.get(view_id) if view_id else None
        if not isinstance(state, Mapping):
            self._user_ratio = None
            return
        self.restore_state(state)

    def set_target_widget(
        self,
        target: Optional[QWidget],
        *,
        visible: bool,
        view_id: Optional[str] = None,
    ) -> None:
        new_view = str(view_id or "")
        if new_view != self._active_view_id:
            old_view = self._active_view_id
            if old_view and self._state_captured_for_switch != old_view:
                self._view_states[old_view] = self.capture_state()
            self._state_captured_for_switch = ""
            self._popups_suspended = False
            self._suspended_popups = []
            self._active_view_id = new_view
            self._restore_view_state(new_view)
        self._target_widget = target
        self._should_show = bool(visible) and target is not None
        self._update_watched_targets(target)
        self.reposition()

    # -- 弹出面板让位与恢复 -----------------------------------------------
    def _popup_windows(self) -> List[QWidget]:
        return _descendant_popup_windows(self._slot_host)

    def _suspend_popups(self, *, foreign: bool) -> None:
        if self._popups_suspended:
            return
        popups = [
            popup for popup in self._popup_windows()
            if self._widget_visible(popup)
        ]
        if not popups:
            return
        self._popups_suspended = True
        self._suspended_popups = list(popups)
        for popup in popups:
            try:
                dismiss = getattr(popup, "dismiss", None)
                if foreign and callable(dismiss):
                    # 非模态对话框在前：只 dismiss，不提交输入框里没写完的角度。
                    dismiss()
                else:
                    popup.hide()
            except RuntimeError:
                continue

    def _resume_popups(self) -> None:
        if not self._popups_suspended:
            return
        self._popups_suspended = False
        popups = list(self._suspended_popups)
        self._suspended_popups = []
        for popup in popups:
            try:
                if sip.isdeleted(popup):
                    continue
                if self._widget_visible(popup):
                    continue
                reopened = False
                parent = popup.parentWidget()
                current = parent
                while current is not None and current is not self._slot_host:
                    toggle = getattr(current, "toggle_panel", None)
                    if callable(toggle):
                        try:
                            toggle()
                            reopened = True
                        except Exception:
                            reopened = False
                        break
                    try:
                        current = current.parentWidget()
                    except Exception:
                        break
                if not reopened and not self._widget_visible(popup):
                    popup.show()
            except RuntimeError:
                continue

    @staticmethod
    def _widget_visible(widget: Optional[QWidget]) -> bool:
        if widget is None:
            return False
        try:
            if sip.isdeleted(widget):
                return False
            return bool(widget.isVisible())
        except RuntimeError:
            return False

    # -- 定位 -------------------------------------------------------------
    def _compute_size(self) -> Tuple[int, int]:
        hint = self.sizeHint()
        if hint.width() <= 1 or hint.height() <= 1:
            layout = self.layout()
            if layout is not None:
                hint = layout.sizeHint()
        return max(42, int(hint.width())), max(42, int(hint.height()))

    def _compute_and_place(self, target: QWidget, *, apply_native: bool) -> None:
        try:
            width, height = self._compute_size()
            self.resize(width, height)
            target_w = max(1, int(target.width()))
            target_h = max(1, int(target.height()))
            if self._user_ratio is not None:
                rx, ry = self._user_ratio
                local_x = int(round(rx * max(0, target_w - width)))
                local_y = int(round(ry * max(0, target_h - height)))
            else:
                local_x = target_w - width - self.MARGIN_RIGHT
                local_y = self.MARGIN_TOP
            local_x = max(4, min(max(4, target_w - width - 4), local_x))
            local_y = max(4, min(max(4, target_h - height - 4), local_y))
            self._last_local_pos = (local_x, local_y)
            self._last_size = (width, height)
            if apply_native:
                global_pos = target.mapToGlobal(QPoint(local_x, local_y))
                if self.pos() != global_pos:
                    self.move(global_pos)
                if not self.isVisible():
                    self.show()
                    raise_overlay(self, self._owner_window)
                else:
                    stack_overlay_below_companions(self, self._owner_window)
        except RuntimeError:
            self._target_widget = None
            if apply_native:
                self.hide()

    def reposition(self) -> None:
        if self._disposed:
            return
        try:
            self._reposition()
        except RuntimeError:
            self._target_widget = None
            if self._native_floating:
                self.hide()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮工具条定位失败")
            if self._native_floating:
                self.hide()

    def _reposition(self) -> None:
        owner = self._owner_window
        target = self._target_widget
        blocked = False
        try:
            blocked = bool(owner is not None and layer_blocked(owner))
        except Exception:
            blocked = False
        if blocked:
            self._host_suspended = True
            foreign = False
            try:
                foreign = bool(foreign_windows(owner) or blocking_windows(owner))
            except Exception:
                foreign = False
            self._suspend_popups(foreign=foreign)
            if self._native_floating:
                self.hide()
            return
        can_show = bool(
            self._should_show
            and target is not None
            and owner is not None
            and self._owner_ready(target)
            and self._has_visible_items()
        )
        if not can_show:
            self._host_suspended = False
            if self._should_show:
                self._suspend_popups(foreign=False)
            else:
                self._popups_suspended = False
                self._suspended_popups = []
                for popup in self._popup_windows():
                    if self._widget_visible(popup):
                        try:
                            dismiss = getattr(popup, "dismiss", None)
                            if callable(dismiss):
                                dismiss()
                            else:
                                popup.hide()
                        except RuntimeError:
                            continue
            if target is not None:
                self._compute_and_place(target, apply_native=False)
            if self._native_floating:
                self.hide()
            return
        self._host_suspended = False
        self._resume_popups()
        self._compute_and_place(target, apply_native=self._native_floating)

    def _owner_ready(self, target: QWidget) -> bool:
        try:
            if self._owner_window is None or not self._owner_window.isVisible():
                return False
            if self._owner_window.isMinimized():
                return False
            return bool(target.isVisible())
        except RuntimeError:
            return False

    # -- 拖动 -------------------------------------------------------------
    def _begin_drag(self, global_pos: QPoint) -> None:
        if self._target_widget is not None and self._last_local_pos is not None:
            try:
                top_left = self._target_widget.mapToGlobal(
                    QPoint(self._last_local_pos[0], self._last_local_pos[1])
                )
                self._drag_offset = global_pos - top_left
                return
            except Exception:
                pass
        self._drag_offset = global_pos - self.frameGeometry().topLeft()

    def _drag_to(self, global_pos: QPoint) -> None:
        if self._drag_offset is None or self._target_widget is None:
            return
        target = self._target_widget
        top_left = global_pos - self._drag_offset
        try:
            local = target.mapFromGlobal(top_left)
            size = self.size()
            if size.width() <= 1 or size.height() <= 1:
                width, height = self._last_size or self._compute_size()
            else:
                width, height = size.width(), size.height()
            max_x = max(4, int(target.width()) - width - 4)
            max_y = max(4, int(target.height()) - height - 4)
            clamped_x = max(4, min(max_x, int(local.x())))
            clamped_y = max(4, min(max_y, int(local.y())))
            self._last_local_pos = (clamped_x, clamped_y)
            if self._native_floating:
                self.move(target.mapToGlobal(QPoint(clamped_x, clamped_y)))
            span_x = max(1, int(target.width()) - width)
            span_y = max(1, int(target.height()) - height)
            self._user_ratio = (
                max(0.0, min(1.0, clamped_x / span_x)),
                max(0.0, min(1.0, clamped_y / span_y)),
            )
        except RuntimeError:
            self._target_widget = None

    def _end_drag(self) -> None:
        self._drag_offset = None
        self._dragging = False

    # -- 整条背景可拖动（1.x 行为） ---------------------------------------
    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self._dragging = True
            self._begin_drag(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._dragging:
            self._drag_to(event.globalPos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if self._dragging and event.button() == Qt.LeftButton:
            self._end_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.LeftButton:
            self.clear_user_position()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    # -- 绘制 -------------------------------------------------------------
    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            bg = QColor(theme.BG_2)
            bg.setAlpha(238)
            painter.setBrush(bg)
            painter.setPen(QPen(QColor(theme.BORDER_HEX), 1.0))
            painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮浮层绘制失败")
        finally:
            painter.end()

    # -- 事件跟随 ---------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        try:
            if self._disposed:
                return False
            etype = event.type()
            if watched is self._owner_window:
                if etype in (QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.WindowStateChange):
                    defer(self, 0, self.reposition)
                elif etype in (QEvent.Hide, QEvent.Close):
                    self._host_suspended = True
                    self._suspend_popups(foreign=False)
                    if self._native_floating:
                        self.hide()
            elif any(watched is widget for widget in self._watched_widgets):
                if etype in (QEvent.Move, QEvent.Resize, QEvent.Show):
                    self.reposition()
                elif etype in (QEvent.Hide, QEvent.Close):
                    self._host_suspended = True
                    self._suspend_popups(foreign=False)
                    if self._native_floating:
                        self.hide()
            elif is_layer_event(watched, event):
                defer(self, 0, self.reposition)
        except RuntimeError:
            return False
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮浮层事件过滤失败")
            return False
        return False


class FloatingSelectionPanel(QFrame):
    """框选次栏宿主：承载 ``canvas.selection_toolbar```，锚定在框选工具按钮左侧。"""

    PADDING = 4
    CORNER_RADIUS = 8
    GAP = 8
    MARGIN = 12

    def __init__(self, owner_window: QWidget, slot_host: QWidget) -> None:
        self._native_floating = not _is_offscreen_platform()
        flags = (
            (Qt.Tool | Qt.FramelessWindowHint)
            if self._native_floating
            else Qt.Widget
        )
        super().__init__(owner_window, flags)
        self.setObjectName("canvas_selection_panel")
        if self._native_floating:
            self.setAttribute(Qt.WA_TranslucentBackground, True)
            self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setStyleSheet(
            "QFrame#canvas_selection_panel { background: transparent; border: none; }"
        )
        self._owner_window = owner_window
        self._slot_host = slot_host
        self._target_widget: Optional[QWidget] = None
        self._anchor_widget: Optional[QWidget] = None
        self._visible_requested = False
        self._disposed = False
        self._last_local_pos: Optional[Tuple[int, int]] = None
        self._last_size: Optional[Tuple[int, int]] = None
        self._compact = False
        self._recheck_scheduled = False
        self._rechecking = False

        layout = QVBoxLayout(self)
        pad = self.PADDING
        layout.setContentsMargins(pad, pad, pad, pad)
        layout.setSpacing(4)
        self._layout = layout
        slot_host.setParent(self)
        layout.addWidget(slot_host, 0, Qt.AlignHCenter)

        if not self._native_floating:
            self.hide()
        self._install_event_filters()

    def _install_event_filters(self) -> None:
        try:
            self._owner_window.installEventFilter(self)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.installEventFilter(self)
            except Exception:
                pass

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._visible_requested = False
        try:
            self._owner_window.removeEventFilter(self)
        except Exception:
            pass
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass
        try:
            self.hide()
        except RuntimeError:
            pass

    def apply_theme(self) -> None:
        self.update()

    @property
    def slot_host(self) -> QWidget:
        return self._slot_host

    @property
    def last_local_position(self) -> Optional[Tuple[int, int]]:
        return self._last_local_pos

    def _has_visible_items(self) -> bool:
        try:
            entries = getattr(self._slot_host, "_entries", None)
            if isinstance(entries, dict):
                return any(
                    entry.visible and entry.widget is not None
                    for entry in entries.values()
                )
        except Exception:
            pass
        return True

    def update_state(
        self,
        *,
        visible: bool,
        target: Optional[QWidget] = None,
        anchor: Optional[QWidget] = None,
    ) -> None:
        self._visible_requested = bool(visible)
        self._target_widget = target
        self._anchor_widget = anchor
        if not self._visible_requested:
            self._recheck_scheduled = False
        self.reposition()

    # -- 定位（移植 1.x canvas_overlay._position_selection_panel） --------
    # 次栏是顶层浮窗，锚点按钮在另一个顶层 Tool 窗口里，两者互不为祖先：
    # QWidget.mapTo(非祖先) 在本机 Qt 5.15.2 上直接访问违例中止进程（复现脚本与
    # 最小探针已证实），所以这里只用 mapToGlobal / mapFromGlobal 的全局坐标。

    @staticmethod
    def _widget_alive(widget: Optional[QWidget]) -> bool:
        if widget is None:
            return False
        try:
            if sip.isdeleted(widget):
                return False
            return bool(widget.isVisible())
        except RuntimeError:
            return False

    @staticmethod
    def _global_rect(widget: QWidget) -> QRect:
        return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())

    @staticmethod
    def _screen_bounds(anchor: QRect) -> QRect:
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        if screen is None:
            return QRect()
        return screen.availableGeometry()

    @staticmethod
    def _fit_panel_position(size, anchor: QRect, bounds: QRect, obstacles) -> QPoint:
        """1.x 择优：先比与障碍的重叠面积，再比到首选位置的曼哈顿距离。"""

        def clamped(x: int, y: int) -> QPoint:
            return QPoint(
                max(bounds.left(), min(x, bounds.right() - size.width() + 1)),
                max(bounds.top(), min(y, bounds.bottom() - size.height() + 1)),
            )

        preferred = QPoint(
            anchor.left() - size.width() - 8,
            anchor.center().y() - size.height() // 2,
        )
        centered_x = anchor.center().x() - size.width() // 2
        candidates = [
            preferred,
            QPoint(centered_x, anchor.top() - size.height() - 8),
            QPoint(centered_x, anchor.bottom() + 9),
            QPoint(anchor.right() + 9, preferred.y()),
            bounds.topLeft(),
            QPoint(bounds.right() - size.width() + 1, bounds.top()),
            QPoint(bounds.left(), bounds.bottom() - size.height() + 1),
            QPoint(bounds.right() - size.width() + 1, bounds.bottom() - size.height() + 1),
        ]
        for obstacle in obstacles:
            candidates.extend(
                (
                    QPoint(obstacle.left() - size.width() - 8, preferred.y()),
                    QPoint(obstacle.right() + 9, preferred.y()),
                    QPoint(centered_x, obstacle.top() - size.height() - 8),
                    QPoint(centered_x, obstacle.bottom() + 9),
                )
            )

        best: Optional[QPoint] = None
        best_score: Optional[Tuple[int, int]] = None
        seen = set()
        for candidate in candidates:
            position = clamped(candidate.x(), candidate.y())
            key = (position.x(), position.y())
            if key in seen:
                continue
            seen.add(key)
            rect = QRect(position, size)
            overlap = 0
            for obstacle in obstacles:
                intersection = rect.intersected(obstacle)
                overlap += max(0, intersection.width()) * max(0, intersection.height())
            score = (overlap, (position - preferred).manhattanLength())
            if best_score is None or score < best_score:
                best = position
                best_score = score
            if overlap == 0 and score[1] == 0:
                break
        return best if best is not None else bounds.topLeft()

    def _layout_obstacles(self) -> List[QRect]:
        """1.x 障碍集合：裁剪 / 框选浮窗，以及工具条自己弹出的面板（如旋转圆盘）。

        只认这两类——视图描边浮窗之类的其它 Tool 窗口不算障碍，否则会把次栏挤到
        工具条上面。
        """
        obstacles: List[QRect] = []
        app = QApplication.instance()
        if app is None:
            return obstacles
        toolbar = getattr(self._owner_window, "floating_toolbar_overlay", None)
        slot_host = getattr(toolbar, "_slot_host", None) if toolbar is not None else None
        for widget in app.topLevelWidgets():
            try:
                if widget is self or sip.isdeleted(widget):
                    continue
                if not widget.isVisible():
                    continue
                if str(widget.objectName() or "") in ("crop_popup", "selection_box_popup"):
                    obstacles.append(self._global_rect(widget))
                    continue
                if slot_host is None or widget.windowType() != Qt.Tool:
                    continue
                if widget is toolbar:
                    continue
                if not is_owned_by(widget, slot_host):
                    continue
                obstacles.append(self._global_rect(widget))
            except RuntimeError:
                continue
        return obstacles

    def _apply_compact(self, compact: bool) -> None:
        """高度不够时切紧凑布局（1.x：间距 0、上下边距 2）。"""
        if self._compact == compact:
            return
        self._compact = compact
        pad = self.PADDING
        self._layout.setSpacing(0 if compact else 4)
        self._layout.setContentsMargins(
            pad, 2 if compact else pad, pad, 2 if compact else pad
        )

    def reposition(self) -> None:
        if self._disposed:
            return
        try:
            self._reposition()
        except RuntimeError:
            self._target_widget = None
            self._hide_native()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("框选次栏定位失败")
            self._hide_native()

    def _hide_native(self) -> None:
        if not self._native_floating:
            return
        try:
            self.hide()
        except RuntimeError:
            pass

    def _schedule_recheck(self) -> None:
        """被别的顶层窗口挡住：先收起，等宿主回到前台再按当时的状态复查。

        一次被挡只排一对复查（0 ms 与 250 ms）；复查期间不再自我重排，否则 0 ms 定时器
        会自旋占满事件循环。之后的显隐变化由事件过滤器（顶层窗口显示 / 隐藏 / 激活）驱动。
        """
        if self._recheck_scheduled or self._rechecking:
            return
        self._recheck_scheduled = True

        def _run() -> None:
            self._recheck_scheduled = False
            self._rechecking = True
            try:
                self.reposition()
            finally:
                self._rechecking = False

        defer(self, 0, _run)
        defer(self, 250, _run)

    def _owner_ready(self) -> bool:
        """宿主窗口是否允许显示次栏：最小化 / 隐藏时顶层浮窗会留在桌面上。"""
        try:
            owner = self._owner_window
            if owner is None or not owner.isVisible():
                return False
            if owner.isMinimized():
                return False
            return True
        except RuntimeError:
            return False

    def _reposition(self) -> None:
        owner = self._owner_window
        target = self._target_widget
        anchor = self._anchor_widget
        blocked = False
        try:
            blocked = bool(owner is not None and layer_blocked(owner))
        except Exception:
            blocked = False
        can_show = bool(
            self._visible_requested
            and target is not None
            and not blocked
            and self._owner_ready()
            and self._widget_alive(target)
            and self._has_visible_items()
        )
        if not can_show:
            self._hide_native()
            if blocked and self._visible_requested:
                self._schedule_recheck()
            return
        parent = target if target is not None else owner
        available_height = max(0, int(parent.height()) - 24)
        self._apply_compact(self.sizeHint().height() > available_height)
        self.adjustSize()
        width = max(42, int(self.width()))
        height = max(42, int(self.height()))
        if width != self.width() or height != self.height():
            self.resize(width, height)
        parent_rect = self._global_rect(parent)
        if self._widget_alive(anchor):
            anchor_rect = self._global_rect(anchor)
        else:
            # 没有可见的框选按钮：按 1.x 默认停靠位（视图右上角）放锚点。
            anchor_rect = QRect(
                parent_rect.right() - self.MARGIN, parent_rect.top() + self.MARGIN, 0, 0
            )
        bounds = self._screen_bounds(anchor_rect).intersected(parent_rect)
        if bounds.isEmpty():
            bounds = parent_rect
        position = self._fit_panel_position(
            self.size(), anchor_rect, bounds, self._layout_obstacles()
        )
        local = parent.mapFromGlobal(position)
        self._last_local_pos = (int(local.x()), int(local.y()))
        self._last_size = (int(self.width()), int(self.height()))
        if self._native_floating:
            self.move(position)
            if not self.isVisible():
                self.show()
            raise_overlay(self, self._owner_window)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            bg = QColor(theme.BG_2)
            bg.setAlpha(240)
            painter.setBrush(bg)
            painter.setPen(QPen(QColor(theme.BORDER_HEX), 1.0))
            painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮浮层绘制失败")
        finally:
            painter.end()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        try:
            if self._disposed:
                return False
            etype = event.type()
            if watched is self._owner_window:
                if etype in (QEvent.Move, QEvent.Resize, QEvent.Show, QEvent.WindowStateChange):
                    defer(self, 0, self.reposition)
                elif etype in (QEvent.Hide, QEvent.Close):
                    if self._native_floating:
                        self.hide()
            elif is_layer_event(watched, event):
                defer(self, 0, self.reposition)
        except RuntimeError:
            return False
        except Exception:  # noqa: BLE001
            _LOGGER.exception("悬浮浮层事件过滤失败")
            return False
        return False
