"""Canvas footer control for a physical, two-ended axis interval."""

from __future__ import annotations

from PyQt5.QtCore import QSize, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QWidget,
)

from bandscope.ui import theme
from bandscope.ui.dual_range_slider import (
    CoordinatePopup,
    DualRangeSlider,
    EndpointSpinBox,
    LockBadge,
)

class AxisIntervalControl(QWidget):
    endpointPreview = pyqtSignal(str, float)
    endpointCommitted = pyqtSignal(str, float)
    centerPreview = pyqtSignal(float)
    centerCommitted = pyqtSignal(float)
    interactionFinished = pyqtSignal()
    lockRequested = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.accent = QFrame(self)
        self.accent.setFixedSize(3, 30)
        self.accent.setStyleSheet(
            f"background: {theme.ACCENT}; border: none; border-radius: 1px;"
        )
        layout.addWidget(self.accent, 0, Qt.AlignVCenter)

        self.title_label = QLabel("二维切片", self)
        self.title_label.setStyleSheet(theme.card_title_qss())
        layout.addWidget(self.title_label, 0, Qt.AlignVCenter)

        self.range_slider = DualRangeSlider(self)
        layout.addWidget(self.range_slider, 1)
        self.range_slider.endpointPreview.connect(self.endpointPreview)
        self.range_slider.endpointCommitted.connect(self.endpointCommitted)
        self.range_slider.centerPreview.connect(self.centerPreview)
        self.range_slider.centerCommitted.connect(self.centerCommitted)
        self.range_slider.interactionFinished.connect(self.interactionFinished)
        self.range_slider.lockRequested.connect(self.lockRequested)

        self.input_length = QDoubleSpinBox(self)
        self.input_length.setFixedSize(112, 29)
        self.input_length.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.input_length.setKeyboardTracking(False)
        self.input_length.setAlignment(Qt.AlignCenter)
        self.input_length.setStyleSheet(theme.value_input_qss())
        self.input_length.setToolTip("区间长度 = 上限 − 下限；以中心扩缩，输入 0 合拢锁定")
        layout.addWidget(self.input_length, 0, Qt.AlignVCenter)

    def apply_theme(self):
        self.accent.setStyleSheet(
            f"background: {theme.ACCENT}; border: none; border-radius: 1px;"
        )
        self.title_label.setStyleSheet(theme.card_title_qss())
        self.input_length.setStyleSheet(theme.value_input_qss())

    def sync(self, space, interval, enabled=True):
        if space is None or interval is None:
            return
        if space.key == "delay":
            self.title_label.setText("时间延迟" if space.label == "时间" else space.label)
            self.input_length.setAccessibleName("积分长度")
        else:
            plane = {"X": "YZ", "Y": "XZ", "E": "XY"}.get(space.key, "二维")
            self.title_label.setText(f"{plane} 切片")
            self.input_length.setAccessibleName("区间长度")
        unit = "" if space.describes_index else space.unit
        self.input_length.setSuffix(f" {unit}" if unit else "")
        self.range_slider.sync(space, interval, enabled)

    def minimumSizeHint(self):
        return QSize(370, 60)


__all__ = ["AxisIntervalControl", "DualRangeSlider"]
