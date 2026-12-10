# 双端区间条：中点圆点的可编辑坐标浮框

- 日期：2026-12-05
- 状态：已实施，已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）；自动化通过，真实窗口与人工视觉验收未执行

## 目标

区间分离（长度 > 0）时轨道中点下方的圆形拖动手柄，与黑白端点一样拥有可编辑的坐标浮框：光标移到圆点上即显示区间中心位置，可直接输入修改，拖动圆点时浮框跟随手柄的位置与数值。

## 负责范围与接口约定

- `bandscope/ui/axis_interval_bar.py`
  - `CoordinatePopup.present` 支持 `center` 目标：显示 `interval.center`，可编辑范围收窄到 `[minimum + length/2, maximum - length/2]`，标记按主题取反色（与 `_draw_center_handle` 一致），无障碍名称为 `… 中心`；锚点仍在滑条上方并与端点一致。
  - `DualRangeSlider` 新增 `centerCommitted(float)`；按下时确定浮框目标并在整个拖动中保持（圆点 → center；合拢合并手柄与锁定端点 → low）；圆点拖动每次按模型重锚，触边停住时浮框停在手柄处。
  - `AxisIntervalControl` 声明并转发 `centerCommitted`。
- `bandscope/ui/axis_interval_controller.py`
  - `_signal_plan` 按名连接 `centerCommitted`（缺信号的旧控件自动跳过）；`_on_range_center_committed` 走 `_commit_value(set_center)`：按物理坐标精确平移、保持长度、一次落定，不发预览、不套用第四轴拖动停靠。
- `bandscope/ui/momentum_calibration_dialog.py`
  - `CalibrationSliceSlider` 把 `centerCommitted` 接到 `_change_center`，与 `centerPreview` 同一处理；动量与能量定标窗口一并生效。
- `scripts/validation/verify_canvas_axis_slices.py`
  - 端点浮框步骤旁新增中点浮框检查：显示中心坐标、截图、拖动时跟随（拖回起点再松手，区间回到原位）。

## 验收标准

- 悬停圆点显示中心浮框；回车或失焦提交、Esc 撤销；拖动时浮框对准圆点并显示当前中心。
- 合拢锁定（长度 0）与锁定端点拖动仍显示下限浮框；端点浮框的内容、锚点与提交语义不变。
- 定向回归与全量回归通过。

## 验证状态（2026-12-05）

- 定向回归 137 项通过：`tests.ui.test_axis_interval_bar`、`tests.ui.test_axis_interval_controller`、`tests.ui.test_momentum_calibration_dialog`、`tests.ui.test_energy_calibration_dialog`、`tests.integration.test_time_value_box_sync`、`tests.integration.test_axis_interval_pages`、`tests.integration.test_canvas_axis_slices`。
- 全量回归 2687 项通过（`python -m unittest discover -s tests -t . -v`，日志 `.local/logs/center-handle-popup-full-regression.log`）。
- 未执行：真实窗口验收（`scripts/validation/verify_canvas_axis_slices.py` 新增的中点浮框检查）与维护者人工视觉复核（浮框位置、圆点到浮框的鼠标行程与 240 ms 隐藏延时是否够用）。

## 下一步

- 维护者在真实窗口复核浮框观感与手感；若希望贴近圆点放在下方，再扩展 `present` 的向下摆放与屏幕底部夹取。
- 时间轴输入中心目前是精确物理平移（帧数可能 ±1）；若维护者要求保持帧数，改为 `_translate_fourth_axis`。
- 随下一版发布时更新 README 发布说明。
