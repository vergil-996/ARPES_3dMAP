# BandScope 2.0 全量模块与功能核销矩阵

2026-12-15 · 架构规范（全量核销基准） · [总计划](full-pluginization.md) · [契约规范](full-pluginization-contracts.md) · [多 Agent 任务书](full-pluginization-workstreams.md)

> **核销规则**：本矩阵覆盖当前仓库（基线 `6433d5512ca6` + 未提交并行会话改动）下的**全部源码模块、3 个根目录兼容入口、4 个官方外部插件、打包/CI 配置与 32 项产品能力**。
> Wave 5 结束时，矩阵中**每一行**都必须完成去向核销（已迁入目标插件 / 留在纯库且通过零副作用静态检查 / 已按 2.0 退役清单删除）；任何一项未核销均不得宣告全面插件化完成。

---

## 1. 十五个产品随附插件（`bandscope/builtin/<id>/`）总表

所有随附插件在 `bandscope/builtin/product_manifest.json` 中统一声明，打包进 CPU 与 NVIDIA 基础安装包（离线可用），并与外部插件使用**完全相同的 `PluginManifestV2` 与 `BandScopePlugin` 接口**。

| # | 随附插件 ID | 定位 | 提供的核心服务 / 扩展点 | 迁入/接管的既有源码来源 | 唯一责任角色 |
|---|---|---|---|---|---|
| 1 | `builtin.shell` | 基础服务（必需·可替换） | `core.shell`（主窗口、顶栏/侧栏/底栏/菜单/状态栏槽位宿主、快捷键、主题、设置窗口、核心服务提供者管理器、插件管理界面） | `app/refactored_app.py`（窗口外壳/顶栏/状态栏/快捷键/主题）、`ui/settings_dialog.py`、`ui/day_night_switch.py`、`ui/toast.py`、`extensions/plugin_dialog.py`、`extensions/plugin_settings_dialog.py` | `R2-Shell` |
| 2 | `builtin.workspace` | 基础服务（必需·可替换） | `core.workspace`（多数据源会话、页面树、6 格视图网格、**Level 1 空视图槽**、**Level 2 自定义页宿主**、页面复制、缩放聚焦、拖拽重排与分组） | `app/source_workspace.py`、`app/view_integration.py`、`ui/result_workspace.py`、`ui/view_grid.py`、`ui/page_tree.py`、`ui/source_switcher.py`、`ui/view_mime.py`、`ui/blank_control_page.py`、`core/source_session.py` | `R3-Workspace` |
| 3 | `builtin.data` | 基础服务（必需·可替换） | `core.data` + `core.compute`（NPZ/MAT 加载、只读视图/原始体抓取、显式当前显示帧与原始帧区分、轴分配对话框与源级轴重设事务、绘制比例对话框、CPU/CUDA 计算调度与资源估算） | `app/volume_source.py`、`app/volume_results.py`、`ui/axis_assignment_dialog.py`、`ui/drawing_ratio_dialog.py`、`ui/file_dialogs.py`、`processing/compute_backends.py`、`core/analyzer_core.py`（加载编排） | `R4-DataCompute` |
| 4 | `builtin.canvas` | 基础服务（必需·可替换） | `core.canvas`（每视图 1D/2D/3D/CustomWidget 渲染面、**统一 2D/3D 输入路由与相机仲裁**、**声明式 2D/3D 叠加层与粒子/不透明度钩子引擎**、圆角/高 DPI 浮窗、悬浮工具条宿主、坐标提示、轴标题编辑、2D 切片迷你体定位器、离屏 3D 测试面） | `app/view_surfaces.py`、`app/view_surfaces_host.py`、`app/slice_locator_integration.py`、`ui/canvas_overlay.py`、`ui/floating_layer.py`、`ui/view_frame_overlay.py`、`ui/plot_coordinate_tooltip.py`、`ui/axis_title_controller.py`、`ui/slice_locator.py`、`rendering/refresh_pipeline.py`（调度接入） | `R5-Canvas` |
| 5 | `builtin.updates` | 基础服务（可选·可替换） | `core.updates`（GitHub / MatElab 更新源、官方插件目录同步与验签、更新设置页与提示） | `updates/update_service.py`、`updates/update_controller.py`、`updates/update_settings_dialog.py`、`updates/sources.py`、`updates/matelab_source.py`、`updates/net.py`、`extensions/catalog.py`、`extensions/upgrade.py` | `R2-Shell` |
| 6 | `builtin.display_controls` | 内置功能插件 | 贡献右侧卡片 `anchor:card.camera`、`anchor:card.levels`、`anchor:card.opacity`；画布底栏 `anchor:bottom.axis_interval`、`anchor:bottom.timeline`；悬浮工具条 `anchor:tool.rotation`；主页 `builtin:home` 页面类型 | `ui/page_render_control.py`（拆分为独立卡片贡献）、`ui/camera_view_controls.py`、`ui/levels_controls.py`、`ui/colormap_selector.py`、`ui/opacity_controls.py`、`ui/opacity_interpolation_switch.py`、`ui/rotation_dial.py`、`ui/axis_interval_bar.py`、`ui/axis_interval_controller.py`、`ui/timeline_bar.py`、`app/time_interval_integration.py` | `R6A-DisplayDenoise` |
| 7 | `builtin.denoise` | 内置功能插件 | 贡献右侧卡片 `anchor:card.denoise`（支持外部插件锚定 `before`/`after`/`inside_footer`）；共享源级去噪管线执行、缓存与 Agent 工具 | `ui/denoise_pipeline.py`、`ui/denoise_control_utils.py`、`app/refactored_app.py`（去噪作业与控件同步逻辑）；复用 `processing/denoise_config.py`、`processing/denoise_engines.py` | `R6A-DisplayDenoise` |
| 8 | `builtin.crop_selection` | 内置功能插件 | 经 `ICanvasService` 注册 2D/3D **裁剪/置空工具**与**多选区框选工具**（`anchor:tool.crop`、`anchor:tool.selection`），贡献右键选区菜单与 Agent 工具 | `app/crop_integration.py`、`ui/crop_controls.py`、`ui/selection_box_controls.py`、`ui/interactive_crop_box.py`；复用 `core/crop_model.py`、`core/page_selections.py`、`core/rotation_geometry.py` | `R6B-CropSelection` |
| 9 | `builtin.local_enhancement` | 内置功能插件 | 经 `ICanvasService` 注册 2D/3D **局部增强区域拖动与缩放工具**，贡献 `anchor:card.display_target`、右键增强菜单与 Agent 工具 | `app/enhancement_integration.py`、`ui/enhancement_controls.py`；复用 `core/local_enhancement.py`、`processing/local_enhancement.py`、`rendering/local_enhancement.py` | `R6C-EnhancementSlicing` |
| 10 | `builtin.slicing` | 内置功能插件 | 经 `ICanvasService` 注册 **2D 折线路径切片工具**（`anchor:tool.path_slice`、`anchor:bottom.path_strip`）与 **XY/XZ/YZ 单向及三向切片命令**（`anchor:tool.slice_xy/xz/yz`）；注册 `builtin:axis_integral`、`builtin:axis_integral_crop`、`builtin:path_slice` 页型与 Agent 工具 | `app/path_slice_integration.py`、`app/axis_slice_operations.py`、`ui/path_slice_controls.py`、`app/refactored_app.py`（轴切片构造逻辑）；复用 `core/path_slice.py`、`processing/path_slice.py`、`rendering/path_slice.py` | `R6C-EnhancementSlicing` |
| 11 | `builtin.spectral_analysis` | 内置功能插件 | 注册 `builtin:edc_curve`、`builtin:slice_dos`、`builtin:energy_dos`、`builtin:second_derivative`、`builtin:curve_comparison_1d`、`builtin:log_curve`、`builtin:generic_curve`、`builtin:generic_curves`、`builtin:generic_map2d` 页型；贡献 `anchor:tool.edc`、`anchor:tool.slice_dos`、`anchor:ctx.analysis_submenu`、`anchor:ctx.curve_ops` 与 Agent 工具 | `app/edc_integration.py`、`app/analysis_operations.py`、`app/plugin_results.py`、`app/plugin_result_pages.py`、`app/refactored_app.py`（EDC/DOS/二阶导/曲线剪贴板与对数逻辑）；复用 `processing/edc.py`、`processing/edc_operation.py`、`core/result_1d.py` | `R7-SpectralCalib` |
| 12 | `builtin.calibration` | 内置功能插件 | 贡献动量（Kx/Ky + K0）与能量（E1/E2 + E0）两点定标入口、对话框、同源 core 替换与几何重映射、定标后 NPZ/MAT 导出 | `ui/momentum_calibration_dialog.py`、`ui/energy_calibration_dialog.py`、`app/source_workspace.py`（定标事务接入）；复用 `processing/momentum_calibration.py`、`processing/energy_calibration.py`、`exporting/calibrated_source.py` | `R7-SpectralCalib` |
| 13 | `builtin.persistence` | 基础服务（必需·可替换） | `core.persistence`（View Recipe Schema 8 存取、Schema 1–7 确定性迁移、`MissingPluginPlaceholderView` 无损占位页、右键配方菜单 `anchor:ctx.recipe`） | `app/view_recipe_integration.py`、`core/view_recipe.py`（升级 Schema 8）、`exporting/recipe_export.py` | `R8-PersistenceExport` |
| 14 | `builtin.export` | 基础服务（必需·可替换） | `core.export`（表格导出、出版图与曲线样式对话框、无弹窗定向 1D/2D 导出、Blender 多页/批量/工程导出与回读、顶栏 `anchor:tb.export` 与 `anchor:tb.blender`） | `app/result_export_operations.py`、`app/blender_recipe_integration.py`、`exporting/publication_dialog.py`、`exporting/curve_style_editor.py`、`exporting/blender_panel.py`、`exporting/blender_project_dialog.py`、`exporting/blender_export.py`、`exporting/blender_jobs.py`、`exporting/blender_batch.py`；复用其余纯导出模块 | `R8-PersistenceExport` |
| 15 | `builtin.agent` | 基础服务（可选·可替换） | `core.agent`（并行多会话、目标绑定、冲突协调、动态工具目录、受限一次性计算、插件制作模式与离屏 GUI/交互自测入口、本地 MCP 桥接、顶栏 `anchor:tb.agent`、状态栏悬浮灯珠 `anchor:status.agent_pet`、设置页 `anchor:settings.agent`） | `agent/*`（除迁入内核的 `policy.py`）、`app/agent_*.py`、`app/mcp_bridge.py`、`rendering/agent_plot.py`、`ui/agent_*.py`、`extensions/api_reference.py`（改为契约实时自省生成器） | `R9-AgentMaker` |

---

## 2. 仓库全量文件去向核销表（无遗漏）

### 2.1 根目录与入口

| 既有路径 | 2.0 归属与处置 | 说明 |
|---|---|---|
| `start.py` | **保留（微内核引导入口）** | 保持 `--agent-mcp` 在 GUI 加载前分流；其余路径调用 `bandscope.kernel.bootstrap.main()`。 |
| `plugin_api.py` | **2.0.0 退役删除（Wave 5）** | 旧 API 1–7 兼容导入，2.0 干净切换不再保留。 |
| `theme.py` | **2.0.0 退役删除（Wave 5）** | 同上；新代码统一使用 `bandscope.contracts.ui` / `bandscope.ui.theme`。 |
| `ui_controls.py` | **2.0.0 退役删除（Wave 5）** | 同上；新代码统一使用 `bandscope.contracts.ui` / `bandscope.ui.ui_controls`。 |

### 2.2 `bandscope/` 全部子包逐模块映射

| 既有包 | 模块清单 | 2.0 归属分类 | 处置要求 |
|---|---|---|---|
| `bandscope/` 顶层 | `__init__.py`、`app_metadata.py` | **常驻微内核共享元信息** | `APP_VERSION` 在 Wave 5 升至 `"2.0.0"`；`__init__.py` 保持轻量零 Qt 导入。 |
| `bandscope/app/` | `qt_bootstrap.py`、`startup.py` | **迁入 `bandscope/kernel/bootstrap.py`** | 保留严格顺序：DPI → Qt 插件路径 → `QApplication` → 内核启动；`startup.py` 保留薄转发入口避免外部脚本断链。 |
| `bandscope/app/` | `refactored_app.py`（10,979 行） | **彻底拆解并删除（Wave 5）** | 全部职责拆入 `builtin.shell`、`builtin.workspace`、`builtin.canvas`、`builtin.display_controls`、`builtin.denoise`、`builtin.crop_selection`、`builtin.local_enhancement`、`builtin.slicing`、`builtin.spectral_analysis`、`builtin.persistence`、`builtin.export`。**Wave 5 结束后文件必须不存在。** |
| `bandscope/app/` | `source_workspace.py`、`view_integration.py` | **迁入 `builtin.workspace`** | 成为 `IWorkspaceService` 随附实现内部模块。 |
| `bandscope/app/` | `volume_source.py`、`volume_results.py` | **迁入 `builtin.data`** | 成为 `IDataService` 随附实现内部模块。 |
| `bandscope/app/` | `view_surfaces.py`、`view_surfaces_host.py`、`slice_locator_integration.py` | **迁入 `builtin.canvas`** | 重构为支持 `PageTypeProvider`、`CanvasToolProvider` 与 `IOverlayLayer` 的随附画布实现。 |
| `bandscope/app/` | `time_interval_integration.py` | **迁入 `builtin.display_controls`** | 经 `IWorkspaceService` + `IDataService` 运作。 |
| `bandscope/app/` | `crop_integration.py` | **迁入 `builtin.crop_selection`** | 必须改为只走 `ICanvasService` 2D/3D 公共工具与叠加层接口。 |
| `bandscope/app/` | `enhancement_integration.py` | **迁入 `builtin.local_enhancement`** | 必须改为只走 `ICanvasService` 2D/3D 公共工具与叠加层接口。 |
| `bandscope/app/` | `path_slice_integration.py`、`axis_slice_operations.py` | **迁入 `builtin.slicing`** | 2D 路径落点/预览与单向/三向切片均走公开契约。 |
| `bandscope/app/` | `edc_integration.py`、`analysis_operations.py`、`plugin_results.py`、`plugin_result_pages.py` | **迁入 `builtin.spectral_analysis`** | `plugin_results.py` / `plugin_result_pages.py` 通用化为 `builtin:generic_curve`、`builtin:generic_curves`、`builtin:generic_map2d` 公共页型。 |
| `bandscope/app/` | `view_recipe_integration.py` | **迁入 `builtin.persistence`** | 对接 `IPersistenceService` 与缺失插件占位页。 |
| `bandscope/app/` | `result_export_operations.py`、`blender_recipe_integration.py` | **迁入 `builtin.export`** | 经 `IExportService` 暴露给 UI、插件与 Agent。 |
| `bandscope/app/` | `agent_analysis.py`、`agent_conflicts.py`、`agent_controls.py`、`agent_jobs.py`、`agent_memory.py`、`agent_oneshot.py`、`agent_operations.py`、`agent_projects.py`、`agent_session_host.py`、`agent_target.py`、`agent_task_controller.py`、`agent_volume.py`、`agent_widgets.py`、`agent_worker.py`、`agent_workspace.py`、`mcp_bridge.py` | **迁入 `builtin.agent`** | 移除对 `refactored_app` 私有字段的反射与直接访问；全部通过 `core.workspace` / `core.data` / `core.canvas` / `core.export` / `core.shell` / `ext.agent_tools` 操作。 |
| `bandscope/extensions/` | `api.py`（旧 V1–V7）、`plugin_host.py`、`analysis_host.py`、`derived_host.py`、`volume_intro.py`、`sandbox.py` | **2.0.0 退役删除（Wave 5）** | 由 `bandscope/contracts/` + `bandscope/kernel/lifecycle.py` + `builtin.canvas` 叠加层引擎完整取代。 |
| `bandscope/extensions/` | `compat.py`、`plugin_manager.py`、`plugin_store.py`、`projects.py`、`packaging.py`、`trial.py`、`trust.py` | **重构迁入 `bandscope/kernel/`** | 升级为 Manifest v2、DAG 依赖、核心提供者替换与崩溃回退、离屏自测与 2.0 确定性打包。 |
| `bandscope/extensions/` | `ui.py` | **重构迁入 `bandscope/contracts/ui.py`** | 保留公共主题与基础控件导出供所有插件复用。 |
| `bandscope/extensions/` | `plugin_dialog.py`、`plugin_settings_dialog.py` | **迁入 `builtin.shell`** | 新增「核心服务提供者」管理页签与回退状态展示。 |
| `bandscope/extensions/` | `catalog.py`、`upgrade.py` | **迁入 `builtin.updates`** | 随官方目录与更新源插件统一管理。 |
| `bandscope/extensions/` | `api_reference.py` | **重构迁入 `builtin.agent`** | 从静态手写大文本升级为基于 `bandscope/contracts/` 与实时扩展点注册表自动生成离线参考。 |
| `bandscope/agent/` | `policy.py` | **迁入 `bandscope/kernel/policy.py`** | 授权裁决成为内核级统一守门员，供 Agent、MCP、Trial 与设置页共用。 |
| `bandscope/agent/` | 其余 16 个模块（`credentials`、`deepseek`、`export`、`grants`、`intent`、`mcp`、`prompts`、`recovery`、`runs`、`sandbox`、`sessions`、`skills`、`task_state`、`tasks`、`tools`、`worker_output`） | **迁入 `builtin.agent`** | 保持零 Qt 约束；`tools.py` 改造为合并 `ext.agent_tools` 动态注册表。 |
| `bandscope/core/` | `analyzer_core`、`axis_assignment`、`axis_interval`、`axis_mapping`、`axis_units`、`blender_recipe`、`crop_model`、`data_scope`、`data_trans`、`display_style`、`drawing_ratio`、`local_enhancement`、`opacity_curve`、`page_selections`、`path_slice`、`result_1d`、`rotation_geometry` | **保留为共享纯库** | 保持零 Qt/VTK、零全局副作用，供所有随附与外部插件复用。 |
| `bandscope/core/` | `source_session.py` | **迁入 `builtin.workspace`（或其底层纯数据留在 `core/`）** | 解除对硬编码 `page_kind` 的依赖，接受任意已注册 `page_kind`。 |
| `bandscope/core/` | `view_recipe.py` | **留在共享纯库并升级 Schema 8** | 由 `builtin.persistence` 调用；移除写死的 `PAGE_KINDS` 校验限制（Schema 1–7 保留历史白名单，Schema 8 接受任意命名空间 `page_kind`）。 |
| `bandscope/processing/` | 全部 12 个模块（`compute_backends`、`denoise_config`、`denoise_engines`、`display_transfer`、`edc`、`edc_operation`、`energy_calibration`、`gpu_display`、`local_enhancement`、`momentum_calibration`、`path_slice`、`scientific_analysis`） | **保留为共享纯数值算法库** | 严禁导入 Qt/VTK 或 `builtin/*`；`compute_backends` 解除对 `rendering.refresh_pipeline` 类型的反向依赖（改用 `contracts/compute.py`）。 |
| `bandscope/rendering/` | `color_mapping`、`local_enhancement`、`path_slice`、`refresh_pipeline`、`render_core`、`slice_locator`、`volume_intro` | **保留为共享纯渲染引擎库** | 由 `builtin.canvas` 驱动；不持有全局窗口状态；`volume_intro` 泛化支持 `ParticleCloud3D` 声明式叠加层。 |
| `bandscope/rendering/` | `agent_plot.py` | **迁入 `builtin.agent`** | 无窗口识图渲染器归属 Agent 插件。 |
| `bandscope/ui/` | **通用无业务基础控件**（保留为共享 UI 控件库）：`theme`、`ui_controls`、`control_layout_utils`、`control_page_base`、`fluent_icon`、`groove_painting`、`relief_painting`、`mpl_canvas`、`numeric_wheel`、`day_night_switch`、`toast`、`floating_layer`、`file_dialogs` | **保留为共享 UI 控件库** | 经 `bandscope/contracts/ui.py` 暴露稳定子集给外部插件；导入零全局副作用。 |
| `bandscope/ui/` | **业务与容器控件**：`settings_dialog`（→`shell`）；`result_workspace`、`view_grid`、`page_tree`、`source_switcher`、`view_mime`、`blank_control_page`（→`workspace`）；`axis_assignment_dialog`、`drawing_ratio_dialog`（→`data`）；`canvas_overlay`、`view_frame_overlay`、`plot_coordinate_tooltip`、`axis_title_controller`、`slice_locator`（→`canvas`）；`page_render_control`（拆卡后迁入 `display_controls`）、`camera_view_controls`、`levels_controls`、`colormap_selector`、`opacity_controls`、`opacity_interpolation_switch`、`rotation_dial`、`axis_interval_bar`、`axis_interval_controller`、`timeline_bar`（→`display_controls`）；`denoise_pipeline`、`denoise_control_utils`（→`denoise`）；`crop_controls`、`selection_box_controls`、`interactive_crop_box`（→`crop_selection`）；`enhancement_controls`（→`local_enhancement`）；`path_slice_controls`（→`slicing`）；`momentum_calibration_dialog`、`energy_calibration_dialog`（→`calibration`）；`agent_cards`、`agent_common`、`agent_config`、`agent_dialog`、`agent_export_dialog`、`agent_pet`、`agent_settings`（→`agent`） | **分别迁入对应随附插件** | 迁出后，对应业务控件只依赖 `contracts/` 与共享纯库，禁止反向耦合其他插件。 |
| `bandscope/exporting/` | 纯数据/出图/格式库：`calibrated_source`、`curve_presentation`、`curve_renderer`、`illustrator_export`、`orientation_preview`、`plugin_result_figures`、`publication_export`、`publication_models`、`publication_renderers`、`recipe_export`、`tabular_export`、`blender_materials`、`blender_project`、`blender_scene`、`blender_script`、`blender_texts`、`blender_volume` | **保留为共享纯导出库** | 注意保留 `blender_script.py` 独立文件路径以兼容 PyInstaller `datas` 与外部 Blender 进程调用。 |
| `bandscope/exporting/` | 交互与任务编排：`publication_dialog`、`curve_style_editor`、`blender_panel`、`blender_project_dialog`、`blender_export`、`blender_jobs`、`blender_batch` | **迁入 `builtin.export`** | 统一挂接 `IExportService` 与顶栏/右键导出命令。 |
| `bandscope/updates/` | 全部 6 个模块（`matelab_source`、`net`、`sources`、`update_controller`、`update_service`、`update_settings_dialog`） | **迁入 `builtin.updates`** | 提供 `IUpdateService` 与官方插件目录源。 |

---

## 3. 四个官方外部插件（`plugins/`）2.0 重写核销表

| 插件目录 | 旧 API / 约束 | 2.0 重写方案（`requires_app: ">=2.0.0,<3.0.0"`, `manifest_version: 2`, `api_version: "2.0"`） | 额外检查 |
|---|---|---|---|
| `plugins/flat_band_opacity` | API 1 (`opacity_multiplier`) | 版本升 `2.0.0`；通过 `core.shell` 贡献右侧卡片（锚定 `after("anchor:card.denoise")`，`when=view_is_3d`），通过 `core.canvas` 注册 `ext.volume_display_hooks` 能量轴不透明度倍率钩子；补齐 `tests/selftest.json` 与 `tests/ui_selftest.py`。 | 验证不改原始强度、色条与导出数值。 |
| `plugins/integral_demo` | API 2 (`data_snapshot_2d`, `analysis_task`, `result_curve_1d`) | 版本升 `2.0.0`；贡献右侧卡片（`when=view_is_2d`），调用 `core.data.capture_view_data` + `core.compute.submit_task` 异步积分 + `core.workspace.create_page("builtin:generic_curve", ...)`；补齐双自测。 | 验证取消、过期代次丢弃与不抢焦点。 |
| `plugins/edc_waterfall` | API 3 (`integration_action`, `derived_result`, `plugin_settings`) | 版本升 `2.0.0`；贡献 `canvas.context_menu` (`anchor:ctx.analysis_submenu`, `order=20.0`)、自定义派生页型 `edc_waterfall:waterfall`（含参数更新、配方序列化与导出）、设置页贡献；补齐双自测。 | 验证停用后配方无损占位与重启用恢复。 |
| `plugins/voxel_swarm_intro` | API 5 (`volume_intro/transition/migration_overlay`, `plugin_settings`) | 版本升 `2.0.0`；订阅 `canvas.volume_loaded` / `canvas.volume_transition` / `canvas.volume_migration` 事件，通过 `core.canvas` 3D `ParticleCloud3D` 声明式叠加层与逐体素揭示通道提交粒子帧，并贡献设置页；补齐双自测。 | 验证单视图入场、裁剪退场吸回与多视图定向迁移。 |
| `plugins/band_reconstruct` | 非发布残留目录（仅含 `__pycache__`） | **清理确认**：核对是否为空缓存目录；保持不进入官方目录与发布清单。 | 防止干扰 `plugins/` 扫描测试。 |

---

## 4. 32 项既有能力（`plugin-capability-inventory.md`）2.0 全覆盖核销

对应 [`docs/development/plugin-capability-inventory.md`](../development/plugin-capability-inventory.md) 的 #1–#32 项能力，在 BandScope 2.0 中全部统一到同一套公开服务，消除「助手能做、插件做不了」的割裂：

| 原清单编号 | 能力组 | 2.0 统一归属服务 / 扩展点 | 外部插件可调用 | Agent 可调用 | 特别说明 |
|---|---|---|---|---|---|
| #1, #2 | 工作区列表与页面元数据读取 | `core.workspace` + `core.data` | 是 | 是 | 统一只读视图/来源/轴/版本查询 |
| #3 | 打开磁盘数据（文件选择器） | `core.data` + `core.shell`（用户交互命令） | 触发受控文件对话框 | 否（保持用户选文件边界） | 防止后台静默扫描任意磁盘 |
| #4 | **复制页面并新建独立视图** | `core.workspace.duplicate_page` | **是（探针 B）** | 是 | 副本独立显示状态，共享只读输入 |
| #5 | **新建空白视图** | `core.workspace.open_empty_view`（Level 1）& `ext.page_types`（Level 2） | **是（探针 A）** | 是 | 彻底解决原 #5 不支持缺口 |
| #6, #7, #8 | 视图打开/切换/交换/排序分组/关闭/删页 | `core.workspace` | 是（关数据源保持用户确认） | 是（保持切画面确认卡） | 登记结果与开视图显式分离 |
| #9–#15 | 选区、轴/帧区间、色阶、色带、不透明度、增强、相机/旋转/比例/主题 | `builtin.display_controls` / `builtin.crop_selection` / `builtin.local_enhancement` / `core.canvas` / `core.shell` 公开服务与命令 | 是（通过对应服务/命令） | 是 | 补齐扫描帧显式帧索引控制 |
| #16 | 体数据入场/过渡/双视图迁移叠加层 | `core.canvas` `ParticleCloud3D` + 揭示通道 | 是 | 触发重播命令 | `voxel_swarm_intro` 2.0 直接复用 |
| #17–#24 | 裁剪/置空、XY/XZ/YZ 切片、EDC、切片积分、能级 DOS、二阶导、折线路径切片、去噪、曲线复制粘贴对数 | 对应功能插件暴露服务/命令与 `ext.agent_tools` | **全部可组合调用** | 是 | 共享去噪继续由冲突协调器保护 |
| #25–#28 | 1D/2D 结果登记、派生页、后台数值任务、自定义交互页 | `core.workspace.create_page` + `core.compute` + `ext.page_types` | 是（含全新自定义交互页） | 是 | 统一校验上限与取消/代次守卫 |
| #29 | 一次性受限数值计算 | `builtin.agent`（AppContainer + Job Object） | 不适用 | 条件是 | 隔离不可用仍不降级 |
| #30–#32 | 表格/出版图/Blender 导出与授权目录 | `core.export` + `ext.exporters` + `kernel.policy` | 可调用已注册导出器或注册新导出器（写文件受目录授权约束） | 扩展支持所有已声明支持导出的内置与插件页型 | 界面与 Agent 复用同一导出管线 |

---

## 5. 打包、安装器与 CI 2.0 同步核销清单

| 文件 | Wave 5 必须完成的改动 |
|---|---|
| `bandscope/app_metadata.py` | `APP_VERSION = "2.0.0"` |
| `packaging/pyinstaller/ARPES_3dMAP.spec` | 移除 `hiddenimports` 中的 `'plugin_api', 'theme', 'ui_controls'`；收集 `bandscope/builtin/**`（含 `product_manifest.json`）与 `bandscope/contracts/**`；**继续保留并严格执行 `assert_no_extension_sources(a)` 禁止 `plugins/` 泄漏**。 |
| `packaging/pyinstaller/ARPES_3dMAP_gpu.spec` | 同上，保持 CUDA / `nvidia` 数据文件收集不变。 |
| `packaging/windows/BandScope.iss` | 默认版本号对齐 `2.0.0`；确认升级安装覆盖清理旧文件。 |
| `.github/workflows/tests.yml` | 更新 `compileall` 列表（去掉 3 个已删根目录兼容模块）；新增独立步骤运行 `tests/architecture/test_pluginization_invariants.py`。 |
| `.github/workflows/release.yml` | 更新 `compileall` 列表；4 个重写官方插件按 2.0 清单打包、Ed25519 签名并生成 `plugins-index.json`（确认聚合策略允许 2.0 新主版本插件目录并存历史 1.x 条目或清晰标注兼容范围）。 |
| `docs/architecture/repository-map.md`、`docs/development/plugins.md`、`docs/development/agent.md`、`docs/development/testing.md`、`docs/development/releasing.md`、`AGENTS.md` | 同步更新目录地图、2.0 插件开发指南、统一授权策略说明、离屏交互自测文档与根目录约定（移除“三个兼容模块”描述）。 |
