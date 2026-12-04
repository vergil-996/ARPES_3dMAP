# -*- coding: utf-8 -*-
"""「体素蜂群入场」卡片内容：总开关、时长、粒子数、磁力、旋进、散开范围、尺寸与重播。

设计约定：

* 面板只读写 :class:swarm.SwarmParams，不接触渲染、数据或宿主私有字段；任何参数
  变化都发 :attr:SwarmPanel.changed。
* 所有槽函数都兜底：它们由用户交互触发，未捕获异常会直接结束进程。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

from PyQt5.QtCore import QSignalBlocker, pyqtSignal
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QVBoxLayout, QWidget

from bandscope.extensions.ui import ActionButton, SyncedSlider, SyncedSwitch, theme

from .swarm import (
    DEFAULT_DURATION,
    DEFAULT_MAGNET,
    DEFAULT_POINTS,
    DEFAULT_SIZE,
    DEFAULT_SPREAD,
    DEFAULT_SWIRL,
    MAX_DURATION,
    MAX_MAGNET,
    MAX_POINTS,
    MAX_SIZE,
    MAX_SPREAD,
    MAX_SWIRL,
    MIN_DURATION,
    MIN_MAGNET,
    MIN_POINTS,
    MIN_SIZE,
    MIN_SPREAD,
    MIN_SWIRL,
    SwarmParams,
)


@dataclass(frozen=True)
class _SliderSpec:
    """一个整数滑块对应的参数：刻度、显示格式与说明。"""

    name: str
    label: str
    tooltip: str
    scale: float
    minimum: float
    maximum: float
    default: float
    integer: bool = False

    def to_value(self, raw: int) -> float:
        value = float(raw) / self.scale
        return float(int(round(value))) if self.integer else value

    def to_raw(self, value: float) -> int:
        return int(round(float(value) * self.scale))

    def format(self, value: float) -> str:
        if self.integer:
            return f"{int(round(value)):,}"
        return f"{float(value):.1f}"

    @property
    def unit(self) -> str:
        return ""


_SLIDER_SPECS = (
    _SliderSpec(
        "duration", "时长", "入场动画从出现到淡入真实数据体的总时长。", 10.0,
        MIN_DURATION, MAX_DURATION, DEFAULT_DURATION,
    ),
    _SliderSpec(
        "points", "粒子数", "参与汇聚的体素粒子数量；越多越能看出能带细节，也越吃显卡。",
        0.001, MIN_POINTS, MAX_POINTS, DEFAULT_POINTS, integer=True,
    ),
    _SliderSpec(
        "magnet", "磁力", "粒子靠近目标时加速的剧烈程度；越大越像被吸过去。", 10.0,
        MIN_MAGNET, MAX_MAGNET, DEFAULT_MAGNET,
    ),
    _SliderSpec(
        "swirl", "旋进", "粒子绕目标螺旋收拢的圈数；0 表示直线飞向目标。", 10.0,
        MIN_SWIRL, MAX_SWIRL, DEFAULT_SWIRL,
    ),
    _SliderSpec(
        "spread", "散开范围", "粒子出发位置相对数据体大小的倍数；越大开场越散。", 10.0,
        MIN_SPREAD, MAX_SPREAD, DEFAULT_SPREAD,
    ),
    _SliderSpec(
        "size", "粒子尺寸", "粒子相对体素边长的倍数。", 10.0,
        MIN_SIZE, MAX_SIZE, DEFAULT_SIZE,
    ),
)


class SwarmPanel(QWidget):
    """入场效果参数与重播入口。"""

    changed = pyqtSignal()
    replay_requested = pyqtSignal()

    def __init__(self, params: SwarmParams, parent=None):
        super().__init__(parent)
        self.params = params
        self._syncing = True
        self._sliders: Dict[str, Tuple[SyncedSlider, QLabel, _SliderSpec]] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(self._build_switch_row())
        for spec in _SLIDER_SPECS:
            layout.addLayout(self._build_slider_row(spec))
        layout.addLayout(self._build_button_row())

        self.lbl_message = QLabel("", self)
        self.lbl_message.setWordWrap(True)
        self.lbl_message.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.lbl_message)

        self._syncing = False
        self.refresh_from_state()

    # ------------------------------------------------------------------ 构造
    def _build_switch_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.switch_enabled = SyncedSwitch(self)
        self.switch_enabled.setFixedSize(36, 20)
        self.switch_enabled.setToolTip(
            "关闭后加载新数据不再播放入场效果，直接显示数据体；参数全部保留。"
        )
        self.switch_enabled.toggled.connect(self._on_enabled_changed)
        label = QLabel("体素蜂群入场", self)
        label.setStyleSheet(theme.field_label_qss())
        row.addWidget(self.switch_enabled)
        row.addWidget(label)
        row.addStretch()
        return row

    def _build_slider_row(self, spec: _SliderSpec):
        block = QVBoxLayout()
        block.setContentsMargins(0, 0, 0, 0)
        block.setSpacing(2)
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        title = QLabel(spec.label, self)
        title.setStyleSheet(theme.field_label_qss())
        value = QLabel("", self)
        value.setStyleSheet(theme.slider_value_qss())
        head.addWidget(title)
        head.addStretch()
        head.addWidget(value)
        block.addLayout(head)

        slider = SyncedSlider(self)
        slider.setRange(spec.to_raw(spec.minimum), spec.to_raw(spec.maximum))
        slider.setFixedHeight(32)
        slider.setToolTip(spec.tooltip)
        theme.style_accent_slider(slider)
        slider.valueChanged.connect(lambda _raw, name=spec.name: self._on_slider_changed(name))
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addStretch()
        row.addWidget(slider)
        row.addStretch()
        block.addLayout(row)
        self._sliders[spec.name] = (slider, value, spec)
        return block

    def _build_button_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.btn_replay = ActionButton(self)
        self.btn_replay.setFixedHeight(30)
        self.btn_replay.setText("重播入场效果")
        self.btn_replay.setToolTip("对当前三维视图里的数据体再播放一次入场动画。")
        theme.style_push_button(self.btn_replay, "primary")
        self.btn_replay.clicked.connect(self._on_replay)

        self.btn_reset = ActionButton(self)
        self.btn_reset.setFixedHeight(30)
        self.btn_reset.setText("恢复默认")
        self.btn_reset.setToolTip("把时长、粒子数、磁力、旋进、散开范围与尺寸恢复为默认值。")
        theme.style_push_button(self.btn_reset, "secondary")
        self.btn_reset.clicked.connect(self._on_reset)

        row.addWidget(self.btn_replay)
        row.addStretch()
        row.addWidget(self.btn_reset)
        return row

    # ------------------------------------------------------------------ 同步
    def refresh_from_state(self) -> None:
        """按当前参数刷新全部控件；不触发 changed。"""
        self._syncing = True
        try:
            params = self.params.clamped()
            blocker = QSignalBlocker(self.switch_enabled)
            self.switch_enabled.setChecked(bool(params.enabled))
            del blocker
            for name, (slider, value_label, spec) in self._sliders.items():
                value = float(getattr(params, name))
                slider_blocker = QSignalBlocker(slider)
                slider.setValue(spec.to_raw(value))
                del slider_blocker
                value_label.setText(spec.format(value))
            self._update_message()
        finally:
            self._syncing = False

    def _update_message(self) -> None:
        if self.params.enabled:
            self.lbl_message.setText(
                "加载新数据后自动播放：体素粒子从四周汇聚成数据体。"
                "在三维视图里拖动视角会立即跳过动画。"
            )
        else:
            self.lbl_message.setText("已关闭：加载新数据时直接显示数据体。")

    # ------------------------------------------------------------------ 槽
    def _on_enabled_changed(self, checked: bool) -> None:
        if self._syncing:
            return
        try:
            self.params.enabled = bool(checked)
            self._update_message()
        except Exception:
            return
        self.changed.emit()

    def _on_slider_changed(self, name: str) -> None:
        if self._syncing:
            return
        try:
            slider, value_label, spec = self._sliders[name]
            value = spec.to_value(int(slider.value()))
            setattr(self.params, name, int(round(value)) if spec.integer else value)
            value_label.setText(spec.format(value))
        except Exception:
            return
        self.changed.emit()

    def _on_reset(self) -> None:
        try:
            for spec in _SLIDER_SPECS:
                setattr(self.params, spec.name, int(spec.default) if spec.integer else float(spec.default))
            self.refresh_from_state()
        except Exception:
            return
        self.changed.emit()

    def _on_replay(self) -> None:
        self.replay_requested.emit()


__all__ = ["SwarmPanel"]
