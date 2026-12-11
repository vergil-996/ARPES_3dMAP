# 方向 B · 视图切换与刷新

在多视图切换、页面树切页、关闭视图或切换数据源时，焦点与画布必须始终对应到正确的页面；任何后台计算（体数据/切片/去噪、局部增强 ROI 去噪、显示统计、去噪后的延迟重绘）晚到时，也只能更新仍然有效的目标，不得覆写新页缓存、误画到已关闭的停靠画布或抢回焦点。日期：2026-12-11；状态：已实施（2026-12-11）——自动化验收通过，真实窗口验收未执行，改动未提交。[解耦总计划](decoupling-roadmap.md)

## 现状与本轮缺口

多视图每视图独立渲染面与交互隔离（v1.26.0）、连续裁剪/置空焦点误跳与 `activate_view()` 失焦复位（v1.26.1），以及方向 A 的页级选区解耦（2026-12-11）已落地。[多视图网格约定](multi-view-grid.md) · [多视图隔离专项](multi-view-focus-isolation.md) · [裁剪与框选专项](crop-and-selection-decoupling.md) · [方向 A 子计划](source-page-state.md)

核对源码后，方向 B 仍有以下 4 处缺口需要本轮收口：

| 事项 | 现状归属与已核实问题 | 本轮判据 |
| --- | --- | --- |
| 视图切换与页面激活时序 | `activate_view()` 顺序是 `view_deactivating` → 切渲染面 → `page_activated` → `view_activated`；但页面树点击、数字快捷键等直接走 `activate_page()` 且目标页已有独立视图时，`_sync_view_binding()` 在 `page_activated` **之前**就发出 `view_activated`，导致 `_on_view_focused()` 提前清掉 `_blurred_image_state` 并弹出浮窗/旋钮，随后 `on_result_page_activated()` 落盘旧页时误写新视图工具条状态并把刚弹出的浮窗/面板全部关掉。此外，单视图下从页面树切到无视图的另一页（复用同一视图）不会触发失焦钩子，裁剪/框选工具会保持开启并顺手给新页挂出盒框。[工作区](../../bandscope/ui/result_workspace.py) · [主窗口](../../bandscope/app/refactored_app.py) | 两条入口严格遵循同一顺序：`view_deactivating(old)` → `_activate_view_surfaces(new)` → `page_activated(page_id)` → `view_activated(new)`；旧页落盘与新视图浮窗恢复不受路径差异影响；在同一视图内切到不同页面时自动退出裁剪/框选工具（按钮置灰、浮窗隐藏、不给新页自动建草稿盒，同时保留旧页已存选区数据）。 |
| 批量重渲染的中止与退出 | `ViewWorkspaceController.refresh_all_views()` 通过 `_refresh_timer` 逐个激活视图，但 `shutdown()` 未停止 `_refresh_timer`、未复位 `_view_bulk_refresh`；轮询途中用户点选视图、拖入建视图、关视图或切源不会中止队列，后续定时回调会把焦点抢回队列视图和旧 `_refresh_restore`。[视图控制器](../../bandscope/app/view_integration.py) | 提供显式中止入口，在用户交互、切源与 `shutdown()` 时立刻停表清队列并恢复非批量态，后续不再抢回焦点。 |
| 刷新目标与晚到结果拦截 | `RefreshRequest` 只有 `page_id`（无 `view_id` / `source_id`）。关掉最后一个视图后 `active_view_id` 变 `None` 但 `current_page_id` 不变且未取消任务，晚到结果仍画进停靠隐藏的渲染面；关视图后重开同页新视图（新 `view_id`）也无法区分旧视图在途请求。`_on_refresh_result` 在目标校验前就写入 `_computed_volume_cache` / `_axis_prefix_cache` / `_second_derivative_volume_cache`；`_on_refresh_failed` 缺目标校验；去噪完成后的 `QTimer.singleShot(0, ...)` 未核对发起时的目标仍有效。[刷新管线](../../bandscope/rendering/refresh_pipeline.py) · [主窗口](../../bandscope/app/refactored_app.py) · [切源事务](../../bandscope/app/source_workspace.py) | 刷新请求与协调器以 `(source_id, page_id, view_id)` 判定目标；写缓存、渲染、改状态栏与延迟重绘前均先验目标，关闭/重开视图或切源后晚到结果一律丢弃。 |
| 增强 ROI 与显示统计后台通道 | `_EnhancementRoiTask` 与 `_DisplayStatsTask` 各自维护独立线程池与轮询定时器，均不绑定 `page_id` / `view_id`；切页与关视图不作废，切源时 `_clear_interaction_objects()` 漏调 `_invalidate_enhancement_roi()`。同源切页后晚到结果仍向**当前活动页**发起 `request_refresh`，且在途期间会卡住 `_finish_ui_refresh()` 里的 `_render_exact_ready = False`。[局部增强接入](../../bandscope/app/enhancement_integration.py) · [主窗口](../../bandscope/app/refactored_app.py) · [切源事务](../../bandscope/app/source_workspace.py) | 两条后台通道均绑定刷新目标；切页、关视图、切源统一作废，晚到结果不触发他页刷新、不阻塞当前页 `_render_exact_ready`。 |

**本轮不做：** 不把单 worker 的 `RefreshCoordinator` 改成多视图并行计算队列；不动插件后台分析与派生任务（`bandscope/extensions/plugin_host.py`、`analysis_host.py` 归属方向 E）；不动分析计算入口（方向 C）与导出契约（方向 D）。

## 目标契约与接入范围

**刷新目标值对象（脱离主窗口可单测）。** 在 `bandscope/rendering/refresh_pipeline.py` 新增冻结数据对象 `RefreshTarget(page_id, view_id=None, source_id=None)` 及 `matches(current)` 匹配方法：按 `page_id` 必配，请求携带 `source_id` 时须与当前源一致，请求携带 `view_id` 时须与当前视图一致（当前无活动视图 `view_id=None` 时，带具体 `view_id` 的视觉请求一律不匹配）。`RefreshRequest` 新增可选默认值字段 `view_id: Optional[str] = None`、`source_id: Optional[str] = None` 与只读 `target` 属性，保持既有 5 参数位置构造完全兼容。

**协调器扩展。** `RefreshCoordinator.make_request()` 与 `make_quality_pair()` 增加可选关键字参数 `view_id=None, source_id=None`，新增 `cancel_view(view_id)` 与 `cancel_source(source_id)`：按视图或源清理待派发槽位（`_pending_preview`、`_pending_exact`、`_pending_compute`）并递增对应页代数，使在途任务完成时不发射 `result_ready`、`failed` 与 `status_changed("complete")`。同时保留既有 `cancel_page(page_id)` 与旋转晚到预览（`present_late_preview`）规则——仅在目标仍有效且同一旋转手势内才允许呈递。注意兼容测试替身 `_RefreshCoordinatorStub` 的签名。[去噪集成测试](../../tests/integration/test_denoise_pipeline.py)

**统一视图切换时序与同视图切页退工具。** 在 `ResultWorkspace.activate_page(page_id)` 中，把 `_sync_view_binding(page_id)` 的 `view_activated` 发出时机延后到 `page_activated.emit(page_id)` **之后**，同时保持 `view_deactivating(previous)` 与 `_activate_view_surfaces(active_view_id)` 在 `page_activated.emit(page_id)` **之前**，使直接激活已有视图页与 `activate_view()` 遵循完全一致的四步时序。切到不同页面（`previous_page_id != page_id`）且**未发生视图切换**（同视图重绑，未经过 `_on_view_about_to_blur`）时，在 `on_result_page_activated(page_id)` 的 `_activate_crop_context` 与 `global_refresh()` 之前退出当前裁剪/框选模式（停用两个控制器、收起浮窗、按钮同步置灰，并将当前视图 `interaction` 的 `active_box_mode` 与浮窗显隐复位为 `"none"` / `False`，避免额外触发一次渲染）：
- 同视图重绑到新页时，工具自动退回 `none`，不会把旧页的裁剪/框选模式带进新页，也不会删除旧页在 `PageSelections` 中已保存的选区数据；
- 跨视图切到已有视图 `V2` 时（已走 `_on_view_about_to_blur(V1)` 且活动渲染面已切至 `V2`），不覆写 `V2.interaction` 中记住的工具状态与浮窗显隐，由随后的 `view_activated(V2)` 照常恢复 `V2` 自己的工具模式与浮窗。
同时复核 `install_source_state()` 中 `source_tree_changed` 触发 `refresh_all_views()` 的时机，避免在 `current_page_id` 与 `_sync_view_binding` 尚未落定前启动批量重渲染。[工作区](../../bandscope/ui/result_workspace.py) · [裁剪与框选接入](../../bandscope/app/crop_integration.py)

**批量重渲染中止。** `ViewWorkspaceController` 新增 `cancel_bulk_refresh()`：停止 `_refresh_timer`、清空 `_refresh_queue` 与 `_refresh_restore`、复位 `_refreshing` 与 `_set_bulk_refresh(False)`。在 `shutdown()`、`on_view_clicked()`、`on_page_drop_requested()` 以及切源失效任务入口调用它，保证用户交互与切源立即终止旧批量刷新。[视图控制器](../../bandscope/app/view_integration.py)

**宿主前置校验与异步通道收口。**
- 宿主提供统一的 `_active_refresh_target()`，组合当前 `page_id`、活动 `view_id`（无活动视图时为 `None`）及当前源标识（`_source_cache_namespace()` 与 `id(self.original_raw_data)`，同时覆盖切源与同源定标/重设轴替换 core）。
- 关闭视图（`_destroy_view_surfaces` / `close_view`）时取消该视图对应的刷新任务及增强/统计后台任务；当工作区无活动视图（最后一个视图已关闭、渲染面停靠隐藏）时，视觉页刷新不向停靠画布派发或渲染。
- `_on_refresh_result` 在写入 `_computed_volume_cache`、`_axis_prefix_cache`、`_second_derivative_volume_cache`、`display_cache` 及渲染之前，先校验目标仍有效；`_on_refresh_failed` 对普通页面刷新同样先校验目标，再修改 `_render_exact_ready` 与状态栏。
- 全局/作用域去噪完成后的 `QTimer.singleShot(0, ...)` 捕获发起时的源与目标信息，触发时若已切源或已无有效视图则静默放弃。
- `_EnhancementRoiTask` 与 `_DisplayStatsTask` 均记录发起时的 `RefreshTarget`；切页（`on_result_page_activated`）、关视图（`_destroy_view_surfaces`）与切源（`_invalidate_pending_tasks` / `_clear_interaction_objects`）统一调用 `_invalidate_enhancement_roi()` 与 `_invalidate_display_statistics()`；轮询回写前核对目标，`_finish_ui_refresh()` 仅在任务目标匹配当前目标时才保持 `_render_exact_ready = False`。

**共享文件与协作边界。** 方向 B 主责 `bandscope/rendering/refresh_pipeline.py`、`bandscope/ui/result_workspace.py`、`bandscope/app/view_integration.py`、`bandscope/app/enhancement_integration.py` 及对应测试；`bandscope/app/refactored_app.py`、`bandscope/app/view_surfaces_host.py`、`bandscope/app/source_workspace.py` 为共享文件，按 [模块地图](../architecture/repository-map.md) 协调修改。实施前先运行 `git status --short` 核对工作区已有改动（尤其方向 A 变更），严禁覆盖其他任务成果。

## 独立验收

### 一、刷新目标与协调器规则可脱离主窗口独立验证

在 [刷新管线测试](../../tests/rendering/test_refresh_pipeline.py) 中仅使用 `RefreshTarget` 与 `RefreshCoordinator`（无需主窗口或渲染面）：
1. 验证 `RefreshTarget.matches()`：同页同视图同源匹配；`page_id`、`view_id` 或 `source_id` 任一不一致不匹配；目标已无活动视图（`current.view_id is None`）时，带 `view_id` 的请求不匹配。
2. `cancel_view(view_id)` 拦截该视图的在途 worker 与待派发 preview/exact/compute，不发出 `result_ready`、`failed` 或 `status_changed("complete")`，同时不影响另一视图（不同 `view_id`）的正常派发与回传。
3. `cancel_source(source_id)` 拦截旧源在途任务与待派发槽位，新源提交同 `page_id` 或新 `page_id` 的请求正常交付。
4. 保持既有 12 项节流合并、旋转晚到预览与取消后下一轮旋转用例全部通过。

### 二、视图切换时序一致且批量重渲染不抢焦点

在 [工作区视图测试](../../tests/integration/test_view_workspace.py)、[视图控制器测试](../../tests/integration/test_view_controller.py) 与 [多视图隔离测试](../../tests/integration/test_view_isolation.py) 补齐以下场景：
1. 两个已打开视图 `(V1, P1)` 与 `(V2, P2)`，V1 处于活动态并带有不同的底条/工具条状态，V2 记住自己的工具模式（如 `crop` 或 `box_select`）与可见浮窗。直接调用 `workspace.activate_page(P2)`（模拟页面树点击或快捷键），断言信号与切换顺序严格为 `view_deactivating(V1)` → `_activate_view_surfaces(V2)` → `page_activated(P2)` → `view_activated(V2)`。
2. 沿用上述链路验证宿主侧状态：P1 落盘保存的是 V1 失焦前的工具条状态（未被 V2 覆盖），V2 聚焦后工具模式与浮窗保持打开（未被 `on_result_page_activated` 关掉）。
3. 单视图下在 P1 开启裁剪或框选工具（按钮置黑、浮窗可见），直接调用 `workspace.activate_page(P2)`（P2 无独立视图、复用同一视图 V1）：断言切到 P2 后裁剪与框选工具均自动退出（`active_box_mode == "none"`、控制器 `enabled` 为 `False`、按钮置灰、浮窗隐藏、不给 P2 自动新建裁剪草稿或框选），同时 P1 已保存的选区条目在 `PageSelections` 中完整保留。
4. `refresh_all_views()` 在 `_render_exact_ready = False` 处于轮询等待途中：
   - 用户点击另一视图或拖入页面时，批量队列立刻中止，`_view_bulk_refresh` 复位为 `False`，随后定时回调不再把焦点切回旧视图或 `_refresh_restore`；
   - 调用 `controller.shutdown()` 时，`_cover_timer` 与 `_refresh_timer` 均停止，`_refreshing` 与 `_view_bulk_refresh` 复位。

### 三、晚到后台结果在切页、关视图、重开视图与切源后只更新有效目标

新增 `tests/integration/test_refresh_target_gating.py`（使用合成数据与受控延迟任务，不依赖 `.local/data/`）：
1. **切页晚到**：对页 P1 发起异步刷新，在结果返回前切到 P2；旧结果晚到后既不渲染到 P2 画布，也不覆写 `_computed_volume_cache` / `_axis_prefix_cache` / `_second_derivative_volume_cache`，失败回调也不改 P2 的 `_render_exact_ready` 与状态栏。
2. **关最后一个视图与重开同页新视图**：对 `(V1, P1)` 发起异步刷新后关闭 V1（此时 `active_view_id is None` 但 `current_page_id == P1`），旧结果晚到不得渲染到停靠画布；若立刻重新为 P1 打开新视图 `V2`，V1 的旧结果仍被拦截，只有 V2 自己的请求可以更新画布。
3. **跨源晚到与去噪延迟回调**：源甲发起普通刷新或去噪任务，完成后/在途中切到源乙；旧结果以及去噪完成后排入的 `QTimer.singleShot(0, ...)` 不得向源乙发起刷新或改写源乙缓存。
4. **增强 ROI 与显示统计后台通道**：在 P1 发起 `_EnhancementRoiTask` 与 `_DisplayStatsTask`，结果返回前切到 P2（同源）或关闭视图或切源；断言新页面 `_finish_ui_refresh()` 正常将 `_render_exact_ready` 置 `True`，且旧任务轮询返回后被丢弃、不再向当前页触发 `request_refresh`。

## 实施顺序与验收命令

1. **刷新目标与协调器**：先在 `bandscope/rendering/refresh_pipeline.py` 落地 `RefreshTarget`、`RefreshRequest` 可选字段及 `cancel_view` / `cancel_source`，补齐 `tests/rendering/test_refresh_pipeline.py` 并验证通过。
2. **视图切换时序与批量刷新中止**：调整 `bandscope/ui/result_workspace.py` 与 `bandscope/app/view_integration.py`，补齐 `test_view_workspace.py`、`test_view_controller.py`、`test_view_isolation.py` 并验证通过。
3. **宿主前置校验与增强异步通道收口**：接入 `refactored_app.py`、`view_surfaces_host.py`、`source_workspace.py`、`enhancement_integration.py`，新增 `tests/integration/test_refresh_target_gating.py` 并补齐必要替身兼容。
4. **回归与真实窗口复核**：先跑定向与相邻回归，集成前跑全量回归；真实验证使用 `.local/data/WSe2_step.npz` 在实窗下复核多视图页面树切换、去噪/旋转途中关视图与切源（未执行则如实标注）。[开发与测试](../development/testing.md)

实施后从仓库根目录执行以下命令：

```powershell
python -m unittest tests.rendering.test_refresh_pipeline -v
python -m unittest tests.integration.test_view_workspace tests.integration.test_view_controller tests.integration.test_view_isolation tests.integration.test_refresh_target_gating -v
python -m unittest tests.integration.test_denoise_pipeline tests.integration.test_local_enhancement_controls tests.integration.test_source_workspaces tests.integration.test_view_zoom tests.integration.test_crop_integration -v
python -m unittest discover -s tests -t . -v
```

## 实施与验收记录（2026-12-11）

**落地内容**

1. `bandscope/rendering/refresh_pipeline.py`：新增冻结值对象 `RefreshTarget(page_id, view_id=None, source_id=None)` 与 `matches(current)`；`RefreshRequest` 增加可选 `view_id` / `source_id` 与只读 `target`（既有 5 参数位置构造不变）；`make_request()` / `make_quality_pair()` 增加 `view_id` / `source_id` 关键字；新增 `cancel_view()` / `cancel_source()`，清理待派发槽位并把在途请求的代数记入 `_cancelled_generations`，完成时不发 `result_ready` / `failed` / `status_changed("complete")`，旋转晚到预览一并失去资格。
2. `bandscope/ui/result_workspace.py`：`_sync_view_binding()` 改为返回待补发的视图 id，`view_activated` 移到 `page_activated` 之后，与 `activate_view()` 严格同序；新增 `activation_view_switched`（本次激活是否伴随视图切换）供宿主区分「同视图重绑」与「切到另一个视图」；`install_source_state()` 的 `source_tree_changed` 改到当前页与视图绑定落定之后再发。
3. `bandscope/app/view_integration.py`：新增 `cancel_bulk_refresh()`，在 `shutdown()`、`on_view_clicked()`、`on_page_drop_requested()` 与切源失效入口调用；`refresh_all_views()` 新一轮先覆盖旧队列；`_poll_refresh()` 在队列已中止时直接作废。
4. 宿主：`refactored_app.py` 新增 `_active_refresh_target()` / `_active_source_id()` / `_active_refresh_view_id()` / `_refresh_target_is_current()` / `_has_active_view_for_refresh()`；`request_refresh()` 给请求带上视图与源标识，无活动视图时不派发；`_dispatch_refresh_request()`、`_on_refresh_result()`（写缓存 / 渲染前）与 `_on_refresh_failed()`（普通页面刷新）先验目标；去噪完成后的延迟重绘改走 `_schedule_denoise_followup_refresh()`；切页统一作废增强 ROI 与显示统计，并在同视图换页时退出裁剪 / 框选工具（`_exit_box_tools_for_page_switch()`）；`_finish_ui_refresh()` 只在后台任务仍指向当前目标时才保持 `_render_exact_ready = False`。`view_surfaces_host.py` 的 `_destroy_view_surfaces()` 调 `_cancel_refresh_for_view()`；`source_workspace.py` 的 `_invalidate_pending_tasks()` 按源作废并停掉批量重渲染，`_clear_interaction_objects()` 补上 `_invalidate_enhancement_roi()`；`enhancement_integration.py` 两条后台通道记录发起时的 `RefreshTarget`，轮询回写前核对。

**自动化验收**（仓库根目录，`.\.venv\Scripts\python.exe`）

- `tests.rendering.test_refresh_pipeline`：23 项通过（原有 12 项 + 新增 11 项）。
- `test_view_workspace` + `test_view_controller` + `test_view_isolation` + `test_refresh_target_gating`：87 项通过（新增四步时序、同视图换页退工具、批量刷新中止与晚到结果判定）。
- 相邻回归 `test_denoise_pipeline` + `test_local_enhancement_controls` + `test_source_workspaces` + `test_view_zoom` + `test_crop_integration`：153 项通过。
- 全量回归 `python -m unittest discover -s tests -t . -v`：3418 项通过（约 384 s，日志 `.local/logs/full-regression-view-switching-final.log`）。首轮全量曾有 2 项 `test_volume_multiview_swarm` 报错（控制器被 `__new__` 部分构造时 `cancel_bulk_refresh()` 取不到 `_refresh_timer`），已改为缺定时器即视为无队列后复跑通过。

**未执行 / 待办**

- 真实窗口验收未执行：未用 `.local/data/WSe2_step.npz` 在实窗下复核多视图页面树切换、去噪 / 旋转途中关视图与切源；上述结论只覆盖自动化契约。
- 改动未提交；工作区同时存在方向 A 的未提交改动（`bandscope/ui/selection_box_controls.py`、`bandscope/core/page_selections.py`、`tests/integration/test_source_workspaces.py` 等），提交前需按任务范围分开核对。
