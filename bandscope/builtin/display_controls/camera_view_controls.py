# -*- coding: utf-8 -*-
"""「视角」面板控件：四个姿态数值框（纯换算与常量来自 bandscope.core.camera_pose）。"""
from __future__ import annotations

import math

from PyQt5.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QAbstractSpinBox,
    QDoubleSpinBox,
    QGridLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core.camera_pose import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    DEGENERATE_THRESHOLD,
    MAX_DISTANCE,
    MIN_DISTANCE,
    WORLD_UP,
    CameraPose,
    clamp_elevation,
    pose_from_vectors,
    vectors_from_pose,
    wrap_signed_degrees,
)

class _CameraValueBox(QDoubleSpinBox):
    """「视角」数值框基类。

    - 编辑被 Esc 中止时通知面板：Qt 中止后既不还原文本也不发
      ``editingFinished``，只靠 ``textEdited`` 记录的“编辑中”标记会永远留着，
      输入框就再也跟不上相机了。
    - 滚轮只在获得焦点时才用于微调：否则面板会吃掉滚轮，右上控制页就没法
      上下滚动了。
    """

    edit_cancelled = pyqtSignal()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.edit_cancelled.emit()
        super().keyPressEvent(event)

    def _wheel_adjusts_value(self):
        """滚轮是否用于微调：只有已经获得焦点时才交给 Qt，否则让页面滚动。"""
        return self.hasFocus()

    def wheelEvent(self, event):
        if self._wheel_adjusts_value():
            super().wheelEvent(event)
            return
        event.ignore()


class _AngleSpinBox(_CameraValueBox):
    """角度输入框：在 ``valueFromText`` 里规范化，交给 Qt 自己把结果写回文本。

    这样「输入 270°」在 Qt 解释文本时就已经变成等价的 -90°，不会出现
    “提交 → 回读 → 再写值”的递归改写。
    """

    def __init__(self, normalize, parent=None):
        super().__init__(parent)
        self._normalize = normalize
        self.setDecimals(CameraViewPanel.ANGLE_DECIMALS)
        # 允许输入 ±360° 之类的等价角度，规范化交给 valueFromText。
        self.setRange(-360.0, 360.0)
        self.setSingleStep(CameraViewPanel.ANGLE_STEP)
        self.setSuffix("°")
        self.setButtonSymbols(QAbstractSpinBox.NoButtons)

    def valueFromText(self, text):
        cleaned = str(text).replace(self.suffix(), "").strip()
        try:
            value = float(cleaned)
        except (TypeError, ValueError):
            return self.value()
        if not math.isfinite(value):
            return self.value()
        return self._normalize(value)


class CameraViewPanel(QWidget):
    """「视角」卡片内容：四个数值框。

    面板只负责输入与回显，不直接接触相机：数值提交后发 :attr:`pose_committed`，
    由主窗口连接渲染状态与相机实例。恢复默认视角统一走画布右侧工具条上的
    「重置视角」按钮，卡片内不再重复放一个同样的入口。
    """

    ANGLE_DECIMALS = 1
    ANGLE_STEP = 1.0
    DISTANCE_DECIMALS = 2
    DISTANCE_STEP = 10.0

    VALUE_BOX_HEIGHT = 30
    MIN_VALUE_BOX_WIDTH = 84
    MAX_VALUE_BOX_WIDTH = 116
    COLUMN_SPACING = 10
    ROW_SPACING = 8

    #: 字段顺序即 2×2 网格的排布顺序（一行两个参数）。
    FIELDS = (
        ("azimuth", "方位角", "绕世界 +Z 轴（数据体 E 轴）的水平方位角。\n"
                              "0° = 相机在 +Kx 一侧，+90° = 转到 +Ky 一侧，范围 -180° ~ 180°；\n"
                              "↑↓ 微调，聚焦后滚轮按 1° 同样生效。"),
        ("elevation", "仰角", "相机相对 Kx-Ky 平面的仰角。\n"
                              "0° = 平视，+90° = 从 +E 方向俯视（极点），范围 -90° ~ 90°；\n"
                              "↑↓ 微调，聚焦后滚轮按 1° 同样生效。"),
        ("roll", "滚转角", "画面绕视线方向的旋转角。\n"
                           "0° = 画面向上对齐世界 +Z 轴（E 轴），范围 -180° ~ 180°；\n"
                           "↑↓ 微调，聚焦后滚轮按 1° 同样生效。"),
        ("distance", "距离", "相机到观察中心的距离（渲染坐标单位，场景为 200×200×200）。\n"
                             "只沿视线方向平移相机，不会改变观察中心；↑↓ 微调，聚焦后滚轮同样生效。"),
    )

    #: 第一个参数是输入框当前姿态，第二个是本次被用户改动的那一项的名字
    #: （``"azimuth"`` / ``"elevation"`` / ``"roll"`` / ``"distance"``）。
    #: 接收方只应采用该项、其余沿用相机的精确值，否则输入框的显示舍入会反写相机。
    pose_committed = pyqtSignal(object, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._syncing = False
        # 用户键入但尚未提交的字段：后台回读时跳过，避免覆盖正在编辑的文本。
        self._dirty = set()
        self._boxes = {}
        self._value_box_width = self.MIN_VALUE_BOX_WIDTH

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(self.COLUMN_SPACING)
        grid.setVerticalSpacing(self.ROW_SPACING)
        self._labels = []
        for index, (key, text, tooltip) in enumerate(self.FIELDS):
            row, column = divmod(index, 2)
            label = QLabel(text, self)
            label.setStyleSheet(theme.field_label_qss())
            label.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
            box = self._create_value_box(key, tooltip)
            label.setBuddy(box)
            grid.addWidget(label, row, column * 2, Qt.AlignVCenter)
            grid.addWidget(box, row, column * 2 + 1, Qt.AlignVCenter)
            self._labels.append(label)
            self._boxes[key] = box
        layout.addLayout(grid)
        self.fit_value_box_width(self._preferred_content_width())

    # ------------------------------------------------------------------
    # 控件创建
    # ------------------------------------------------------------------
    def _create_value_box(self, key, tooltip):
        if key == "distance":
            box = _CameraValueBox(self)
            box.setDecimals(self.DISTANCE_DECIMALS)
            box.setRange(MIN_DISTANCE, MAX_DISTANCE)
            box.setSingleStep(self.DISTANCE_STEP)
            box.setButtonSymbols(QAbstractSpinBox.NoButtons)
            # 超出 [MIN_DISTANCE, MAX_DISTANCE] 时就近修正（默认会退回上一个值），
            # 保证距离永远是合法的正数。
            box.setCorrectionMode(QAbstractSpinBox.CorrectToNearestValue)
        else:
            normalize = clamp_elevation if key == "elevation" else wrap_signed_degrees
            box = _AngleSpinBox(normalize, self)

        box.setToolTip(tooltip)
        box.setKeyboardTracking(False)
        box.setAlignment(Qt.AlignCenter)
        box.setFixedHeight(self.VALUE_BOX_HEIGHT)
        box.setFixedWidth(self.MIN_VALUE_BOX_WIDTH)
        box.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        box.setStyleSheet(theme.value_input_qss())

        line_edit = box.lineEdit()
        if line_edit is not None:
            line_edit.textEdited.connect(lambda _text, name=key: self._mark_edited(name))
        box.valueChanged.connect(lambda _value, name=key: self._on_field_committed(name))
        # 失焦或回车后文本已被 Qt 解释，无论成功与否都解除“编辑中”标记；
        # 无法解释的残留文本会在下一次回读时被规范值替换。
        box.editingFinished.connect(lambda name=key: self._dirty.discard(name))
        box.edit_cancelled.connect(lambda name=key: self._cancel_edit(name))
        return box

    def _preferred_content_width(self):
        """构造期先按最小卡片宽度定一个可读的数值框宽度，随后由页面自适应覆盖。"""
        return (
            2 * self._label_width()
            + 2 * self.MIN_VALUE_BOX_WIDTH
            + 3 * self.COLUMN_SPACING
        )

    def _label_width(self):
        return max(label.sizeHint().width() for label in self._labels)

    def fit_value_box_width(self, available_width):
        """按卡片内的可用宽度分配数值框宽度，保证标签与数值都不被截断。"""
        width = (
            (int(available_width) - 3 * self.COLUMN_SPACING) // 2 - self._label_width()
        )
        width = max(self.MIN_VALUE_BOX_WIDTH, min(self.MAX_VALUE_BOX_WIDTH, width))
        if width == self._value_box_width:
            return
        self._value_box_width = width
        for box in self._boxes.values():
            box.setFixedWidth(width)

    # ------------------------------------------------------------------
    # 读 / 写
    # ------------------------------------------------------------------
    def current_pose(self):
        """当前输入框代表的姿态（已规范化）。"""
        return CameraPose(
            wrap_signed_degrees(self._boxes["azimuth"].value()),
            clamp_elevation(self._boxes["elevation"].value()),
            wrap_signed_degrees(self._boxes["roll"].value()),
            max(MIN_DISTANCE, min(MAX_DISTANCE, self._boxes["distance"].value())),
        )

    def sync_pose(self, pose, *, force=False):
        """按真实相机姿态回读输入框；编辑中（未提交）的框跳过，除非 ``force``。"""
        if pose is None:
            return
        values = {
            "azimuth": wrap_signed_degrees(pose.azimuth),
            "elevation": clamp_elevation(pose.elevation),
            "roll": wrap_signed_degrees(pose.roll),
            "distance": pose.distance,
        }
        self._syncing = True
        blockers = []
        try:
            for key, box in self._boxes.items():
                if not force and self._is_editing(key, box):
                    continue
                blockers.append(QSignalBlocker(box))
                box.setValue(values[key])
        finally:
            self._syncing = False
            del blockers

    def _is_editing(self, key, box):
        """只有确实存在未提交的用户输入时才跳过回读，避免标记卡死后输入框失联。

        ``isModified()`` 由 Qt 在用户键入时置位、在 ``setValue`` 重写文本后复位，
        正好表示“显示的不是已提交的值”。Esc 中止编辑与失焦提交都会解除它。
        """
        if key not in self._dirty:
            return False
        line_edit = box.lineEdit()
        return line_edit is not None and line_edit.isModified()

    def _mark_edited(self, key):
        self._dirty.add(key)

    def _cancel_edit(self, key):
        """Esc 中止编辑：解除编辑中标记，并按已提交的值重画文本。"""
        self._dirty.discard(key)
        box = self._boxes[key]
        blockers = [QSignalBlocker(box)]
        try:
            # QT 的 setValue 即使值不变也会重写文本，用它还原中止编辑后的显示。
            box.setValue(box.value())
        finally:
            del blockers

    def _on_field_committed(self, key):
        if self._syncing:
            return
        self._dirty.discard(key)
        self.pose_committed.emit(self.current_pose(), key)
