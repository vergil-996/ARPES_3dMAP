# 19 个插件的实施顺序与验收清单

[返回 BandScope 1.x 业务功能与交互恢复计划](full-pluginization-parity.md)

逐项将旧版行为落到当前 15 个随附插件和 4 个官方外部插件。每项给出首批核查场景，实施时还需从旧版所有入口反查，补齐没有现成测试的功能。

随附插件位于 `bandscope/builtin/`，外部插件位于 `plugins/`。以下按功能依赖安排工作，插件实际加载顺序仍由内核管理。旧版链接指向 v1.28.0 测试，现版路径相对 `tests/`，均为拟复用或扩展的检查。

## 一、窗口、数据与交互响应

依赖旧版样例和计时基线。先用一次不透明度拖动贯通控件、页面状态和画布，测出阻塞发生在哪里。再检查窗口其余控件和文件加载，分别修复能复现的问题。

### 1. 主窗口、工具栏与设置（builtin.shell）

**实施内容**　接收工作区的焦点、页面与视图类型，由插件声明可见条件。恢复顶栏分组、图标与提示、左右栏、设置入口、主题和状态提示。只在相关上下文改变时重新组织菜单和工具。

**验收场景**　单视图隐藏放大按钮。两视图切焦点时，只有焦点视图显示工具栏。拖动后缩放窗口，工具栏仍在视图内，双击手柄复位。弹窗前后检查遮挡、恢复位置和未提交的输入。切换主题不重新计算原始数据。

**旧版依据**　[test_canvas_overlay.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_canvas_overlay.py)、[test_3d_background.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_3d_background.py)、[test_view_zoom.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_view_zoom.py)。

**现版测试**　[`builtin/test_shell_slots.py`](../../tests/builtin/test_shell_slots.py)、[`builtin/test_shell_settings.py`](../../tests/builtin/test_shell_settings.py)、[`builtin/test_shell_plugin_catalog.py`](../../tests/builtin/test_shell_plugin_catalog.py)。

### 2. 数据源、页面树和多视图（builtin.workspace）

**实施内容**　以稳定的数据源、页面和视图标识保存各自状态。恢复重命名、搜索、分组、复制、拖放、交换、放大和焦点交接。保留 2.0 的空视图槽及插件自定义页面。

**验收场景**　树中点选未打开的页面替换当前视图，拖入新页增加视图，重复拖入聚焦已有视图。第七个视图被拒绝。关视图保留页面，删分支按旧规则处理子页，搜索隐藏的子页也要计入。切源往返后选区、时间、相机与显示状态互不串用。

**旧版依据**　[test_view_workspace.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_view_workspace.py)、[test_page_management.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_page_management.py)、[test_source_workspaces.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_source_workspaces.py)。

**现版测试**　[`builtin/test_workspace_page_tree.py`](../../tests/builtin/test_workspace_page_tree.py)、[`builtin/test_workspace_view_grid.py`](../../tests/builtin/test_workspace_view_grid.py)、[`builtin/test_workspace_service.py`](../../tests/builtin/test_workspace_service.py)、[`integration/test_v2_vertical_slice.py`](../../tests/integration/test_v2_vertical_slice.py)。

### 3. 文件加载、轴分配与后台计算（builtin.data）

**实施内容**　从真实打开文件入口跟到工作区登记、自动建页和画布首帧。分开测 NPZ 读取、MAT 转换、轴识别、状态通知、计算与绘制。后台处理可独立完成的工作，界面只接收仍有效的结果。恢复信息卡、绘图比例和定标入口。

**验收场景**　用静态三维、带扫描轴四维、非时间扫描和缺轴数据测试。取消、坏文件和应用中途失败保留原工作区。只有主页时重新分配轴更新当前源，已有分析结果时新建独立源。仅调整滑块设置不另建源。切换计算后端检查结果和错误提示。

**旧版依据**　[test_axis_assignment.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_axis_assignment.py)、[test_drawing_ratio_session.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_drawing_ratio_session.py)、[test_axis_assignment_dialog.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_axis_assignment_dialog.py)。

**现版测试**　[`builtin/test_data_ui.py`](../../tests/builtin/test_data_ui.py)、[`builtin/test_data_compute_tasks.py`](../../tests/builtin/test_data_compute_tasks.py)、[`integration/test_v2_data_load_command.py`](../../tests/integration/test_v2_data_load_command.py)。

### 4. 画布、相机与输入路由（builtin.canvas）

**实施内容**　为工作区挂载实际 2D、3D 或自定义画布。区分焦点视图与右键命中视图，传递命中对象和工具状态。恢复视角重置、显示坐标、图像翻转、坐标提示、轴标题和切片定位。核查同一次变化是否重复提交 3D 绘制。

**验收场景**　切源、换页和重建体数据后，相机按视图恢复。反复翻转只改变显示方向，体素、原始坐标和选区不变。图上标题、重命名和隐藏状态正确反映在导出图中。关闭视图后，迟到的绘图请求和叠加层均不污染新视图。

**旧版依据**　[test_camera_persistence.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_camera_persistence.py)、[test_e_axis_flip.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_e_axis_flip.py)、[test_axis_title_integration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_axis_title_integration.py)、[test_refresh_target_gating.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_refresh_target_gating.py)。

**现版测试**　[`builtin/test_canvas_context_menu.py`](../../tests/builtin/test_canvas_context_menu.py)、[`builtin/test_canvas_input_routing.py`](../../tests/builtin/test_canvas_input_routing.py)、[`builtin/test_canvas_3d_axes.py`](../../tests/builtin/test_canvas_3d_axes.py)、[`builtin/test_canvas_render_quality.py`](../../tests/builtin/test_canvas_render_quality.py)。

### 5. 色阶、不透明度、旋转与区间（builtin.display_controls）

**实施内容**　按画布类型和操作对象恢复卡片顺序、折叠、色锁、色带、曲线插值、相机参数、旋转盘和时间控件。区分拖动预览、松手提交和程序回填。让页面保留最终参数，让画布合并同一目标的中间刷新。

**验收场景**　在 3D 页拖动、插入和删除控制点，再切到 2D 页核对不透明度卡片隐藏。测试逆向与非均匀坐标、两端锁定、精细数值输入、窄窗口换行。程序回填不触发循环写入。拖动中有预览，松手只提交一次最终值，旧帧不得盖住新帧。

**旧版依据**　[test_display_style_controls.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_display_style_controls.py)、[test_time_preview.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_time_preview.py)、[test_axis_interval_pages.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_axis_interval_pages.py)、[test_axis_interval_controller.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_axis_interval_controller.py)。

**现版测试**　[`builtin/test_display_controls_opacity_controls.py`](../../tests/builtin/test_display_controls_opacity_controls.py)、[`builtin/test_display_controls_widgets.py`](../../tests/builtin/test_display_controls_widgets.py)、[`builtin/test_display_controls_axis_interval_controller.py`](../../tests/builtin/test_display_controls_axis_interval_controller.py)、[`rendering/test_refresh_pipeline.py`](../../tests/rendering/test_refresh_pipeline.py)。

## 二、定标、切片和分析

依赖数据源、坐标、显示参数与刷新目标已经能够稳定区分。先明确选区、裁剪和切片的输入，再让能谱分析消费这些输入。比较同一组物理坐标上的科学结果和显示结果。

### 6. 动量与能量定标（builtin.calibration）

**实施内容**　从数据信息卡进入轴分配窗口，恢复 Kx / Ky 与能量定标两个入口。由数据服务提交坐标更新，工作区保留源标识与页面树，定标插件负责点选、比例和零点。与改轴、另存新源分开。

**验收场景**　带着当前帧、选区和分析页进入定标。分别校零、两点定标、反向定标和再次应用，只重映射涉及的几何与区间，原始强度不变。无效点、取消和失败不得破坏旧状态。建议将现版派生新源保留为独立操作，验明另存后可读回。

**旧版依据**　[test_momentum_calibration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_momentum_calibration.py)、[test_energy_calibration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_energy_calibration.py)。

**现版测试**　[`builtin/test_calibration_plugin.py`](../../tests/builtin/test_calibration_plugin.py)、[`builtin/test_data_ui.py`](../../tests/builtin/test_data_ui.py)。

### 7. 去噪管线（builtin.denoise）

**实施内容**　通过数据和计算服务应用每个数据源的去噪配置。还原添加、排序、启停、删除、参数编辑和忙碌反馈。同一算法的多个节点各自保存参数，禁用保留配置，清空恢复未处理状态。

**验收场景**　输入数字立即回显，停输 600 毫秒后计算，结束编辑、换序或删除时立即提交。连续修改后再切源、切页或关闭，检查待处理任务取消、旧结果隔离与缓存更新。比较各步数值及下游切片，保留原始数据。

**旧版依据**　[test_denoise_pipeline.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_denoise_pipeline.py)、[test_denoise_parameter_widgets.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_denoise_parameter_widgets.py)。

**现版测试**　[`builtin/test_denoise_pipeline_widget.py`](../../tests/builtin/test_denoise_pipeline_widget.py)、[`builtin/test_denoise_plugin.py`](../../tests/builtin/test_denoise_plugin.py)、[`integration/test_v2_denoise_probes.py`](../../tests/integration/test_v2_denoise_probes.py)。

### 8. 框选、裁剪和置空（builtin.crop_selection）

**实施内容**　由画布提供坐标映射与工具互斥状态。恢复框选次栏中 EDC、切片内强度积分、新增框选范围的顺序和启用条件。各页独立保存草稿。恢复同一浮窗内的裁剪和置空。

**验收场景**　按旧版测试拖动、输入边界、重叠多框、反向非均匀轴和能量轴翻转。右键不误弹范围窗，Esc 分层关闭浮窗和工具。空裁剪不建页，成功退出工具。检查置空掩膜、裁剪边界和导出的采样点一致。

**旧版依据**　[test_canvas_overlay.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_canvas_overlay.py)、[test_crop_controls.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_crop_controls.py)、[test_crop_integration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_crop_integration.py)、[test_erase_regions.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_erase_regions.py)。

**现版测试**　[`builtin/test_crop_selection_tools.py`](../../tests/builtin/test_crop_selection_tools.py)、[`builtin/test_crop_selection_actions.py`](../../tests/builtin/test_crop_selection_actions.py)、[`builtin/test_crop_selection_geometry.py`](../../tests/builtin/test_crop_selection_geometry.py)。

### 9. 轴切片、路径切片和定位器（builtin.slicing）

**实施内容**　读取当前源、法向轴、旋转、裁剪及时间区间。仅在 3D 视图暴露 XY、XZ、YZ，2D 上保留合法的路径切片和返回来源入口。恢复切片区间编辑、定位器、节点与路径参数。

**验收场景**　三方向按实际坐标跨度的 25% 至 75% 初始化区间，核对端点及逐点求和。切片独立保留时间区间，裁剪后仍可返回有效 3D 来源。转动视角不改范围。路径双击改名不加点，切帧保留节点，排除遮罩外样本，导出完整能量范围与路径元数据。

**旧版依据**　[test_canvas_axis_slices.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_canvas_axis_slices.py)、[test_path_slice.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_path_slice.py)、[test_slice_locator_pages.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_slice_locator_pages.py)。

**现版测试**　[`builtin/test_slicing_axis.py`](../../tests/builtin/test_slicing_axis.py)、[`builtin/test_slicing_path.py`](../../tests/builtin/test_slicing_path.py)、[`builtin/test_slicing_path_controls.py`](../../tests/builtin/test_slicing_path_controls.py)、[`builtin/test_canvas_slice_locator.py`](../../tests/builtin/test_canvas_slice_locator.py)。

### 10. 局部增强（builtin.local_enhancement）

**实施内容**　让背景和各区域保存各自的显示状态，恢复选择单个对象、全部联改、区域编辑、颜色锁及色阶复制粘贴。按右键实际命中的区域提供操作。只影响显示，保持分析输入不变。

**验收场景**　建立相交和不相交区域，切片只投影相交部分。逐个和同时调节背景、区域，核对首次精确画面锁定范围及粘贴后的锁状态。切换 1D 结果页不继承区域效果，按相同参数重新计算科学数据得到相同结果。

**旧版依据**　[test_local_enhancement_controls.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_local_enhancement_controls.py)、[test_multi_region_interaction.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_multi_region_interaction.py)。

**现版测试**　[`builtin/test_local_enhancement_gaps.py`](../../tests/builtin/test_local_enhancement_gaps.py)、[`builtin/test_local_enhancement_controls.py`](../../tests/builtin/test_local_enhancement_controls.py)、[`builtin/test_local_enhancement_state.py`](../../tests/builtin/test_local_enhancement_state.py)。

### 11. EDC、积分、态密度和二阶导（builtin.spectral_analysis）

**实施内容**　从框选和切片接收冻结的帧、区域、旋转与轴区间。按页面、切片方向和数据维度筛选「处理分析」。恢复 3D 主页选择 X、Y、E 方向计算二阶导，并对照旧版的曲线比较、对数变换及导出路径。

**验收场景**　多框 EDC 生成对比页，XY 使用全能量范围，XZ 取选定能量与法向范围。切片内积分须有至少两个扫描帧。2D 无有效框不可退回整图，3D 无框取全体、有框取并集，重叠只算一次。用已知曲率验证方向和坐标间距，取消不建页。

**旧版依据**　[test_edc_integration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_edc_integration.py)、[test_selection_slice_dos.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_selection_slice_dos.py)、[test_energy_dos_time_integral.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_energy_dos_time_integral.py)、[test_second_derivative.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_second_derivative.py)、[test_curve_log.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_curve_log.py)。

**现版测试**　[`builtin/test_spectral_analysis_plugin.py`](../../tests/builtin/test_spectral_analysis_plugin.py)、[`builtin/test_spectral_analysis_intervals.py`](../../tests/builtin/test_spectral_analysis_intervals.py)。

## 三、复现、导出、Agent 与更新

出版图导出和复现共用同一时刻的目标页快照，两者联调。Agent 的目标绑定依赖工作区和数据服务。更新与插件管理随外壳验收，可在分析功能完成前独立核查。

### 12. 视图复现与工作区保存（builtin.persistence）

**实施内容**　区分随出版图保存的单图复现文件和 2.0 整工作区保存。前者冻结目标页及必要祖先、处理链、相机、区域、时间、标题、映射和出版草稿，不写入原始数据的本机路径。保留旧格式迁移和缺失插件占位。

**验收场景**　保存后改动当前页面，再选择原数据重开复现文件，检查作为新源恢复且没有夹带无关页面。取消、摘要不符或中途失败须保留现场。缺插件时保留原始载荷、禁止错误导出，恢复插件后复查。空视图槽不进入复现数据。

**旧版依据**　[test_view_recipe.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/core/test_view_recipe.py)、[test_view_recipe_roundtrip.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_view_recipe_roundtrip.py)、[test_recipe_export.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/exporting/test_recipe_export.py)。

**现版测试**　[`builtin/test_persistence.py`](../../tests/builtin/test_persistence.py)、[`builtin/test_export_publication_recipe_export_ui.py`](../../tests/builtin/test_export_publication_recipe_export_ui.py)。

### 13. 出版图、数据与工程导出（builtin.export）

**实施内容**　顶栏「导出」和截图样式入口打开出版图窗口，更新预览时重新冻结目标。悬浮栏「导出结果」按页提供 MAT、NPZ 和适用的 TXT、CSV。核查定标数据体、曲线对比、路径、派生页、Blender 工程与批量输出的专有规则。

**验收场景**　切页后检查预览仍对应正确目标。写出并回读 PNG、PDF、SVG，核对图层、标题、字体、尺寸和坐标。勾选默认复现文件时，图片与复现文件要一同成功或一同回滚。数据另验强度、维度、单位、轴序及区域信息。AI 转换和 Blender 实际打开需对应软件验证。

**旧版依据**　[test_publication_output_options_ui.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/exporting/test_publication_output_options_ui.py)、[test_export_payloads.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_export_payloads.py)、[test_tabular_export.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_tabular_export.py)、[test_blender_batch.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/integration/test_blender_batch.py)。

**现版测试**　[`builtin/test_export.py`](../../tests/builtin/test_export.py)、[`builtin/test_export_publication_plugin.py`](../../tests/builtin/test_export_publication_plugin.py)、[`builtin/test_export_publication_output_options_ui.py`](../../tests/builtin/test_export_publication_output_options_ui.py)、[`builtin/test_export_blender_export.py`](../../tests/builtin/test_export_blender_export.py)。

### 14. Agent 对话与插件制作（builtin.agent）

**实施内容**　按旧版还原窗口分区、会话搜索与右键菜单、滚动位置、输入和快捷键、消息卡片、工具详情、暂停与恢复。保留处理分析和插件制作模式，以及新增的并行会话、未读提示、绑定目标、冲突处理和中断恢复。

**验收场景**　同一会话运行时锁定工作模式，暂停后按旧规则切换。A 在图甲运行，B 打开图乙并输入，验证 A 持续推进、结果留在图甲且不抢焦点。并发修改同一对象时正确提示。用模拟回复覆盖流式中断、续写、权限确认、自测和回滚，再单列真实模型验证。

**窗口比对**　在仓库根运行 [`python scripts/validation/compare_agent_dialog_v128.py`](../../scripts/validation/compare_agent_dialog_v128.py)。脚本从本机 Git 提取 `v1.28.0`，分别用隔离进程在同一台机器渲染两版完整 Qt 窗口。浅色和深色各 30 个场景，覆盖会话历史与搜索、工作模式与数据源菜单、输入区、运行与暂停、恢复、最近作品与绑定、工具调用、窄窗、导出预览和七类任务卡。逐像素对照的结果写入 `.local/outputs/agent-dialog-v128/results.json`，尺寸不同记为 -1，颜色不同记差异像素数。每项要求为 0。

**比对范围**　使用相同的合成会话、离线服务、授权选项与窗口大小。为使导出大小可比，两版预览使用相同的 v1.28.0 工具目录。实际导出保留各自工具目录。新配置的默认授权沿用 2.0「每次询问」，旧版默认「自动授权」。另验运行中右键齿轮的并行会话与导出入口、取消选择数据源后停止读取该来源、安装取消和更新安装、结束试用及重开会话。真实模型与安装包另行验收。

**旧版依据**　[test_agent_dialog_binding.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_agent_dialog_binding.py)、[test_agent_dialog_sessions.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/ui/test_agent_dialog_sessions.py)。

**现版测试**　[`builtin/test_agent_window_phase5.py`](../../tests/builtin/test_agent_window_phase5.py)、[`builtin/test_agent_cards.py`](../../tests/builtin/test_agent_cards.py)、[`builtin/test_agent_parity.py`](../../tests/builtin/test_agent_parity.py)、[`builtin/test_agent_parity2.py`](../../tests/builtin/test_agent_parity2.py)、[`builtin/test_agent_plugin.py`](../../tests/builtin/test_agent_plugin.py)、[`builtin/test_agent_stream_recovery.py`](../../tests/builtin/test_agent_stream_recovery.py)。

### 15. 更新设置与官方插件目录（builtin.updates）

**实施内容**　通过设置页和外壳恢复更新源、账号设置、主动检查、自动通知和插件目录同步。核查现版新增的版本兼容提示和升级影响评估。用隔离设置、模拟时钟与模拟服务验证，不触发真实升级或发布。

**验收场景**　切换来源同时刷新对应目录，密码不回显，取消保留已保存值。手动检查先保存、窗口保留、忙时防重复。对照旧版 12 小时周期、失败提醒及三天免打扰，免打扰期间仍检查，手动失败仍提示。版本提醒与网络失败分别验收。

**旧版依据**　[test_update_sources.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/updates/test_update_sources.py)、[test_update_settings_dialog.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/updates/test_update_settings_dialog.py)、[test_update_auto_check.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/updates/test_update_auto_check.py)。

**现版测试**　[`builtin/test_updates_settings_flows.py`](../../tests/builtin/test_updates_settings_flows.py)、[`builtin/test_updates_controller.py`](../../tests/builtin/test_updates_controller.py)、[`builtin/test_updates_service.py`](../../tests/builtin/test_updates_service.py)、[`builtin/test_updates_catalog.py`](../../tests/builtin/test_updates_catalog.py)。

## 四、官方外部插件

在对应宿主流程可用后，分别检查单独启用和共同启用。使用各插件自己的版本和公开接口。对照 1.x 功能时，两边使用各自兼容的包，避免将旧包直接装入 2.0。

### 16. 平带不透明度（flat_band_opacity）

**实施内容**　依赖 3D 画布、显示钩子和右栏卡片。恢复有效中心自动启用、按光标位滚轮微调、参数保留和重叠增强规则。

**验收场景**　仅在 3D 显示卡片。连续滚轮和切页后，关闭再开启仍保留参数。重叠区域按最大增强处理，原强度和数据导出不变。比较有无插件时的拖动时延及重复绘制。

**旧版依据**　[test_flat_band_panel.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/flat_band_opacity/test_flat_band_panel.py)、[test_flat_band_effect.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/flat_band_opacity/test_flat_band_effect.py)。

**现版测试**　[`plugins/flat_band_opacity/test_flat_band_plugin2.py`](../../tests/plugins/flat_band_opacity/test_flat_band_plugin2.py)、[`plugins/flat_band_opacity/test_flat_band_effect.py`](../../tests/plugins/flat_band_opacity/test_flat_band_effect.py)。

### 17. 二维积分示例（integral_demo）

**实施内容**　依赖已完成的 2D 快照、后台计算服务和工作区。在合适的二维页面按 X 或 Y 方向分块求和，保留另一轴的坐标及单位。

**验收场景**　运行期间防重复、允许取消且界面可继续输入。核对手算结果，成功在原页下建立曲线且不抢焦点。取消、切换或删除来源后，过期结果不得落到其他页面。

**旧版依据**　[test_integral_demo.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/integral_demo/test_integral_demo.py)。

**现版测试**　[`plugins/integral_demo/test_integral_demo.py`](../../tests/plugins/integral_demo/test_integral_demo.py)、[`plugins/test_official_plugins_integration.py`](../../tests/plugins/test_official_plugins_integration.py)。

### 18. EDC 瀑布图（edc_waterfall）

**实施内容**　依赖合法二维切片、处理分析子菜单、设置、页型和导出接口。沿 X 或 Y 积分的切片及适用矩形裁剪页可创建瀑布图，按创建时冻结的来源进入派生页。

**验收场景**　对照 XY、XZ、YZ、矩形裁剪和无关页的菜单顺序与显隐。动量坐标最近邻取样含两端，按物理坐标升序、逐曲线归一化。分开测试「新建默认值」与「应用当前页」、自动与手动步长、密集绘制和结果回读。

**旧版依据**　[test_edc_waterfall.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/edc_waterfall/test_edc_waterfall.py)、[test_settings_panel.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/edc_waterfall/test_settings_panel.py)。

**现版测试**　[`plugins/edc_waterfall/test_waterfall_page.py`](../../tests/plugins/edc_waterfall/test_waterfall_page.py)、[`plugins/edc_waterfall/test_settings_panel.py`](../../tests/plugins/edc_waterfall/test_settings_panel.py)。

### 19. 体素入场和跨视图过渡（voxel_swarm_intro）

**实施内容**　依赖画布的体数据加载、过渡和迁移事件。核对入场逐步点亮、裁剪或置空时散出、切回吸回、平铺视图间的方向和源区恢复。

**验收场景**　合成数据核对轨迹、权重和透明度。原生 3D 窗口检查粒子不穿过视图间隙、动画中控件仍然跟手。快速切源、关视图、停用或热重载后，定时器和叠加层清理干净。

**旧版依据**　[test_entry.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/voxel_swarm_intro/test_entry.py)、[test_transition.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/voxel_swarm_intro/test_transition.py)、[test_migration.py](https://github.com/vergil-996/ARPES_3dMAP/blob/v1.28.0/tests/plugins/voxel_swarm_intro/test_migration.py)。

**现版测试**　[`plugins/voxel_swarm_intro/test_swarm.py`](../../tests/plugins/voxel_swarm_intro/test_swarm.py)、[`plugins/voxel_swarm_intro/test_migration.py`](../../tests/plugins/voxel_swarm_intro/test_migration.py)、[`builtin/test_canvas_volume_intro.py`](../../tests/builtin/test_canvas_volume_intro.py)、[`integration/test_v2_volume_events.py`](../../tests/integration/test_v2_volume_events.py)。
