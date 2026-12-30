# -*- coding: utf-8 -*-
"""插件管理「设置」入口里的参数面板：总开关、时长、粒子数、磁力、旋进、散开范围、尺寸。

设计约定：

* 面板只读写 :class:swarm.SwarmParams，不接触渲染、数据或宿主私有字段；任何参数
  变化都发 SwarmSettingsPanel.changed 信号。
* 「保存为新建默认值」与「关闭」由宿主的设置对话框提供，不在本面板里。
* 面板要能完整放进宿主对话框的滚动区：六个滑块排成两列压低高度，sizeHint 比最小
  宽度多留一份纵向滚动条的余量，避免右侧数值被裁。
* 所有槽函数都兜底：它们由用户交互触发，未捕获异常会直接结束进程。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, Tuple

from PyQt5.QtCore import QSignalBlocker, QSize, pyqtSignal
from PyQt5.QtWidgets import QGridLayout, QHBoxLayout, QLabel, QVBoxLayout, QWidget

from bandscope.ui import theme
from bandscope.ui.plugin_text import PluginText
from bandscope.ui.ui_controls import ActionButton, SyncedSlider, SyncedSwitch

from .swarm import (
    DEFAULT_DURATION,
    DEFAULT_EXIT_DURATION,
    DEFAULT_MAGNET,
    DEFAULT_POINTS,
    DEFAULT_SIZE,
    DEFAULT_SPREAD,
    DEFAULT_SWIRL,
    MAX_DURATION,
    MAX_EXIT_DURATION,
    MAX_MAGNET,
    MAX_POINTS,
    MAX_SIZE,
    MAX_SPREAD,
    MAX_SWIRL,
    MIN_DURATION,
    MIN_EXIT_DURATION,
    MIN_MAGNET,
    MIN_POINTS,
    MIN_SIZE,
    MIN_SPREAD,
    MIN_SWIRL,
    SwarmParams,
)

#: 滑块的最小宽度：对话框里滑块铺满可用宽度，比外观页卡片里的窄滑块好调。
#: 宿主把面板放进 QScrollArea，而滚动区的宽度提示会被 Qt 截到 36 倍字体高度
#: （实测视口 474 px）：两列滑块的最小宽度必须落在那个上限以内，否则面板比视口宽，
#: 右侧数值会被裁掉、只剩一条横向滚动条能拖过去。
SLIDER_MIN_WIDTH = 180

#: 六个滑块排成两列三行：面板高度压到宿主对话框滚动区的初始高度以内，不滚动就能看全。
GRID_COLUMNS = 2
COLUMN_SPACING = 20
ROW_SPACING = 8

#: 宿主对话框按面板 sizeHint 定宽，再扣掉纵向滚动条；多留这一份余量，面板的最小宽度
#: 才不会超出视口（超出时右侧数值会被视口裁掉，只剩一条约 6 像素高的横向滚动条能拖过去）。
WIDTH_HEADROOM = 32

#: 参数面板底部的固定说明：改动何时生效、什么会被保留。
NOTE_TEXT = (
    "改动立即对下一次入场生效；点「保存为新建默认值」后重启仍保留，"
    "关闭对话框时未保存的改动会丢弃。"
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
    _SliderSpec(
        "exit_duration", "退场时长", "裁剪 / 裁空之后，被去掉的体素散出视野外所用的时长。", 10.0,
        MIN_EXIT_DURATION, MAX_EXIT_DURATION, DEFAULT_EXIT_DURATION,
    ),
)


class SwarmSettingsPanel(QWidget):
    """入场效果的全部参数；由宿主挂进插件管理里本插件的设置对话框。"""

    changed = pyqtSignal()

    def __init__(self, params: SwarmParams, parent=None, *, text=None):
        super().__init__(parent)
        self._text = text or PluginText()
        self.params = params
        self._syncing = True
        self._sliders: Dict[str, Tuple[SyncedSlider, QLabel, _SliderSpec]] = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        layout.addLayout(self._build_switch_row())
        layout.addLayout(self._build_slider_grid())
        layout.addLayout(self._build_exit_switch_row())
        layout.addLayout(self._build_button_row())

        self.lbl_message = QLabel("", self)
        self.lbl_message.setProperty("i18nSkip", True)
        self.lbl_message.setWordWrap(True)
        self.lbl_message.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.lbl_message)

        self.lbl_note = QLabel(NOTE_TEXT, self)
        self.lbl_note.setWordWrap(True)
        self.lbl_note.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 11px;")
        layout.addWidget(self.lbl_note)

        self._syncing = False
        self.refresh_from_state()
        self._text.watch(self._update_message)

    # ------------------------------------------------------------------ 构造
    def _build_slider_grid(self):
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(COLUMN_SPACING)
        grid.setVerticalSpacing(ROW_SPACING)
        for index, spec in enumerate(_SLIDER_SPECS):
            row, column = divmod(index, GRID_COLUMNS)
            grid.addLayout(self._build_slider_row(spec), row, column)
        for column in range(GRID_COLUMNS):
            grid.setColumnStretch(column, 1)
        return grid

    def _build_switch_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.switch_enabled = SyncedSwitch(self)
        self.switch_enabled.setObjectName("swarm_enabled_switch")
        # 开关是自绘控件，轨道圆角半径取高度的一半；按它自己的尺寸提示固定（应用字体下
        # 约 51×32）。写成更小的固定高度会被控件的最小尺寸提示顶回去，渲染成一个圆。
        self.switch_enabled.setFixedSize(self.switch_enabled.sizeHint())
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

    def _build_exit_switch_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.switch_exit = SyncedSwitch(self)
        self.switch_exit.setObjectName("swarm_exit_switch")
        self.switch_exit.setFixedSize(self.switch_exit.sizeHint())
        self.switch_exit.setToolTip(
            "裁剪 / 裁空之后，被去掉的体素以蜂群形式散出视野外；关闭后直接显示结果。"
        )
        self.switch_exit.toggled.connect(self._on_exit_enabled_changed)
        label = QLabel("裁剪 / 裁空退场", self)
        label.setStyleSheet(theme.field_label_qss())
        row.addWidget(self.switch_exit)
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
        slider.setObjectName("swarm_slider_" + spec.name)
        slider.setRange(spec.to_raw(spec.minimum), spec.to_raw(spec.maximum))
        slider.setFixedHeight(32)
        slider.setMinimumWidth(SLIDER_MIN_WIDTH)
        slider.setToolTip(spec.tooltip)
        theme.style_accent_slider(slider)
        slider.valueChanged.connect(lambda _raw, name=spec.name: self._on_slider_changed(name))
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(slider)
        block.addLayout(row)
        self._sliders[spec.name] = (slider, value, spec)
        return block

    def _build_button_row(self):
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.btn_reset = ActionButton(self)
        self.btn_reset.setObjectName("swarm_reset_button")
        self.btn_reset.setFixedHeight(30)
        self.btn_reset.setText("恢复默认")
        self.btn_reset.setToolTip(
            "把时长、粒子数、磁力、旋进、散开范围、尺寸与退场开关、退场时长恢复为默认值。"
        )
        theme.style_push_button(self.btn_reset, "secondary")
        self.btn_reset.clicked.connect(self._on_reset)
        row.addWidget(self.btn_reset)
        row.addStretch()
        return row

    # ------------------------------------------------------------------ 同步
    def set_params(self, params: SwarmParams) -> None:
        """换一份参数对象并刷新控件；不触发 changed 信号。"""
        self.params = params
        self.refresh_from_state()

    def sizeHint(self):
        """宿主按 sizeHint 给对话框定宽；比最小宽度多留一份滚动条余量，避免右侧被裁。"""
        hint = super().sizeHint()
        minimum = self.minimumSizeHint()
        return QSize(max(hint.width(), minimum.width() + WIDTH_HEADROOM), hint.height())

    def refresh_from_state(self) -> None:
        """按当前参数刷新全部控件；不触发 changed。"""
        self._syncing = True
        try:
            params = self.params.clamped()
            blocker = QSignalBlocker(self.switch_enabled)
            self.switch_enabled.setChecked(bool(params.enabled))
            del blocker
            exit_blocker = QSignalBlocker(self.switch_exit)
            self.switch_exit.setChecked(bool(params.exit_enabled))
            del exit_blocker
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
            message = self._text.tr(
                "加载新数据后自动播放：体素粒子从四周汇聚成数据体。"
                "在三维视图里拖动视角会立即跳过动画。"
            )
        else:
            message = self._text.tr("已关闭：加载新数据时直接显示数据体。")
        if self.params.exit_enabled:
            message += " " + self._text.tr("裁剪 / 裁空后被去掉的体素会散出视野外。")
        self.lbl_message.setText(message)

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

    def _on_exit_enabled_changed(self, checked: bool) -> None:
        if self._syncing:
            return
        try:
            self.params.exit_enabled = bool(checked)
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
            self.params.exit_enabled = True
            self.refresh_from_state()
        except Exception:
            return
        self.changed.emit()


__all__ = [
    "COLUMN_SPACING",
    "GRID_COLUMNS",
    "NOTE_TEXT",
    "ROW_SPACING",
    "SLIDER_MIN_WIDTH",
    "SwarmSettingsPanel",
    "WIDTH_HEADROOM",
]
