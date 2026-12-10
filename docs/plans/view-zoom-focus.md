# 专注画布改为多视图放大：单一视图收起、放大当前视图为唯一视图

状态：已实施（2026-12-09），已随 v1.26.0 发布 GitHub 与 MatElab（2026-12-10）。

## 目标

「专注画布」不再隐藏分析与页面侧栏，改为多视图下的放大开关：

- 单一视图下整颗按钮（连同分隔线）收起：没有可放大 / 可恢复的对象。
- 多视图下点击把当前视图放大为唯一视图，再点一次回到多视图。
- 放大模式下点左侧标签，当前视图改为该标签对应的视图；放大前的多视图里已有该标签的视图时，点恢复后聚焦视图自动是它。

## 已确认的决策

- 放大只是显示状态：视图记录、顺序与渲染面的父子关系都不动。渲染面只隐藏、不销毁、不换父控件——换父控件会让 VTK 的原生窗口重建。
- 放大的对象是「当前活动视图」：活动视图换了（点标签、开结果页、关视图）放大画面跟着换。
- 标签切换沿用 `ResultWorkspace._sync_view_binding` 的既有语义：已有视图→聚焦它；没有视图→重绑当前视图。同一页面仍然只会有一个视图，放大前的多视图布局不会被改写。
- 视图不足两个时不能放大；关视图 / 删页 / 换源把视图降到 1 个时自动退出放大并收起按钮。
- 放大是全局开关，但工具条每视图一份：所有工具条同步勾选与可用性，视图聚焦恢复后按全局状态重写（不沿用该视图失焦时记下的勾选）。
- 收起渲染面时按「有没有被可见视图引用」判断，不只看键：旧键万一还指着活动视图那一套，按键隐藏会把正在显示的画布一起藏掉。
- 分析面板与页面树保持可见：放大时仍要靠左侧标签换视图。
- 换源 / 换主题后的全量重渲染（`refresh_all_views`）在放大时照常逐个激活视图：放大画面会跟着轮换一遍，结束后回到原活动视图。本次没有改它。

## 负责范围与改动文件

- `bandscope/ui/view_grid.py`：`can_zoom` / `is_zoomed` / `set_zoomed` / `visible_view_ids`；`_relayout` 只摆可见视图并收起其余的标题条、单元格、预览与渲染面，恢复时重新显示；`_sync_frames` 只给可见视图摆描边浮窗；`_hide_cells_outside` 按引用判断渲染面。
- `bandscope/ui/canvas_overlay.py`：提示改为「放大当前视图为唯一视图 / 恢复多视图」；新增 `set_focus_available`（按钮与分隔线一起收起）；初始提示按未放大写一次。
- `bandscope/app/refactored_app.py`：`_set_canvas_focus_mode` 不再隐藏 `right_panel` / `page_tree`，改为 `_set_view_zoom`；新增 `_view_zoom_grid` / `_view_count` / `_sync_view_zoom_tools`；`_on_view_focused` 末尾按全局状态同步。
- `bandscope/app/view_integration.py`：视图开 / 关 / 换序时调用宿主 `_sync_view_zoom_tools`。
- 自动化：`tests/ui/test_view_grid.py` 新增 `ViewGridZoomTests`（7 项）；`tests/ui/test_canvas_overlay.py` 新增 2 项；新增 `tests/integration/test_view_zoom.py`（8 项，走真实窗口与真实页面树信号）。
- 验收脚本：`scripts/validation/verify_view_grid.py` 新增「专注画布放大」步骤（23 项检查）；`smoke_test.py`、`verify_fluent_icon_windows.py`、`verify_slice_locator.py`、`verify_canvas_rotation_dial.py`、`verify_fluent_icon_dpi.py` 按新语义更新。

## 验证状态

自动化（合成数据，不依赖 `.local/data/`）：

- 定向：网格、工具条、页面树、视图（工作区 / 控制器 / 隔离 / 渲染面宿主）、页面管理、数据源工作区、三维背景与切片定位器共 361 项通过（2026-12-09）。
- 新增用例：网格 7 项（只摆活动视图与恢复、跟随活动视图、不足两个不能放大并在关视图时退出、放大时不拦截被收起视图的按下、原生渲染面的描边浮窗随放大收起、旧键不藏活动视图的渲染面、挂接到另一个视图时清掉旧键）；工具条 2 项（提示改为放大 / 恢复多视图、单一视图收起按钮与分隔线）；集成 8 项（单一视图收起且侧栏可见、放大只留活动视图且再点恢复、放大时点已有视图的标签后恢复聚焦它、放大时点没有视图的标签则重绑当前视图、放大时点分组副本标签同路、关到只剩一个视图或换源丢视图时退出放大并收起按钮、关掉最后一个视图再打开后渲染面保持可见）。
- 全量回归 `python -m unittest discover -s tests -t . -v`：3136 项，8 项失败、5 项跳过（2026-12-09，日志 `.local/logs/view-zoom-full-regression-final.txt`）；此前一次结果相同。本次改动涉及的模块没有失败。
- 8 项失败的归因（已证实与本次改动无关）：
  - 失败项：方向预览 1、区间条 2、动量标定 5；这三个模块单独运行 63 项全过。
  - 在未改动的 HEAD 导出副本（`git archive HEAD`）上全量回归：3074 项、同样这 8 项失败、5 项跳过（日志 `.local/logs/head-baseline-full-regression.txt`）。
  - 顺序实验：HEAD 上 `tests.ui.test_canvas_overlay` 后接 `tests.ui.test_momentum_calibration_dialog` 同样 5 项失败；用既有的工具条用例作前置也失败，用区间条模块作前置则通过。
  - 其他记录：`docs/plans/view-rounded-corners.md` 记有这 8 项与 `tests.integration.test_slice_locator_pages` 同进程时复现；`docs/plans/live-slice-rotation-interactions.md` 在 2026-11-27 已记过同类失败（Qt 全局状态／测试顺序隔离）。按模块分段的全量回归不受影响。

真实窗口（默认 `.local/data/WSe2_step.npz`）：

- `scripts/validation/verify_view_grid.py`：全部通过（日志 `.local/logs/verify-view-grid-zoom-2.log`）。新增的「专注画布放大」步骤 23 项：多视图下按钮可见；点击后只摆活动视图且占满网格；其余渲染面收起；右侧分析栏与页面树保持可见；每套工具条同步；放大时**真实点击**页面树标签切到该标签已有的视图且放大前的绑定不变；再点一次恢复原布局并聚焦该标签视图；关到只剩一个视图时按钮收起且渲染面可见。
- 整屏截图（能同时拍到原生画布与顶层工具条）：`.local/outputs/view-grid/screen_focus_zoom.png`、`screen_focus_zoom_restored.png`、`screen_single_view.png`。
- 其余按新语义更新过的脚本均已实跑通过：`verify_slice_locator.py` 34 项（它走到该步骤时是多视图，脚本按实际视图数分支）、`verify_fluent_icon_windows.py`（报告 `status: PASS`）、`verify_canvas_rotation_dial.py` 41 项、`smoke_test.py`（`[smoke] PASS`）。
- 圆角会话记录的「活动视图的渲染面被隐藏」3 项已不再出现。根因是 `ViewGrid._surfaces` 里的旧键（视图全关掉再打开时留下），`attach_surface` 挂接时清掉旧键的修复由另一会话完成；本次另在 `_hide_cells_outside` 里按引用判断并补了回归用例。

未执行：`verify_fluent_icon_dpi.py` 只改了图标清单里的一个标签文字（「恢复侧栏」→「恢复多视图」），没有重跑；维护者人工复核（放大后的画面观感、切换时的渲染等待）。

## 下一步

1. 维护者人工复核：放大 / 恢复的观感、放大时点标签换视图、单一视图下按钮收起。
