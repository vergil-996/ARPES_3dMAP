# -*- coding: utf-8 -*-
"""外壳全局快捷键与焦点隔离（还原 1.x refactored_app 事件过滤器）。

- Ctrl+O / Ctrl+S / Ctrl+1 / Ctrl+W 由外壳命令表的 ``shortcut`` 生成窗口级 QShortcut；
- 数字 1..9 按页面树当前可见行切页（鼠标不在左侧页面树区域时不生效）；
- ←/→ 逐帧（Shift 步进 10 帧），文本/树/滑条等焦点下不触发；
- 曲线 Ctrl+C / Ctrl+V 只在左侧页面树与中央视图区、且焦点不在可编辑控件时生效；
- 2D 画布 MouseMove 节流 100ms 上报「光标: x=…, y=…」到状态栏；
- 应用级数值输入框滚轮过滤器在窗口创建时安装。
"""
from __future__ import annotations

import time
from typing import Any, List, Optional

from PyQt5.QtCore import QEvent, QObject, Qt
from PyQt5.QtGui import QCursor
from PyQt5.QtWidgets import QApplication, QWidget


class ShellShortcutController(QObject):
    """挂在主窗口上的应用级事件过滤器与快捷键守卫。"""

    EDITABLE_CLASS_MARKERS = ("LineEdit", "EditBox", "SpinBox", "TextEdit", "PlainTextEdit")
    NAVIGATION_CLASS_MARKERS = ("Slider", "Combo", "Tree")

    def __init__(self, window: QWidget, service: Any, parent: Optional[QObject] = None) -> None:
        super().__init__(parent if parent is not None else window)
        self._window = window
        self._service = service
        self._disposed = False
        self._last_cursor_status_ts = 0.0
        app = QApplication.instance()
        if app is not None:
            try:
                app.installEventFilter(self)
            except Exception:
                pass

    # -- 生命周期 ---------------------------------------------------------
    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        app = QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass

    # -- 窗口归属与焦点判定 -----------------------------------------------
    def _page_keyboard_shortcuts_enabled(self) -> bool:
        try:
            return bool(
                self._window.isVisible()
                and QApplication.activeWindow() is self._window
                and QApplication.activeModalWidget() is None
            )
        except RuntimeError:
            return False

    def _is_own_window_event(self, watched: Any) -> bool:
        if not isinstance(watched, QWidget):
            return False
        try:
            return watched.window() is self._window
        except Exception:
            return False

    @staticmethod
    def _widget_has_class_marker(widget: Any, markers: Any) -> bool:
        if widget is None:
            return False
        current_class = widget.__class__
        while current_class is not object and current_class is not None:
            name = current_class.__name__
            if any(marker in name for marker in markers):
                return True
            current_class = current_class.__base__
        return False

    @staticmethod
    def _widget_is_descendant(widget: Any, ancestor: Any) -> bool:
        if widget is None or ancestor is None:
            return False
        current = widget
        steps = 0
        while current is not None and steps < 64:
            if current is ancestor:
                return True
            try:
                current = current.parentWidget()
            except Exception:
                return False
            steps += 1
        return False

    def _focus_accepts_number_input(self, focus_widget: Any = None) -> bool:
        if focus_widget is None:
            focus_widget = QApplication.focusWidget()
        if self._widget_has_class_marker(focus_widget, self.EDITABLE_CLASS_MARKERS):
            return True
        if self._widget_has_class_marker(focus_widget, ("ComboBox",)):
            is_editable = getattr(focus_widget, "isEditable", None)
            return bool(is_editable()) if callable(is_editable) else False
        return False

    def _timeline_slider(self) -> Any:
        getter = getattr(self._service, "timeline_slider", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:
            return None

    def _focus_blocks_frame_step(self, focus_widget: Any = None) -> bool:
        if focus_widget is None:
            focus_widget = QApplication.focusWidget()
        if focus_widget is None:
            return False
        slider = self._timeline_slider()
        if slider is not None:
            if focus_widget is slider:
                return False
            bar = getattr(slider, "_bar", None)
            if isinstance(bar, QWidget) and self._widget_is_descendant(focus_widget, bar):
                return False
        if self._widget_has_class_marker(focus_widget, self.EDITABLE_CLASS_MARKERS):
            return True
        return self._widget_has_class_marker(focus_widget, self.NAVIGATION_CLASS_MARKERS)

    @staticmethod
    def _cursor_inside_widget(widget: Any, global_pos: Any = None) -> bool:
        if widget is None:
            return False
        try:
            if not widget.isVisible():
                return False
            pos = global_pos if global_pos is not None else QCursor.pos()
            if not widget.rect().contains(widget.mapFromGlobal(pos)):
                return False
            hovered = QApplication.widgetAt(pos)
            if hovered is None:
                return True
            current = hovered
            steps = 0
            while current is not None and steps < 128:
                if current is widget:
                    return True
                current = current.parentWidget()
                steps += 1
            return False
        except Exception:
            return False

    def _left_workspace_widget(self) -> Any:
        return getattr(self._window, "left_container", None)

    def _center_workspace_widget(self) -> Any:
        getter = getattr(self._window, "region_container", None)
        if callable(getter):
            try:
                return getter("region.center.views")
            except Exception:
                return None
        return None

    # -- 数字切页 ---------------------------------------------------------
    @staticmethod
    def _number_shortcut_index(event: Any) -> Optional[int]:
        key_map = {
            Qt.Key_1: 0,
            Qt.Key_2: 1,
            Qt.Key_3: 2,
            Qt.Key_4: 3,
            Qt.Key_5: 4,
            Qt.Key_6: 5,
            Qt.Key_7: 6,
            Qt.Key_8: 7,
            Qt.Key_9: 8,
        }
        return key_map.get(event.key())

    def _ordered_page_ids(self) -> List[str]:
        getter = getattr(self._service, "visible_page_ids", None)
        if not callable(getter):
            return []
        try:
            return [str(page_id) for page_id in (getter() or ()) if page_id]
        except Exception:
            return []

    def _select_page_by_index(self, index: int) -> bool:
        page_ids = self._ordered_page_ids()
        if not (0 <= index < len(page_ids)):
            return False
        try:
            receipt = self._service.execute_command(
                "builtin.shell:activate_page", page_id=page_ids[index]
            )
        except Exception:
            return False
        return bool(getattr(receipt, "ok", False))

    def _select_page_under_cursor(self, index: int) -> bool:
        if not self._cursor_inside_widget(self._left_workspace_widget()):
            return False
        return self._select_page_by_index(index)

    def _handle_number_page_shortcut(self, event: Any) -> bool:
        if event.isAutoRepeat():
            return False
        if event.modifiers() not in (Qt.NoModifier, Qt.KeypadModifier):
            return False
        index = self._number_shortcut_index(event)
        if index is None or self._focus_accepts_number_input():
            return False
        return self._select_page_under_cursor(index)

    # -- ←/→ 逐帧 ---------------------------------------------------------
    def _handle_frame_step_shortcut(self, event: Any) -> bool:
        if event.modifiers() not in (Qt.NoModifier, Qt.KeypadModifier, Qt.ShiftModifier):
            return False
        if event.key() not in (Qt.Key_Left, Qt.Key_Right):
            return False
        if self._focus_blocks_frame_step():
            return False
        slider = self._timeline_slider()
        if slider is None:
            return False
        try:
            is_enabled = getattr(slider, "isEnabled", None)
            if callable(is_enabled) and not bool(is_enabled()):
                return False
            if int(slider.maximum()) <= int(slider.minimum()):
                return False
        except Exception:
            return False
        step = 10 if event.modifiers() & Qt.ShiftModifier else 1
        delta = step if event.key() == Qt.Key_Right else -step
        try:
            receipt = self._service.execute_command("builtin.shell:step_frame", delta=delta)
        except Exception:
            return False
        return bool(getattr(receipt, "ok", False) and getattr(receipt, "result", False))

    # -- 曲线剪贴板 -------------------------------------------------------
    def _curve_clipboard_targets_workspace(self) -> bool:
        if self._focus_accepts_number_input():
            return False
        focus_widget = QApplication.focusWidget()
        targets = [
            self._left_workspace_widget(),
            self._center_workspace_widget(),
        ]
        if focus_widget is not None:
            for target in targets:
                if self._widget_is_descendant(focus_widget, target):
                    return True
        for target in targets:
            if self._cursor_inside_widget(target):
                return True
        return False

    def _handle_curve_clipboard_shortcut(self, event: Any) -> bool:
        if event.isAutoRepeat() or event.modifiers() != Qt.ControlModifier:
            return False
        if event.key() not in (Qt.Key_C, Qt.Key_V):
            return False
        if not self._curve_clipboard_targets_workspace():
            return False
        command_id = (
            "builtin.shell:curve_copy"
            if event.key() == Qt.Key_C
            else "builtin.shell:curve_paste"
        )
        try:
            receipt = self._service.execute_command(command_id)
        except Exception:
            return False
        return bool(getattr(receipt, "ok", False))

    # -- 2D 光标坐标 ------------------------------------------------------
    def _handle_cursor_motion(self, watched: Any, event: Any) -> None:
        try:
            if not isinstance(watched, QWidget):
                return
            if watched.window() is not self._window:
                return
            class_name = watched.__class__.__name__
            if "FigureCanvas" not in class_name and not hasattr(watched, "mpl_connect"):
                return
            ctx = self._service.workspace_context()
            if str(getattr(ctx, "view_kind", "") or "") != "2d":
                return
            view_id = str(getattr(ctx, "view_id", "") or "")
            if not view_id:
                return
            now = time.monotonic()
            if self._last_cursor_status_ts and now - self._last_cursor_status_ts < 0.1:
                return
            self._last_cursor_status_ts = now
            pos = event.pos()
            coords = self._service.map_cursor_to_data(
                view_id, float(pos.x()), float(pos.y())
            )
            if coords is None:
                setter = getattr(self._window, "clear_status_cursor", None)
                if callable(setter):
                    setter()
                return
            text = f"光标: x={coords[0]:.3f}, y={coords[1]:.3f}"
            setter = getattr(self._window, "set_status_cursor_text", None)
            if callable(setter):
                setter(text)
        except Exception:
            return

    # -- 事件过滤器 -------------------------------------------------------
    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        try:
            if self._disposed:
                return False
            event_type = event.type()
            if event_type == QEvent.KeyPress:
                if not self._page_keyboard_shortcuts_enabled():
                    return False
                if not self._is_own_window_event(watched):
                    return False
                if self._handle_curve_clipboard_shortcut(event):
                    return True
                if self._handle_number_page_shortcut(event):
                    return True
                if self._handle_frame_step_shortcut(event):
                    return True
            elif event_type == QEvent.MouseMove:
                self._handle_cursor_motion(watched, event)
            return False
        except Exception:
            # 应用级过滤器里的异常会被 PyQt 转成致命错误：只放弃本次处理。
            return False
