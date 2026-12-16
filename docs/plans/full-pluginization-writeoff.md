# BandScope 2.0 源码模块核销台账（197 项）

> 由 ``scripts/diagnostics/writeoff_ledger.py`` 生成；状态主记录，勿手改表格。
> 判定口径来自 [核销矩阵](full-pluginization-inventory.md) §2.2：每个模块必须「已迁入目标插件 /
> 留在纯库且通过零副作用静态检查 / 已按 2.0 退役清单删除」。
> **机械判定不等于能力等价**：迁入类模块即使旧文件已删，仍需责任组在交接里给出目标位置与测试证据，
> 并由 Merge Gate 5 独立审查与 Wave 6 的 QA-1 复核。

## 汇总

- 清单模块数：197（核销矩阵 §2.2；包初始化文件 ``bandscope/__init__.py`` 不计入，``app_metadata.py`` 计入）
- 保留：69
- 保留（薄转发入口）：1
- 已核销（已删除）：7
- 已核销（旧文件已删）：120
- 清单提到但仓库里不存在的路径：127
  - `bandscope/agent/credentials.py`
  - `bandscope/agent/deepseek.py`
  - `bandscope/agent/export.py`
  - `bandscope/agent/grants.py`
  - `bandscope/agent/intent.py`
  - `bandscope/agent/mcp.py`
  - `bandscope/agent/policy.py`
  - `bandscope/agent/prompts.py`
  - `bandscope/agent/recovery.py`
  - `bandscope/agent/runs.py`
  - `bandscope/agent/sandbox.py`
  - `bandscope/agent/sessions.py`
  - `bandscope/agent/skills.py`
  - `bandscope/agent/task_state.py`
  - `bandscope/agent/tasks.py`
  - `bandscope/agent/tools.py`
  - `bandscope/agent/worker_output.py`
  - `bandscope/app/agent_analysis.py`
  - `bandscope/app/agent_conflicts.py`
  - `bandscope/app/agent_controls.py`
  - `bandscope/app/agent_jobs.py`
  - `bandscope/app/agent_memory.py`
  - `bandscope/app/agent_oneshot.py`
  - `bandscope/app/agent_operations.py`
  - `bandscope/app/agent_projects.py`
  - `bandscope/app/agent_session_host.py`
  - `bandscope/app/agent_target.py`
  - `bandscope/app/agent_task_controller.py`
  - `bandscope/app/agent_volume.py`
  - `bandscope/app/agent_widgets.py`
  - `bandscope/app/agent_worker.py`
  - `bandscope/app/agent_workspace.py`
  - `bandscope/app/analysis_operations.py`
  - `bandscope/app/axis_slice_operations.py`
  - `bandscope/app/blender_recipe_integration.py`
  - `bandscope/app/crop_integration.py`
  - `bandscope/app/edc_integration.py`
  - `bandscope/app/enhancement_integration.py`
  - `bandscope/app/mcp_bridge.py`
  - `bandscope/app/path_slice_integration.py`
  - `bandscope/app/plugin_result_pages.py`
  - `bandscope/app/plugin_results.py`
  - `bandscope/app/qt_bootstrap.py`
  - `bandscope/app/refactored_app.py`
  - `bandscope/app/result_export_operations.py`
  - `bandscope/app/slice_locator_integration.py`
  - `bandscope/app/source_workspace.py`
  - `bandscope/app/time_interval_integration.py`
  - `bandscope/app/view_integration.py`
  - `bandscope/app/view_recipe_integration.py`
  - `bandscope/app/view_surfaces.py`
  - `bandscope/app/view_surfaces_host.py`
  - `bandscope/app/volume_results.py`
  - `bandscope/app/volume_source.py`
  - `bandscope/exporting/blender_batch.py`
  - `bandscope/exporting/blender_export.py`
  - `bandscope/exporting/blender_jobs.py`
  - `bandscope/exporting/blender_panel.py`
  - `bandscope/exporting/blender_project_dialog.py`
  - `bandscope/exporting/curve_style_editor.py`
  - `bandscope/exporting/publication_dialog.py`
  - `bandscope/extensions/analysis_host.py`
  - `bandscope/extensions/api.py`
  - `bandscope/extensions/api_reference.py`
  - `bandscope/extensions/catalog.py`
  - `bandscope/extensions/compat.py`
  - `bandscope/extensions/derived_host.py`
  - `bandscope/extensions/packaging.py`
  - `bandscope/extensions/plugin_dialog.py`
  - `bandscope/extensions/plugin_host.py`
  - `bandscope/extensions/plugin_manager.py`
  - `bandscope/extensions/plugin_settings_dialog.py`
  - `bandscope/extensions/plugin_store.py`
  - `bandscope/extensions/projects.py`
  - `bandscope/extensions/sandbox.py`
  - `bandscope/extensions/trial.py`
  - `bandscope/extensions/trust.py`
  - `bandscope/extensions/ui.py`
  - `bandscope/extensions/upgrade.py`
  - `bandscope/extensions/volume_intro.py`
  - `bandscope/rendering/agent_plot.py`
  - `bandscope/ui/agent_cards.py`
  - `bandscope/ui/agent_common.py`
  - `bandscope/ui/agent_config.py`
  - `bandscope/ui/agent_dialog.py`
  - `bandscope/ui/agent_export_dialog.py`
  - `bandscope/ui/agent_pet.py`
  - `bandscope/ui/agent_settings.py`
  - `bandscope/ui/axis_assignment_dialog.py`
  - `bandscope/ui/axis_interval_bar.py`
  - `bandscope/ui/axis_interval_controller.py`
  - `bandscope/ui/axis_title_controller.py`
  - `bandscope/ui/blank_control_page.py`
  - `bandscope/ui/camera_view_controls.py`
  - `bandscope/ui/canvas_overlay.py`
  - `bandscope/ui/colormap_selector.py`
  - `bandscope/ui/crop_controls.py`
  - `bandscope/ui/denoise_control_utils.py`
  - `bandscope/ui/denoise_pipeline.py`
  - `bandscope/ui/drawing_ratio_dialog.py`
  - `bandscope/ui/energy_calibration_dialog.py`
  - `bandscope/ui/enhancement_controls.py`
  - `bandscope/ui/interactive_crop_box.py`
  - `bandscope/ui/levels_controls.py`
  - `bandscope/ui/momentum_calibration_dialog.py`
  - `bandscope/ui/opacity_controls.py`
  - `bandscope/ui/opacity_interpolation_switch.py`
  - `bandscope/ui/page_render_control.py`
  - `bandscope/ui/page_tree.py`
  - `bandscope/ui/path_slice_controls.py`
  - `bandscope/ui/plot_coordinate_tooltip.py`
  - `bandscope/ui/result_workspace.py`
  - `bandscope/ui/rotation_dial.py`
  - `bandscope/ui/selection_box_controls.py`
  - `bandscope/ui/settings_dialog.py`
  - `bandscope/ui/slice_locator.py`
  - `bandscope/ui/source_switcher.py`
  - `bandscope/ui/timeline_bar.py`
  - `bandscope/ui/view_frame_overlay.py`
  - `bandscope/ui/view_grid.py`
  - `bandscope/ui/view_mime.py`
  - `bandscope/updates/matelab_source.py`
  - `bandscope/updates/net.py`
  - `bandscope/updates/sources.py`
  - `bandscope/updates/update_controller.py`
  - `bandscope/updates/update_service.py`
  - `bandscope/updates/update_settings_dialog.py`
- 矩阵未覆盖的 bandscope 模块（基线之外的 2.0 新增模块会出现在这里）：10
  - `bandscope/core/camera_pose.py`
  - `bandscope/core/display_target.py`
  - `bandscope/core/interval_binding.py`
  - `bandscope/core/resources.py`
  - `bandscope/core/slice_locator_scene.py`
  - `bandscope/processing/volume_intro.py`
  - `bandscope/ui/dual_range_slider.py`
  - `bandscope/ui/frame_overlay.py`
  - `bandscope/ui/opacity_curve_editor.py`
  - `bandscope/ui/surface_style.py`

## 台账

| # | 模块 | 处置 | 目标 | 责任组 | 现状 | 备注 | 2.0 侧导入方 |
|---|---|---|---|---|---|---|---|
| 1 | `bandscope/agent/credentials.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 2 | `bandscope/agent/deepseek.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 3 | `bandscope/agent/export.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 4 | `bandscope/agent/grants.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | 2.0 目标 bandscope/builtin/agent/grants.py 现无生产导入方（授权由三档矩阵与 kernel.policy 承接），保留为兼容与测试辅助 | — |
| 5 | `bandscope/agent/intent.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 6 | `bandscope/agent/mcp.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 7 | `bandscope/agent/policy.py` | 迁入内核 | bandscope/kernel/policy.py | R0 收口 | 已核销（旧文件已删） | — | — |
| 8 | `bandscope/agent/prompts.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 9 | `bandscope/agent/recovery.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 10 | `bandscope/agent/runs.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | 2.0 目标 bandscope/builtin/agent/runs.py 现无生产导入方（运行记录由新 runtime / jobs 承接），保留为兼容与测试辅助 | — |
| 11 | `bandscope/agent/sandbox.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 12 | `bandscope/agent/sessions.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 13 | `bandscope/agent/skills.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 14 | `bandscope/agent/task_state.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 15 | `bandscope/agent/tasks.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | 2.0 目标 bandscope/builtin/agent/tasks.py 现无生产导入方（任务状态由新 runtime 承接），保留为兼容与测试辅助 | — |
| 16 | `bandscope/agent/tools.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 17 | `bandscope/agent/worker_output.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 18 | `bandscope/app/agent_analysis.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 19 | `bandscope/app/agent_conflicts.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 20 | `bandscope/app/agent_controls.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 21 | `bandscope/app/agent_jobs.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 22 | `bandscope/app/agent_memory.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | 2.0 目标 bandscope/builtin/agent/memory.py 现无生产导入方（会话记忆由新 runtime 承接），保留为兼容与测试辅助 | — |
| 23 | `bandscope/app/agent_oneshot.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 24 | `bandscope/app/agent_operations.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 25 | `bandscope/app/agent_projects.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 26 | `bandscope/app/agent_session_host.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 27 | `bandscope/app/agent_target.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 28 | `bandscope/app/agent_task_controller.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 29 | `bandscope/app/agent_volume.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 30 | `bandscope/app/agent_widgets.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 31 | `bandscope/app/agent_worker.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 32 | `bandscope/app/agent_workspace.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 33 | `bandscope/app/analysis_operations.py` | 迁入插件 | builtin.spectral_analysis | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 34 | `bandscope/app/axis_slice_operations.py` | 迁入插件 | builtin.slicing | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 35 | `bandscope/app/blender_recipe_integration.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 36 | `bandscope/app/crop_integration.py` | 迁入插件 | builtin.crop_selection | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 37 | `bandscope/app/edc_integration.py` | 迁入插件 | builtin.spectral_analysis | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 38 | `bandscope/app/enhancement_integration.py` | 迁入插件 | builtin.local_enhancement | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 39 | `bandscope/app/mcp_bridge.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 40 | `bandscope/app/path_slice_integration.py` | 迁入插件 | builtin.slicing | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 41 | `bandscope/app/plugin_result_pages.py` | 迁入插件 | builtin.spectral_analysis | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 42 | `bandscope/app/plugin_results.py` | 迁入插件 | builtin.spectral_analysis | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 43 | `bandscope/app/qt_bootstrap.py` | 迁入内核 | bandscope/kernel/bootstrap.py | R0 收口 | 已核销（旧文件已删） | — | — |
| 44 | `bandscope/app/refactored_app.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 45 | `bandscope/app/result_export_operations.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | 2.0 目标 bandscope/builtin/export/direct.py 现无生产导入方（定向导出由新 runtime → IExportService.export_page 承接），保留为兼容与测试辅助 | — |
| 46 | `bandscope/app/slice_locator_integration.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 47 | `bandscope/app/source_workspace.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 48 | `bandscope/app/startup.py` | 迁入内核 | bandscope/kernel/bootstrap.py | R0 收口 | 保留（薄转发入口） | — | — |
| 49 | `bandscope/app/time_interval_integration.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 50 | `bandscope/app/view_integration.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 51 | `bandscope/app/view_recipe_integration.py` | 迁入插件 | builtin.persistence | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 52 | `bandscope/app/view_surfaces.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 53 | `bandscope/app/view_surfaces_host.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 54 | `bandscope/app/volume_results.py` | 迁入插件 | builtin.data | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 55 | `bandscope/app/volume_source.py` | 迁入插件 | builtin.data | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 56 | `bandscope/app_metadata.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/agent/export.py:24`、`bandscope/builtin/agent/sessions.py:20`、`bandscope/builtin/agent/skills.py:13`、`bandscope/builtin/persistence/service.py:687`、`bandscope/builtin/updates/catalog.py:33`、`bandscope/builtin/updates/controller.py:28`、`bandscope/builtin/updates/matelab_source.py:42`、`bandscope/builtin/updates/service.py:25`、`bandscope/builtin/updates/settings_page.py:28`、`bandscope/builtin/updates/update_service.py:23`、`bandscope/core/blender_recipe.py:76`、`tests/builtin/test_updates_controller.py:23`、`tests/builtin/test_updates_service.py:16` |
| 57 | `bandscope/core/analyzer_core.py` | 保留 | 原地 | R0 守护 | 保留 | — | `tests/builtin/test_calibration_plugin.py:39`、`tests/core/test_axis_assignment.py:9`、`tests/core/test_axis_mapping.py:7`、`tests/core/test_momentum_calibration.py:7`、`tests/core/test_time_integrated_slice.py:6`、`tests/core/test_view_recipe.py:9`、`tests/exporting/test_calibrated_source.py:7`、`tests/exporting/test_publication_export.py:873` |
| 58 | `bandscope/core/axis_assignment.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/data/axis_assignment_dialog.py:25`、`bandscope/builtin/data/loader.py:20`、`bandscope/builtin/data/model.py:16`、`bandscope/builtin/data/service.py:68`、`bandscope/builtin/data/volumes.py:33`、`bandscope/core/analyzer_core.py:6`、`bandscope/core/data_trans.py:12`、`bandscope/exporting/calibrated_source.py:6`、`tests/core/test_axis_assignment.py:10` |
| 59 | `bandscope/core/axis_interval.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/dialogs.py:36`、`bandscope/builtin/data/axis_assignment_dialog.py:34`、`bandscope/builtin/display_controls/axis_interval_controller.py:18`、`bandscope/builtin/display_controls/home_page.py:20`、`bandscope/builtin/display_controls/state.py:20`、`bandscope/builtin/display_controls/timeline_bar.py:26`、`bandscope/builtin/slicing/axis_pages.py:13`、`bandscope/builtin/slicing/common.py:11`、`bandscope/builtin/slicing/common.py:316`、`bandscope/builtin/spectral_analysis/intervals.py:14`、`bandscope/builtin/spectral_analysis/providers.py:14`、`bandscope/builtin/spectral_analysis/sources.py:18`、`bandscope/core/interval_binding.py:22`、`bandscope/core/source_session.py:24`、`tests/builtin/test_canvas_render_quality.py:206`、`tests/builtin/test_canvas_slice_locator.py:13`、`tests/builtin/test_canvas_slice_locator_host.py:15`、`tests/builtin/test_canvas_slice_locator_scene.py:12`、`tests/builtin/test_data_ui.py:36`、`tests/builtin/test_display_controls_axis_interval_bar.py:15`、`tests/builtin/test_display_controls_axis_interval_controller.py:13`、`tests/builtin/test_display_controls_binding.py:31`、`tests/builtin/test_display_controls_plugin.py:36`、`tests/builtin/test_display_controls_widgets.py:15`、`tests/builtin/test_spectral_analysis_intervals.py:23`、`tests/core/test_axis_interval.py:8`、`tests/integration/test_v2_merge_gate_wiring.py:27` |
| 60 | `bandscope/core/axis_mapping.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/snapshot.py:18`、`bandscope/builtin/data/volumes.py:34`、`bandscope/core/analyzer_core.py:5`、`bandscope/core/axis_assignment.py:9`、`bandscope/core/crop_model.py:6`、`bandscope/core/data_trans.py:11`、`bandscope/core/local_enhancement.py:6`、`bandscope/exporting/calibrated_source.py:7`、`tests/builtin/test_calibration_plugin.py:40`、`tests/core/test_axis_mapping.py:8`、`tests/exporting/test_calibrated_source.py:8` |
| 61 | `bandscope/core/axis_units.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/data/model.py:25`、`bandscope/builtin/display_controls/home_page.py:21`、`bandscope/builtin/slicing/common.py:317`、`bandscope/builtin/spectral_analysis/intervals.py:15`、`bandscope/core/result_1d.py:20`、`bandscope/exporting/publication_models.py:21`、`tests/core/test_axis_assignment.py:11`、`tests/core/test_axis_units.py:4` |
| 62 | `bandscope/core/blender_recipe.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender.py:1093`、`bandscope/builtin/export/blender.py:766`、`bandscope/builtin/export/blender.py:85`、`bandscope/builtin/export/blender_jobs.py:15`、`bandscope/builtin/export/blender_panel.py:20`、`bandscope/exporting/blender_project.py:18`、`tests/builtin/test_export.py:1048`、`tests/builtin/test_export.py:705`、`tests/builtin/test_export.py:991`、`tests/builtin/test_export_blender_recipe_export.py:10`、`tests/core/test_blender_recipe.py:7` |
| 63 | `bandscope/core/crop_model.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/agent/operations.py:29`、`bandscope/builtin/canvas/volume_events.py:36`、`bandscope/builtin/crop_selection/crop_controls.py:24`、`bandscope/builtin/crop_selection/model.py:15`、`bandscope/builtin/crop_selection/selection_box_controls.py:16`、`bandscope/builtin/display_controls/render_support.py:10`、`bandscope/builtin/slicing/render_support.py:10`、`bandscope/builtin/spectral_analysis/common.py:492`、`bandscope/builtin/spectral_analysis/contexts.py:11`、`bandscope/builtin/spectral_analysis/render_support.py:14`、`bandscope/core/local_enhancement.py:7`、`bandscope/exporting/publication_export.py:23`、`bandscope/processing/edc.py:8`、`bandscope/processing/edc_operation.py:17`、`bandscope/processing/scientific_analysis.py:9`、`tests/builtin/test_agent_parity2.py:57`、`tests/builtin/test_canvas_volume_events.py:19`、`tests/builtin/test_crop_selection_actions.py:16`、`tests/builtin/test_crop_selection_controls.py:19`、`tests/builtin/test_slicing_axis.py:403`、`tests/builtin/test_slicing_path.py:585`、`tests/builtin/test_spectral_analysis_plugin.py:41`、`tests/core/test_crop_model.py:6`、`tests/core/test_page_selections.py:10`、`tests/core/test_result_1d.py:11`、`tests/core/test_rotation_crop.py:5`、`tests/integration/test_v2_gate2_rework.py:51`、`tests/integration/test_v2_merge_gate_wiring.py:28`、`tests/processing/test_edc.py:5`、`tests/processing/test_edc_operation.py:10`、`tests/processing/test_scientific_analysis.py:8`、`tests/rendering/test_local_enhancement.py:16` |
| 64 | `bandscope/core/data_scope.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/processing/edc.py:9`、`bandscope/processing/edc_operation.py:24`、`bandscope/processing/scientific_analysis.py:10`、`bandscope/rendering/slice_locator.py:197`、`tests/processing/test_edc.py:6`、`tests/processing/test_edc_operation.py:11`、`tests/rendering/test_slice_locator.py:7` |
| 65 | `bandscope/core/data_trans.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/data/loader.py:85`、`tests/core/test_axis_assignment.py:12`、`tests/core/test_data_trans.py:11`、`tests/exporting/test_calibrated_source.py:9` |
| 66 | `bandscope/core/display_style.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/quality_settings.py:18`、`bandscope/builtin/canvas/service.py:66`、`bandscope/builtin/display_controls/home_page.py:22`、`bandscope/builtin/display_controls/render_support.py:11`、`bandscope/builtin/display_controls/state.py:31`、`bandscope/builtin/export/blender.py:178`、`bandscope/builtin/export/blender.py:845`、`bandscope/builtin/export/blender_project_dialog.py:32`、`bandscope/builtin/export/service.py:465`、`bandscope/builtin/local_enhancement/controller.py:15`、`bandscope/builtin/local_enhancement/state.py:25`、`bandscope/builtin/slicing/render_support.py:11`、`bandscope/builtin/spectral_analysis/render_support.py:15`、`bandscope/core/local_enhancement.py:8`、`bandscope/core/view_recipe.py:16`、`bandscope/exporting/blender_project.py:1361`、`bandscope/exporting/blender_project.py:44`、`bandscope/exporting/blender_project.py:953`、`bandscope/exporting/blender_scene.py:15`、`bandscope/exporting/publication_export.py:25`、`bandscope/exporting/publication_renderers.py:1766`、`bandscope/exporting/publication_renderers.py:87`、`bandscope/processing/display_transfer.py:6`、`bandscope/processing/gpu_display.py:125`、`bandscope/processing/gpu_display.py:146`、`bandscope/processing/local_enhancement.py:8`、`bandscope/rendering/render_core.py:12`、`tests/builtin/test_canvas_render_quality.py:23`、`tests/builtin/test_display_controls_external_target.py:19`、`tests/builtin/test_display_controls_levels_controls.py:13`、`tests/builtin/test_display_controls_plugin.py:306`、`tests/builtin/test_export.py:1049`、`tests/builtin/test_export_blender_independent_display.py:11`、`tests/builtin/test_local_enhancement_gaps.py:30`、`tests/builtin/test_local_enhancement_state.py:20`、`tests/builtin/test_slicing_axis.py:404`、`tests/builtin/test_slicing_path.py:586`、`tests/builtin/test_spectral_analysis_plugin.py:47`、`tests/core/test_blender_recipe.py:15`、`tests/core/test_display_style.py:5`、`tests/core/test_view_recipe_display.py:6`、`tests/exporting/test_blender_volume.py:173`、`tests/exporting/test_display_transfer.py:12`、`tests/exporting/test_independent_publication.py:6`、`tests/processing/test_independent_display.py:6`、`tests/rendering/test_render_2d_fast_path.py:8`、`tests/rendering/test_volume_quality.py:8` |
| 67 | `bandscope/core/drawing_ratio.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/service.py:296`、`bandscope/builtin/canvas/surfaces.py:1964`、`bandscope/builtin/data/drawing_ratio_dialog.py:28`、`bandscope/builtin/data/service.py:69`、`bandscope/builtin/data/ui_controller.py:26`、`bandscope/builtin/export/blender.py:177`、`bandscope/builtin/export/blender_project_dialog.py:335`、`bandscope/builtin/export/blender_project_dialog.py:511`、`bandscope/builtin/export/service.py:487`、`bandscope/core/analyzer_core.py:442`、`bandscope/core/analyzer_core.py:464`、`bandscope/core/source_session.py:25`、`bandscope/core/view_recipe.py:347`、`bandscope/exporting/blender_project.py:1130`、`bandscope/exporting/blender_project.py:1364`、`bandscope/exporting/blender_scene.py:477`、`bandscope/exporting/publication_export.py:385`、`bandscope/processing/local_enhancement.py:208`、`bandscope/rendering/render_core.py:1293`、`bandscope/rendering/render_core.py:1867`、`bandscope/rendering/slice_locator.py:212`、`tests/builtin/test_canvas_3d_axes.py:31`、`tests/builtin/test_data_compute.py:43`、`tests/builtin/test_data_ui.py:35`、`tests/builtin/test_data_ui.py:42`、`tests/core/test_display_style.py:21`、`tests/core/test_drawing_ratio.py:6`、`tests/processing/test_independent_display.py:119`、`tests/rendering/test_volume_quality.py:9` |
| 68 | `bandscope/core/local_enhancement.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/display_controls/render_support.py:12`、`bandscope/builtin/export/blender.py:650`、`bandscope/builtin/export/blender.py:846`、`bandscope/builtin/local_enhancement/controller.py:20`、`bandscope/builtin/local_enhancement/state.py:26`、`bandscope/builtin/local_enhancement/tool.py:13`、`bandscope/builtin/slicing/render_support.py:12`、`bandscope/builtin/spectral_analysis/render_support.py:16`、`bandscope/core/view_recipe.py:28`、`bandscope/exporting/publication_export.py:314`、`bandscope/processing/local_enhancement.py:9`、`bandscope/rendering/local_enhancement.py:5`、`tests/builtin/test_local_enhancement_gaps.py:31`、`tests/core/test_local_enhancement.py:5`、`tests/core/test_view_recipe_display.py:7`、`tests/processing/test_local_enhancement.py:6`、`tests/rendering/test_local_enhancement.py:17` |
| 69 | `bandscope/core/opacity_curve.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/state.py:38`、`bandscope/core/display_style.py:7`、`bandscope/processing/display_transfer.py:14`、`bandscope/processing/gpu_display.py:153`、`tests/builtin/test_display_controls_opacity_interpolation_switch.py:14`、`tests/builtin/test_display_controls_plugin.py:37`、`tests/builtin/test_display_controls_widgets.py:16`、`tests/builtin/test_export_blender_independent_display.py:10`、`tests/core/test_opacity_curve.py:5`、`tests/core/test_view_recipe_display.py:8`、`tests/exporting/test_independent_publication.py:7`、`tests/processing/test_independent_display.py:201`、`tests/processing/test_independent_display.py:224` |
| 70 | `bandscope/core/page_selections.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/crop_selection/selection_box_controls.py:17`、`tests/builtin/test_crop_selection_controls.py:20`、`tests/core/test_page_selections.py:11`、`tests/core/test_page_selections.py:9` |
| 71 | `bandscope/core/path_slice.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/slicing/entry.py:30`、`bandscope/builtin/slicing/path_pages.py:17`、`bandscope/builtin/slicing/path_tool.py:14`、`bandscope/builtin/slicing/runtime.py:15`、`bandscope/processing/path_slice.py:9`、`bandscope/rendering/path_slice.py:12`、`tests/builtin/test_slicing_path.py:36`、`tests/exporting/test_path_slice.py:6`、`tests/integration/test_v2_gate2_rework.py:52`、`tests/processing/test_path_slice.py:6`、`tests/rendering/test_path_slice.py:8` |
| 72 | `bandscope/core/result_1d.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/export/direct.py:16`、`bandscope/builtin/spectral_analysis/exporting.py:16`、`bandscope/builtin/spectral_analysis/exporting.py:340`、`bandscope/core/crop_model.py:7`、`bandscope/exporting/publication_export.py:24`、`tests/builtin/test_spectral_analysis_plugin.py:483`、`tests/core/test_result_1d.py:12` |
| 73 | `bandscope/core/rotation_geometry.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/agent/operations.py:35`、`bandscope/builtin/canvas/volume_events.py:501`、`bandscope/builtin/display_controls/render_support.py:13`、`bandscope/builtin/slicing/render_support.py:13`、`bandscope/builtin/spectral_analysis/render_support.py:17`、`bandscope/core/crop_model.py:8`、`bandscope/processing/edc_operation.py:29`、`bandscope/processing/scientific_analysis.py:11` |
| 74 | `bandscope/core/source_session.py` | 保留（core） | 原地（矩阵允许） | R12B 工作区 | 保留 | — | `tests/core/test_source_session.py:5` |
| 75 | `bandscope/core/view_recipe.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender.py:1094`、`bandscope/builtin/export/blender.py:314`、`bandscope/builtin/export/blender.py:635`、`bandscope/builtin/export/blender.py:651`、`bandscope/builtin/export/blender.py:675`、`bandscope/builtin/export/blender.py:814`、`bandscope/builtin/export/blender.py:951`、`bandscope/builtin/export/publication_dialog.py:94`、`bandscope/builtin/persistence/codec.py:18`、`bandscope/builtin/persistence/service.py:710`、`bandscope/core/analyzer_core.py:138`、`bandscope/core/analyzer_core.py:3`、`bandscope/core/blender_recipe.py:10`、`bandscope/exporting/recipe_export.py:10`、`tests/builtin/test_export.py:1052`、`tests/builtin/test_export.py:65`、`tests/builtin/test_export.py:710`、`tests/builtin/test_export.py:717`、`tests/builtin/test_export.py:992`、`tests/builtin/test_export_blender_recipe_export.py:11`、`tests/builtin/test_persistence.py:220`、`tests/builtin/test_persistence.py:35`、`tests/builtin/test_persistence.py:593`、`tests/builtin/test_persistence.py:60`、`tests/core/test_blender_recipe.py:16`、`tests/core/test_view_recipe.py:10`、`tests/core/test_view_recipe_display.py:9`、`tests/exporting/test_recipe_export.py:8` |
| 76 | `bandscope/exporting/blender_batch.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | 守护白名单条目 | — |
| 77 | `bandscope/exporting/blender_export.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 78 | `bandscope/exporting/blender_jobs.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 79 | `bandscope/exporting/blender_materials.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender_jobs.py:34`、`bandscope/exporting/blender_project.py:19`、`tests/builtin/test_export_blender_panel_ui.py:16`、`tests/exporting/test_blender_materials.py:7` |
| 80 | `bandscope/exporting/blender_panel.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 81 | `bandscope/exporting/blender_project.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender.py:323`、`bandscope/builtin/export/blender.py:381`、`bandscope/builtin/export/blender.py:94`、`bandscope/builtin/export/blender.py:952`、`bandscope/builtin/export/blender_export.py:470`、`bandscope/builtin/export/blender_jobs.py:35`、`bandscope/builtin/export/blender_panel.py:27`、`bandscope/builtin/export/blender_project_dialog.py:28`、`tests/builtin/test_export.py:1053`、`tests/builtin/test_export.py:43`、`tests/builtin/test_export.py:706`、`tests/builtin/test_export.py:993`、`tests/builtin/test_export_blender_independent_display.py:17`、`tests/builtin/test_export_blender_panel_ui.py:17`、`tests/builtin/test_export_blender_recipe_export.py:14`、`tests/core/test_blender_recipe.py:17`、`tests/core/test_blender_recipe.py:18`、`tests/exporting/test_blender_materials.py:12`、`tests/exporting/test_blender_volume.py:9` |
| 82 | `bandscope/exporting/blender_project_dialog.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 83 | `bandscope/exporting/blender_scene.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender_export.py:20`、`bandscope/builtin/export/blender_jobs.py:49`、`bandscope/exporting/blender_project.py:1489`、`bandscope/exporting/blender_project.py:30`、`tests/builtin/test_export_blender_independent_display.py:24`、`tests/exporting/test_blender_materials.py:16`、`tests/exporting/test_blender_scene.py:9`、`tests/exporting/test_blender_volume.py:13` |
| 84 | `bandscope/exporting/blender_script.py` | 保留 | 原地 | R0 守护 | 保留 | — | — |
| 85 | `bandscope/exporting/blender_texts.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender_jobs.py:51`、`bandscope/exporting/blender_project.py:52` |
| 86 | `bandscope/exporting/blender_volume.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender_jobs.py:50`、`bandscope/builtin/export/blender_panel.py:30`、`bandscope/exporting/blender_project.py:36`、`tests/exporting/test_blender_volume.py:14` |
| 87 | `bandscope/exporting/calibrated_source.py` | 保留 | 原地 | R0 守护 | 保留 | — | `tests/exporting/test_calibrated_source.py:10` |
| 88 | `bandscope/exporting/curve_presentation.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/curve_style_editor.py:20`、`bandscope/builtin/export/curve_style_editor.py:633`、`bandscope/builtin/export/publication_dialog.py:89`、`bandscope/exporting/curve_renderer.py:11`、`bandscope/exporting/publication_export.py:22`、`tests/builtin/test_export_publication_annotation_drag.py:9`、`tests/builtin/test_export_publication_curve_style_ui.py:9`、`tests/builtin/test_export_publication_ticks.py:129`、`tests/builtin/test_export_publication_ticks.py:168`、`tests/exporting/test_curve_presentation.py:11` |
| 89 | `bandscope/exporting/curve_renderer.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/curve_style_editor.py:24`、`bandscope/exporting/publication_renderers.py:1125` |
| 90 | `bandscope/exporting/curve_style_editor.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 91 | `bandscope/exporting/illustrator_export.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/publication_dialog.py:88`、`bandscope/exporting/publication_renderers.py:2033`、`tests/exporting/test_illustrator_export.py:11` |
| 92 | `bandscope/exporting/orientation_preview.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/publication_dialog.py:87`、`tests/exporting/test_orientation_preview.py:9` |
| 93 | `bandscope/exporting/plugin_result_figures.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/spectral_analysis/exporting.py:341`、`bandscope/builtin/spectral_analysis/exporting.py:430`、`tests/builtin/test_spectral_analysis_plugin.py:1133` |
| 94 | `bandscope/exporting/publication_dialog.py` | 迁入插件 | builtin.export | R12E 导出 | 已核销（旧文件已删） | — | — |
| 95 | `bandscope/exporting/publication_export.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/export/blender_batch.py:8`、`bandscope/builtin/export/blender_panel.py:33`、`bandscope/builtin/export/blender_panel.py:432`、`bandscope/builtin/export/direct.py:331`、`bandscope/builtin/export/publication_dialog.py:52`、`bandscope/exporting/recipe_export.py:23`、`tests/builtin/test_export_publication_annotation_drag.py:15`、`tests/builtin/test_export_publication_axis_label_ui.py:19`、`tests/builtin/test_export_publication_fonts.py:11`、`tests/builtin/test_export_publication_orientation_ui.py:10`、`tests/builtin/test_export_publication_ticks.py:11`、`tests/builtin/test_export_publication_title_ui.py:19`、`tests/exporting/test_curve_presentation.py:15`、`tests/exporting/test_display_transfer.py:13`、`tests/exporting/test_local_enhancement.py:7`、`tests/exporting/test_path_slice.py:7`、`tests/exporting/test_publication_export.py:17`、`tests/exporting/test_publication_export.py:902`、`tests/exporting/test_publication_export.py:911`、`tests/exporting/test_publication_export.py:920`、`tests/exporting/test_publication_export.py:930` |
| 96 | `bandscope/exporting/publication_models.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/export/blender.py:179`、`bandscope/builtin/export/blender.py:636`、`bandscope/builtin/export/curve_style_editor.py:568`、`bandscope/builtin/export/direct.py:332`、`bandscope/builtin/export/exporters.py:207`、`bandscope/builtin/export/exporters.py:232`、`bandscope/builtin/export/publication_dialog.py:1175`、`bandscope/builtin/export/publication_dialog.py:1473`、`bandscope/builtin/export/publication_dialog.py:62`、`bandscope/builtin/export/service.py:468`、`bandscope/builtin/spectral_analysis/exporting.py:342`、`bandscope/builtin/spectral_analysis/exporting.py:431`、`bandscope/exporting/blender_project.py:65`、`bandscope/exporting/curve_renderer.py:12`、`bandscope/exporting/orientation_preview.py:11`、`bandscope/exporting/plugin_result_figures.py:45`、`bandscope/exporting/publication_export.py:28`、`bandscope/exporting/publication_renderers.py:42`、`tests/builtin/test_canvas_axis_title.py:108`、`tests/builtin/test_export.py:928`、`tests/builtin/test_export_publication_annotation_drag.py:16`、`tests/builtin/test_export_publication_axis_label_ui.py:20`、`tests/builtin/test_export_publication_fonts.py:12`、`tests/builtin/test_export_publication_orientation_ui.py:11`、`tests/builtin/test_export_publication_output_options_ui.py:19`、`tests/builtin/test_export_publication_recipe_export_ui.py:10`、`tests/builtin/test_export_publication_ticks.py:12`、`tests/builtin/test_export_publication_title_ui.py:20`、`tests/builtin/test_spectral_analysis_plugin.py:1137`、`tests/exporting/test_blender_scene.py:14`、`tests/exporting/test_colorbar_position.py:8`、`tests/exporting/test_curve_presentation.py:16`、`tests/exporting/test_display_transfer.py:14`、`tests/exporting/test_export_effect.py:11`、`tests/exporting/test_illustrator_export.py:17`、`tests/exporting/test_independent_publication.py:8`、`tests/exporting/test_local_enhancement.py:8`、`tests/exporting/test_path_slice.py:8`、`tests/exporting/test_publication_export.py:16`、`tests/exporting/test_publication_export.py:18`、`tests/exporting/test_publication_orientation.py:9`、`tests/exporting/test_recipe_export.py:9` |
| 97 | `bandscope/exporting/publication_renderers.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/export/blender.py:180`、`bandscope/builtin/export/blender_panel.py:433`、`bandscope/builtin/export/blender_project_dialog.py:505`、`bandscope/builtin/export/exporters.py:212`、`bandscope/builtin/export/exporters.py:271`、`bandscope/builtin/export/publication_dialog.py:76`、`bandscope/builtin/export/service.py:488`、`bandscope/builtin/spectral_analysis/exporting.py:289`、`bandscope/builtin/spectral_analysis/exporting.py:348`、`bandscope/exporting/blender_project.py:66`、`bandscope/exporting/blender_scene.py:12`、`bandscope/exporting/curve_renderer.py:203`、`bandscope/exporting/publication_export.py:45`、`bandscope/rendering/slice_locator.py:495`、`tests/builtin/test_export_publication_annotation_drag.py:22`、`tests/builtin/test_export_publication_colorbar_drag_ui.py:10`、`tests/builtin/test_export_publication_fonts.py:16`、`tests/builtin/test_export_publication_orientation_ui.py:133`、`tests/builtin/test_export_publication_ticks.py:130`、`tests/builtin/test_export_publication_ticks.py:15`、`tests/builtin/test_export_publication_ticks.py:169`、`tests/builtin/test_export_publication_ticks.py:187`、`tests/builtin/test_spectral_analysis_plugin.py:1143`、`tests/exporting/test_blender_scene.py:15`、`tests/exporting/test_colorbar_position.py:9`、`tests/exporting/test_curve_presentation.py:17`、`tests/exporting/test_display_transfer.py:15`、`tests/exporting/test_export_effect.py:12`、`tests/exporting/test_export_effect.py:41`、`tests/exporting/test_illustrator_export.py:23`、`tests/exporting/test_independent_publication.py:9`、`tests/exporting/test_local_enhancement.py:13`、`tests/exporting/test_path_slice.py:9`、`tests/exporting/test_publication_export.py:30`、`tests/exporting/test_publication_export.py:472`、`tests/exporting/test_publication_export.py:671`、`tests/exporting/test_publication_export.py:826`、`tests/exporting/test_publication_orientation.py:12` |
| 98 | `bandscope/exporting/recipe_export.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/publication_dialog.py:95`、`tests/builtin/test_export_publication_recipe_export_ui.py:11`、`tests/exporting/test_recipe_export.py:10` |
| 99 | `bandscope/exporting/tabular_export.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/exporters.py:156`、`bandscope/builtin/export/exporters.py:337`、`bandscope/builtin/export/publication_dialog.py:519`、`tests/exporting/test_tabular_export.py:13` |
| 100 | `bandscope/extensions/analysis_host.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 101 | `bandscope/extensions/api.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 102 | `bandscope/extensions/api_reference.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 103 | `bandscope/extensions/catalog.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 104 | `bandscope/extensions/compat.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 105 | `bandscope/extensions/derived_host.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 106 | `bandscope/extensions/packaging.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 107 | `bandscope/extensions/plugin_dialog.py` | 迁入插件 | builtin.shell | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 108 | `bandscope/extensions/plugin_host.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 109 | `bandscope/extensions/plugin_manager.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 110 | `bandscope/extensions/plugin_settings_dialog.py` | 迁入插件 | builtin.shell | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 111 | `bandscope/extensions/plugin_store.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 112 | `bandscope/extensions/projects.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 113 | `bandscope/extensions/sandbox.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 114 | `bandscope/extensions/trial.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 115 | `bandscope/extensions/trust.py` | 迁入内核 | bandscope/kernel/ | R0 收口 | 已核销（旧文件已删） | — | — |
| 116 | `bandscope/extensions/ui.py` | 迁入契约 | bandscope/contracts/ui.py | R0 收口 | 已核销（旧文件已删） | — | — |
| 117 | `bandscope/extensions/upgrade.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 118 | `bandscope/extensions/volume_intro.py` | 删除 | — | R0 收口 | 已核销（已删除） | — | — |
| 119 | `bandscope/processing/compute_backends.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/data/compute_service.py:41`、`tests/builtin/test_data_compute_backends.py:14`、`tests/builtin/test_spectral_analysis_plugin.py:49`、`tests/processing/test_compute_backends.py:6` |
| 120 | `bandscope/processing/denoise_config.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/denoise/pipeline.py:23`、`bandscope/builtin/denoise/pipeline_widget.py:30`、`bandscope/processing/denoise_engines.py:11`、`tests/builtin/test_denoise_pipeline_widget.py:14`、`tests/builtin/test_denoise_plugin.py:40`、`tests/processing/test_denoise_config.py:3`、`tests/processing/test_denoise_engines.py:6` |
| 121 | `bandscope/processing/denoise_engines.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/denoise/pipeline.py:24`、`bandscope/processing/compute_backends.py:214`、`bandscope/processing/compute_backends.py:453`、`tests/builtin/test_denoise_plugin.py:41`、`tests/integration/test_v2_gate2_rework.py:54`、`tests/processing/test_denoise_engines.py:26` |
| 122 | `bandscope/processing/display_transfer.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/canvas/volume_events.py:45`、`bandscope/builtin/display_controls/levels_controls.py:11`、`bandscope/builtin/export/blender_project_dialog.py:31`、`bandscope/builtin/slicing/path_pages.py:32`、`bandscope/core/display_style.py:222`、`bandscope/core/display_style.py:85`、`bandscope/core/view_recipe.py:348`、`bandscope/exporting/blender_project.py:1168`、`bandscope/exporting/blender_project.py:1362`、`bandscope/exporting/blender_scene.py:22`、`bandscope/exporting/publication_renderers.py:1772`、`bandscope/exporting/publication_renderers.py:88`、`bandscope/processing/gpu_display.py:126`、`bandscope/processing/local_enhancement.py:10`、`bandscope/rendering/path_slice.py:13`、`bandscope/rendering/render_core.py:14`、`tests/builtin/test_canvas_volume_events.py:26`、`tests/builtin/test_export_blender_independent_display.py:25`、`tests/core/test_display_style.py:22`、`tests/core/test_display_style.py:78`、`tests/exporting/test_blender_scene.py:18`、`tests/exporting/test_independent_publication.py:10`、`tests/processing/test_display_transfer.py:6`、`tests/processing/test_gpu_display.py:6`、`tests/processing/test_independent_display.py:120`、`tests/processing/test_independent_display.py:8`、`tests/rendering/test_display_transfer.py:14`、`tests/rendering/test_local_enhancement.py:10`、`tests/rendering/test_volume_quality.py:10`、`tests/rendering/test_volume_reveal.py:17` |
| 123 | `bandscope/processing/edc.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/processing/edc_operation.py:30`、`tests/builtin/test_spectral_analysis_plugin.py:50`、`tests/processing/test_edc.py:7` |
| 124 | `bandscope/processing/edc_operation.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/spectral_analysis/contexts.py:12`、`bandscope/builtin/spectral_analysis/recompute.py:10`、`bandscope/builtin/spectral_analysis/runtime.py:15`、`bandscope/builtin/spectral_analysis/sources.py:19`、`bandscope/processing/scientific_analysis.py:12`、`tests/processing/test_edc_operation.py:12` |
| 125 | `bandscope/processing/energy_calibration.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/dialogs.py:1682`、`bandscope/builtin/calibration/dialogs.py:1738`、`bandscope/builtin/calibration/snapshot.py:19`、`bandscope/core/analyzer_core.py:16`、`tests/builtin/test_calibration_plugin.py:42`、`tests/processing/test_energy_calibration.py:6` |
| 126 | `bandscope/processing/gpu_display.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/processing/display_transfer.py:287`、`bandscope/processing/local_enhancement.py:120`、`bandscope/processing/local_enhancement.py:19`、`tests/processing/test_gpu_display.py:5`、`tests/processing/test_independent_display.py:7` |
| 127 | `bandscope/processing/local_enhancement.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/surfaces.py:1823`、`bandscope/builtin/display_controls/render_support.py:14`、`bandscope/builtin/display_controls/state.py:42`、`bandscope/builtin/local_enhancement/controller.py:28`、`bandscope/builtin/local_enhancement/state.py:37`、`bandscope/builtin/local_enhancement/stats.py:14`、`bandscope/builtin/slicing/render_support.py:14`、`bandscope/builtin/spectral_analysis/render_support.py:18`、`bandscope/exporting/publication_export.py:315`、`bandscope/rendering/local_enhancement.py:6`、`tests/builtin/test_display_controls_levels_controls.py:14`、`tests/builtin/test_display_controls_plugin.py:43`、`tests/builtin/test_display_controls_widgets.py:17`、`tests/exporting/test_display_transfer.py:16`、`tests/exporting/test_independent_publication.py:14`、`tests/exporting/test_local_enhancement.py:14`、`tests/integration/test_v2_merge_gate_wiring.py:315`、`tests/processing/test_cumulative_histogram.py:5`、`tests/processing/test_gpu_display.py:7`、`tests/processing/test_independent_display.py:16`、`tests/processing/test_local_enhancement.py:7`、`tests/rendering/test_display_transfer.py:13`、`tests/rendering/test_local_enhancement.py:11`、`tests/rendering/test_render_2d_fast_path.py:9`、`tests/rendering/test_volume_quality.py:14` |
| 128 | `bandscope/processing/momentum_calibration.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/dialogs.py:716`、`bandscope/builtin/calibration/dialogs.py:828`、`bandscope/builtin/calibration/snapshot.py:23`、`bandscope/core/analyzer_core.py:17`、`tests/builtin/test_calibration_plugin.py:46`、`tests/processing/test_momentum_calibration.py:6` |
| 129 | `bandscope/processing/path_slice.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/slicing/path_pages.py:33`、`bandscope/rendering/path_slice.py:14`、`tests/exporting/test_path_slice.py:10`、`tests/processing/test_path_slice.py:7`、`tests/rendering/test_path_slice.py:9` |
| 130 | `bandscope/processing/scientific_analysis.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `tests/builtin/test_spectral_analysis_plugin.py:51`、`tests/processing/test_scientific_analysis.py:9` |
| 131 | `bandscope/rendering/agent_plot.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 132 | `bandscope/rendering/color_mapping.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/colormap_selector.py:22`、`bandscope/builtin/display_controls/widgets.py:23`、`bandscope/builtin/export/blender_project_dialog.py:43`、`bandscope/rendering/render_core.py:15`、`bandscope/rendering/volume_intro.py:23`、`tests/builtin/test_display_controls_colormap_selector.py:16`、`tests/builtin/test_display_controls_colormap_selector.py:54`、`tests/rendering/test_color_mapping.py:9` |
| 133 | `bandscope/rendering/local_enhancement.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/surfaces.py:1119`、`bandscope/exporting/publication_export.py:335`、`bandscope/exporting/publication_renderers.py:1009`、`bandscope/exporting/publication_renderers.py:1771`、`bandscope/rendering/render_core.py:1577`、`bandscope/rendering/render_core.py:1935`、`tests/exporting/test_display_transfer.py:17`、`tests/exporting/test_independent_publication.py:15`、`tests/exporting/test_local_enhancement.py:15`、`tests/processing/test_local_enhancement.py:9`、`tests/rendering/test_display_transfer.py:15`、`tests/rendering/test_local_enhancement.py:12` |
| 134 | `bandscope/rendering/path_slice.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/dialogs.py:37`、`bandscope/builtin/slicing/runtime.py:25`、`bandscope/exporting/plugin_result_figures.py:15`、`bandscope/exporting/publication_export.py:26`、`bandscope/exporting/publication_renderers.py:41`、`tests/rendering/test_path_slice.py:10` |
| 135 | `bandscope/rendering/refresh_pipeline.py` | 保留 | 原地 | R0 守护 | 保留 | — | `tests/builtin/test_data_compute_backends.py:125`、`tests/processing/test_compute_backends.py:7`、`tests/rendering/test_refresh_pipeline.py:7` |
| 136 | `bandscope/rendering/render_core.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/service.py:258`、`bandscope/builtin/canvas/surfaces.py:1513`、`bandscope/builtin/canvas/surfaces.py:1937`、`bandscope/builtin/export/blender_project_dialog.py:485`、`bandscope/exporting/publication_export.py:211`、`bandscope/exporting/publication_renderers.py:1722`、`bandscope/exporting/publication_renderers.py:1770`、`bandscope/exporting/publication_renderers.py:1788`、`bandscope/exporting/publication_renderers.py:40`、`bandscope/rendering/local_enhancement.py:160`、`bandscope/rendering/local_enhancement.py:212`、`bandscope/rendering/local_enhancement.py:45`、`bandscope/rendering/local_enhancement.py:76`、`bandscope/rendering/path_slice.py:15`、`bandscope/rendering/slice_locator.py:498`、`tests/builtin/test_canvas_axis_title.py:168`、`tests/builtin/test_canvas_render_quality.py:179`、`tests/exporting/test_display_transfer.py:18`、`tests/exporting/test_export_effect.py:13`、`tests/exporting/test_independent_publication.py:63`、`tests/exporting/test_local_enhancement.py:16`、`tests/exporting/test_publication_export.py:39`、`tests/processing/test_local_enhancement.py:8`、`tests/rendering/test_alpha_channel.py:13`、`tests/rendering/test_axis_titles.py:18`、`tests/rendering/test_color_lock.py:20`、`tests/rendering/test_display_transfer.py:16`、`tests/rendering/test_local_enhancement.py:15`、`tests/rendering/test_render_2d_aspect.py:14`、`tests/rendering/test_render_2d_fast_path.py:10`、`tests/rendering/test_volume_quality.py:15`、`tests/rendering/test_volume_render_session.py:8`、`tests/rendering/test_volume_reveal.py:18` |
| 137 | `bandscope/rendering/slice_locator.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/slice_locator.py:14`、`bandscope/builtin/canvas/slice_locator_host.py:20`、`bandscope/builtin/data/drawing_ratio_dialog.py:184`、`tests/builtin/test_canvas_slice_locator.py:14`、`tests/builtin/test_canvas_slice_locator_host.py:16`、`tests/rendering/test_slice_locator.py:8` |
| 138 | `bandscope/rendering/volume_intro.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/canvas/surfaces.py:1514`、`tests/builtin/test_canvas_volume_intro.py:12`、`tests/rendering/test_volume_intro_overlay.py:12` |
| 139 | `bandscope/ui/agent_cards.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 140 | `bandscope/ui/agent_common.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 141 | `bandscope/ui/agent_config.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 142 | `bandscope/ui/agent_dialog.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 143 | `bandscope/ui/agent_export_dialog.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 144 | `bandscope/ui/agent_pet.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 145 | `bandscope/ui/agent_settings.py` | 迁入插件 | builtin.agent | R0 收口（R9C 完成后） | 已核销（旧文件已删） | — | — |
| 146 | `bandscope/ui/axis_assignment_dialog.py` | 迁入插件 | builtin.data | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 147 | `bandscope/ui/axis_interval_bar.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 148 | `bandscope/ui/axis_interval_controller.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 149 | `bandscope/ui/axis_title_controller.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 150 | `bandscope/ui/blank_control_page.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 151 | `bandscope/ui/camera_view_controls.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 152 | `bandscope/ui/canvas_overlay.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 153 | `bandscope/ui/colormap_selector.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 154 | `bandscope/ui/control_layout_utils.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/timeline_bar.py:21`、`bandscope/builtin/workspace/source_switcher.py:21` |
| 155 | `bandscope/ui/control_page_base.py` | 保留 | 原地 | R0 守护 | 保留 | — | — |
| 156 | `bandscope/ui/crop_controls.py` | 迁入插件 | builtin.crop_selection | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 157 | `bandscope/ui/day_night_switch.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/shell/service.py:279`、`tests/builtin/test_shell_slots.py:218` |
| 158 | `bandscope/ui/denoise_control_utils.py` | 迁入插件 | builtin.denoise | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 159 | `bandscope/ui/denoise_pipeline.py` | 迁入插件 | builtin.denoise | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 160 | `bandscope/ui/drawing_ratio_dialog.py` | 迁入插件 | builtin.data | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 161 | `bandscope/ui/energy_calibration_dialog.py` | 迁入插件 | builtin.calibration | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 162 | `bandscope/ui/enhancement_controls.py` | 迁入插件 | builtin.local_enhancement | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 163 | `bandscope/ui/file_dialogs.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/data/ui_controller.py:61`、`bandscope/builtin/export/publication_dialog.py:50`、`plugins/flat_band_opacity/entry.py:20` |
| 164 | `bandscope/ui/floating_layer.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/crop_selection/crop_controls.py:25`、`tests/builtin/test_display_controls_axis_interval_bar.py:24` |
| 165 | `bandscope/ui/fluent_icon.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/export/blender_project_dialog.py:44`、`bandscope/builtin/workspace/page_tree.py:40`、`bandscope/builtin/workspace/view_grid.py:38`、`tests/builtin/test_export_blender_panel_ui.py:20` |
| 166 | `bandscope/ui/groove_painting.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/levels_controls.py:12` |
| 167 | `bandscope/ui/interactive_crop_box.py` | 迁入插件 | builtin.crop_selection | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 168 | `bandscope/ui/levels_controls.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 169 | `bandscope/ui/momentum_calibration_dialog.py` | 迁入插件 | builtin.calibration | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 170 | `bandscope/ui/mpl_canvas.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/calibration/dialogs.py:11`、`bandscope/builtin/canvas/surfaces.py:61`、`bandscope/builtin/canvas/test_surfaces.py:59`、`bandscope/builtin/data/drawing_ratio_dialog.py:29`、`bandscope/builtin/spectral_analysis/providers.py:294`、`plugins/edc_waterfall/waterfall_page.py:106`、`tests/builtin/test_canvas_2d_mapping.py:42` |
| 171 | `bandscope/ui/numeric_wheel.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/crop_selection/crop_controls.py:26`、`tests/plugins/flat_band_opacity/test_flat_band_panel.py:16` |
| 172 | `bandscope/ui/opacity_controls.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 173 | `bandscope/ui/opacity_interpolation_switch.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 174 | `bandscope/ui/page_render_control.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 175 | `bandscope/ui/page_tree.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 176 | `bandscope/ui/path_slice_controls.py` | 迁入插件 | builtin.slicing | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 177 | `bandscope/ui/plot_coordinate_tooltip.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 178 | `bandscope/ui/relief_painting.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/levels_controls.py:13` |
| 179 | `bandscope/ui/result_workspace.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 180 | `bandscope/ui/rotation_dial.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 181 | `bandscope/ui/selection_box_controls.py` | 迁入插件 | builtin.crop_selection | R12D1 去噪/增强/切片/裁剪 | 已核销（旧文件已删） | — | — |
| 182 | `bandscope/ui/settings_dialog.py` | 迁入插件 | builtin.shell | R12D2 定标/数据/外壳/能谱/持久化 | 已核销（旧文件已删） | — | — |
| 183 | `bandscope/ui/slice_locator.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 184 | `bandscope/ui/source_switcher.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 185 | `bandscope/ui/theme.py` | 保留 | 原地 | R13 白名单清零 | 保留 | 守护白名单条目 | `bandscope/builtin/calibration/dialogs.py:38`、`bandscope/builtin/canvas/axis_title_controller.py:26`、`bandscope/builtin/canvas/plot_coordinate_tooltip.py:5`、`bandscope/builtin/canvas/quality_settings.py:23`、`bandscope/builtin/canvas/service.py:638`、`bandscope/builtin/canvas/slice_locator.py:13`、`bandscope/builtin/canvas/surfaces.py:31`、`bandscope/builtin/crop_selection/crop_controls.py:23`、`bandscope/builtin/crop_selection/selection_box_controls.py:15`、`bandscope/builtin/data/axis_assignment_dialog.py:42`、`bandscope/builtin/data/drawing_ratio_dialog.py:27`、`bandscope/builtin/data/settings_page.py:15`、`bandscope/builtin/denoise/pipeline_widget.py:31`、`bandscope/builtin/denoise/widgets.py:10`、`bandscope/builtin/display_controls/axis_interval_bar.py:14`、`bandscope/builtin/display_controls/axis_interval_controller.py:26`、`bandscope/builtin/display_controls/camera_view_controls.py:18`、`bandscope/builtin/display_controls/colormap_selector.py:20`、`bandscope/builtin/display_controls/levels_controls.py:10`、`bandscope/builtin/display_controls/rotation_dial.py:13`、`bandscope/builtin/display_controls/timeline_bar.py:20`、`bandscope/builtin/display_controls/widgets.py:10`、`bandscope/builtin/export/blender_panel.py:19`、`bandscope/builtin/export/blender_project_dialog.py:20`、`bandscope/builtin/export/curve_style_editor.py:25`、`bandscope/builtin/export/publication_dialog.py:51`、`bandscope/builtin/local_enhancement/enhancement_controls.py:6`、`bandscope/builtin/shell/feedback_style.py:10`、`bandscope/builtin/shell/plugin_manager.py:39`、`bandscope/builtin/shell/provider_settings.py:34`、`bandscope/builtin/shell/recovery_banner.py:14`、`bandscope/builtin/shell/service.py:19`、`bandscope/builtin/shell/toast.py:15`、`bandscope/builtin/slicing/path_slice_controls.py:23`、`bandscope/builtin/spectral_analysis/providers.py:325`、`bandscope/builtin/updates/settings_page.py:27`、`bandscope/builtin/workspace/page_tree.py:39`、`bandscope/builtin/workspace/source_switcher.py:20`、`bandscope/builtin/workspace/view_grid.py:37`、`bandscope/builtin/workspace/widgets.py:22`、`bandscope/rendering/local_enhancement.py:161`、`bandscope/rendering/path_slice.py:11`、`bandscope/rendering/render_core.py:11`、`plugins/edc_waterfall/settings_page.py:10`、`plugins/edc_waterfall/settings_panel.py:14`、`plugins/edc_waterfall/waterfall_page.py:166`、`plugins/flat_band_opacity/controls.py:30`、`plugins/flat_band_opacity/entry.py:41`、`plugins/integral_demo/panel.py:10`、`plugins/voxel_swarm_intro/settings_page.py:9`、`plugins/voxel_swarm_intro/settings_panel.py:21`、`tests/builtin/test_calibration_plugin.py:1176`、`tests/builtin/test_calibration_plugin.py:941`、`tests/builtin/test_canvas_axis_title.py:109`、`tests/builtin/test_canvas_plot_coordinate_tooltip.py:10`、`tests/builtin/test_denoise_anchor_probe.py:103`、`tests/builtin/test_denoise_pipeline_widget.py:24`、`tests/builtin/test_display_controls_axis_interval_bar.py:22`、`tests/builtin/test_display_controls_integration.py:50`、`tests/builtin/test_display_controls_levels_controls.py:15`、`tests/builtin/test_display_controls_opacity_controls.py:14`、`tests/builtin/test_display_controls_opacity_controls.py:653`、`tests/builtin/test_display_controls_opacity_controls.py:664`、`tests/builtin/test_display_controls_opacity_interpolation_switch.py:15`、`tests/builtin/test_shell_settings.py:29`、`tests/builtin/test_shell_slots.py:94`、`tests/builtin/test_updates_controller.py:189`、`tests/builtin/test_updates_installer_flow.py:95`、`tests/builtin/test_updates_service.py:618`、`tests/builtin/test_updates_settings_flows.py:134`、`tests/builtin/test_workspace_page_tree.py:30`、`tests/builtin/test_workspace_source_switcher.py:12`、`tests/builtin/test_workspace_ui.py:21`、`tests/builtin/test_workspace_view_grid.py:31`、`tests/core/test_resources.py:49`、`tests/integration/test_v2_denoise_probes.py:74`、`tests/integration/test_v2_gate2_rework.py:114`、`tests/integration/test_v2_merge_gate_wiring.py:67`、`tests/integration/test_v2_vertical_slice.py:170`、`tests/rendering/test_axis_titles.py:19` |
| 186 | `bandscope/ui/timeline_bar.py` | 迁入插件 | builtin.display_controls | R12A 显示控件 | 已核销（旧文件已删） | — | — |
| 187 | `bandscope/ui/toast.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/shell/toast.py:16` |
| 188 | `bandscope/ui/ui_controls.py` | 保留 | 原地 | R0 守护 | 保留 | — | `bandscope/builtin/display_controls/rotation_dial.py:14`、`bandscope/builtin/display_controls/timeline_bar.py:28`、`bandscope/builtin/display_controls/widgets.py:25`、`plugins/flat_band_opacity/controls.py:31`、`plugins/voxel_swarm_intro/settings_panel.py:22`、`tests/builtin/test_display_controls_axis_interval_controller.py:27` |
| 189 | `bandscope/ui/view_frame_overlay.py` | 迁入插件 | builtin.canvas | R12C 画布 | 已核销（旧文件已删） | — | — |
| 190 | `bandscope/ui/view_grid.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 191 | `bandscope/ui/view_mime.py` | 迁入插件 | builtin.workspace | R12B 工作区 | 已核销（旧文件已删） | — | — |
| 192 | `bandscope/updates/matelab_source.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 193 | `bandscope/updates/net.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 194 | `bandscope/updates/sources.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 195 | `bandscope/updates/update_controller.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 196 | `bandscope/updates/update_service.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |
| 197 | `bandscope/updates/update_settings_dialog.py` | 迁入插件 | builtin.updates | R0 收口 | 已核销（旧文件已删） | — | — |

