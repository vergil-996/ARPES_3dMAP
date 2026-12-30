# -*- coding: utf-8 -*-
"""builtin.canvas 贡献的曲线页工具：缩放倍率工具与「回到放大前的视图」复位按钮。

两个控件都只通过画布服务按视图转发到当前聚焦的曲线宿主（内置 1D 渲染面、多曲线
自定义页控制器、瀑布图页控制器）；与显示控制插件的 3D 重置项互斥显示，插件之间零调用。
"""
from __future__ import annotations

import logging
import math
import re
from typing import Any, Dict, Mapping, Optional

from PyQt5.QtCore import QEvent, QObject, QPoint, QRectF, QSignalBlocker, QSize, Qt, pyqtSignal, pyqtSlot
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.builtin.canvas.topics import (
    CANVAS_CURVE_ZOOM_CHANGED_TOPIC,
    CANVAS_FOCUSED_VIEW_CHANGED_TOPIC,
)
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.curve_zoom import (
    MAX_AXIS_RATIO,
    ratio_from_requested,
    requested_from_ratio,
)
from bandscope.ui.ui_controls import ActionButton

_LOGGER = logging.getLogger("bandscope.builtin.canvas.curve_zoom")

#: 比例输入框的默认小数位；滚轮按更高数位步进时自动加位，保证回显不丢精度。
_RATIO_DECIMALS = 2
_RATIO_MAX_DECIMALS = 6
#: 只对普通小数文本定位数位；科学计数法等写法不猜数位（滚轮不动）。
_PLAIN_DECIMAL_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)$")


def _format_ratio(value: float) -> str:
    """比例的显示文本：默认两位小数；两位不足以精确回显时逐位加到 6 位。

    仍然不够（比例极小）时改用 6 位有效数字。
    """
    for decimals in range(_RATIO_DECIMALS, _RATIO_MAX_DECIMALS + 1):
        text = "{:.{}f}".format(value, decimals)
        try:
            parsed = float(text)
        except ValueError:  # pragma: no cover - 格式串固定
            continue
        if parsed > 0.0 and abs(parsed - value) <= 1e-12 * max(1.0, abs(value)):
            return text
    return "{:.6g}".format(value)


def _text_decimals(text: str) -> int:
    """文本里小数点后的位数（没有小数点为 0）。"""
    stripped = text.strip()
    dot = stripped.find(".")
    return 0 if dot == -1 else len(stripped) - dot - 1


def _digit_place(text: str, index: Any) -> Optional[float]:
    """光标所在数位的权值（个位 1、十分位 0.1、百分位 0.01…）。

    光标不在数字上（落在小数点、符号、空白或文本末尾）时取左侧最近的数字；左侧没有
    数字时取右侧第一个数字。文本里没有数字时返回 None。
    """
    stripped = text.strip()
    if not stripped or not _PLAIN_DECIMAL_RE.match(stripped):
        return None
    lead = len(text) - len(text.lstrip())
    try:
        caret = int(index) - lead
    except (TypeError, ValueError):
        caret = len(stripped)
    caret = max(0, min(caret, len(stripped)))
    digits = [i for i, ch in enumerate(stripped) if ch.isdigit()]
    if not digits:
        return None
    if caret < len(stripped) and stripped[caret].isdigit():
        position = caret
    else:
        left = [i for i in digits if i < caret]
        position = left[-1] if left else digits[0]
    dot = stripped.find(".")
    if dot == -1:
        exponent = len(stripped) - 1 - position
    elif position < dot:
        exponent = dot - 1 - position
    else:
        exponent = dot - position
    return float(10.0 ** exponent)


def _index_for_place(text: str, place: Any) -> Optional[int]:
    """文本里权值等于 ``place`` 的那个数字的下标；没有这一位时返回最后一位数字的下标。"""
    stripped = text.strip()
    if not stripped or not _PLAIN_DECIMAL_RE.match(stripped):
        return None
    lead = len(text) - len(text.lstrip())
    digits = [i for i, ch in enumerate(stripped) if ch.isdigit()]
    if not digits:
        return None
    dot = stripped.find(".")
    try:
        wanted = float(place)
    except (TypeError, ValueError):
        return digits[-1] + lead
    for i in digits:
        if dot == -1:
            exponent = len(stripped) - 1 - i
        elif i < dot:
            exponent = dot - 1 - i
        else:
            exponent = dot - i
        if float(10.0 ** exponent) == wanted:
            return i + lead
    return digits[-1] + lead


def _snapshot_ratio(snapshot: Optional[Mapping[str, Any]]) -> float:
    """从视图快照取「纵轴 ÷ 横轴」比例；缺字段时按设定倍率换算。"""
    if not isinstance(snapshot, Mapping):
        return 1.0
    value = snapshot.get("aspect_ratio")
    if value is None:
        return ratio_from_requested(snapshot.get("requested"))
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 1.0
    return number if math.isfinite(number) and number > 0.0 else 1.0


def _resolve_service(ctx: Any) -> Any:
    if ctx is None:
        return None
    try:
        return ctx.get_service(CORE_CANVAS, required=False)
    except Exception:  # noqa: BLE001
        return None


def _focused_view_id(service: Any) -> str:
    try:
        # 热换时在获取代理属性的阶段就可能因旧实例停用而被拒绝。
        return str(service.focused_view_id() or "") if service is not None else ""
    except Exception:  # noqa: BLE001
        return ""


def _view_snapshot(service: Any, view_id: str) -> Optional[Mapping[str, Any]]:
    if service is None or not view_id:
        return None
    try:
        snapshot = service.curve_zoom_snapshot(view_id)
    except Exception:  # noqa: BLE001
        return None
    return snapshot if isinstance(snapshot, Mapping) else None


class _ZoomSubscriptions(QObject):
    """在控件的 destroyed 信号中解除订阅，不用已析构的控件自身接收信号。"""

    def __init__(self, parent: QWidget, ctx: Any, on_focus, on_zoom) -> None:
        super().__init__(parent)
        self._handles = []
        parent.destroyed.connect(self.release)
        for topic, handler in (
            (CANVAS_FOCUSED_VIEW_CHANGED_TOPIC, on_focus),
            (CANVAS_CURVE_ZOOM_CHANGED_TOPIC, on_zoom),
        ):
            try:
                handle = ctx.subscribe(topic, handler) if ctx is not None else None
            except Exception:  # 插件已停用，不再接收通知
                self.release()
                return
            if handle is not None:
                self._handles.append(handle)

    @pyqtSlot()
    def release(self) -> None:
        while self._handles:
            try:
                self._handles.pop().release()
            except Exception:
                _LOGGER.debug("释放曲线工具栏订阅失败", exc_info=True)


class CurveZoomPanel(QFrame):
    """顶层透明浮窗：「纵轴 ÷ 横轴」倍率比的单个输入框 + 换算结果回显。

    只调比例、不分别调两轴倍率：较小轴固定 1×，另一轴按比例放大。
    """

    #: 用户提交了有效输入（回车或结束编辑）。
    committed = pyqtSignal()
    #: 用户按 Esc 收起面板。
    closed = pyqtSignal()

    CORNER_RADIUS = 10

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setObjectName("curve_zoom_panel")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._presented: float = 1.0
        #: 滚轮角度余量：触控板等小增量累计到 120 才走一步。
        self._wheel_accum = 0.0

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 14)
        layout.setSpacing(10)

        self.title_label = QLabel("缩放倍率比", self)
        self.title_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        layout.addWidget(self.title_label)

        row = QHBoxLayout()
        row.setSpacing(10)
        self.axis_label = QLabel("纵轴 ÷ 横轴", self)
        row.addWidget(self.axis_label, 0, Qt.AlignVCenter)
        self.edit = self._make_edit()
        row.addWidget(self.edit, 1)
        layout.addLayout(row)

        self.result_label = QLabel(self)
        self.result_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        layout.addWidget(self.result_label)
        self.effective_label = QLabel(self)
        layout.addWidget(self.effective_label)

        self.apply_theme()
        self.present(1.0)
        self.adjustSize()

    def _make_edit(self) -> QLineEdit:
        edit = QLineEdit(self)
        edit.setObjectName("curve_zoom_axis_ratio")
        edit.setAccessibleName("纵轴 ÷ 横轴 倍率比")
        edit.setToolTip(
            "纵轴放大倍率 ÷ 横轴放大倍率（> 0）；回车或结束编辑后生效，较小轴固定 1×；"
            "滚轮按光标所在数位增减"
        )
        edit.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        edit.setFixedWidth(96)
        edit.installEventFilter(self)
        edit.editingFinished.connect(self.commit_pending)
        edit.textChanged.connect(self._on_text_changed)
        return edit

    def apply_theme(self) -> None:
        theme.set_stylesheet_if_changed(self.title_label, theme.card_title_qss())
        theme.set_stylesheet_if_changed(self.axis_label, theme.field_label_qss())
        theme.set_stylesheet_if_changed(self.edit, theme.value_input_qss())
        theme.set_stylesheet_if_changed(self.result_label, theme.slider_value_qss())
        theme.set_stylesheet_if_changed(self.effective_label, theme.slider_value_qss())
        self.update()

    # ---- 数值 ---------------------------------------------------------
    def present(self, ratio: Any) -> None:
        """回显「纵轴 ÷ 横轴」比例（不触发提交）。"""
        try:
            number = float(ratio)
        except (TypeError, ValueError):
            number = self._presented
        if not math.isfinite(number) or number <= 0.0:
            number = 1.0
        text = _format_ratio(number)
        try:
            self._presented = float(text)
        except ValueError:  # pragma: no cover - 格式串固定
            self._presented = number
        blocker = QSignalBlocker(self.edit)
        # 回显后光标留在原位：滚轮按数位步进时下一格还作用在同一位上。
        index = self.edit.cursorPosition()
        self.edit.setText(text)
        self.edit.setCursorPosition(max(0, min(int(index), len(text))))
        del blocker
        self._update_result(self._presented)

    def value(self) -> Optional[float]:
        """当前输入的比例；不是有限正数时返回 None。"""
        try:
            number = float(self.edit.text().strip())
        except (TypeError, ValueError):
            return None
        return number if math.isfinite(number) and number > 0.0 else None

    def commit_pending(self) -> None:
        """输入被改动且有效时发出 committed；无效输入回显当前比例。"""
        value = self.value()
        if value is None:
            self.present(self._presented)
            return
        if value == self._presented:
            return
        self.committed.emit()

    def _on_text_changed(self, _text: str) -> None:
        self._update_result(self.value())

    def _update_result(self, ratio: Optional[float]) -> None:
        """回显该比例换算出的两轴倍率；输入无效时显示占位符。"""
        pair = requested_from_ratio(ratio) if ratio is not None else None
        if pair is None:
            self.result_label.setText("—")
            return
        self.result_label.setText(f"设定  横轴 {pair[0]:.2f}× · 纵轴 {pair[1]:.2f}×")

    def present_snapshot(self, snapshot: Optional[Mapping[str, Any]]) -> None:
        """设定倍率比与当前窗口实际倍率分别展示，例如复位后实际为 1×。"""
        self.present(_snapshot_ratio(snapshot))
        try:
            x, y = (float(v) for v in (snapshot or {}).get("requested", ()))
            if all(math.isfinite(v) and v > 0 for v in (x, y)):
                self.result_label.setText(f"设定  横轴 {x:.2f}× · 纵轴 {y:.2f}×")
        except (ValueError, TypeError):
            pass
        try:
            x, y = (float(v) for v in (snapshot or {}).get("effective", ()))
            if not all(math.isfinite(v) and v > 0 for v in (x, y)):
                raise ValueError
        except (ValueError, TypeError):
            self.effective_label.hide()
        else:
            self.effective_label.setText(f"当前  横轴 {x:.2f}× · 纵轴 {y:.2f}×")
            self.effective_label.show()

    # ---- 显隐 ---------------------------------------------------------
    @staticmethod
    def _clamp_position(point: QPoint) -> QPoint:
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        if screen is None:
            return point
        area = screen.availableGeometry()
        return QPoint(
            max(area.left(), min(point.x(), max(area.left(), area.right() - 1))),
            max(area.top(), min(point.y(), max(area.top(), area.bottom() - 1))),
        )

    def show_near(self, anchor_widget: Optional[QWidget] = None) -> None:
        """在按钮左侧打开；没有锚点时落在屏幕中央。"""
        self.adjustSize()
        position = None
        if anchor_widget is not None:
            try:
                origin = anchor_widget.mapToGlobal(QPoint(0, 0))
                position = QPoint(
                    origin.x() - self.width() - 8,
                    origin.y() - self.height() // 2 + anchor_widget.height() // 2,
                )
            except (RuntimeError, TypeError):
                position = None
        if position is None:
            screen = QApplication.primaryScreen()
            if screen is not None:
                center = screen.availableGeometry().center()
                position = QPoint(
                    center.x() - self.width() // 2, center.y() - self.height() // 2
                )
            else:
                position = QPoint(8, 8)
        self.move(self._clamp_position(position))
        self.show()
        self.raise_()

    def dismiss(self) -> None:
        self.hide()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt 命名
        if watched is self.edit and event.type() == QEvent.Wheel:
            # 滚轮只改比例输入框：向上滚放大比例，向下滚缩小比例。
            self._on_edit_wheel(event)
            return True
        if event.type() == QEvent.KeyPress and event.key() == Qt.Key_Escape:
            self.closed.emit()
            self.hide()
            return True
        return super().eventFilter(watched, event)

    def _on_edit_wheel(self, event: Any) -> None:
        """在输入框上滚动滚轮：光标在哪一位就增减哪一位（个位 ±1、十分位 ±0.1…）。

        向上滚增加、向下滚减少，每格一步；结果立即提交。滚到 0 或以下、超过上限、
        输入不是有效数字时都不动。
        """
        try:
            delta = float(event.angleDelta().y())
        except (AttributeError, TypeError, ValueError):
            return
        self._wheel_accum += delta
        steps = int(self._wheel_accum // 120.0)
        self._wheel_accum -= steps * 120.0
        if not steps:
            return
        current = self.value()
        if current is None:
            return
        text = self.edit.text()
        place = _digit_place(text, self.edit.cursorPosition())
        if place is None:
            return
        decimals = max(_text_decimals(text), max(0, int(round(-math.log10(place)))))
        new_ratio = current + steps * place
        if not math.isfinite(new_ratio) or new_ratio <= 0.0:
            return
        new_ratio = min(new_ratio, MAX_AXIS_RATIO)
        rounded = round(new_ratio, decimals)
        if rounded <= 0.0:
            rounded = new_ratio
        if rounded == current:
            return
        self.present(rounded)
        # 进位（如 9.99 → 10.00）后文本变长：把光标重新放回同一位，下一格还作用在它上面。
        index = _index_for_place(self.edit.text(), place)
        if index is not None:
            self.edit.setCursorPosition(index)
        self.committed.emit()

    def keyPressEvent(self, event):  # noqa: N802 - Qt 命名
        if event.key() == Qt.Key_Escape:
            self.closed.emit()
            self.hide()
            event.accept()
            return
        super().keyPressEvent(event)

    def paintEvent(self, _event):  # noqa: N802 - Qt 命名
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing, True)
            # QRect.adjusted 只收整数：必须先包成 QRectF，否则 float 会让 PyQt5
            # 在绘制回调里 qFatal 直接中止宿主进程。
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.setPen(QPen(QColor(theme.BORDER_HEX), 1))
            painter.setBrush(QColor(theme.BG_2))
            painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)
        except Exception:  # noqa: BLE001 - 绘制异常不得中止宿主进程
            _LOGGER.debug("曲线缩放面板绘制失败", exc_info=True)


class CurveZoomToolWidget(QFrame):
    """悬浮工具栏的曲线缩放倍率工具：可勾选图标按钮 + 倍率输入浮层。

    勾选态严格对应面板展开 / 收起（置黑 / 置白）；面板开合按视图记忆，切焦时收起旧面板。
    """

    def __init__(self, parent: Optional[QWidget] = None, *, ctx: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("canvas_curve_zoom_tool")
        self._ctx = ctx
        self._service = _resolve_service(ctx)
        self._view_id = ""
        self._panel_open_by_view: Dict[str, bool] = {}
        self._switching_view = False

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.toggle_button = ActionButton(self)
        self.toggle_button.setObjectName("canvas_curve_zoom_toggle")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setProperty("workspaceChecked", True)
        self.toggle_button.setProperty("compactIconButton", True)
        self.toggle_button.setText("")
        self.toggle_button.setAccessibleName("曲线缩放倍率")
        self._edit_tip = (
            "曲线缩放倍率比：滚轮以光标为中心缩放，左键拖动平移；点击设置纵轴 ÷ 横轴倍率比"
        )
        self.toggle_button.setFixedSize(28, 26)
        self.toggle_button.setIconSize(QSize(16, 16))
        self.toggle_button.setFocusPolicy(Qt.StrongFocus)
        theme.style_push_button(self.toggle_button, "quiet")
        theme.set_button_icon(self.toggle_button, "ic_fluent_zoom_in_regular", 16)
        self.toggle_button.clicked.connect(self.toggle_panel)
        layout.addWidget(self.toggle_button, 0, Qt.AlignHCenter)

        self.panel = CurveZoomPanel(self)
        self.panel.hide()
        self.panel.committed.connect(self._on_panel_committed)
        self.panel.closed.connect(self._on_panel_closed)

        self._subscriptions = _ZoomSubscriptions(self, ctx, self._on_focus_changed, self._on_zoom_changed)
        self.setFixedSize(28, 26)
        self.bind_view(_focused_view_id(self._service))

    # ---- 状态同步 -----------------------------------------------------
    def _sync_toggle_button(self) -> None:
        blocker = QSignalBlocker(self.toggle_button)
        self.toggle_button.setChecked(bool(self.panel.isVisible()))
        del blocker

    def _snapshot(self) -> Optional[Mapping[str, Any]]:
        return _view_snapshot(self._service, _focused_view_id(self._service))

    def refresh_from_service(self) -> None:
        """按聚焦视图的缩放快照刷新可用性与输入框。"""
        snapshot = self._snapshot()
        available = bool(snapshot and snapshot.get("available"))
        writable = bool(available and snapshot.get("can_set_ratio"))
        self.panel.present_snapshot(snapshot if available else None)
        tip = self._edit_tip if writable else "当前视图暂无曲线缩放数据"
        if available and not writable:
            tip = f"曲线缩放倍率比（只读）  {_format_ratio(_snapshot_ratio(snapshot))}"
        self.toggle_button.setToolTip(tip)
        self.setToolTip(tip)
        self.setEnabled(writable)
        if not writable:
            if self.panel.isVisible():
                self.panel.dismiss()
            self._sync_toggle_button()
            return
        if not self.panel.isVisible():
            self._sync_toggle_button()

    def _on_focus_changed(self, _payload: Any = None) -> None:
        self.bind_view(_focused_view_id(self._service))

    def _on_zoom_changed(self, payload: Any = None) -> None:
        if isinstance(payload, Mapping) and "view_id" in payload:
            view_id = str(payload.get("view_id") or "")
            if payload.get("detached"):
                self._panel_open_by_view.pop(view_id, None)
                return
            if view_id != _focused_view_id(self._service):
                return
        self.refresh_from_service()

    def bind_view(self, view_id: str) -> None:
        """切焦：收起旧面板并记住开合态，再按新视图刷新。"""
        new_view = str(view_id or "")
        if new_view == self._view_id:
            self.refresh_from_service()
            return
        old_view = self._view_id
        if old_view and self.panel.isVisible():
            self._panel_open_by_view[old_view] = True
        self._switching_view = True
        try:
            self.panel.dismiss()
        finally:
            self._switching_view = False
        self._view_id = new_view
        self.refresh_from_service()
        if new_view and self._panel_open_by_view.get(new_view, False) and self.isEnabled():
            self.open_panel()
        else:
            self._sync_toggle_button()

    # ---- 面板开合 -----------------------------------------------------
    @staticmethod
    def _host_layer_blocked() -> bool:
        try:
            from bandscope.ui.floating_layer import layer_blocked

            app = QApplication.instance()
            host = app.activeWindow() if app is not None else None
            return bool(host is not None and layer_blocked(host))
        except Exception:  # noqa: BLE001
            return False

    def open_panel(self) -> None:
        if not self.isEnabled():
            self._sync_toggle_button()
            return
        if self._view_id:
            self._panel_open_by_view[self._view_id] = True
        if self._host_layer_blocked():
            self._sync_toggle_button()
            return
        self.refresh_from_service()
        if not self.isEnabled():
            return
        self.panel.show_near(self.toggle_button)
        self._sync_toggle_button()

    def close_panel(self, *, commit: bool = True, remember: bool = True) -> None:
        if remember and self._view_id:
            self._panel_open_by_view[self._view_id] = False
        if self.panel.isVisible():
            if commit:
                self.panel.commit_pending()
            self.panel.dismiss()
        self._sync_toggle_button()

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.close_panel(commit=True, remember=True)
            return
        self.open_panel()

    def _on_panel_closed(self) -> None:
        if self._switching_view:
            return
        if self._view_id:
            self._panel_open_by_view[self._view_id] = False
        self._sync_toggle_button()

    def _on_panel_committed(self) -> None:
        if self._switching_view:
            return
        pair = requested_from_ratio(self.panel.value())
        if pair is None:
            self.refresh_from_service()
            return
        service = self._service
        view_id = _focused_view_id(service)
        if view_id and view_id == self._view_id and self.isEnabled():
            try:
                service.set_curve_zoom_ratio(view_id, pair[0], pair[1])
            except Exception:  # noqa: BLE001
                pass
        # 回显夹紧后的比例（较小轴固定 1×）。
        self.refresh_from_service()


class CurveZoomResetButton(ActionButton):
    """曲线页「回到放大前的视图」复位按钮（28×26，与 3D 重置按钮同外观）。"""

    def __init__(self, parent: Optional[QWidget] = None, *, ctx: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("canvas_curve_zoom_reset")
        self._ctx = ctx
        self._service = _resolve_service(ctx)
        self.setProperty("compactIconButton", True)
        self.setText("")
        self.setAccessibleName("重置视角")
        self.setToolTip("回到放大前的视图")
        theme.set_button_icon(self, "ic_fluent_arrow_reset_regular", 16)
        self.setIconSize(QSize(16, 16))
        self.setFixedSize(28, 26)
        self.setFocusPolicy(Qt.StrongFocus)
        theme.style_push_button(self, "quiet")
        self.clicked.connect(self._on_clicked)
        self._subscriptions = _ZoomSubscriptions(self, ctx, self._sync_enabled, self._sync_enabled)
        self._sync_enabled()

    def _sync_enabled(self, _payload: Any = None) -> None:
        snapshot = _view_snapshot(self._service, _focused_view_id(self._service))
        self.setEnabled(bool(snapshot and snapshot.get("can_reset")))

    def _on_clicked(self, *_args: Any) -> None:
        service = self._service
        view_id = _focused_view_id(service)
        if not view_id or not self.isEnabled():
            return
        try:
            service.reset_curve_zoom(view_id)
        except Exception:  # noqa: BLE001
            pass


def create_curve_zoom_tool(parent: Any, ctx: Any) -> QWidget:
    """悬浮工具栏「曲线缩放倍率」工具的模块级控件工厂。"""
    parent_widget = parent if isinstance(parent, QWidget) else None
    return CurveZoomToolWidget(parent_widget, ctx=ctx)


def create_curve_zoom_reset_button(parent: Any, ctx: Any) -> QWidget:
    """悬浮工具栏曲线页「回到放大前的视图」按钮的模块级控件工厂。"""
    parent_widget = parent if isinstance(parent, QWidget) else None
    return CurveZoomResetButton(parent_widget, ctx=ctx)


__all__ = [
    "CurveZoomPanel",
    "CurveZoomResetButton",
    "CurveZoomToolWidget",
    "create_curve_zoom_reset_button",
    "create_curve_zoom_tool",
]
