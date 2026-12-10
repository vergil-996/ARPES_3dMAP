# 视图圆角：二维画布裁剪与三维画布描边浮窗

状态：已实施（2026-12-09），已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 目标

视图画布的四角与单元格的圆角聚焦框对齐：二维画布与快照按圆角裁剪，三维画布是原生窗口、裁不出圆角，改由输入透明的顶层描边浮窗把同一圈描边画在它上面。

## 已确认的决策

- 一套几何：描边外沿 = 单元格画面区的圆角外轮廓（圆角 8），描边 2px 向内，画布可见区域圆角 6。原先描边是圆心 (9,9)、半径 7~9，与单元格自己的圆角框不是一套；渲染面只内缩 2px 时，直角尖角会盖住描边的弧线并戳出外沿约 0.9px。
- 单元格底板、边框与描边改由 `ViewCellBody.paintEvent` 抗锯齿绘制：实测 QSS 的 `border-radius` 在这里画不圆（四角仍是直角底色）。
- 渲染栈底色透明、不带圆角（`display_stack_qss()`）：栈的直角底色会盖住下面描边的弧线；主题切换的三个落点都走这个函数。
- 光栅面自己裁圆角：二维画布 `BandScopeFigureCanvas.set_corner_radius()`（抗锯齿裁剪路径）；快照标签按同一区域裁剪；空白页四角本来透明、滚动区内缩 16px，不用改。
- 原生面（三维画布）不裁剪：渲染面多收 1px（内缩 3），让直角尖角落在描边外沿以内，再由 `ViewFrameOverlay` 把同一圈描边画在它上面。浮窗是 `Qt.Tool | FramelessWindowHint | WindowTransparentForInput | WindowDoesNotAcceptFocus` + `WA_TranslucentBackground`，与悬浮工具条同一套 DWM 合成做法；它跟着渲染面与宿主窗口移动 / 缩放 / 显隐，模态对话框打开时收起。
- 「当前页是不是原生窗口」只看没被显式隐藏的原生子控件；渲染面换页（`currentChanged`）时网格重新布局。

## 负责范围与改动文件

- `bandscope/ui/view_frame_overlay.py`（新增）：描边浮窗。
- `bandscope/ui/view_grid.py`：圆角常量、`surface_inset()` / `_has_native_window()`、单元格自绘、快照标签裁剪、原生渲染面内缩与浮窗管理、换页重排。
- `bandscope/ui/mpl_canvas.py`：`corner_radius` / `set_corner_radius()` 与裁剪（三个定标对话框里的画布保持直角）。
- `bandscope/app/view_surfaces_host.py`：`display_stack_qss()`、创建期给二维画布设圆角。
- `bandscope/app/refactored_app.py`：主题切换改用 `display_stack_qss()`。
- `tests/ui/test_view_grid.py`（`ViewRoundedCornerTests`）、`tests/ui/test_mpl_canvas.py`、`tests/integration/test_display_stack_style.py`（新增）。
- `scripts/validation/verify_view_grid.py`：内缩口径改按渲染面、主题检查改按实际绘制、圆角检查步骤。

同一时段另有会话在改 `view_grid.py`（未聚焦视图按下时的补充处理、多视图放大）。两边改的是文件里不同的区域；`_sync_frames()` 已由对方改成按 `visible_view_ids()` 遍历。

## 验证状态

自动化（合成数据，不依赖 `.local/data/`）：

- `tests/ui/test_view_grid.py` 的 `ViewRoundedCornerTests`：描边外沿对齐单元格圆角框、快照按圆角裁剪、原生渲染面多收 1px 且有浮窗、浮窗标志（输入透明 / 不抢焦点 / 不激活）、浮窗绘制（聚焦是强调色环，非聚焦是画布底色 + 1px 边框）、浮窗跟随渲染面并随之显隐、隐藏着的原生子控件不算、换页触发重新布局。
- `tests/ui/test_mpl_canvas.py`：圆角裁剪（含局部重绘与撤销回直角）。
- `tests/integration/test_display_stack_style.py`：栈样式透明、无圆角。
- 定向 70 项通过（2026-12-09，与另一处正在进行的「多视图放大」改动同处一个工作区时的状态）。
- 全量回归 `python -m unittest discover -s tests -t .`：3099 项、10 项失败（2026-12-09，日志 `.local/logs/full-regression.log`）。10 项失败都来自另一处正在进行的切片定位器改动：关掉本次新增的网格钩子后原样复现；单独跑 `tests.ui.test_axis_interval_bar`、`tests.ui.test_momentum_calibration_dialog`、`tests.exporting.test_orientation_preview` 共 63 项全过；与 `tests.integration.test_slice_locator_pages` 同进程时这 8 项失败，另 2 项是该模块自己的用例。

真实窗口：`scripts/validation/verify_view_grid.py`（默认 `.local/data/WSe2_step.npz`，日志 `.local/logs/verify-view-grid-rounded.log`，屏幕截图 `.local/outputs/view-grid/screen_rounded_corners.png`）——120 项通过、3 项失败。取样与命中测试期间脚本把应用窗口临时置顶，结束后恢复。通过的部分覆盖：六个三维视图都有描边浮窗、浮窗几何等于画面区、带 `WindowTransparentForInput` 与 `WS_EX_TRANSPARENT`、系统层命中测试落在浮窗下面的窗口上（`WindowFromPoint`）、显隐跟随渲染面、聚焦状态跟随；聚焦三维视图四角的屏幕像素是描边（对角线上 (3,3) 为强调色、(1,1) 在描边之外）、直边上是描边；主题切换后单元格底板与渲染栈样式正确。截图里聚焦的三维视图描边四角是圆角，画布没有戳出弧线。3 项失败都是「某个视图的渲染面被隐藏」（活动视图的渲染栈不可见，连带工具条不显示），来自另一处正在进行的「多视图放大」改动（`ViewGrid._hide_cells_outside` 与 `_surfaces` 旧键），不是圆角改动引入。

未执行：

- 全量回归在「多视图放大」改动之后没有重跑（上一轮 3099 项、10 项失败，归属见上）。**2026-12-10 发布前已重跑：3293 项全部通过**，见 [v1.26.0 发布记录](../archive/releases/v1.26.0.md)。
- 150% 独立 DPI 实跑、冻结包验收、维护者人工视觉复核。

## 下一步

1. 等「多视图放大」改动收尾后重跑全量回归与本脚本：渲染面不再被隐藏后应全部通过。
2. 维护者人工复核观感（深浅主题、分数 DPI），再按发布流程走。
